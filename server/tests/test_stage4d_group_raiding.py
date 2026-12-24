from __future__ import annotations

from pathlib import Path

from app.config import DEFAULT_MAP_PATH, DEFAULT_REGION_DIR, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import WorldEngine
from app.sim.pathfinding import find_path
from app.sim.skills import xp_for_level
from app.sim.world_map import WorldMap


def _find_open_footprint(engine: WorldEngine, w: int, h: int, zone: str, start_x: int = 10, start_y: int = 10) -> tuple[int, int]:
    for y in range(start_y, min(engine.world_map.height - h - 1, start_y + 100)):
        for x in range(start_x, min(engine.world_map.width - w - 1, start_x + 100)):
            if engine.world_map.security_level_at(x, y) != zone:
                continue
            ok = True
            for dy in range(h):
                for dx in range(w):
                    fx, fy = x + dx, y + dy
                    if (
                        engine.world_map.security_level_at(fx, fy) != zone
                        or not engine.world_map.is_walkable(fx, fy)
                        or engine.world_map.get_object_at(fx, fy) is not None
                    ):
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                return (x, y)
    raise AssertionError(f"Could not find open {w}x{h} footprint in zone {zone}")


async def test_group_co_ownership_and_palisade_gate_passability(tmp_path: Path) -> None:
    db_path = tmp_path / "group_gate.db"
    cfg = ServerConfig(map_path=DEFAULT_REGION_DIR, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=31)
    await engine.initialize()

    try:
        gx, gy = _find_open_footprint(engine, 1, 1, zone="lawless", start_x=20, start_y=20)
        b1 = engine.ensure_entity("b1", "Alden", kind="player", spawn_xy=(gx - 1, gy))
        b2 = engine.ensure_entity("b2", "Bryn", kind="player", spawn_xy=(gx + 1, gy))
        outsider = engine.ensure_entity("out1", "Crow", kind="player", spawn_xy=(gx, gy + 1))

        for ent in (b1, b2):
            ent.skills.add_xp("construction", xp_for_level(35), 1.0)
            ent.inv.add_item(engine.items, "hammer", 1)
        b1.inv.add_item(engine.items, "oak_plank", 10)
        b1.inv.add_item(engine.items, "bronze_nails", 15)
        b1.inv.add_item(engine.items, "copper_bar", 4)

        # Place Palisade Gate (min_builders = 2, work_ticks = 6)
        r_place = engine.submit_action(
            b1.id,
            ActionRequest(request_id="gp1", action="place_blueprint", params={"blueprint_id": "palisade_gate", "x": gx, "y": gy}),
        )
        assert r_place.status == "completed"
        gate_id = r_place.details["structure_id"]

        # Solo builder does all 6 ticks -> still waiting on 2nd builder!
        for i in range(6):
            res = engine.submit_action(
                b1.id, ActionRequest(request_id=f"gb1_{i}", action="build", params={"target_id": gate_id})
            )
            assert res.status == "completed"
        assert engine.structures[gate_id].state == "site"
        assert res.details["needs_more_builders"] == 1

        # 2nd builder contributes 1 tick (1/7 ≈ 14.3% >= 10%) -> completes and becomes co-owner!
        res2 = engine.submit_action(
            b2.id, ActionRequest(request_id="gb2_0", action="build", params={"target_id": gate_id})
        )
        assert res2.status == "completed"
        gate = engine.structures[gate_id]
        assert gate.state == "complete"
        assert b2.id in gate.co_owners

        # Both owner and co-owner can pass the Palisade Gate; outsider is blocked
        assert engine.world_map.is_walkable(gx, gy, entity_id=b1.id) is True
        assert engine.world_map.is_walkable(gx, gy, entity_id=b2.id) is True
        assert engine.world_map.is_walkable(gx, gy, entity_id=outsider.id) is False
    finally:
        await engine.db.close()


async def test_bridge_spans_water_and_updates_pathfinding(tmp_path: Path) -> None:
    db_path = tmp_path / "bridge_test.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=37)
    await engine.initialize()

    try:
        # Create a 1-tile-wide water channel blocking (10, 15) -> (12, 15) via water at (11, 15)
        wx, wy = 11, 15
        engine.world_map.set_tile(wx, wy, "~")
        assert engine.world_map.is_walkable(wx, wy) is False

        builders = [
            engine.ensure_entity(f"br_{i}", f"Mason{i}", kind="player")
            for i in range(3)
        ]
        for b in builders:
            b.x, b.y = wx - 1, wy
            b.skills.add_xp("construction", xp_for_level(30), 1.0)
            b.inv.add_item(engine.items, "hammer", 1)
        builders[0].inv.add_item(engine.items, "plank", 15)
        builders[0].inv.add_item(engine.items, "bronze_nails", 20)

        # Trying to place bridge on land is rejected
        r_land = engine.submit_action(
            builders[0].id,
            ActionRequest(request_id="bl0", action="place_blueprint", params={"blueprint_id": "bridge_segment", "x": wx - 1, "y": wy - 1}),
        )
        assert r_land.status == "rejected"
        assert r_land.reason_code == "REQUIRES_WATER"

        # Place bridge on water tile (wx, wy)
        r_pl = engine.submit_action(
            builders[0].id,
            ActionRequest(request_id="bl1", action="place_blueprint", params={"blueprint_id": "bridge_segment", "x": wx, "y": wy}),
        )
        assert r_pl.status == "completed"
        br_id = r_pl.details["structure_id"]

        # 3 builders contribute across 8 ticks -> bridge completes and converts tile to 'b' (walkable)
        for i in range(8):
            b = builders[i % 3]
            res = engine.submit_action(
                b.id, ActionRequest(request_id=f"bb_{i}", action="build", params={"target_id": br_id})
            )
            assert res.status == "completed"

        assert engine.structures[br_id].state == "complete"
        assert engine.world_map.get_tile_code(wx, wy) == "b"
        assert engine.world_map.is_walkable(wx, wy) is True
        path = find_path(engine.world_map, (wx - 1, wy), (wx + 1, wy))
        assert path is not None and (wx, wy) in path
        assert any(c.category == "bridge_raiser" for c in engine.build_chronicle())
    finally:
        await engine.db.close()


async def test_settlement_hall_watchtower_well_and_lawless_raiding(tmp_path: Path) -> None:
    db_path = tmp_path / "settlement_raid.db"
    cfg = ServerConfig(map_path=DEFAULT_REGION_DIR, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=41)
    await engine.initialize()

    try:
        sx, sy = _find_open_footprint(engine, 3, 3, zone="lawless", start_x=25, start_y=25)
        founders = [
            engine.ensure_entity(f"f_{i}", f"Founder{i}", kind="player")
            for i in range(4)
        ]
        for f in founders:
            f.x, f.y = sx - 1, sy
            f.skills.add_xp("construction", xp_for_level(50), 1.0)
            f.inv.add_item(engine.items, "hammer", 1)
        founders[0].inv.add_item(engine.items, "oak_plank", 40)
        founders[0].inv.add_item(engine.items, "plank", 30)
        founders[0].inv.add_item(engine.items, "bronze_nails", 60)
        founders[0].inv.add_item(engine.items, "bronze_bar", 20)

        # Found a 3x3 Settlement Hall (min_builders = 4, work_ticks = 16)
        r_hall = engine.submit_action(
            founders[0].id,
            ActionRequest(request_id="sh0", action="place_blueprint", params={"blueprint_id": "settlement_hall", "x": sx, "y": sy}),
        )
        assert r_hall.status == "completed"
        hall_id = r_hall.details["structure_id"]
        for i in range(16):
            f = founders[i % 4]
            res = engine.submit_action(
                f.id,
                ActionRequest(
                    request_id=f"shb_{i}",
                    action="build",
                    params={"target_id": hall_id, "settlement_name": "Ironwood Keep"},
                ),
            )
            assert res.status == "completed"

        hall = engine.structures[hall_id]
        assert hall.state == "complete"
        assert len(engine.settlements) == 1
        sm = next(iter(engine.settlements.values()))
        assert sm.name == "Ironwood Keep"
        assert set(sm.member_ids) == {f.id for f in founders}
        assert any(c.category == "frontier_founder" for c in engine.build_chronicle())

        # Store valuable items inside the Settlement Hall vault
        founders[0].inv.add_item(engine.items, "bronze_bar", 5)
        assert engine.submit_action(
            founders[0].id,
            ActionRequest(request_id="st_hall", action="store", params={"target_id": hall_id, "item_id": "bronze_bar", "quantity": 5}),
        ).status == "completed"

        # Build a Watchtower nearby (2x2, min_builders = 3, work_ticks = 10)
        wx, wy = _find_open_footprint(engine, 2, 2, zone="lawless", start_x=sx + 4, start_y=sy)
        for f in founders[:3]:
            f.x, f.y = wx - 1, wy
        founders[0].inv.add_item(engine.items, "oak_plank", 20)
        founders[0].inv.add_item(engine.items, "bronze_nails", 30)
        founders[0].inv.add_item(engine.items, "bronze_bar", 10)
        r_wt = engine.submit_action(
            founders[0].id,
            ActionRequest(request_id="wt0", action="place_blueprint", params={"blueprint_id": "watchtower", "x": wx, "y": wy}),
        )
        assert r_wt.status == "completed"
        wt_id = r_wt.details["structure_id"]
        for i in range(10):
            assert engine.submit_action(
                founders[i % 3].id, ActionRequest(request_id=f"wtb_{i}", action="build", params={"target_id": wt_id})
            ).status == "completed"
        assert engine.structures[wt_id].state == "complete"

        # Armed raider enters within 12 tiles of Watchtower -> watchtower_alert fired!
        raider = engine.ensure_entity("raider_1", "Grim", kind="player")
        raider.x, raider.y = wx + 3, wy
        raider.skills.add_xp("attack", xp_for_level(40), 1.0)
        engine.meta.current_tick = 10
        engine._tick_resources_and_loot()
        assert any(ev.event_type == "watchtower_alert" and ev.payload.get("intruder_id") == raider.id for ev in engine.recent_events)

        # Save checkpoint & verify Settlement survives SQLite restart before raiding it down
        await engine.save_checkpoint()
        wm2 = WorldMap.load(cfg.map_path)
        engine2 = WorldEngine(cfg, wm2, WorldDatabase(db_path), rng_seed=41)
        await engine2.initialize()
        try:
            assert sm.id in engine2.settlements
            assert engine2.settlements[sm.id].name == "Ironwood Keep"
        finally:
            await engine2.db.close()

        # Raider attacks Settlement Hall in lawless territory until collapse
        raider.x, raider.y = sx - 1, sy
        engine.structures[hall_id].hp = 15  # soften for quick collapse test
        r_atk = engine.submit_action(
            raider.id,
            ActionRequest(request_id="raid_1", action="attack_structure", params={"target_id": hall_id}),
        )
        assert r_atk.status == "completed"
        assert r_atk.details["destroyed"] is True
        assert hall_id not in engine.structures
        assert sm.id not in engine.settlements
        assert any(ev.event_type == "structure_under_attack" for ev in engine.recent_events)
        assert any(ev.event_type == "structure_destroyed" for ev in engine.recent_events)
        # Stored bronze_bar x5 + 30% salvage spilled as ground loot with raider exclusive access
        assert any(
            loot.item_id == "bronze_bar" and loot.quantity == 5 and loot.exclusive_entity_id == raider.id
            for loot in engine.ground_loot.values()
        )
        assert any(c.category == "notorious_raider" and c.holder_id == raider.id for c in engine.build_chronicle())

        # Attempting to raid a guarded structure flags vandal as Outlaw and is rejected
        gx, gy = _find_open_footprint(engine, 1, 1, zone="guarded", start_x=120, start_y=120)
        founders[0].x, founders[0].y = gx - 1, gy
        founders[0].inv.add_item(engine.items, "logs", 5)
        r_cf = engine.submit_action(
            founders[0].id,
            ActionRequest(request_id="cf0", action="place_blueprint", params={"blueprint_id": "campfire", "x": gx, "y": gy}),
        )
        assert r_cf.status == "completed"
        cf_id = r_cf.details["structure_id"]
        for i in range(2):
            engine.submit_action(founders[0].id, ActionRequest(request_id=f"cfb_{i}", action="build", params={"target_id": cf_id}))
        raider.x, raider.y = gx + 1, gy
        r_vand = engine.submit_action(
            raider.id,
            ActionRequest(request_id="vand_1", action="attack_structure", params={"target_id": cf_id}),
        )
        assert r_vand.status == "rejected"
        assert r_vand.reason_code == "ZONE_PROTECTED"
        assert raider.is_outlaw_at(engine.current_tick) is True
    finally:
        await engine.db.close()
