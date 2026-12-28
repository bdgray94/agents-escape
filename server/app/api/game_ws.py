from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import ValidationError

from app.protocol import ActionRequest, ActionResult, ChunkDataPayload, WorldEventView
from app.sim.engine import WorldEngine

PLAY_UI_DIR = Path(__file__).resolve().parents[1] / "play_ui"
PLAY_HTML_PATH = PLAY_UI_DIR / "index.html"


class GameConnectionManager:
    """Manages connected Inhabitant Mode clients (e.g., Godot 4 desktop client)."""

    def __init__(self, engine: WorldEngine) -> None:
        self.engine = engine
        self._sockets: dict[str, WebSocket] = {}
        self.engine.add_tick_listener(self._on_tick)
        self.engine.add_action_result_listener(self._on_action_result)

    @property
    def connected_count(self) -> int:
        return len(self._sockets)

    async def connect(self, websocket: WebSocket, entity_id: str, name: str) -> str:
        await websocket.accept()
        entity = self.engine.ensure_entity(entity_id=entity_id, name=name, kind="player")
        prev_ws = self._sockets.get(entity.id)
        self._sockets[entity.id] = websocket
        if prev_ws is not None and prev_ws is not websocket:
            try:
                await prev_ws.close(code=4000, reason="Signed in from another session")
            except Exception:
                pass
        self.engine.set_entity_connected(entity.id, True)
        init_payload = self.engine.build_world_init(entity.id)
        await websocket.send_text(init_payload.model_dump_json())
        return entity.id

    def disconnect(self, entity_id: str, websocket: WebSocket | None = None) -> None:
        current = self._sockets.get(entity_id)
        if websocket is not None and current is not websocket:
            return
        self._sockets.pop(entity_id, None)
        self.engine.set_entity_connected(entity_id, False)

    async def handle_message(self, entity_id: str, raw_text: str) -> None:
        websocket = self._sockets.get(entity_id)
        if websocket is None:
            return
        try:
            data: dict[str, Any] = json.loads(raw_text)
        except json.JSONDecodeError:
            await websocket.send_text(
                ActionResult(
                    request_id="malformed",
                    actor_id=entity_id,
                    tick_resolved=self.engine.current_tick,
                    status="rejected",
                    reason_code="INVALID_JSON",
                    message="Payload must be valid JSON.",
                ).model_dump_json()
            )
            return

        if data.get("type") == "ping":
            await websocket.send_text(
                json.dumps({"type": "pong", "tick": self.engine.current_tick})
            )
            return

        if data.get("type") == "chunk_request":
            raw_chunks = data.get("chunks", [])
            if not isinstance(raw_chunks, list):
                raw_chunks = []
            payloads = []
            for pair in raw_chunks[:25]:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    try:
                        cx, cy = int(pair[0]), int(pair[1])
                    except (TypeError, ValueError):
                        continue
                    cp = self.engine.build_chunk_payload(cx, cy)
                    if cp is not None:
                        payloads.append(cp)
            await websocket.send_text(
                ChunkDataPayload(chunks=payloads).model_dump_json()
            )
            return

        try:
            req = ActionRequest.model_validate(data)
        except ValidationError as exc:
            await websocket.send_text(
                ActionResult(
                    request_id=str(data.get("request_id", "invalid")),
                    actor_id=entity_id,
                    tick_resolved=self.engine.current_tick,
                    status="rejected",
                    reason_code="INVALID_ACTION_SCHEMA",
                    message="ActionRequest failed validation.",
                    details={"errors": exc.errors()},
                ).model_dump_json()
            )
            return

        result = self.engine.submit_action(entity_id, req)
        await websocket.send_text(result.model_dump_json())
        if result.status == "completed" and req.action in (
            "bank_deposit",
            "bank_withdraw",
            "buy",
            "sell",
            "equip",
            "unequip",
            "drop",
            "eat",
            "cook",
            "smith",
            "craft",
            "saw_plank",
            "store",
            "retrieve",
            "trade_accept",
            "trade_decline",
            "trade_offer",
            "market_list",
            "market_buy",
            "market_cancel",
        ):
            delta = self.engine.build_tick_delta(entity_id, [])
            await websocket.send_text(delta.model_dump_json())

    async def _on_action_result(self, result: ActionResult) -> None:
        ws = self._sockets.get(result.actor_id)
        if ws is None:
            return
        try:
            await ws.send_text(result.model_dump_json())
        except Exception:
            self.disconnect(result.actor_id)

    async def _on_tick(self, _tick: int, tick_events: list[WorldEventView]) -> None:
        dead: list[str] = []
        for entity_id, ws in list(self._sockets.items()):
            if entity_id not in self.engine.entities:
                dead.append(entity_id)
                continue
            delta = self.engine.build_tick_delta(entity_id, tick_events)
            try:
                await ws.send_text(delta.model_dump_json())
            except Exception:
                dead.append(entity_id)
        for entity_id in dead:
            self.disconnect(entity_id)

    async def resync_all_clients(self) -> None:
        """Push fresh world_init payloads to connected gameplay clients after a snapshot restore."""
        dead: list[str] = []
        for entity_id, ws in list(self._sockets.items()):
            if entity_id not in self.engine.entities:
                dead.append(entity_id)
                continue
            self.engine.set_entity_connected(entity_id, True)
            init_payload = self.engine.build_world_init(entity_id)
            try:
                await ws.send_text(init_payload.model_dump_json())
            except Exception:
                dead.append(entity_id)
        for entity_id in dead:
            self.disconnect(entity_id)


def create_game_app(engine: WorldEngine, manager: GameConnectionManager) -> FastAPI:
    """Create the Inhabitant Mode ASGI app (strictly no Observer routes here)."""
    app = FastAPI(title="Agent's Escape — Game Server", version="0.1.0")

    @app.get("/", response_class=HTMLResponse)
    @app.get("/play", response_class=HTMLResponse)
    async def play_client() -> HTMLResponse:
        return HTMLResponse(PLAY_HTML_PATH.read_text(encoding="utf-8"))

    @app.get("/play/manifest.webmanifest")
    async def play_manifest() -> Response:
        return Response(
            content=(PLAY_UI_DIR / "manifest.webmanifest").read_text(encoding="utf-8"),
            media_type="application/manifest+json",
        )

    @app.get("/play/sw.js")
    async def play_sw() -> Response:
        return Response(
            content=(PLAY_UI_DIR / "sw.js").read_text(encoding="utf-8"),
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/"},
        )

    @app.get("/play/icon-192.png")
    async def play_icon_192() -> FileResponse:
        return FileResponse(PLAY_UI_DIR / "icon-192.png", media_type="image/png")

    @app.get("/play/icon-512.png")
    async def play_icon_512() -> FileResponse:
        return FileResponse(PLAY_UI_DIR / "icon-512.png", media_type="image/png")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "region": engine.world_map.region_name,
            "tick": engine.current_tick,
            "world_time": engine.world_time.formatted,
            "connected_clients": manager.connected_count,
        }

    @app.get("/game/players")
    async def list_players() -> dict[str, Any]:
        """List existing human player characters so players can sign back into the same character across devices."""
        players = [
            {
                "id": e.id,
                "name": e.name,
                "connected": e.connected,
                "total_level": e.skills.total_level(),
            }
            for e in engine.entities.values()
            if e.kind == "player"
        ]
        players.sort(key=lambda p: (not p["connected"], str(p["name"]).lower()))
        return {"players": players}

    @app.websocket("/game/ws")
    async def game_ws(
        websocket: WebSocket,
        entity_id: str = Query(default="player_visitor"),
        name: str = Query(default="Visitor"),
    ) -> None:
        bound_id = await manager.connect(websocket, entity_id=entity_id, name=name)
        try:
            while True:
                raw_text = await websocket.receive_text()
                await manager.handle_message(bound_id, raw_text)
        except WebSocketDisconnect:
            manager.disconnect(bound_id, websocket=websocket)
        except Exception:
            manager.disconnect(bound_id, websocket=websocket)

    return app
