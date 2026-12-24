from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.game_ws import GameConnectionManager, create_game_app
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


@pytest.mark.asyncio
async def test_asset_forge_custom_tree_permanent_vs_temporary_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "asset_forge.db"
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=db_path,
        snapshots_dir=tmp_path / "snapshots",
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    engine = WorldEngine(cfg, world_map, WorldDatabase(cfg.db_path), rng_seed=11)
    await engine.initialize()
    game_mgr = GameConnectionManager(engine)
    obs_app = create_observer_app(engine, game_mgr)

    try:
        obs_client = TestClient(obs_app)

        # 1. Create a custom wood item in Item Forge
        item_res = obs_client.post(
            "/observer/api/admin/items",
            json={
                "item_id": "willow_logs",
                "name": "Willow Logs",
                "category": "resource",
                "value": 22,
                "description": "Supple riverside willow timber.",
            },
        )
        assert item_res.status_code == 200

        # 2. Create a custom tree type in Asset Forge yielding willow_logs
        asset_res = obs_client.post(
            "/observer/api/admin/assets",
            json={
                "kind": "willow_tree",
                "name": "Willow Tree",
                "asset_category": "tree",
                "color": "#2a9d8f",
                "blocks_movement": True,
                "skill": "woodcutting",
                "req_level": 1,
                "tool_tag": "axe",
                "yield_item": "willow_logs",
                "xp": 55,
                "cycle_ticks": 1,
                "base_success": 1.0,
                "deplete_chance": 1.0,
                "respawn_ticks": 5,
                "depleted_name": "Willow Stump",
                "description": "A drooping silver-green willow tree.",
            },
        )
        assert asset_res.status_code == 200
        assert "willow_tree" in engine.asset_types.assets
        assert "willow_tree" in engine.resource_types

        # Observer snapshot exposes asset_catalog
        snap = obs_client.get("/observer/api/state").json()
        assert "willow_tree" in snap["asset_catalog"]
        assert snap["asset_catalog"]["willow_tree"]["yield_item"] == "willow_logs"

        # 3. Place one PERMANENT Willow Tree and one TEMPORARY Willow Tree
        perm_res = obs_client.post(
            "/observer/api/admin/objects",
            json={"kind": "willow_tree", "x": 16, "y": 15, "permanent": True},
        )
        assert perm_res.status_code == 200
        perm_obj_id = perm_res.json()["object"]["id"]
        assert perm_res.json()["object"]["permanent"] is True

        temp_res = obs_client.post(
            "/observer/api/admin/objects",
            json={"kind": "willow_tree", "x": 14, "y": 15, "permanent": False},
        )
        assert temp_res.status_code == 200
        temp_obj_id = temp_res.json()["object"]["id"]
        assert temp_res.json()["object"]["permanent"] is False

        # 4. Gather from the TEMPORARY tree -> yields willow_logs and vanishes on depletion
        player = engine.ensure_entity("lumberjack_1", "Rowan", kind="player", spawn_xy=(15, 15))
        res_gather_temp = engine.submit_action(
            player.id, ActionRequest(request_id="g_temp", action="gather", params={"target_id": temp_obj_id})
        )
        assert res_gather_temp.status == "accepted"
        for _ in range(3):
            await engine.step_tick()

        assert player.inv.count_item("willow_logs") == 1
        assert engine.world_map.get_object(temp_obj_id) is None  # Temporary spot vanished!

        # 5. Gather from the PERMANENT tree -> yields willow_logs, depletes to Willow Stump, then regrows!
        res_gather_perm = engine.submit_action(
            player.id, ActionRequest(request_id="g_perm", action="gather", params={"target_id": perm_obj_id})
        )
        assert res_gather_perm.status == "accepted"
        for _ in range(3):
            await engine.step_tick()

        assert player.inv.count_item("willow_logs") == 2
        assert engine.world_map.get_object(perm_obj_id) is not None
        assert engine.resource_states[perm_obj_id].depleted is True
        assert engine._object_view(perm_obj_id).name == "Willow Stump"

        for _ in range(6):
            await engine.step_tick()
        assert engine.resource_states[perm_obj_id].depleted is False
        assert engine._object_view(perm_obj_id).name == "Willow Tree"
    finally:
        await engine.shutdown()

    # 6. Restart engine on the SAME SQLite DB -> custom tree type & permanent spot persist!
    world_map2 = WorldMap.from_json_file(cfg.map_path)
    engine2 = WorldEngine(cfg, world_map2, WorldDatabase(cfg.db_path), rng_seed=11)
    await engine2.initialize()
    try:
        assert "willow_tree" in engine2.asset_types.assets
        assert "willow_tree" in engine2.resource_types
        assert engine2.world_map.get_object(perm_obj_id) is not None
        assert engine2.world_map.get_object(temp_obj_id) is None
    finally:
        await engine2.shutdown()


@pytest.mark.asyncio
async def test_npc_forge_custom_types_drop_table_editing_persistence_and_zero_leak(tmp_path: Path) -> None:
    db_path = tmp_path / "npc_forge.db"
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=db_path,
        snapshots_dir=tmp_path / "snapshots",
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    engine = WorldEngine(cfg, world_map, WorldDatabase(cfg.db_path), rng_seed=23)
    await engine.initialize()
    game_mgr = GameConnectionManager(engine)
    game_app = create_game_app(engine, game_mgr)
    obs_app = create_observer_app(engine, game_mgr)

    try:
        obs_client = TestClient(obs_app)
        game_client = TestClient(game_app)

        # 1. Observer snapshot includes full npc_catalog with stats & drops
        snap = obs_client.get("/observer/api/state").json()
        assert "goblin" in snap["npc_catalog"]
        assert snap["npc_catalog"]["goblin"]["max_hp"] >= 1
        assert len(snap["npc_catalog"]["goblin"]["drops"]) >= 1

        # 2. Forge a brand-new custom NPC type ("timber_wolf") with custom drops
        wolf_type_res = obs_client.post(
            "/observer/api/admin/npc_types",
            json={
                "type_id": "timber_wolf",
                "name": "Timber Wolf",
                "visual_role": "wolf",
                "color": "#a855f7",
                "behavior": "wander",
                "wander_radius": 2,
                "aggressive": True,
                "aggro_radius": 3,
                "combat_capable": True,
                "max_hp": 15,
                "attack_lvl": 8,
                "defense_lvl": 6,
                "max_hit": 4,
                "attack_speed_ticks": 3,
                "respawn_ticks": 45,
                "description": "A fierce grey wolf with amber eyes.",
                "drops": [
                    {"item_id": "raw_beef", "min_qty": 1, "max_qty": 2, "chance": 1.0},
                    {"item_id": "cowhide", "min_qty": 1, "max_qty": 1, "chance": 1.0},
                ],
                "apply_to_live": False,
            },
        )
        assert wolf_type_res.status_code == 200
        assert "timber_wolf" in engine.npc_types.npc_types

        # 3. Spawn Timber Wolf from the NPC library
        spawn_res = obs_client.post(
            "/observer/api/admin/spawn_npc",
            json={"x": 16, "y": 15, "npc_type": "timber_wolf", "respawn_ticks": 45},
        )
        assert spawn_res.status_code == 200
        wolf_data = spawn_res.json()["npc"]
        wolf_id = wolf_data["id"]
        assert wolf_data["name"] == "Timber Wolf"
        assert wolf_data["max_hp"] == 15
        assert wolf_data["attack_lvl"] == 8
        assert wolf_data["color"] == "#a855f7"
        assert len(wolf_data["drops"]) == 2

        # 4. Update NPC type with apply_to_live=True -> updates live Timber Wolf automatically!
        update_type_res = obs_client.post(
            "/observer/api/admin/npc_types",
            json={
                "type_id": "timber_wolf",
                "name": "Alpha Timber Wolf",
                "visual_role": "wolf",
                "color": "#dc2626",
                "max_hp": 20,
                "attack_lvl": 10,
                "defense_lvl": 7,
                "max_hit": 5,
                "attack_speed_ticks": 3,
                "respawn_ticks": 45,
                "drops": [{"item_id": "iron_axe", "min_qty": 1, "max_qty": 1, "chance": 1.0}],
                "apply_to_live": True,
            },
        )
        assert update_type_res.status_code == 200
        assert update_type_res.json()["updated_live_count"] == 1
        assert engine.entities[wolf_id].name == "Alpha Timber Wolf"
        assert engine.entities[wolf_id].max_hp == 20
        assert engine.entities[wolf_id].npc_def is not None
        assert [d.item_id for d in engine.entities[wolf_id].npc_def.drops] == ["iron_axe"]

        # 5. Modify an individual traditional live NPC's drop table via PATCH /observer/api/admin/npc/{npc_id}
        patch_cow = obs_client.patch(
            "/observer/api/admin/npc/npc_cow_01",
            json={
                "max_hp": 5,
                "drops": [
                    {"item_id": "bronze_sword", "min_qty": 1, "max_qty": 1, "chance": 1.0},
                ],
            },
        )
        assert patch_cow.status_code == 200
        assert patch_cow.json()["npc"]["drops"] == [
            {"item_id": "bronze_sword", "min_qty": 1, "max_qty": 1, "chance": 1.0}
        ]

        # 6. Defeat npc_cow_01 -> verify it actually drops bronze_sword onto the ground!
        cow = engine.entities["npc_cow_01"]
        hero = engine.ensure_entity("hunter_1", "Cael", kind="player", spawn_xy=(cow.x, cow.y))
        cow.hp = 1
        engine._handle_entity_death(victim=cow, killer=hero)
        dropped_ids = [loot.item_id for loot in engine.ground_loot.values() if loot.x == cow.x and loot.y == cow.y]
        assert "bronze_sword" in dropped_ids

        # 7. Zero leakage check (§11.3): gameplay WebSocket never receives drop tables or NPC stats
        with game_client.websocket_connect("/game/ws?entity_id=player_leak_chk&name=Vera") as ws:
            init = ws.receive_json()
            assert init["type"] == "world_init"
            wolf_pub = next(e for e in init["entities"] if e["id"] == wolf_id)
            assert wolf_pub["name"] == "Alpha Timber Wolf"
            assert wolf_pub["color"] == "#dc2626"
            assert "drops" not in wolf_pub
            assert "attack_lvl" not in wolf_pub
            assert "is_admin_spawned" not in wolf_pub
    finally:
        await engine.shutdown()

    # 8. Restart engine on the SAME SQLite DB -> custom NPC type, live custom wolf, and patched cow drops persist!
    world_map2 = WorldMap.from_json_file(cfg.map_path)
    engine2 = WorldEngine(cfg, world_map2, WorldDatabase(cfg.db_path), rng_seed=23)
    await engine2.initialize()
    try:
        assert "timber_wolf" in engine2.npc_types.npc_types
        assert wolf_id in engine2.entities
        assert engine2.entities[wolf_id].name == "Alpha Timber Wolf"
        cow2 = engine2.entities["npc_cow_01"]
        assert cow2.npc_def is not None
        assert [d.item_id for d in cow2.npc_def.drops] == ["bronze_sword"]
    finally:
        await engine2.shutdown()
