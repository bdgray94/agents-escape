from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

from app.api.game_ws import GameConnectionManager
from app.config import PROJECT_ROOT
from app.protocol import WorldEventView
from app.sim.engine import WorldEngine
from app.sim.osrs_wiki import ASHBROOK_SPRITE_PACK, OSRSWikiImporter, list_sprite_pack_specs

if TYPE_CHECKING:
    from app.agents.manager import AgentManager


OBSERVER_UI_DIR = Path(__file__).resolve().parents[1] / "observer_ui"
OBSERVER_HTML_PATH = OBSERVER_UI_DIR / "index.html"


def _read_git_version() -> dict[str, str | None]:
    """Read short commit hash and branch name for Observer display (best-effort)."""
    commit: str | None = None
    branch: str | None = None
    try:
        commit_res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if commit_res.returncode == 0:
            commit = commit_res.stdout.strip() or None
        branch_res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if branch_res.returncode == 0:
            branch = branch_res.stdout.strip() or None
    except Exception:
        pass
    return {"git_commit": commit, "git_branch": branch}


class TimeScalePayload(BaseModel):
    time_scale: float = Field(ge=1.0, le=1440.0)


class ServerRebootPayload(BaseModel):
    auto_snapshot: bool = True


class AdminSpawnItemPayload(BaseModel):
    item_id: str = Field(min_length=1, max_length=64)
    quantity: int = Field(default=1, ge=1, le=100000)
    x: int
    y: int
    despawn_ticks: int | None = Field(default=None, ge=10, le=1_000_000)
    qc_tag: str | None = Field(default=None, max_length=64)
    require_stealth: bool = False


class AdminDropEntryPayload(BaseModel):
    item_id: str = Field(min_length=1, max_length=64)
    min_qty: int = Field(default=1, ge=1)
    max_qty: int = Field(default=1, ge=1)
    chance: float = Field(default=1.0, ge=0.0, le=1.0)


class AdminSpawnNpcPayload(BaseModel):
    x: int
    y: int
    template: str | None = Field(default=None, max_length=48)
    npc_type: str | None = Field(default=None, max_length=48)
    name: str | None = Field(default=None, max_length=64)
    visual_role: str | None = Field(default=None, max_length=32)
    color: str | None = Field(default=None, max_length=16)
    max_hp: int | None = Field(default=None, ge=1, le=10000)
    attack_lvl: int | None = Field(default=None, ge=1, le=99)
    defense_lvl: int | None = Field(default=None, ge=1, le=99)
    max_hit: int | None = Field(default=None, ge=1, le=500)
    attack_speed_ticks: int | None = Field(default=None, ge=1, le=30)
    behavior: str | None = Field(default=None, pattern="^(wander|patrol|stationary)$")
    wander_radius: int | None = Field(default=None, ge=0, le=15)
    aggressive: bool | None = None
    aggro_radius: int | None = Field(default=None, ge=1, le=15)
    combat_capable: bool | None = None
    respawn_ticks: int | None = Field(default=None, ge=0, le=10000)
    description: str | None = Field(default=None, max_length=256)
    drops: list[AdminDropEntryPayload] | None = None
    require_stealth: bool = False


class AdminUpdateNpcPayload(BaseModel):
    name: str | None = Field(default=None, max_length=64)
    visual_role: str | None = Field(default=None, max_length=32)
    color: str | None = Field(default=None, max_length=16)
    max_hp: int | None = Field(default=None, ge=1, le=10000)
    attack_lvl: int | None = Field(default=None, ge=1, le=99)
    defense_lvl: int | None = Field(default=None, ge=1, le=99)
    max_hit: int | None = Field(default=None, ge=1, le=500)
    attack_speed_ticks: int | None = Field(default=None, ge=1, le=30)
    behavior: str | None = Field(default=None, pattern="^(wander|patrol|stationary)$")
    wander_radius: int | None = Field(default=None, ge=0, le=15)
    aggressive: bool | None = None
    aggro_radius: int | None = Field(default=None, ge=1, le=15)
    combat_capable: bool | None = None
    respawn_ticks: int | None = Field(default=None, ge=0, le=10000)
    description: str | None = Field(default=None, max_length=256)
    drops: list[AdminDropEntryPayload] | None = None


class AdminUpsertNpcTypePayload(BaseModel):
    type_id: str = Field(min_length=2, max_length=48)
    name: str = Field(min_length=1, max_length=64)
    visual_role: str | None = Field(default=None, max_length=32)
    color: str = Field(default="#f97316", max_length=16)
    behavior: str = Field(default="wander", pattern="^(wander|patrol|stationary)$")
    wander_radius: int = Field(default=3, ge=0, le=15)
    aggressive: bool = False
    aggro_radius: int = Field(default=3, ge=1, le=15)
    combat_capable: bool = True
    max_hp: int = Field(default=10, ge=1, le=10000)
    attack_lvl: int = Field(default=2, ge=1, le=99)
    defense_lvl: int = Field(default=2, ge=1, le=99)
    max_hit: int = Field(default=2, ge=1, le=500)
    attack_speed_ticks: int = Field(default=4, ge=1, le=30)
    respawn_ticks: int = Field(default=30, ge=0, le=10000)
    description: str = Field(default="", max_length=256)
    drops: list[AdminDropEntryPayload] = Field(default_factory=list)
    apply_to_live: bool = False


class CreateSnapshotPayload(BaseModel):
    label: str = Field(default="pre_experiment", max_length=48)


class RestoreSnapshotPayload(BaseModel):
    filename: str = Field(min_length=1, max_length=128)


class ArrivalBatchPayload(BaseModel):
    count: int = Field(default=3, ge=1, le=25)
    names: list[str] | None = None
    x: int | None = None
    y: int | None = None


class WakeAgentPayload(BaseModel):
    mode: str = Field(default="decide", pattern="^(decide|reflect)$")
    reason: str = Field(default="observer_manual_wake", max_length=64)


class ResetAgentsPayload(BaseModel):
    respawn_count: int = Field(default=0, ge=0, le=25)


class AdminAddObjectPayload(BaseModel):
    kind: str = Field(min_length=1, max_length=48)
    x: int
    y: int
    name: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=200)
    interact_message: str | None = Field(default=None, max_length=240)
    blocks_movement: bool | None = None
    interact_range: int | None = Field(default=None, ge=1, le=5)
    permanent: bool = True


class AdminUpsertAssetPayload(BaseModel):
    kind: str = Field(min_length=2, max_length=48)
    name: str = Field(min_length=1, max_length=64)
    asset_category: str = Field(default="tree", pattern="^(tree|ore|fishing|structure)$")
    color: str = Field(default="#2d6a4f", max_length=16)
    blocks_movement: bool = True
    interact_range: int = Field(default=1, ge=1, le=5)
    description: str = Field(default="", max_length=200)
    interact_message: str = Field(default="", max_length=240)
    skill: str | None = Field(default=None, max_length=24)
    req_level: int = Field(default=1, ge=1, le=99)
    tool_tag: str = Field(default="", max_length=32)
    yield_item: str = Field(default="", max_length=64)
    xp: int = Field(default=25, ge=0, le=10000)
    cycle_ticks: int = Field(default=3, ge=1, le=20)
    base_success: float = Field(default=0.45, ge=0.05, le=1.0)
    level_bonus_per_lvl: float = Field(default=0.012, ge=0.0, le=0.1)
    deplete_chance: float = Field(default=0.35, ge=0.0, le=1.0)
    respawn_ticks: int = Field(default=25, ge=1, le=10000)
    depleted_name: str = Field(default="", max_length=64)
    seed_item_id: str = Field(default="", max_length=64)
    seed_drop_chance: float = Field(default=0.0, ge=0.0, le=1.0)
    yields: list[dict[str, Any]] = Field(default_factory=list)
    consume_item: str = Field(default="", max_length=64)
    consume_qty: int = Field(default=1, ge=1, le=100)


class AdminUpsertBlueprintPayload(BaseModel):
    blueprint_id: str = Field(min_length=2, max_length=48)
    name: str = Field(min_length=1, max_length=64)
    req_level: int = Field(default=1, ge=1, le=99)
    width: int = Field(default=1, ge=1, le=6)
    height: int = Field(default=1, ge=1, le=6)
    blocks_movement: bool = True
    requires_hammer: bool = True
    materials: dict[str, int] = Field(default_factory=dict)
    work_ticks: int = Field(default=3, ge=1, le=200)
    xp_per_work: int = Field(default=25, ge=0, le=10000)
    completion_xp: int = Field(default=80, ge=0, le=50000)
    max_hp: int = Field(default=80, ge=10, le=10000)
    storage_slots: int = Field(default=0, ge=0, le=56)
    rest_bonus: int = Field(default=0, ge=0, le=20)
    is_home: bool = False
    owner_passable: bool = False
    min_builders: int = Field(default=1, ge=1, le=20)
    requires_water: bool = False
    watch_radius: int = Field(default=0, ge=0, le=32)
    claim_radius: int = Field(default=0, ge=0, le=32)
    allowed_zones: list[str] = Field(default_factory=lambda: ["guarded", "borderlands", "lawless"])
    color: str = Field(default="#a16207", max_length=16)
    description: str = Field(default="", max_length=240)


class AdminUpsertRecipePayload(BaseModel):
    recipe_id: str = Field(min_length=2, max_length=48)
    name: str = Field(min_length=1, max_length=64)
    skill: str = Field(default="crafting", pattern="^(cooking|crafting|smithing)$")
    req_level: int = Field(default=1, ge=1, le=99)
    station_kinds: list[str] = Field(default_factory=list)
    requires_tool_tag: str = Field(default="", max_length=32)
    inputs: dict[str, int] = Field(default_factory=dict)
    output_item: str = Field(min_length=1, max_length=64)
    output_qty: int = Field(default=1, ge=1, le=100)
    xp: int = Field(default=25, ge=0, le=50000)


class AdminPlaceStructurePayload(BaseModel):
    blueprint_id: str = Field(min_length=2, max_length=48)
    x: int
    y: int
    state: str = Field(default="complete", pattern="^(complete|site)$")


class AdminUpsertItemPayload(BaseModel):
    item_id: str = Field(min_length=2, max_length=48)
    name: str = Field(min_length=1, max_length=64)
    category: str = Field(default="weapon", max_length=24)
    stackable: bool = False
    equip_slot: str | None = Field(default=None, max_length=24)
    tool_tags: list[str] = Field(default_factory=list)
    tool_tier: int = Field(default=0, ge=0, le=10)
    attack_bonus: int = Field(default=0, ge=-50, le=500)
    strength_bonus: int = Field(default=0, ge=-50, le=500)
    defense_bonus: int = Field(default=0, ge=-50, le=500)
    speed_ticks: int = Field(default=4, ge=1, le=20)
    heal_hp: int = Field(default=0, ge=0, le=500)
    req_skill: str | None = Field(default=None, max_length=32)
    req_level: int = Field(default=1, ge=1, le=99)
    value: int = Field(default=10, ge=0, le=1_000_000)
    description: str = Field(default="", max_length=240)
    # Seed / Farming growth fields (used when category == 'seed')
    growth_type: str | None = Field(default=None, max_length=24)
    grows_into_kind: str | None = Field(default=None, max_length=48)
    growth_ticks: int = Field(default=0, ge=0, le=100000)
    plant_xp: int = Field(default=0, ge=0, le=10000)
    check_health_xp: int = Field(default=0, ge=0, le=50000)
    planted_yield_min: int = Field(default=0, ge=0, le=500)
    planted_yield_max: int = Field(default=0, ge=0, le=500)


class GenerateSpritePayload(BaseModel):
    category: str = Field(default="npc", max_length=24)
    archetype: str = Field(default="", max_length=48)
    primary_color: str = Field(default="#ef4444", max_length=16)
    secondary_color: str | None = Field(default=None, max_length=16)
    seed: str = Field(default="", max_length=64)
    scale: int = Field(default=4, ge=1, le=8)


class AssignSpritePayload(BaseModel):
    target_kind: str = Field(pattern="^(asset|npc|agent_skin)$")
    target_id: str = Field(min_length=1, max_length=64)
    data_url: str = Field(min_length=22, max_length=65536)
    archetype: str = Field(default="", max_length=48)
    primary_color: str = Field(default="#ef4444", max_length=16)
    secondary_color: str = Field(default="#f59e0b", max_length=16)


class UpsertShopStockPayload(BaseModel):
    shop_id: str = Field(default="barnaby_general", min_length=2, max_length=48)
    shop_name: str = Field(default="Barnaby's General Store", min_length=1, max_length=64)
    item_id: str = Field(min_length=1, max_length=48)
    buy_price: int = Field(default=15, ge=1, le=1_000_000)
    sell_price: int = Field(default=6, ge=0, le=1_000_000)
    quantity: int = Field(default=10, ge=0, le=100_000)
    max_quantity: int = Field(default=10, ge=0, le=100_000)


class SetNoticeMotdPayload(BaseModel):
    message: str = Field(default="", max_length=280)
    author: str = Field(default="Town Crier", max_length=48)
    urgent: bool = False


class UpsertAreaPayload(BaseModel):
    area_id: str = Field(min_length=2, max_length=48)
    name: str = Field(min_length=1, max_length=64)
    x: int
    y: int
    radius: int = Field(default=14, ge=3, le=80)
    description: str = Field(default="", max_length=240)


class RelocateTargetPayload(BaseModel):
    target_id: str = Field(min_length=1, max_length=64)
    x: int
    y: int


class ReplaceWorldObjectsPayload(BaseModel):
    old_kind: str = Field(min_length=1, max_length=64)
    new_kind: str = Field(min_length=1, max_length=64)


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


class OsrsImportPayload(BaseModel):
    kind: str = Field(default="item", pattern="^(item|npc|resource)$")
    title: str | None = Field(default=None, max_length=120)
    titles: list[str] | None = None
    assign_sprite: bool = True
    auto_import_deps: bool = True
    max_auto_drops: int = Field(default=6, ge=0, le=12)
    override_payload: dict[str, Any] | None = None


class OsrsSpritePackPayload(BaseModel):
    pack: str = Field(default="ashbrook_core", pattern="^(ashbrook_core|ashbrook_full|core|full)$")
    categories: list[str] | None = None
    overwrite: bool = False
    delay_seconds: float = Field(default=0.10, ge=0.0, le=1.0)


class PaintTerrainTile(BaseModel):
    x: int
    y: int
    code: str = Field(min_length=1, max_length=2)


class PaintTerrainPayload(BaseModel):
    tiles: list[PaintTerrainTile] | None = None
    x: int | None = None
    y: int | None = None
    code: str | None = Field(default=None, min_length=1, max_length=2)
    radius: int = Field(default=0, ge=0, le=4)


class SpawnShopkeeperPayload(BaseModel):
    shop_id: str = Field(min_length=2, max_length=48)
    shop_name: str = Field(min_length=1, max_length=64)
    npc_name: str | None = Field(default=None, max_length=64)
    x: int
    y: int


class SnapshotSettingsPayload(BaseModel):
    max_snapshots: int = Field(ge=1, le=100)


class WorldResetPayload(BaseModel):
    mode: str = Field(default="keep_world", pattern="^(keep_world|factory)$")
    respawn_agents: int = Field(default=3, ge=0, le=25)
    backup_snapshot: bool = True


def create_observer_app(
    engine: WorldEngine,
    game_manager: GameConnectionManager,
    agent_manager: AgentManager | None = None,
    on_reboot_requested: Callable[[], Awaitable[None] | None] | None = None,
    boot_id: str | None = None,
    osrs_importer: OSRSWikiImporter | None = None,
) -> FastAPI:
    """
    Create the strictly isolated Observer Mode ASGI app (§11.2–11.3).
    Runs on its own port (default 8766) with zero leakage to players or AI agents.
    """
    app = FastAPI(title="Agent's Escape — Observer Interface", version="0.3.0")
    hub = ObserverHub(engine, game_manager)
    resolved_boot_id = boot_id or uuid.uuid4().hex[:12]
    git_info = _read_git_version()
    reboot_state = {"in_progress": False}
    wiki_importer = osrs_importer or OSRSWikiImporter(
        cache_dir=engine.config.db_path.parent / "osrs_cache"
    )

    @app.get("/", response_class=HTMLResponse)
    @app.get("/observer", response_class=HTMLResponse)
    async def observer_dashboard() -> HTMLResponse:
        return HTMLResponse(OBSERVER_HTML_PATH.read_text(encoding="utf-8"))

    @app.get("/observer/manifest.webmanifest")
    async def observer_manifest() -> Response:
        return Response(
            content=(OBSERVER_UI_DIR / "manifest.webmanifest").read_text(encoding="utf-8"),
            media_type="application/manifest+json",
        )

    @app.get("/observer/sw.js")
    async def observer_sw() -> Response:
        return Response(
            content=(OBSERVER_UI_DIR / "sw.js").read_text(encoding="utf-8"),
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/"},
        )

    @app.get("/observer/icon-192.png")
    async def observer_icon_192() -> FileResponse:
        return FileResponse(OBSERVER_UI_DIR / "icon-192.png", media_type="image/png")

    @app.get("/observer/icon-512.png")
    async def observer_icon_512() -> FileResponse:
        return FileResponse(OBSERVER_UI_DIR / "icon-512.png", media_type="image/png")

    @app.get("/observer/api/state")
    async def observer_state() -> dict[str, Any]:
        return engine.build_observer_snapshot(game_manager.connected_count).model_dump()

    @app.get("/observer/api/map/terrain")
    async def observer_map_terrain() -> dict[str, Any]:
        wm = engine.world_map
        return {
            "region_id": wm.region_id,
            "region_name": wm.region_name,
            "width": wm.width,
            "height": wm.height,
            "chunk_size": wm.chunk_size,
            "chunks_x": wm.chunks_x,
            "chunks_y": wm.chunks_y,
            "spawn_tile": {"x": wm.spawn_tile[0], "y": wm.spawn_tile[1]},
            "terrain_version": engine._terrain_version,
            "terrain_rows": wm.terrain_rows,
            "tile_legend": wm.raw_tile_legend,
        }

    @app.get("/observer/api/admin/sprite_archetypes")
    async def admin_sprite_archetypes() -> dict[str, Any]:
        from app.sim.pixel_art import list_sprite_archetypes

        return {"archetypes": list_sprite_archetypes()}

    @app.post("/observer/api/admin/generate_sprite")
    async def admin_generate_sprite(body: GenerateSpritePayload) -> dict[str, Any]:
        from app.sim.pixel_art import generate_pixel_sprite_data_url

        return generate_pixel_sprite_data_url(
            category=body.category,
            archetype=body.archetype,
            primary_color=body.primary_color,
            secondary_color=body.secondary_color,
            seed=body.seed,
            scale=body.scale,
        )

    @app.post("/observer/api/admin/sprites/assign")
    async def admin_assign_sprite(body: AssignSpritePayload) -> dict[str, Any]:
        try:
            res = await engine.admin_assign_sprite(
                target_kind=body.target_kind,
                target_id=body.target_id,
                data_url=body.data_url,
                archetype=body.archetype,
                primary_color=body.primary_color,
                secondary_color=body.secondary_color,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/sprites/{target_kind}/{target_id}")
    async def admin_delete_sprite(target_kind: str, target_id: str) -> dict[str, Any]:
        res = await engine.admin_delete_sprite(target_kind, target_id)
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/admin/shops")
    async def admin_list_shops() -> dict[str, Any]:
        return {"shops": engine.shops}

    @app.post("/observer/api/admin/shops/stock")
    async def admin_upsert_shop_stock(body: UpsertShopStockPayload) -> dict[str, Any]:
        try:
            res = await engine.admin_upsert_shop_stock(
                shop_id=body.shop_id,
                shop_name=body.shop_name,
                item_id=body.item_id,
                buy_price=body.buy_price,
                sell_price=body.sell_price,
                quantity=body.quantity,
                max_quantity=body.max_quantity,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/shops/{shop_id}/stock/{item_id}")
    async def admin_delete_shop_stock(shop_id: str, item_id: str) -> dict[str, Any]:
        res = await engine.admin_delete_shop_stock(shop_id, item_id)
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/shops/spawn_shopkeeper")
    async def admin_spawn_shopkeeper(body: SpawnShopkeeperPayload) -> dict[str, Any]:
        try:
            res = await engine.admin_spawn_shopkeeper(
                shop_id=body.shop_id,
                shop_name=body.shop_name,
                x=body.x,
                y=body.y,
                npc_name=body.npc_name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/terrain/paint")
    async def admin_paint_terrain(body: PaintTerrainPayload) -> dict[str, Any]:
        tiles_to_paint: list[tuple[int, int, str]] = []
        if body.tiles:
            for t in body.tiles[:400]:
                tiles_to_paint.append((t.x, t.y, t.code))
        elif body.x is not None and body.y is not None and body.code:
            r = max(0, min(4, int(body.radius)))
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    tiles_to_paint.append((body.x + dx, body.y + dy, body.code))
        if not tiles_to_paint:
            raise HTTPException(status_code=400, detail="Provide 'tiles' or (x, y, code).")
        try:
            res = await engine.admin_paint_terrain(tiles_to_paint)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/notice_board")
    async def admin_set_notice_board(body: SetNoticeMotdPayload) -> dict[str, Any]:
        res = await engine.admin_set_notice_motd(
            message=body.message,
            author=body.author,
            urgent=body.urgent,
        )
        pinged = 0
        if body.urgent and agent_manager is not None:
            pinged = await agent_manager.ping_agents_for_urgent_notice()
        res["pinged_agents"] = pinged
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/admin/areas")
    async def admin_list_areas() -> dict[str, Any]:
        return {"named_areas": engine.named_areas_list()}

    @app.post("/observer/api/admin/areas")
    async def admin_upsert_area(body: UpsertAreaPayload) -> dict[str, Any]:
        try:
            res = await engine.admin_upsert_area(
                area_id=body.area_id,
                name=body.name,
                x=body.x,
                y=body.y,
                radius=body.radius,
                description=body.description,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/areas/{area_id}")
    async def admin_delete_area(area_id: str) -> dict[str, Any]:
        try:
            res = await engine.admin_delete_area(area_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/relocate_object")
    async def admin_relocate_object(body: RelocateTargetPayload) -> dict[str, Any]:
        try:
            res = await engine.admin_relocate_object(body.target_id, body.x, body.y)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/relocate_entity")
    async def admin_relocate_entity(body: RelocateTargetPayload) -> dict[str, Any]:
        try:
            res = await engine.admin_relocate_entity(body.target_id, body.x, body.y)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/admin/wishlist")
    async def admin_list_wishlist(include_single: bool = False) -> dict[str, Any]:
        await engine.flush_dirty_wishlist()
        return {"world_wishlist": engine.wishlist_view(include_single_hits=include_single)}

    @app.post("/observer/api/admin/wishlist/{entry_id:path}/resolve")
    async def admin_resolve_wishlist(entry_id: str) -> dict[str, Any]:
        try:
            res = await engine.admin_resolve_wishlist_item(entry_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/wishlist")
    async def admin_clear_wishlist() -> dict[str, Any]:
        res = await engine.admin_clear_wishlist()
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/chronicle")
    async def observer_chronicle() -> dict[str, Any]:
        return {"entries": [c.model_dump() for c in engine.build_chronicle()]}

    @app.get("/observer/api/hiscores")
    async def observer_hiscores(skill: str = "overall") -> dict[str, Any]:
        from app.sim.skills import STARTER_SKILLS

        selected = (skill or "overall").strip().lower()
        skill_names = list(STARTER_SKILLS)
        if selected != "overall" and selected not in skill_names:
            selected = "overall"

        rows: list[dict[str, Any]] = []
        peaks: dict[str, dict[str, Any]] = {
            sk: {"skill": sk, "max_level": 0, "xp": 0, "leader": "—", "leader_id": None}
            for sk in skill_names
        }

        for ent in engine.entities.values():
            if not ent.is_inhabitant:
                continue
            sk_map: dict[str, dict[str, int]] = {}
            total_lvl = 0
            total_xp = 0
            for sk in skill_names:
                s_obj = ent.skills.skills.get(sk)
                lvl = int(s_obj.level) if s_obj else 1
                xp = int(s_obj.xp) if s_obj else 0
                sk_map[sk] = {"level": lvl, "xp": xp}
                total_lvl += lvl
                total_xp += xp
                p = peaks[sk]
                if (lvl, xp) > (p["max_level"], p["xp"]):
                    p["max_level"] = lvl
                    p["xp"] = xp
                    p["leader"] = ent.name
                    p["leader_id"] = ent.id

            rows.append(
                {
                    "id": ent.id,
                    "name": ent.name,
                    "kind": ent.kind,
                    "x": ent.x,
                    "y": ent.y,
                    "activity": ent.activity,
                    "coins": ent.coins,
                    "total_level": total_lvl,
                    "total_xp": total_xp,
                    "skills": sk_map,
                }
            )

        if selected == "overall":
            rows.sort(key=lambda r: (-r["total_level"], -r["total_xp"], r["name"].lower()))
        else:
            rows.sort(
                key=lambda r: (
                    -r["skills"][selected]["level"],
                    -r["skills"][selected]["xp"],
                    r["name"].lower(),
                )
            )
        for idx, r in enumerate(rows, start=1):
            r["rank"] = idx

        return {
            "skill": selected,
            "skills": skill_names,
            "skill_peaks": [peaks[sk] for sk in skill_names],
            "entries": rows,
            "tick": engine.current_tick,
        }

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

    # ------------------------------------------------------------------
    # Stage 3: Isolated AI Inhabitant Inspector & Arrival Controls (§9)
    # ------------------------------------------------------------------
    @app.get("/observer/api/agents")
    async def list_agents() -> dict[str, Any]:
        if agent_manager is None:
            return {"agents": [], "metrics": {}}
        return {
            "agents": agent_manager.list_agent_summaries(),
            "metrics": agent_manager.get_metrics(),
        }

    @app.get("/observer/api/diagnostics")
    async def get_agent_diagnostics(
        limit: int = Query(default=100, ge=1, le=250),
        agent_id: str | None = Query(default=None),
        only_issues: bool = Query(default=False),
    ) -> dict[str, Any]:
        if agent_manager is None:
            return {
                "entries": [],
                "total_matching": 0,
                "total_buffered": 0,
                "counts": {"ok": 0, "rejected": 0, "auto_walk": 0, "trade_ignored": 0, "blocked": 0},
            }
        return agent_manager.get_diagnostics(
            limit=limit,
            agent_id=agent_id,
            only_issues=only_issues,
        )

    @app.delete("/observer/api/diagnostics")
    async def clear_agent_diagnostics() -> dict[str, Any]:
        if agent_manager is None:
            return {"cleared": 0}
        return {"cleared": agent_manager.clear_diagnostics()}

    @app.get("/observer/api/agents/{agent_id}")
    async def inspect_agent(agent_id: str) -> dict[str, Any]:
        if agent_manager is None:
            raise HTTPException(status_code=503, detail="AgentManager is not enabled.")
        try:
            return await agent_manager.get_agent_inspector(agent_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/observer/api/agents/arrive")
    async def trigger_arrival_batch(body: ArrivalBatchPayload) -> dict[str, Any]:
        if agent_manager is None:
            raise HTTPException(status_code=503, detail="AgentManager is not enabled.")
        spawn_xy = (body.x, body.y) if (body.x is not None and body.y is not None) else None
        res = await agent_manager.spawn_arrival_batch(
            count=body.count,
            names=body.names,
            spawn_xy=spawn_xy,
        )
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/agents/{agent_id}/wake")
    async def wake_agent(agent_id: str, body: WakeAgentPayload) -> dict[str, Any]:
        if agent_manager is None:
            raise HTTPException(status_code=503, detail="AgentManager is not enabled.")
        try:
            if body.mode == "reflect":
                res = await agent_manager.step_agent_reflection(agent_id)
            else:
                res = await agent_manager.step_agent_decision(agent_id, reason=body.reason)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/agents/{agent_id}")
    async def remove_agent(agent_id: str) -> dict[str, Any]:
        if agent_manager is None:
            raise HTTPException(status_code=503, detail="AgentManager is not enabled.")
        try:
            res = await agent_manager.remove_agent(agent_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/players/{entity_id}")
    async def remove_player(entity_id: str) -> dict[str, Any]:
        game_manager.disconnect(entity_id)
        res = await engine.remove_player(entity_id)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error", "Player not found."))
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/agents/reset")
    async def reset_agents(body: ResetAgentsPayload) -> dict[str, Any]:
        if agent_manager is None:
            raise HTTPException(status_code=503, detail="AgentManager is not enabled.")
        res = await agent_manager.reset_all_agents(respawn_count=body.respawn_count)
        await hub.broadcast_now()
        return res

    # ------------------------------------------------------------------
    # Stage 2.5: Isolated Admin QC Tools & World Snapshots (§11.2–11.3)
    # ------------------------------------------------------------------
    @app.get("/observer/api/admin/sightline")
    async def admin_sightline(x: int = Query(...), y: int = Query(...)) -> dict[str, Any]:
        try:
            return engine.check_tile_sightline(x, y)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/observer/api/admin/assets")
    async def admin_list_assets() -> dict[str, Any]:
        return {"assets": engine.asset_types.raw_assets}

    @app.post("/observer/api/admin/assets")
    async def admin_upsert_asset(body: AdminUpsertAssetPayload) -> dict[str, Any]:
        try:
            info = body.model_dump(exclude={"kind"})
            res = await engine.admin_upsert_asset_type(body.kind, info)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/assets/{kind}")
    async def admin_remove_asset(kind: str) -> dict[str, Any]:
        try:
            res = await engine.admin_remove_asset_type(kind)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/admin/blueprints")
    async def admin_list_blueprints() -> dict[str, Any]:
        return {"blueprints": engine.blueprint_registry.raw_blueprints}

    @app.post("/observer/api/admin/blueprints")
    async def admin_upsert_blueprint(body: AdminUpsertBlueprintPayload) -> dict[str, Any]:
        try:
            info = body.model_dump(exclude={"blueprint_id"})
            res = await engine.admin_upsert_structure_blueprint(body.blueprint_id, info)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/blueprints/{bp_id}")
    async def admin_delete_blueprint(bp_id: str) -> dict[str, Any]:
        try:
            res = await engine.admin_delete_structure_blueprint(bp_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/admin/recipes")
    async def admin_list_recipes() -> dict[str, Any]:
        return {"recipes": engine.recipes.raw_recipes}

    @app.post("/observer/api/admin/recipes")
    async def admin_upsert_recipe(body: AdminUpsertRecipePayload) -> dict[str, Any]:
        try:
            info = body.model_dump(exclude={"recipe_id"})
            res = await engine.admin_upsert_recipe(body.recipe_id, info)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/recipes/{recipe_id}")
    async def admin_delete_recipe(recipe_id: str) -> dict[str, Any]:
        try:
            res = await engine.admin_delete_recipe(recipe_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/place_structure")
    async def admin_place_structure(body: AdminPlaceStructurePayload) -> dict[str, Any]:
        try:
            res = await engine.admin_place_structure(
                blueprint_id=body.blueprint_id,
                x=body.x,
                y=body.y,
                state=body.state,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/objects")
    async def admin_add_object(body: AdminAddObjectPayload) -> dict[str, Any]:
        try:
            res = await engine.admin_add_object(
                kind=body.kind,
                x=body.x,
                y=body.y,
                name=body.name,
                description=body.description,
                interact_message=body.interact_message,
                blocks_movement=body.blocks_movement,
                interact_range=body.interact_range,
                permanent=body.permanent,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/objects/replace")
    async def admin_replace_objects(body: ReplaceWorldObjectsPayload) -> dict[str, Any]:
        try:
            res = await engine.admin_replace_world_objects(
                old_kind=body.old_kind,
                new_kind=body.new_kind,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/objects/{object_id}")
    async def admin_remove_object(object_id: str) -> dict[str, Any]:
        try:
            res = await engine.admin_remove_object(object_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/admin/items")
    async def admin_list_items() -> dict[str, Any]:
        return {"items": engine.items.raw_items}

    @app.post("/observer/api/admin/items")
    async def admin_upsert_item(body: AdminUpsertItemPayload) -> dict[str, Any]:
        try:
            info = body.model_dump(exclude={"item_id"})
            res = await engine.admin_upsert_item(body.item_id, info)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/items/{item_id}")
    async def admin_remove_item(item_id: str) -> dict[str, Any]:
        try:
            res = await engine.admin_remove_item(item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/admin/npc_types")
    async def admin_list_npc_types() -> dict[str, Any]:
        return {"npc_types": engine.npc_types.raw_npc_types}

    @app.post("/observer/api/admin/npc_types")
    async def admin_upsert_npc_type(body: AdminUpsertNpcTypePayload) -> dict[str, Any]:
        try:
            info = body.model_dump(exclude={"type_id", "apply_to_live"})
            res = await engine.admin_upsert_npc_type(
                body.type_id, info, apply_to_live=body.apply_to_live
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/npc_types/{type_id}")
    async def admin_remove_npc_type(type_id: str) -> dict[str, Any]:
        try:
            res = await engine.admin_remove_npc_type(type_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    # ------------------------------------------------------------------
    # OSRS Wiki API Importer (Search, Preview & Single/Batch Import)
    # ------------------------------------------------------------------
    @app.get("/observer/api/admin/osrs/search")
    async def admin_osrs_search(
        q: str = Query(..., min_length=1, max_length=80),
        limit: int = Query(default=12, ge=1, le=25),
    ) -> dict[str, Any]:
        try:
            results = await wiki_importer.search(q, limit=limit)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OSRS Wiki search failed: {exc}") from exc
        return {"query": q, "results": results}

    @app.get("/observer/api/admin/osrs/preview")
    async def admin_osrs_preview(
        title: str = Query(..., min_length=1, max_length=120),
        kind: str = Query(default="item", pattern="^(item|npc|resource)$"),
    ) -> dict[str, Any]:
        try:
            return await wiki_importer.preview(title, kind=kind, fetch_sprite=True)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OSRS Wiki preview failed: {exc}") from exc

    async def _ensure_osrs_item_exists(
        item_id: str,
        wiki_title: str,
        *,
        assign_sprite: bool,
        fallback_category: str = "misc",
        auto_created_items: list[dict[str, Any]],
    ) -> str:
        """Ensure an item referenced by a resource yield or monster drop exists in engine.items."""
        if engine.items.get(item_id) is not None:
            return item_id
        try:
            item_prev = await wiki_importer.preview(wiki_title, kind="item", fetch_sprite=assign_sprite)
            ip = dict(item_prev["payload"])
            resolved_id = str(ip.pop("item_id"))
            if engine.items.get(resolved_id) is None:
                await engine.admin_upsert_item(resolved_id, ip)
                sp_url = item_prev.get("sprite_data_url")
                sp_ok = False
                if assign_sprite and sp_url:
                    await engine.admin_assign_sprite("item", resolved_id, sp_url, archetype="osrs_wiki")
                    sp_ok = True
                auto_created_items.append(
                    {
                        "id": resolved_id,
                        "name": ip.get("name", resolved_id),
                        "wiki_title": item_prev.get("wiki_title", wiki_title),
                        "sprite_assigned": sp_ok,
                    }
                )
            return resolved_id
        except Exception:
            # Fallback stub item so resource/drop table never breaks if wiki lookup fails
            stub_name = wiki_title.strip()[:64] or item_id.replace("_", " ").title()
            await engine.admin_upsert_item(
                item_id,
                {
                    "name": stub_name,
                    "category": fallback_category,
                    "stackable": fallback_category == "resource",
                    "value": 5,
                    "description": f"{stub_name} auto-created for OSRS Wiki import.",
                },
            )
            auto_created_items.append(
                {
                    "id": item_id,
                    "name": stub_name,
                    "wiki_title": wiki_title,
                    "sprite_assigned": False,
                }
            )
            return item_id

    @app.post("/observer/api/admin/osrs/import")
    async def admin_osrs_import(body: OsrsImportPayload) -> dict[str, Any]:
        titles_to_import: list[str] = []
        if body.titles:
            titles_to_import.extend(t.strip() for t in body.titles if t and t.strip())
        elif body.title and body.title.strip():
            titles_to_import.append(body.title.strip())
        if not titles_to_import:
            raise HTTPException(status_code=400, detail="Provide 'title' or non-empty 'titles'.")
        if len(titles_to_import) > 30:
            raise HTTPException(status_code=400, detail="Batch import is limited to 30 entries at a time.")

        previews = await wiki_importer.preview_batch(
            titles_to_import,
            kind=body.kind,
            fetch_sprite=body.assign_sprite,
            delay_seconds=0.12 if len(titles_to_import) > 1 else 0.0,
        )

        imported: list[dict[str, Any]] = []
        auto_created_items: list[dict[str, Any]] = []
        auto_created_recipes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        any_item_changed = False

        for entry in previews:
            if not entry.get("ok"):
                errors.append({"query": entry.get("query", ""), "error": entry.get("error", "Unknown error")})
                continue
            payload = dict(entry["payload"])
            if body.override_payload and len(titles_to_import) == 1:
                payload.update(body.override_payload)
            sprite_url = entry.get("sprite_data_url")
            sprite_assigned = False
            try:
                if body.kind == "item":
                    item_id = str(payload.pop("item_id"))
                    await engine.admin_upsert_item(item_id, payload)
                    any_item_changed = True
                    if body.assign_sprite and sprite_url:
                        await engine.admin_assign_sprite("item", item_id, sprite_url, archetype="osrs_wiki")
                        sprite_assigned = True

                    item_recipes_created: list[dict[str, Any]] = []
                    if body.auto_import_deps and entry.get("recipes"):
                        recipe_wiki_map = {
                            str(d["item_id"]): str(d["wiki_title"])
                            for d in (entry.get("recipe_wiki_items") or [])
                        }
                        for rec in entry.get("recipes") or []:
                            rec_inputs = dict(rec.get("inputs") or {})
                            if not rec_inputs:
                                continue
                            resolved_inputs: dict[str, int] = {}
                            for mat_id, qty in rec_inputs.items():
                                mid = str(mat_id).strip().lower()
                                if not mid:
                                    continue
                                if engine.items.get(mid) is None:
                                    wtitle = recipe_wiki_map.get(mid, mid.replace("_", " ").title())
                                    mid = await _ensure_osrs_item_exists(
                                        mid,
                                        wtitle,
                                        assign_sprite=body.assign_sprite,
                                        fallback_category="resource",
                                        auto_created_items=auto_created_items,
                                    )
                                    any_item_changed = True
                                resolved_inputs[mid] = resolved_inputs.get(mid, 0) + max(1, int(qty))
                            if not resolved_inputs:
                                continue
                            rec_id = str(rec.get("id") or item_id)
                            rec_payload = {
                                "name": rec.get("name") or payload.get("name", item_id),
                                "skill": rec.get("skill", "crafting"),
                                "req_level": int(rec.get("req_level", 1)),
                                "station_kinds": list(rec.get("station_kinds") or []),
                                "requires_tool_tag": str(rec.get("requires_tool_tag") or ""),
                                "inputs": resolved_inputs,
                                "output_item": item_id,
                                "output_qty": int(rec.get("output_qty", 1)),
                                "xp": int(rec.get("xp", 20)),
                            }
                            saved = await engine.admin_upsert_recipe(rec_id, rec_payload)
                            rec_summary = {
                                "id": saved["id"],
                                "name": rec_payload["name"],
                                "skill": rec_payload["skill"],
                                "req_level": rec_payload["req_level"],
                                "inputs": resolved_inputs,
                                "output_item": item_id,
                            }
                            item_recipes_created.append(rec_summary)
                            auto_created_recipes.append(rec_summary)

                    imported.append(
                        {
                            "kind": "item",
                            "id": item_id,
                            "name": payload.get("name", item_id),
                            "wiki_title": entry.get("wiki_title"),
                            "sprite_assigned": sprite_assigned,
                            "sprite_data_url": sprite_url,
                            "recipes_created": len(item_recipes_created),
                        }
                    )
                elif body.kind == "npc":
                    type_id = str(payload.pop("type_id"))
                    drop_wiki_map = {
                        str(d["item_id"]): str(d["wiki_title"])
                        for d in (entry.get("drop_wiki_items") or [])
                    }
                    raw_drops = list(payload.get("drops") or [])
                    resolved_drops: list[dict[str, Any]] = []
                    auto_count_for_npc = 0
                    for d in raw_drops:
                        did = str(d.get("item_id", "")).strip()
                        if not did:
                            continue
                        if engine.items.get(did) is None:
                            if body.auto_import_deps and auto_count_for_npc < body.max_auto_drops:
                                wtitle = drop_wiki_map.get(did, did.replace("_", " ").title())
                                did = await _ensure_osrs_item_exists(
                                    did,
                                    wtitle,
                                    assign_sprite=body.assign_sprite,
                                    fallback_category="misc",
                                    auto_created_items=auto_created_items,
                                )
                                any_item_changed = True
                                auto_count_for_npc += 1
                            else:
                                # Skip missing drop items when auto_import_deps is disabled or cap reached
                                continue
                        resolved_drops.append(
                            {
                                "item_id": did,
                                "min_qty": int(d.get("min_qty", 1)),
                                "max_qty": int(d.get("max_qty", 1)),
                                "chance": float(d.get("chance", 0.1)),
                            }
                        )
                    payload["drops"] = resolved_drops
                    await engine.admin_upsert_npc_type(type_id, payload, apply_to_live=False)
                    if body.assign_sprite and sprite_url:
                        await engine.admin_assign_sprite("npc", type_id, sprite_url, archetype="osrs_wiki")
                        sprite_assigned = True
                    imported.append(
                        {
                            "kind": "npc",
                            "id": type_id,
                            "name": payload.get("name", type_id),
                            "wiki_title": entry.get("wiki_title"),
                            "drop_count": len(resolved_drops),
                            "sprite_assigned": sprite_assigned,
                            "sprite_data_url": sprite_url,
                        }
                    )
                else:
                    # Resource (tree, ore, fishing spot)
                    res_kind = str(payload.pop("kind"))
                    yield_id = str(payload.get("yield_item", "")).strip()
                    yield_wiki = str(entry.get("yield_wiki_title") or yield_id.replace("_", " ").title())
                    if yield_id and engine.items.get(yield_id) is None:
                        if body.auto_import_deps:
                            resolved_yield = await _ensure_osrs_item_exists(
                                yield_id,
                                yield_wiki,
                                assign_sprite=body.assign_sprite,
                                fallback_category="resource",
                                auto_created_items=auto_created_items,
                            )
                            payload["yield_item"] = resolved_yield
                            any_item_changed = True
                        else:
                            raise ValueError(
                                f"Yield item '{yield_id}' does not exist yet. Enable auto_import_deps or import '{yield_wiki}' first."
                            )
                    await engine.admin_upsert_asset_type(res_kind, payload)
                    if body.assign_sprite and sprite_url:
                        await engine.admin_assign_sprite("asset", res_kind, sprite_url, archetype="osrs_wiki")
                        sprite_assigned = True
                    imported.append(
                        {
                            "kind": "resource",
                            "id": res_kind,
                            "name": payload.get("name", res_kind),
                            "wiki_title": entry.get("wiki_title"),
                            "skill": payload.get("skill"),
                            "req_level": payload.get("req_level"),
                            "yield_item": payload.get("yield_item"),
                            "sprite_assigned": sprite_assigned,
                            "sprite_data_url": sprite_url,
                        }
                    )
            except Exception as exc:
                errors.append({"query": entry.get("query", ""), "error": str(exc)})

        if any_item_changed:
            await game_manager.resync_all_clients()
        if imported or auto_created_items or auto_created_recipes:
            await hub.broadcast_now()

        return {
            "imported_count": len(imported),
            "auto_created_items_count": len(auto_created_items),
            "auto_created_recipes_count": len(auto_created_recipes),
            "error_count": len(errors),
            "imported": imported,
            "auto_created_items": auto_created_items,
            "auto_created_recipes": auto_created_recipes,
            "errors": errors,
        }

    @app.get("/observer/api/admin/osrs/sprite_packs")
    async def admin_osrs_sprite_packs() -> dict[str, Any]:
        return {
            "packs": [
                {
                    "id": "ashbrook_core",
                    "name": "Ashbrook Core (World, NPCs & Skins)",
                    "categories": ["assets", "npcs", "agent_skins"],
                    "count": len(list_sprite_pack_specs("ashbrook_core")),
                },
                {
                    "id": "ashbrook_full",
                    "name": "Ashbrook Full (+ Starter Loot Items)",
                    "categories": ["assets", "npcs", "agent_skins", "items"],
                    "count": len(list_sprite_pack_specs("ashbrook_full")),
                },
            ],
            "category_counts": {k: len(v) for k, v in ASHBROOK_SPRITE_PACK.items()},
        }

    @app.post("/observer/api/admin/osrs/fetch_sprite_pack")
    async def admin_osrs_fetch_sprite_pack(body: OsrsSpritePackPayload) -> dict[str, Any]:
        cat = engine.sprite_catalog or {}
        existing_by_kind = {
            "asset": set((cat.get("assets") or {}).keys()),
            "npc": set((cat.get("npcs") or {}).keys()),
            "item": set((cat.get("items") or {}).keys()),
            "agent_skin": {
                str(s.get("id", ""))
                for s in (cat.get("agent_skins") or [])
                if isinstance(s, dict) and s.get("id")
            },
        }
        try:
            entries = await wiki_importer.fetch_sprite_pack(
                pack=body.pack,
                categories=body.categories,
                existing_by_kind=existing_by_kind,
                overwrite=body.overwrite,
                delay_seconds=body.delay_seconds,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OSRS Wiki sprite pack fetch failed: {exc}") from exc

        assigned: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []

        for entry in entries:
            status = entry.get("status")
            if status == "skipped":
                skipped.append(entry)
                continue
            if status != "fetched" or not entry.get("data_url"):
                failed.append(entry)
                continue
            try:
                await engine.admin_assign_sprite(
                    target_kind=str(entry["target_kind"]),
                    target_id=str(entry["target_id"]),
                    data_url=str(entry["data_url"]),
                    archetype="osrs_wiki",
                )
                assigned.append(
                    {
                        "target_kind": entry["target_kind"],
                        "target_id": entry["target_id"],
                        "label": entry.get("label", entry["target_id"]),
                        "source": entry.get("source", ""),
                    }
                )
            except Exception as exc:
                failed.append(
                    {
                        "target_kind": entry.get("target_kind"),
                        "target_id": entry.get("target_id"),
                        "label": entry.get("label", ""),
                        "error": str(exc),
                    }
                )

        if assigned:
            await game_manager.resync_all_clients()
            await hub.broadcast_now()

        return {
            "pack": body.pack,
            "assigned_count": len(assigned),
            "skipped_count": len(skipped),
            "failed_count": len(failed),
            "assigned": assigned,
            "skipped": skipped,
            "failed": failed,
        }

    @app.post("/observer/api/admin/spawn_item")
    async def admin_spawn_item(body: AdminSpawnItemPayload) -> dict[str, Any]:
        try:
            res = engine.admin_spawn_item(
                item_id=body.item_id,
                quantity=body.quantity,
                x=body.x,
                y=body.y,
                despawn_ticks=body.despawn_ticks,
                qc_tag=body.qc_tag,
                require_stealth=body.require_stealth,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/spawn_npc")
    async def admin_spawn_npc(body: AdminSpawnNpcPayload) -> dict[str, Any]:
        try:
            res = engine.admin_spawn_npc(
                x=body.x,
                y=body.y,
                template=body.template,
                npc_type=body.npc_type,
                name=body.name,
                visual_role=body.visual_role,
                color=body.color,
                max_hp=body.max_hp,
                attack_lvl=body.attack_lvl,
                defense_lvl=body.defense_lvl,
                max_hit=body.max_hit,
                attack_speed_ticks=body.attack_speed_ticks,
                behavior=body.behavior,
                wander_radius=body.wander_radius,
                aggressive=body.aggressive,
                aggro_radius=body.aggro_radius,
                combat_capable=body.combat_capable,
                respawn_ticks=body.respawn_ticks,
                description=body.description,
                drops=[d.model_dump() for d in body.drops] if body.drops is not None else None,
                require_stealth=body.require_stealth,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.patch("/observer/api/admin/npc/{npc_id}")
    async def admin_update_npc(npc_id: str, body: AdminUpdateNpcPayload) -> dict[str, Any]:
        try:
            res = await engine.admin_update_npc(
                npc_id,
                name=body.name,
                visual_role=body.visual_role,
                color=body.color,
                max_hp=body.max_hp,
                attack_lvl=body.attack_lvl,
                defense_lvl=body.defense_lvl,
                max_hit=body.max_hit,
                attack_speed_ticks=body.attack_speed_ticks,
                behavior=body.behavior,
                wander_radius=body.wander_radius,
                aggressive=body.aggressive,
                aggro_radius=body.aggro_radius,
                combat_capable=body.combat_capable,
                respawn_ticks=body.respawn_ticks,
                description=body.description,
                drops=[d.model_dump() for d in body.drops] if body.drops is not None else None,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.delete("/observer/api/admin/npc/{npc_id}")
    async def admin_despawn_npc(npc_id: str) -> dict[str, Any]:
        try:
            res = await engine.admin_despawn_npc(npc_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/admin/snapshots")
    async def list_snapshots() -> dict[str, Any]:
        return {
            "snapshots": engine.list_world_snapshots(),
            "max_snapshots": await engine.get_max_snapshots(),
        }

    @app.post("/observer/api/admin/snapshots")
    async def create_snapshot(body: CreateSnapshotPayload) -> dict[str, Any]:
        meta = await engine.create_world_snapshot(label=body.label)
        await hub.broadcast_now()
        return {
            "snapshot": meta,
            "snapshots": engine.list_world_snapshots(),
            "max_snapshots": await engine.get_max_snapshots(),
        }

    @app.post("/observer/api/admin/snapshots/settings")
    async def update_snapshot_settings(body: SnapshotSettingsPayload) -> dict[str, Any]:
        res = await engine.set_max_snapshots(body.max_snapshots)
        await hub.broadcast_now()
        return res

    @app.post("/observer/api/admin/world/reset")
    async def reset_world(body: WorldResetPayload) -> dict[str, Any]:
        try:
            res = await engine.reset_world(
                mode=body.mode,
                backup_snapshot=body.backup_snapshot,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if agent_manager is not None:
            await agent_manager.reload_from_db()
            if body.respawn_agents > 0:
                await agent_manager.spawn_arrival_batch(count=body.respawn_agents)
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return {
            **res,
            "respawned_agents": body.respawn_agents if agent_manager is not None else 0,
            "snapshots": engine.list_world_snapshots(),
        }

    @app.post("/observer/api/admin/snapshots/restore")
    async def restore_snapshot(body: RestoreSnapshotPayload) -> dict[str, Any]:
        try:
            res = await engine.restore_world_snapshot(body.filename)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if agent_manager is not None:
            await agent_manager.reload_from_db()
        await game_manager.resync_all_clients()
        await hub.broadcast_now()
        return res

    @app.get("/observer/api/server/status")
    async def server_status() -> dict[str, Any]:
        return {
            "ok": True,
            "boot_id": resolved_boot_id,
            "supervised": os.getenv("AE_SUPERVISED") == "1",
            "can_reboot": on_reboot_requested is not None,
            "rebooting": reboot_state["in_progress"],
            "git_commit": git_info["git_commit"],
            "git_branch": git_info["git_branch"],
            "tick": engine.current_tick,
        }

    @app.post("/observer/api/server/reboot")
    async def reboot_server(body: ServerRebootPayload | None = None) -> dict[str, Any]:
        if on_reboot_requested is None:
            raise HTTPException(
                status_code=501,
                detail="Server reboot is not enabled in this runtime mode.",
            )
        supervised = os.getenv("AE_SUPERVISED") == "1"
        if reboot_state["in_progress"]:
            return {
                "status": "rebooting",
                "already_in_progress": True,
                "boot_id": resolved_boot_id,
                "supervised": supervised,
            }

        reboot_state["in_progress"] = True
        opts = body or ServerRebootPayload()
        snapshot_meta: dict[str, Any] | None = None
        if opts.auto_snapshot:
            try:
                snapshot_meta = await engine.create_world_snapshot(label="pre_reboot")
            except Exception:
                snapshot_meta = None
        await engine.save_checkpoint()

        cb_res = on_reboot_requested()
        if cb_res is not None and hasattr(cb_res, "__await__"):
            await cb_res

        return {
            "status": "rebooting",
            "already_in_progress": False,
            "boot_id": resolved_boot_id,
            "supervised": supervised,
            "snapshot": snapshot_meta,
            "git_commit": git_info["git_commit"],
            "git_branch": git_info["git_branch"],
        }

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
