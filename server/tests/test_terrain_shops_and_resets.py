from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agents.manager import AgentManager
from app.api.game_ws import GameConnectionManager
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.llm.provider import HeuristicMockLLMProvider
from app.persistence.db import WorldDatabase
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


@pytest.mark.asyncio
async def test_terrain_painter_shopkeeper_snapshot_cap_and_world_resets(tmp_path: Path) -> None:
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "world_tools.db",
        snapshots_dir=tmp_path / "snapshots",
        llm_provider="mock",
        initial_agent_count=0,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=42)
    await engine.initialize()
    manager = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=42), rng_seed=42)
    await manager.initialize(spawn_initial_if_empty=False)

    try:
        gm = GameConnectionManager(engine)
        app = create_observer_app(engine, gm, agent_manager=manager)
        client = TestClient(app)

        # 1. Paint terrain with 3x3 brush (radius=1) and verify persistence
        orig_tile = engine.world_map.get_tile_code(5, 5)
        paint_code = "c" if orig_tile != "c" else "p"
        tv_before = engine._terrain_version
        r_paint = client.post(
            "/observer/api/admin/terrain/paint",
            json={"x": 5, "y": 5, "code": paint_code, "radius": 1},
        )
        assert r_paint.status_code == 200
        assert r_paint.json()["painted"] == 9
        assert engine._terrain_version > tv_before
        assert engine.world_map.get_tile_code(5, 5) == paint_code
        assert engine.world_map.get_tile_code(6, 6) == paint_code

        # 2. Spawn a specialized shopkeeper bound to a new shop_id
        sx, sy = engine.world_map.spawn_tile
        r_keeper = client.post(
            "/observer/api/admin/shops/spawn_shopkeeper",
            json={
                "shop_id": "fishing_supplies",
                "shop_name": "Gerrant's Fishing Shop",
                "npc_name": "Gerrant",
                "x": sx,
                "y": sy,
            },
        )
        assert r_keeper.status_code == 200
        kdata = r_keeper.json()
        assert kdata["shop_id"] == "fishing_supplies"
        assert "fishing_supplies" in engine.shops
        keeper_ent = engine.entities.get(kdata["entity_id"])
        assert keeper_ent is not None
        assert keeper_ent.visual_role == "shopkeeper"
        assert keeper_ent.npc_def is not None
        assert "fishing_supplies" in keeper_ent.npc_def.description
        assert keeper_ent.to_public_view().shop_id == "fishing_supplies"
        assert keeper_ent.to_observer_view().shop_id == "fishing_supplies"
        barnaby_ents = [e for e in engine.entities.values() if e.visual_role == "shopkeeper" and e.id != keeper_ent.id]
        if barnaby_ents:
            assert barnaby_ents[0].to_public_view().shop_id == "barnaby_general"

        # Add stock to the new shop so it persists in shop_stock
        r_stock = client.post(
            "/observer/api/admin/shops/stock",
            json={
                "shop_id": "fishing_supplies",
                "shop_name": "Gerrant's Fishing Shop",
                "item_id": "fishing_net",
                "buy_price": 12,
                "sell_price": 5,
                "quantity": 10,
                "max_quantity": 10,
            },
        )
        assert r_stock.status_code == 200

        # 3. Max snapshot cap automatically prunes oldest snapshots
        r_cap = client.post("/observer/api/admin/snapshots/settings", json={"max_snapshots": 2})
        assert r_cap.status_code == 200
        assert r_cap.json()["max_snapshots"] == 2

        for i in range(4):
            r_snap = client.post("/observer/api/admin/snapshots", json={"label": f"cap_test_{i}"})
            assert r_snap.status_code == 200
            await asyncio.sleep(0.02)

        r_list = client.get("/observer/api/admin/snapshots")
        assert r_list.status_code == 200
        assert r_list.json()["max_snapshots"] == 2
        assert len(r_list.json()["snapshots"]) == 2

        # Advance simulation ticks & spawn an agent before testing Day 1 resets
        await manager.spawn_arrival_batch(count=1, names=["Rowan"])
        for _ in range(5):
            await engine.step_tick()
        assert engine.current_tick >= 5

        # 4a. Reset Timeline (Keep Built World): tick resets to 0 / Day 1, fresh agents spawned,
        #     painted terrain & custom shopkeeper/shop are PRESERVED!
        r_keep = client.post(
            "/observer/api/admin/world/reset",
            json={"mode": "keep_world", "respawn_agents": 2, "backup_snapshot": True},
        )
        assert r_keep.status_code == 200
        assert engine.current_tick == 0
        assert engine.world_time.day == 1
        assert len(manager.profiles) == 2
        assert engine.world_map.get_tile_code(5, 5) == paint_code
        assert "fishing_supplies" in engine.shops
        assert any(e.name == "Gerrant" for e in engine.entities.values())

        # 4b. Factory Reset (Default World): tick resets to 0 / Day 1 AND painted terrain & custom shops are cleared!
        r_factory = client.post(
            "/observer/api/admin/world/reset",
            json={"mode": "factory", "respawn_agents": 1, "backup_snapshot": False},
        )
        assert r_factory.status_code == 200
        assert engine.current_tick == 0
        assert engine.world_time.day == 1
        assert len(manager.profiles) == 1
        assert engine.world_map.get_tile_code(5, 5) == orig_tile
        assert "fishing_supplies" not in engine.shops
    finally:
        await manager.stop()
        await engine.shutdown()
