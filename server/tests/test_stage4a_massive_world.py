from __future__ import annotations

import base64
import time
import tracemalloc
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.game_ws import GameConnectionManager, create_game_app
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, DEFAULT_REGION_DIR, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.chunks import CHUNK_SIZE, Chunk, ChunkStore
from app.sim.engine import WorldEngine
from app.sim.pathfinding import _local_astar, find_path
from app.sim.pixel_art import generate_pixel_sprite_data_url, generate_terrain_atlas_png
from app.sim.world_map import TileDef, WorldMap, WorldObject


def _path_cost(world_map: WorldMap, start: tuple[int, int], path: list[tuple[int, int]]) -> float:
    cost = 0.0
    prev = start
    for step in path:
        dx = abs(step[0] - prev[0])
        dy = abs(step[1] - prev[1])
        mult = 1.414 if (dx == 1 and dy == 1) else 1.0
        cost += mult * world_map.move_cost(step[0], step[1])
        prev = step
    return cost


def test_chunk_roundtrip_and_256_region_load() -> None:
    ck = Chunk.from_rows(2, 3, ["." * CHUNK_SIZE for _ in range(CHUNK_SIZE)])
    ck.set_code(5, 7, "b")
    assert ck.get_code(5, 7) == "b"
    assert ck.version == 2
    rt = Chunk.from_dict(ck.to_dict())
    assert rt.get_code(5, 7) == "b"
    assert rt.cx == 2 and rt.cy == 3

    wm = WorldMap.load(DEFAULT_REGION_DIR)
    assert wm.width == 256
    assert wm.height == 256
    assert wm.chunks_x == 8 and wm.chunks_y == 8
    assert wm.is_chunked_world is True
    assert wm.spawn_tile == (127, 127)
    assert wm.security_level_at(123, 124) == "bank_safe"
    assert wm.security_level_at(127, 127) == "guarded"
    assert wm.security_level_at(95, 127) == "borderlands"
    assert wm.security_level_at(20, 20) == "lawless"


def test_multitile_footprint_and_passable_by() -> None:
    wm = WorldMap.load(DEFAULT_REGION_DIR)
    gate = WorldObject(
        id="test_gate",
        kind="palisade_gate",
        name="Test Gate",
        x=126,
        y=120,
        width=2,
        height=1,
        blocks_movement=True,
        interact_range=1,
        passable_by={"owner_1"},
    )
    wm.add_object(gate)
    assert wm.is_walkable(126, 120) is False
    assert wm.is_walkable(127, 120) is False
    assert wm.is_walkable(126, 120, entity_id="owner_1") is True
    assert wm.is_walkable(127, 120, entity_id="owner_1") is True
    assert wm.is_walkable(126, 120, entity_id="stranger") is False

    wm.remove_object("test_gate")
    assert wm.is_walkable(126, 120) is True
    assert wm.is_walkable(127, 120) is True


def test_hpa_accuracy_and_dynamic_tile_invalidation() -> None:
    wm = WorldMap.load(DEFAULT_REGION_DIR)
    start = (127, 127)
    goal = (188, 182)  # Deep Quarry Fringe (> 60 tiles away -> triggers HPA*)

    hpa_path = find_path(wm, start, goal)
    assert hpa_path is not None and len(hpa_path) > 50
    assert hpa_path[-1] == goal

    exact_path = _local_astar(wm, start, goal, max_nodes=30000)
    assert exact_path is not None
    hpa_cost = _path_cost(wm, start, hpa_path)
    exact_cost = _path_cost(wm, start, exact_path)
    # HPA* path cost should be within 5% of exact A*
    assert hpa_cost <= exact_cost * 1.05, f"HPA* cost {hpa_cost:.2f} > 1.05x exact {exact_cost:.2f}"

    # Verify dynamic tile mutation (building a bridge over water) updates HPA* immediately
    # Find a water tile on the Millstream River far from Ashbrook Plaza
    water_y = None
    for y in range(120, 175):
        if wm.get_tile_code(200, y) == "~":
            water_y = y
            break
    assert water_y is not None
    assert wm.is_walkable(200, water_y) is False
    wm.set_tile(200, water_y, "b")
    assert wm.is_walkable(200, water_y) is True
    p_bridge = find_path(wm, start, (200, water_y))
    assert p_bridge is not None and p_bridge[-1] == (200, water_y)


async def test_protocol_v4_chunk_streaming_and_observer_apis(tmp_path: Path) -> None:
    cfg = ServerConfig(map_path=DEFAULT_REGION_DIR, db_path=tmp_path / "region_world.db")
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(cfg.db_path))
    await engine.initialize()

    # Spawn a distant inhabitant far outside visible_radius
    engine.ensure_entity("far_agent", "FarScout", kind="ai_inhabitant", spawn_xy=(20, 20))
    engine.ensure_entity("near_agent", "NearScout", kind="ai_inhabitant", spawn_xy=(128, 127))

    game_mgr = GameConnectionManager(engine)
    game_app = create_game_app(engine, game_mgr)
    observer_app = create_observer_app(engine, game_mgr)

    try:
        game_client = TestClient(game_app)
        obs_client = TestClient(observer_app)

        with game_client.websocket_connect("/game/ws?entity_id=p1&name=Lyra") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "world_init"
            assert init_msg["protocol_version"] == 4
            assert init_msg["chunked"] is True
            assert init_msg["width"] == 256 and init_msg["height"] == 256
            assert init_msg["terrain_rows"] == []  # Not blasted in world_init on chunked maps
            assert len(init_msg["initial_chunks"]) >= 9  # 5x5 around (3,3)

            vis_ids = {e["id"] for e in init_msg["entities"]}
            assert "p1" in vis_ids
            assert "near_agent" in vis_ids
            assert "far_agent" not in vis_ids  # Strictly scoped to visible_radius

            # Request distant chunks over protocol v4
            ws.send_json({"type": "chunk_request", "chunks": [[0, 0], [7, 7]]})
            ck_msg = ws.receive_json()
            assert ck_msg["type"] == "chunk_data"
            assert len(ck_msg["chunks"]) == 2
            assert ck_msg["chunks"][0]["cx"] == 0 and ck_msg["chunks"][0]["cy"] == 0
            assert len(ck_msg["chunks"][0]["terrain_rows"]) == 32

        # Observer snapshot omits terrain_rows on chunked worlds; /observer/api/map/terrain serves it once
        obs_state = obs_client.get("/observer/api/state").json()
        assert obs_state["chunked"] is True
        assert obs_state["terrain_rows"] == []
        terrain_resp = obs_client.get("/observer/api/map/terrain").json()
        assert terrain_resp["width"] == 256
        assert len(terrain_resp["terrain_rows"]) == 256

        # Admin QC 16px Pixel Art Sprite Generator
        spr = obs_client.post(
            "/observer/api/admin/generate_sprite",
            json={"category": "npc", "archetype": "Fire Dragon", "primary_color": "#dc2626", "scale": 4},
        ).json()
        assert spr["archetype"] == "dragon"
        assert spr["native_size"] == 16
        assert spr["data_url"].startswith("data:image/png;base64,")
        raw_png = base64.b64decode(spr["data_url"].split(",", 1)[1])
        assert raw_png.startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        await engine.shutdown()


async def test_legacy_32x32_save_migration_to_256x256(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_upgrade.db"

    # 1. Create and checkpoint a legacy 32x32 world save
    cfg_old = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    wm_old = WorldMap.load(cfg_old.map_path)
    eng_old = WorldEngine(cfg_old, wm_old, WorldDatabase(db_path))
    await eng_old.initialize()
    p = eng_old.ensure_entity("player_legacy", "Rowan", kind="player", spawn_xy=(15, 15))
    eng_old._spawn_ground_loot(
        16, 15, "logs", 3,
        exclusive_entity_id=None,
        public_at_tick=0,
        despawn_at_tick=1000,
        source_kind="drop",
    )
    await eng_old.save_checkpoint()
    await eng_old.shutdown()

    # 2. Reopen the same SQLite DB on the 256x256 Ashbrook Vale region -> auto-migrates by (112, 112)
    cfg_new = ServerConfig(map_path=DEFAULT_REGION_DIR, db_path=db_path)
    wm_new = WorldMap.load(cfg_new.map_path)
    eng_new = WorldEngine(cfg_new, wm_new, WorldDatabase(db_path))
    await eng_new.initialize()
    try:
        migrated_p = eng_new.entities["player_legacy"]
        assert (migrated_p.x, migrated_p.y) == (127, 127)
        loot_coords = {(l.x, l.y) for l in eng_new.ground_loot.values()}
        assert (128, 127) in loot_coords
    finally:
        await eng_new.shutdown()

    # 3. Reopening a second time must be idempotent (no double-shift!)
    eng_again = WorldEngine(cfg_new, WorldMap.load(cfg_new.map_path), WorldDatabase(db_path))
    await eng_again.initialize()
    try:
        again_p = eng_again.entities["player_legacy"]
        assert (again_p.x, again_p.y) == (127, 127)
    finally:
        await eng_again.shutdown()


async def test_2048x2048_world_150_agents_benchmark(tmp_path: Path) -> None:
    """Verify OSRS-scale 2048x2048 (64x64 chunks = 4.19M tiles) stays < 50ms/tick and < 1GB RAM with 150 agents."""
    tracemalloc.start()
    store = ChunkStore(chunk_size=CHUNK_SIZE)
    for cy in range(64):
        for cx in range(64):
            store.get_or_create_chunk(cx, cy, fill_code=".")

    raw_legend = {
        ".": {"type": "grass", "walkable": True, "move_cost": 1.0},
        "~": {"type": "water", "walkable": False, "move_cost": 999.0},
    }
    tile_legend = {
        ".": TileDef(".", "grass", True, 1.0),
        "~": TileDef("~", "water", False, 999.0),
    }
    wm = WorldMap(
        region_id="bench_2048",
        region_name="Bench Continent",
        width=2048,
        height=2048,
        spawn_tile=(1024, 1024),
        tile_legend=tile_legend,
        raw_tile_legend=raw_legend,
        chunk_store=store,
    )
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=tmp_path / "bench_2048.db")
    engine = WorldEngine(cfg, wm, WorldDatabase(cfg.db_path), rng_seed=99)
    await engine.initialize()

    try:
        # Spawn 150 agents spread across the 2048x2048 continent and issue long HPA* moves
        for i in range(150):
            sx = 64 + (i % 15) * 120
            sy = 64 + (i // 15) * 180
            aid = f"bench_agent_{i:03d}"
            engine.ensure_entity(aid, f"Explorer{i}", kind="ai_inhabitant", spawn_xy=(sx, sy))
            tx = min(2000, sx + 90)
            ty = min(2000, sy + 70)
            res = engine.submit_action(
                aid,
                ActionRequest(request_id=f"mv_{i}", action="move_to", params={"x": tx, "y": ty}),
            )
            assert res.status == "accepted"

        # Time 20 authoritative simulation ticks
        t0 = time.perf_counter()
        for _ in range(20):
            await engine.step_tick()
        avg_ms = ((time.perf_counter() - t0) * 1000.0) / 20.0
        _, peak_bytes = tracemalloc.get_traced_memory()
        peak_mb = peak_bytes / (1024 * 1024)

        assert avg_ms < 50.0, f"Average tick time {avg_ms:.2f}ms exceeded 50ms budget"
        assert peak_mb < 1024.0, f"Peak memory {peak_mb:.1f}MB exceeded 1GB budget"
    finally:
        tracemalloc.stop()
        await engine.shutdown()


def test_pixel_art_atlas_and_sprites_valid_png() -> None:
    atlas = generate_terrain_atlas_png()
    assert atlas.startswith(b"\x89PNG\r\n\x1a\n")
    for cat, hint in (("npc", "dragon"), ("item", "oak_seed"), ("asset", "watchtower")):
        out = generate_pixel_sprite_data_url(category=cat, archetype=hint, primary_color="#22c55e", scale=2)
        raw = base64.b64decode(str(out["data_url"]).split(",", 1)[1])
        assert raw.startswith(b"\x89PNG\r\n\x1a\n")
