from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.api.game_ws import GameConnectionManager, create_game_app
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, DEFAULT_REGION_DIR, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import PLANTED_TREE_CHUNK_CAP, WorldEngine
from app.sim.skills import xp_for_level
from app.sim.world_map import WorldMap


async def test_farming_plant_growth_check_health_harvest_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "farming_lifecycle.db"
    cfg = ServerConfig(map_path=DEFAULT_REGION_DIR, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=42)
    await engine.initialize()

    try:
        # Place farmer in open borderlands grass west of Ashbrook Village
        farmer = engine.ensure_entity("farmer_1", "Rowan", kind="player", spawn_xy=(100, 120))
        farmer.inv.add_item(engine.items, "pine_seed", 2)
        farmer.inv.add_item(engine.items, "oak_seed", 1)

        # Oak seed requires Farming 15 -> rejected at level 1
        res_oak = engine.submit_action(
            farmer.id,
            ActionRequest(request_id="p_oak", action="plant", params={"item_id": "oak_seed", "x": 101, "y": 120}),
        )
        assert res_oak.status == "rejected"
        assert res_oak.reason_code == "INSUFFICIENT_SKILL_LEVEL"

        # Invalid soil (cobble in village plaza) -> rejected
        farmer.x, farmer.y = 127, 127
        res_cobble = engine.submit_action(
            farmer.id,
            ActionRequest(request_id="p_cob", action="plant", params={"item_id": "pine_seed", "x": 127, "y": 127}),
        )
        assert res_cobble.status == "rejected"
        assert res_cobble.reason_code == "INVALID_SOIL"

        # Valid grass tile in borderlands -> succeeds
        farmer.x, farmer.y = 100, 120
        res_plant = engine.submit_action(
            farmer.id,
            ActionRequest(request_id="p_pine", action="plant", params={"item_id": "pine_seed", "x": 101, "y": 120}),
        )
        assert res_plant.status == "completed"
        pt_id = res_plant.details["object_id"]
        assert pt_id in engine.planted_trees
        assert engine.planted_trees[pt_id].stage == "seedling"
        assert farmer.skills.xp("farming") >= 15

        # Spacing rule: adjacent tile (102, 120) is < 2 tiles away -> rejected
        res_close = engine.submit_action(
            farmer.id,
            ActionRequest(request_id="p_close", action="plant", params={"item_id": "pine_seed", "x": 102, "y": 120}),
        )
        assert res_close.status == "rejected"
        assert res_close.reason_code == "TOO_CLOSE_TO_OBJECT"

        # Cannot chop a seedling
        res_early = engine.submit_action(
            farmer.id,
            ActionRequest(request_id="g_early", action="gather", params={"target_id": pt_id}),
        )
        assert res_early.status == "rejected"
        assert res_early.reason_code == "TREE_NOT_MATURE"

        # Notice Board records Green Thumb
        chron = engine.build_chronicle()
        assert any(c.category == "green_thumb" and c.holder_id == farmer.id for c in chron)

        # Persist mid-growth and verify clean recovery after restart
        await engine.save_checkpoint()
    finally:
        await engine.shutdown()

    # Reload from SQLite and fast-forward growth to maturity
    engine2 = WorldEngine(cfg, WorldMap.load(cfg.map_path), WorldDatabase(db_path), rng_seed=42)
    await engine2.initialize()
    try:
        assert pt_id in engine2.planted_trees
        pt = engine2.planted_trees[pt_id]
        farmer2 = engine2.entities["farmer_1"]

        # Fast-forward halfway -> sapling/young
        engine2.meta.current_tick = pt.planted_at_tick + 600
        await engine2.step_tick()
        assert pt.stage == "sapling"

        # Fast-forward to maturity -> mature
        engine2.meta.current_tick = pt.mature_at_tick
        await engine2.step_tick()
        assert pt.stage == "mature"
        assert engine2._object_view(pt_id).planted_stage == "mature"
        assert engine2._object_view(pt_id).available is True

        # Check health awards Farming XP once
        xp_before = farmer2.skills.xp("farming")
        res_chk = engine2.submit_action(
            farmer2.id,
            ActionRequest(request_id="chk_1", action="check_tree", params={"target_id": pt_id}),
        )
        assert res_chk.status == "completed"
        assert farmer2.skills.xp("farming") >= xp_before + 180

        # Second check_tree rejected
        res_chk2 = engine2.submit_action(
            farmer2.id,
            ActionRequest(request_id="chk_2", action="check_tree", params={"target_id": pt_id}),
        )
        assert res_chk2.status == "rejected"
        assert res_chk2.reason_code == "ALREADY_CHECKED"

        # Harvest full deterministic high-yield pool; verify zero seeds dropped and tree vanishes when empty
        expected_logs = pt.remaining_yield
        assert 10 <= expected_logs <= 16
        seeds_before = farmer2.inv.count_item("pine_seed")
        logs_before = farmer2.inv.count_item("logs")

        res_g = engine2.submit_action(
            farmer2.id,
            ActionRequest(request_id="chop_planted", action="gather", params={"target_id": pt_id}),
        )
        assert res_g.status == "accepted"

        for _ in range(expected_logs * 5 + 5):
            await engine2.step_tick()
            if pt_id not in engine2.planted_trees:
                break

        assert pt_id not in engine2.planted_trees
        assert engine2.world_map.get_object(pt_id) is None
        assert farmer2.inv.count_item("logs") - logs_before == expected_logs
        assert farmer2.inv.count_item("pine_seed") == seeds_before  # Planted trees NEVER drop seeds
    finally:
        await engine2.shutdown()


async def test_planted_tree_caps_and_zone_ownership(tmp_path: Path) -> None:
    cfg = ServerConfig(map_path=DEFAULT_REGION_DIR, db_path=tmp_path / "caps.db")
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(cfg.db_path), rng_seed=7)
    await engine.initialize()

    try:
        # 1. Per-agent cap at Farming 1 is 3 trees (pick 4 verified open lawless tiles)
        lawless_spots: list[tuple[int, int]] = []
        for x in range(18, 56, 3):
            ok, _, _ = engine._is_valid_plant_tile(x, 30)
            if ok and engine.world_map.security_level_at(x, 30) == "lawless":
                lawless_spots.append((x, 30))
        assert len(lawless_spots) >= 4

        f1 = engine.ensure_entity("f1", "Pip", kind="player", spawn_xy=lawless_spots[0])
        f1.inv.add_item(engine.items, "pine_seed", 20)

        planted_ids = []
        for idx in range(3):
            tx, ty = lawless_spots[idx]
            f1.x, f1.y = tx, ty + 1
            r = engine.submit_action(
                f1.id, ActionRequest(request_id=f"p{idx}", action="plant", params={"item_id": "pine_seed", "x": tx, "y": ty})
            )
            assert r.status == "completed"
            planted_ids.append(r.details["object_id"])

        # 4th tree at Farming 1 -> AGENT_TREE_CAP_REACHED
        tx4, ty4 = lawless_spots[3]
        f1.x, f1.y = tx4, ty4 + 1
        r4 = engine.submit_action(
            f1.id, ActionRequest(request_id="p4", action="plant", params={"item_id": "pine_seed", "x": tx4, "y": ty4})
        )
        assert r4.status == "rejected"
        assert r4.reason_code == "AGENT_TREE_CAP_REACHED"

        # Raising Farming to level 10 increases per-agent cap to 4
        f1.skills.add_xp("farming", xp_for_level(10))
        r4_ok = engine.submit_action(
            f1.id, ActionRequest(request_id="p4_ok", action="plant", params={"item_id": "pine_seed", "x": tx4, "y": ty4})
        )
        assert r4_ok.status == "completed"

        # 2. Lawless zone: another inhabitant CAN chop f1's mature planted tree
        lawless_pt_id = planted_ids[0]
        pt_lawless = engine.planted_trees[lawless_pt_id]
        engine.meta.current_tick = pt_lawless.mature_at_tick
        await engine.step_tick()

        raider = engine.ensure_entity("raider_1", "Vex", kind="ai_inhabitant", spawn_xy=(pt_lawless.x, pt_lawless.y + 1))
        r_raid = engine.submit_action(
            raider.id, ActionRequest(request_id="raid_tree", action="gather", params={"target_id": lawless_pt_id})
        )
        assert r_raid.status == "accepted"

        # 3. Guarded/Borderlands zone: non-owner chop is rejected with NOT_TREE_OWNER (and guard flags Outlaw!)
        gx, gy = next(
            (x, y)
            for y in range(119, 134)
            for x in range(119, 134)
            if engine.world_map.security_level_at(x, y) == "guarded" and engine._is_valid_plant_tile(x, y)[0]
        )
        f2 = engine.ensure_entity("f2", "Elin", kind="player", spawn_xy=(gx, gy + 1))
        f2.inv.add_item(engine.items, "pine_seed", 2)
        r_g = engine.submit_action(
            f2.id, ActionRequest(request_id="pg", action="plant", params={"item_id": "pine_seed", "x": gx, "y": gy})
        )
        assert r_g.status == "completed"
        guarded_pt_id = r_g.details["object_id"]
        pt_guarded = engine.planted_trees[guarded_pt_id]
        engine.meta.current_tick = pt_guarded.mature_at_tick
        await engine.step_tick()

        thief = engine.ensure_entity("thief_1", "Sneak", kind="ai_inhabitant", spawn_xy=(gx, gy + 1))
        # Ensure guard is within witness range
        guard = engine.entities["npc_guard_01"]
        guard.x, guard.y = gx + 2, gy + 1
        r_steal = engine.submit_action(
            thief.id, ActionRequest(request_id="steal_tree", action="gather", params={"target_id": guarded_pt_id})
        )
        assert r_steal.status == "rejected"
        assert r_steal.reason_code == "NOT_TREE_OWNER"
        assert thief.is_outlaw_at(engine.current_tick) is True

        # 4. Chunk density cap (12 planted trees in a single 32x32 chunk)
        # Use chunk (1, 1) -> tiles 32..63, 32..63 with 3 farmers
        farmers = []
        for fi in range(4):
            ent = engine.ensure_entity(f"cf_{fi}", f"Planter{fi}", kind="player", spawn_xy=(40, 40))
            ent.skills.add_xp("farming", xp_for_level(20))  # cap 5 each
            ent.inv.add_item(engine.items, "pine_seed", 10)
            farmers.append(ent)

        # Pick 13 well-spaced grass tiles in chunk (0, 2) -> x in [4..28], y in [68..92]
        spots: list[tuple[int, int]] = []
        for y in range(68, 92, 3):
            for x in range(4, 28, 3):
                ok, _, _ = engine._is_valid_plant_tile(x, y)
                if ok:
                    spots.append((x, y))
        assert len(spots) >= PLANTED_TREE_CHUNK_CAP + 1

        for idx in range(PLANTED_TREE_CHUNK_CAP):
            ent = farmers[idx // 4]
            sx, sy = spots[idx]
            ent.x, ent.y = sx, sy + 1
            rr = engine.submit_action(
                ent.id, ActionRequest(request_id=f"ck_{idx}", action="plant", params={"item_id": "pine_seed", "x": sx, "y": sy})
            )
            assert rr.status == "completed"

        # 13th tree in the same chunk must hit CHUNK_TREE_CAP_REACHED
        sx, sy = spots[PLANTED_TREE_CHUNK_CAP]
        farmers[3].x, farmers[3].y = sx, sy + 1
        r_cap = engine.submit_action(
            farmers[3].id, ActionRequest(request_id="ck_over", action="plant", params={"item_id": "pine_seed", "x": sx, "y": sy})
        )
        assert r_cap.status == "rejected"
        assert r_cap.reason_code == "CHUNK_TREE_CAP_REACHED"
    finally:
        await engine.shutdown()


async def test_natural_tree_rare_seed_drop_and_forge_custom_seed(tmp_path: Path) -> None:
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=tmp_path / "forge_seed.db")
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(cfg.db_path), rng_seed=11)
    await engine.initialize()

    game_mgr = GameConnectionManager(engine)
    obs_app = create_observer_app(engine, game_mgr)
    obs_client = TestClient(obs_app)

    try:
        # 1. Forge a custom seed in Admin QC Item Forge with custom growth attributes
        res_item = obs_client.post(
            "/observer/api/admin/items",
            json={
                "item_id": "willow_seed",
                "name": "Willow Seed",
                "category": "seed",
                "stackable": True,
                "req_skill": "farming",
                "req_level": 1,
                "value": 30,
                "growth_type": "tree",
                "grows_into_kind": "tree",
                "growth_ticks": 30,
                "plant_xp": 22,
                "check_health_xp": 210,
                "planted_yield_min": 12,
                "planted_yield_max": 12,
                "description": "Custom forged willow seed.",
            },
        )
        assert res_item.status_code == 200
        saved_item = res_item.json()["item"]
        assert saved_item["growth_type"] == "tree"
        assert saved_item["grows_into_kind"] == "tree"
        assert saved_item["growth_ticks"] == 30

        # 2. Configure natural 'tree' in Asset Forge to drop willow_seed at 100% chance for deterministic test
        res_asset = obs_client.post(
            "/observer/api/admin/assets",
            json={
                "kind": "tree",
                "name": "Pine Tree",
                "asset_category": "tree",
                "color": "#1e5428",
                "skill": "woodcutting",
                "req_level": 1,
                "tool_tag": "axe",
                "yield_item": "logs",
                "xp": 25,
                "cycle_ticks": 1,
                "base_success": 1.0,
                "deplete_chance": 0.0,
                "respawn_ticks": 10,
                "seed_item_id": "willow_seed",
                "seed_drop_chance": 1.0,
            },
        )
        assert res_asset.status_code == 200

        # 3. Chop natural tree -> receives willow_seed, then plants & grows it in 30 ticks!
        chopper = engine.ensure_entity("chop_1", "Maren", kind="player", spawn_xy=(4, 4))
        r_gather = engine.submit_action(
            chopper.id, ActionRequest(request_id="g_nat", action="gather", params={"target_id": "obj_tree_01"})
        )
        assert r_gather.status == "accepted"
        for _ in range(3):
            await engine.step_tick()
        assert chopper.inv.count_item("willow_seed") >= 1

        chopper.x, chopper.y = 1, 2
        r_plant = engine.submit_action(
            chopper.id, ActionRequest(request_id="p_custom", action="plant", params={"item_id": "willow_seed", "x": 1, "y": 1})
        )
        assert r_plant.status == "completed"
        custom_pt_id = r_plant.details["object_id"]
        assert engine.planted_trees[custom_pt_id].remaining_yield == 12
    finally:
        await engine.shutdown()
