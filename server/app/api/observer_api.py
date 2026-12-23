from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.api.game_ws import GameConnectionManager
from app.protocol import WorldEventView
from app.sim.engine import WorldEngine


OBSERVER_HTML_PATH = Path(__file__).resolve().parents[1] / "observer_ui" / "index.html"


class TimeScalePayload(BaseModel):
    time_scale: float = Field(ge=1.0, le=1440.0)


class ObserverHub:
    """Broadcasts administrative snapshots to connected Observer dashboards (§11.2)."""

    def __init__(self, engine: WorldEngine, game_manager: GameConnectionManager) -> None:
        self.engine = engine
        self.game_manager = game_manager
        self._sockets: set[WebSocket] = set()
        self.engine.add_tick_listener(self._on_tick)

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self._sockets.add(websocket)
        snapshot = self.engine.build_observer_snapshot(self.game_manager.connected_count)
        await websocket.send_text(snapshot.model_dump_json())

    def disconnect(self, websocket: WebSocket) -> None:
        self._sockets.discard(websocket)

    async def broadcast_now(self) -> None:
        if not self._sockets:
            return
        payload = self.engine.build_observer_snapshot(
            self.game_manager.connected_count
        ).model_dump_json()
        dead: list[WebSocket] = []
        for ws in list(self._sockets):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._sockets.discard(ws)

    async def _on_tick(self, _tick: int, _events: list[WorldEventView]) -> None:
        await self.broadcast_now()


def create_observer_app(
    engine: WorldEngine, game_manager: GameConnectionManager
) -> FastAPI:
    """
    Create the strictly isolated Observer Mode ASGI app (§11.2–11.3).
    Runs on its own port (default 8766) with zero leakage to players or AI agents.
    """
    app = FastAPI(title="Agent's Escape — Observer Interface", version="0.1.0")
    hub = ObserverHub(engine, game_manager)

    @app.get("/", response_class=HTMLResponse)
    @app.get("/observer", response_class=HTMLResponse)
    async def observer_dashboard() -> HTMLResponse:
        return HTMLResponse(OBSERVER_HTML_PATH.read_text(encoding="utf-8"))

    @app.get("/observer/api/state")
    async def observer_state() -> dict[str, Any]:
        return engine.build_observer_snapshot(game_manager.connected_count).model_dump()

    @app.post("/observer/api/pause")
    async def pause_sim() -> dict[str, Any]:
        engine.set_paused(True)
        await engine.save_checkpoint()
        await hub.broadcast_now()
        return {"paused": engine.paused, "tick": engine.current_tick}

    @app.post("/observer/api/resume")
    async def resume_sim() -> dict[str, Any]:
        engine.set_paused(False)
        await hub.broadcast_now()
        return {"paused": engine.paused, "tick": engine.current_tick}

    @app.post("/observer/api/time_scale")
    async def update_time_scale(body: TimeScalePayload) -> dict[str, Any]:
        engine.set_time_scale(body.time_scale)
        await hub.broadcast_now()
        return {"time_scale": engine.meta.time_scale}

    @app.post("/observer/api/checkpoint")
    async def force_checkpoint() -> dict[str, Any]:
        await engine.save_checkpoint()
        await hub.broadcast_now()
        return {"saved": True, "tick": engine.current_tick}

    @app.websocket("/observer/ws")
    async def observer_ws(websocket: WebSocket) -> None:
        await hub.connect(websocket)
        try:
            while True:
                # Observer WebSocket is receive-only keepalive; control uses REST endpoints
                await websocket.receive_text()
        except WebSocketDisconnect:
            hub.disconnect(websocket)
        except Exception:
            hub.disconnect(websocket)

    return app
