"""
Tests for Named Map Areas, Asset/NPC Relocation, Urgent Notice Board Pings + Read Memory,
and the Smart World Wish List / Bottleneck Detector.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agents.context_builder import FORBIDDEN_META_TERMS
from app.agents.manager import AgentManager
from app.api.game_ws import GameConnectionManager
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.llm.provider import HeuristicMockLLMProvider
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


@pytest.mark.asyncio
async def test_named_areas_relocate_urgent_notices_and_wishlist(tmp_path: Path) -> None:
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "features.db",
        llm_provider="mock",
        initial_agent_count=0,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=42)
    await engine.initialize()
    try:
        manager = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=42), rng_seed=42)
        await manager.initialize(spawn_initial_if_empty=False)
        await manager.spawn_arrival_batch(count=1, names=["Lyra"])
        aid = next(iter(manager.profiles.keys()))
        agent = engine.entities[aid]

        gm = GameConnectionManager(engine)
        app = create_observer_app(engine, gm, agent_manager=manager)
        client = TestClient(app)

        # 1. Named Map Areas: default Ashbrook Village exists, can be renamed & new towns created
        r_list = client.get("/observer/api/admin/areas")
        assert r_list.status_code == 200
        areas = r_list.json()["named_areas"]
        assert any(a["id"] == "ashbrook_village" for a in areas)

        sx, sy = engine.world_map.spawn_tile
        r_rename = client.post(
            "/observer/api/admin/areas",
            json={
                "area_id": "ashbrook_village",
                "name": "Oakridge Haven",
                "x": sx,
                "y": sy,
                "radius": 18,
                "description": "Renamed starting town square.",
            },
        )
        assert r_rename.status_code == 200
        assert r_rename.json()["area"]["name"] == "Oakridge Haven"

        r_new_area = client.post(
            "/observer/api/admin/areas",
            json={
                "area_id": "port_gerrant",
                "name": "Port Gerrant",
                "x": min(engine.world_map.width - 2, sx + 10),
                "y": sy,
                "radius": 12,
                "description": "Bustling fishing docks and supply store.",
            },
        )
        assert r_new_area.status_code == 200

        # Agent context sees current_area and known_areas without leaking meta-terms
        ctx, sys_p, usr_p = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="test_areas",
        )
        assert ctx["current_area"] == "Oakridge Haven"
        assert any(a["name"] == "Port Gerrant" for a in ctx["known_areas"])
        combined = (sys_p + "\n" + usr_p).lower()
        for term in FORBIDDEN_META_TERMS:
            assert term not in combined, f"Leaked forbidden term: {term}"

        # 2. Relocate placed object & spawned shopkeeper NPC without deleting
        r_add_obj = client.post(
            "/observer/api/admin/objects",
            json={"kind": "oak_tree", "x": sx + 1, "y": sy, "permanent": True},
        )
        assert r_add_obj.status_code == 200
        obj_id = r_add_obj.json()["object"]["id"]

        r_move_obj = client.post(
            "/observer/api/admin/relocate_object",
            json={"target_id": obj_id, "x": sx + 2, "y": sy + 1},
        )
        assert r_move_obj.status_code == 200
        moved_obj = engine.world_map.get_object(obj_id)
        assert moved_obj is not None
        assert (moved_obj.x, moved_obj.y) == (sx + 2, sy + 1)

        r_keeper = client.post(
            "/observer/api/admin/shops/spawn_shopkeeper",
            json={"shop_id": "fishing_supplies", "shop_name": "Gerrant's", "npc_name": "Gerrant", "x": sx, "y": sy},
        )
        assert r_keeper.status_code == 200
        keeper_id = r_keeper.json()["entity_id"]
        dest_tiles = engine.world_map.walkable_tiles_in_range(sx, sy, 3)
        dest_x, dest_y = next((tx, ty) for tx, ty in dest_tiles if (tx, ty) != (sx, sy))
        r_move_ent = client.post(
            "/observer/api/admin/relocate_entity",
            json={"target_id": keeper_id, "x": dest_x, "y": dest_y},
        )
        assert r_move_ent.status_code == 200
        keeper_ent = engine.entities[keeper_id]
        assert (keeper_ent.x, keeper_ent.y) == (dest_x, dest_y)
        assert keeper_ent.npc_def is not None
        assert (keeper_ent.npc_def.x, keeper_ent.npc_def.y) == (dest_x, dest_y)

        # 3. Urgent Notice Board flag + one-time ping & read_notices memory
        r_notice = client.post(
            "/observer/api/admin/notice_board",
            json={
                "author": "Town Crier",
                "message": "Port Gerrant fishing shop is now open east of town!",
                "urgent": True,
            },
        )
        assert r_notice.status_code == 200
        nd = r_notice.json()
        assert nd["notice_motd"]["urgent"] is True
        assert nd["notice_motd"]["notice_id"] >= 1
        assert nd["pinged_agents"] == 1

        # First decision context sees unread_urgent_notice
        ctx_u1, _, _ = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="urgent_village_notice",
        )
        assert ctx_u1["unread_urgent_notice"] is not None
        assert "Port Gerrant" in ctx_u1["unread_urgent_notice"]["message"]

        # Simulate agent decision turn marking the notice as read
        await manager.step_agent_decision(aid, "urgent_village_notice")

        # Second decision context no longer shows unread_urgent_notice and re-pinging pings 0 agents
        ctx_u2, _, _ = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="idle_check",
        )
        assert ctx_u2["unread_urgent_notice"] is None
        assert await manager.ping_agents_for_urgent_notice() == 0

        # 4. Smart World Wish List / Bottleneck Detector
        # Mark our relocated oak tree depleted and have Lyra try to gather it twice
        rstate = engine.resource_states[obj_id]
        rstate.depleted = True
        rstate.respawn_at_tick = engine.current_tick + 999
        agent.x, agent.y = sx + 2, sy
        for i in range(2):
            res_g = engine.submit_action(
                aid, ActionRequest(request_id=f"g_{i}", action="gather", params={"target_id": obj_id})
            )
            assert res_g.reason_code == "RESOURCE_DEPLETED"

        r_wl = client.get("/observer/api/admin/wishlist")
        assert r_wl.status_code == 200
        wl = r_wl.json()["world_wishlist"]
        assert any(w["id"] == "resource_shortage:oak_tree" and w["count"] >= 2 and "Lyra" in w["agents"] for w in wl)

        # Resolve the wishlist entry
        r_res = client.post("/observer/api/admin/wishlist/resource_shortage:oak_tree/resolve")
        assert r_res.status_code == 200
        assert not any(w["id"] == "resource_shortage:oak_tree" for w in r_res.json()["world_wishlist"])
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_bulk_replace_world_objects_persists_across_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "bulk_replace.db"
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=db_path,
        llm_provider="mock",
        initial_agent_count=0,
    )
    engine = WorldEngine(cfg, WorldMap.from_json_file(cfg.map_path), WorldDatabase(db_path), rng_seed=42)
    await engine.initialize()
    try:
        gm = GameConnectionManager(engine)
        app = create_observer_app(engine, gm)
        client = TestClient(app)

        # Register an OSRS-style replacement asset 'tin_rocks'
        await engine.admin_upsert_asset_type(
            "tin_rocks",
            {
                "name": "Tin rocks",
                "asset_category": "ore",
                "is_gatherable": True,
                "skill": "mining",
                "req_level": 1,
                "yield_item": "tin_ore",
                "xp": 18,
                "tool_tag": "pickaxe",
                "blocks_movement": True,
            },
        )

        orig_tin = [o for o in engine.world_map.objects.values() if o.kind == "tin_rock"]
        assert len(orig_tin) > 0
        orig_coords = {(o.x, o.y) for o in orig_tin}

        r_rep = client.post(
            "/observer/api/admin/objects/replace",
            json={"old_kind": "tin_rock", "new_kind": "tin_rocks"},
        )
        assert r_rep.status_code == 200
        rdata = r_rep.json()
        assert rdata["replaced_count"] == len(orig_tin)
        assert not any(o.kind == "tin_rock" for o in engine.world_map.objects.values())
        new_tin = [o for o in engine.world_map.objects.values() if o.kind == "tin_rocks"]
        assert {(o.x, o.y) for o in new_tin} == orig_coords
        for o in new_tin:
            assert o.id in engine.resource_states
    finally:
        await engine.shutdown()

    # Reboot against the same DB and verify all replaced nodes persisted
    engine2 = WorldEngine(cfg, WorldMap.from_json_file(cfg.map_path), WorldDatabase(db_path), rng_seed=42)
    await engine2.initialize()
    try:
        assert not any(o.kind == "tin_rock" for o in engine2.world_map.objects.values())
        reloaded = [o for o in engine2.world_map.objects.values() if o.kind == "tin_rocks"]
        assert {(o.x, o.y) for o in reloaded} == orig_coords
    finally:
        await engine2.shutdown()

