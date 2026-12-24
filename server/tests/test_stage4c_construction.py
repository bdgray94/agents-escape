from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.api.game_ws import GameConnectionManager
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, DEFAULT_REGION_DIR, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import SITE_DECAY_TICKS, WorldEngine
from app.sim.skills import xp_for_level
from app.sim.world_map import WorldMap


def _find_open_footprint(engine: WorldEngine, w: int, h: int, zone: str, start_x: int = 80, start_y: int = 100) -> tuple[int, int]:
    """Find a verified clear w×h walkable footprint in the requested security zone."""
    for y in range(start_y, min(engine.world_map.height - h - 1, start_y + 80)):
        for x in range(start_x, min(engine.world_map.width - w - 1, start_x + 80)):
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


async def test_saw_plank_and_smithing_chain(tmp_path: Path) -> None:
    db_path = tmp_path / "construction_craft.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=7)
    await engine.initialize()

    try:
        # Sawmill bench is at (13, 18) on 32x32 map; furnace (20, 17), anvil (19, 17)
        crafter = engine.ensure_entity("crafter_1", "Bram", kind="player", spawn_xy=(13, 17))
        crafter.inv.add_item(engine.items, "logs", 4)
        crafter.inv.add_item(engine.items, "oak_logs", 2)

        # Missing saw -> rejected
        r_nosaw = engine.submit_action(
            crafter.id,
            ActionRequest(request_id="s1", action="saw_plank", params={"item_id": "logs", "quantity": 2}),
        )
        assert r_nosaw.status == "rejected"
        assert r_nosaw.reason_code == "MISSING_TOOL"

        # Give saw and saw planks
        logs_before = crafter.inv.count_item("logs")
        crafter.inv.add_item(engine.items, "saw", 1)
        r_saw = engine.submit_action(
            crafter.id,
            ActionRequest(request_id="s2", action="saw_plank", params={"item_id": "logs", "quantity": 3}),
        )
        assert r_saw.status == "completed"
        assert crafter.inv.count_item("plank") == 3
        assert crafter.inv.count_item("logs") == logs_before - 3
        assert crafter.skills.xp("construction") >= 30

        r_oak = engine.submit_action(
            crafter.id,
            ActionRequest(request_id="s3", action="saw_plank", params={"item_id": "oak_logs", "quantity": 2}),
        )
        assert r_oak.status == "completed"
        assert crafter.inv.count_item("oak_plank") == 2

        # Move adjacent to furnace (19, 11) and anvil (18, 12)
        crafter.x, crafter.y = 19, 12
        crafter.inv.add_item(engine.items, "copper_ore", 3)
        crafter.inv.add_item(engine.items, "tin_ore", 2)

        r_bar = engine.submit_action(
            crafter.id,
            ActionRequest(request_id="sm1", action="smith", params={"recipe": "bronze_bar", "quantity": 2}),
        )
        assert r_bar.status == "completed"
        assert crafter.inv.count_item("bronze_bar") == 2
        assert crafter.skills.xp("smithing") >= 36

        # Forging nails requires hammer
        r_noham = engine.submit_action(
            crafter.id,
            ActionRequest(request_id="sm2", action="smith", params={"recipe": "bronze_nails", "quantity": 1}),
        )
        assert r_noham.status == "rejected"
        assert r_noham.reason_code == "MISSING_TOOL"

        crafter.inv.add_item(engine.items, "hammer", 1)
        r_nails = engine.submit_action(
            crafter.id,
            ActionRequest(request_id="sm3", action="smith", params={"recipe": "bronze_nails", "quantity": 1}),
        )
        assert r_nails.status == "completed"
        assert crafter.inv.count_item("bronze_nails") == 15
        assert crafter.inv.count_item("bronze_bar") == 1
    finally:
        await engine.db.close()


async def test_construction_lifecycle_storage_door_home_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "construction_lifecycle.db"
    cfg = ServerConfig(map_path=DEFAULT_REGION_DIR, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=11)
    await engine.initialize()

    try:
        hx, hy = _find_open_footprint(engine, 2, 2, zone="borderlands", start_x=90, start_y=110)
        builder = engine.ensure_entity("builder_1", "Orin", kind="player", spawn_xy=(hx - 1, hy))
        outsider = engine.ensure_entity("outsider_1", "Vex", kind="player", spawn_xy=(hx - 2, hy))

        # Level 1 cannot place Small Hut (req_level 15)
        r_low = engine.submit_action(
            builder.id,
            ActionRequest(request_id="b0", action="place_blueprint", params={"blueprint_id": "small_hut", "x": hx, "y": hy}),
        )
        assert r_low.status == "rejected"
        assert r_low.reason_code == "LEVEL_TOO_LOW"

        # Raise Construction to 15 and give tools + materials
        builder.skills.add_xp("construction", xp_for_level(15), 1.0)
        builder.inv.add_item(engine.items, "hammer", 1)
        builder.inv.add_item(engine.items, "plank", 20)
        builder.inv.add_item(engine.items, "bronze_nails", 40)

        # Place 2x2 Small Hut site
        r_place = engine.submit_action(
            builder.id,
            ActionRequest(request_id="b1", action="place_blueprint", params={"blueprint_id": "small_hut", "x": hx, "y": hy}),
        )
        assert r_place.status == "completed"
        hut_id = r_place.details["structure_id"]
        assert engine.structures[hut_id].state == "site"

        # Build through all 6 work ticks to completion
        for i in range(6):
            res_b = engine.submit_action(
                builder.id,
                ActionRequest(request_id=f"build_{i}", action="build", params={"target_id": hut_id}),
            )
            assert res_b.status == "completed"

        hut = engine.structures[hut_id]
        assert hut.state == "complete"
        assert hut.hp == hut.max_hp == 160
        assert engine.inhabitant_stats[builder.id].get("structures_built") == 1

        # Owner-passable door: builder can walk onto (hx, hy), outsider cannot
        assert engine.world_map.is_walkable(hx, hy, entity_id=builder.id) is True
        assert engine.world_map.is_walkable(hx, hy, entity_id=outsider.id) is False

        # Home rest bonus: builder gets +2 base + 2 hut rest_bonus = +4 HP per regen tick
        builder.hp = 5
        engine.submit_action(builder.id, ActionRequest(request_id="rest1", action="rest"))
        engine.meta.current_tick = engine.config.hp_regen_interval_ticks
        engine._tick_combat()
        assert builder.hp == 9

        # Home respawn anchor on death
        builder.x, builder.y = 50, 50
        builder.hp = 0
        engine._handle_entity_death(builder, outsider)
        assert max(abs(builder.x - hx), abs(builder.y - hy)) <= 2

        # Restock tools & materials after death drop and build a Storage Crate nearby
        builder.inv.add_item(engine.items, "hammer", 1)
        builder.inv.add_item(engine.items, "plank", 6)
        builder.inv.add_item(engine.items, "bronze_nails", 10)
        cx, cy = _find_open_footprint(engine, 1, 1, zone="borderlands", start_x=hx + 3, start_y=hy)
        builder.x, builder.y = cx - 1, cy
        r_crate = engine.submit_action(
            builder.id,
            ActionRequest(request_id="c1", action="place_blueprint", params={"blueprint_id": "storage_crate", "x": cx, "y": cy}),
        )
        assert r_crate.status == "completed"
        crate_id = r_crate.details["structure_id"]
        for i in range(3):
            assert engine.submit_action(
                builder.id, ActionRequest(request_id=f"cb_{i}", action="build", params={"target_id": crate_id})
            ).status == "completed"

        builder.inv.add_item(engine.items, "logs", 5)
        assert engine.submit_action(
            builder.id,
            ActionRequest(request_id="st1", action="store", params={"target_id": crate_id, "item_id": "logs", "quantity": 4}),
        ).status == "completed"
        assert engine.structures[crate_id].storage["logs"] == 4

        # Outsider cannot retrieve from builder's crate
        outsider.x, outsider.y = cx + 1, cy
        r_theft = engine.submit_action(
            outsider.id,
            ActionRequest(request_id="st2", action="retrieve", params={"target_id": crate_id, "item_id": "logs", "quantity": 1}),
        )
        assert r_theft.status == "rejected"
        assert r_theft.reason_code == "NOT_OWNER"

        assert engine.submit_action(
            builder.id,
            ActionRequest(request_id="st3", action="retrieve", params={"target_id": crate_id, "item_id": "logs", "quantity": 2}),
        ).status == "completed"
        assert engine.structures[crate_id].storage["logs"] == 2

        # Damage crate and repair it
        engine.structures[crate_id].hp = 40
        builder.inv.add_item(engine.items, "plank", 1)
        r_rep = engine.submit_action(
            builder.id,
            ActionRequest(request_id="rep1", action="repair", params={"target_id": crate_id}),
        )
        assert r_rep.status == "completed"
        assert engine.structures[crate_id].hp == 60

        # Master Builder appears on Notice Board chronicle
        chronicle = engine.build_chronicle()
        assert any(c.category == "master_builder" and c.holder_id == builder.id for c in chronicle)

        await engine.save_checkpoint()
    finally:
        await engine.db.close()

    # Reload from SQLite and verify structures + storage + owner-passable door survive restart
    wm2 = WorldMap.load(cfg.map_path)
    engine2 = WorldEngine(cfg, wm2, WorldDatabase(db_path), rng_seed=11)
    await engine2.initialize()
    try:
        assert hut_id in engine2.structures
        assert engine2.structures[hut_id].state == "complete"
        assert engine2.world_map.is_walkable(hx, hy, entity_id="builder_1") is True
        assert engine2.world_map.is_walkable(hx, hy, entity_id="outsider_1") is False
        assert crate_id in engine2.structures
        assert engine2.structures[crate_id].storage.get("logs") == 2
        assert engine2.structures[crate_id].hp == 60
    finally:
        await engine2.db.close()


async def test_construction_site_decay_and_zone_caps(tmp_path: Path) -> None:
    db_path = tmp_path / "construction_decay.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=19)
    await engine.initialize()

    try:
        gx1, gy1 = _find_open_footprint(engine, 1, 1, zone="guarded", start_x=10, start_y=14)
        builder = engine.ensure_entity("b_guard", "Sera", kind="player")
        builder.x, builder.y = gx1 + 1, gy1
        builder.inv.add_item(engine.items, "logs", 4)

        # Place campfire #1 in guarded zone and deliver 3 logs (1 work tick of 2)
        r1 = engine.submit_action(
            builder.id,
            ActionRequest(request_id="g1", action="place_blueprint", params={"blueprint_id": "campfire", "x": gx1, "y": gy1}),
        )
        assert r1.status == "completed"
        site_id = r1.details["structure_id"]
        r_work = engine.submit_action(
            builder.id,
            ActionRequest(request_id="g1b", action="build", params={"target_id": site_id}),
        )
        assert r_work.status == "completed"
        assert engine.structures[site_id].materials_delivered["logs"] == 3

        # Guarded zone allows max 2 structures per owner
        gx2, gy2 = _find_open_footprint(engine, 1, 1, zone="guarded", start_x=gx1 + 1, start_y=gy1)
        builder.x, builder.y = gx2 - 1, gy2
        r2 = engine.submit_action(
            builder.id,
            ActionRequest(request_id="g2", action="place_blueprint", params={"blueprint_id": "campfire", "x": gx2, "y": gy2}),
        )
        assert r2.status == "completed"

        gx3, gy3 = _find_open_footprint(engine, 1, 1, zone="guarded", start_x=gx2 + 1, start_y=gy2)
        builder.x, builder.y = gx3 - 1, gy3
        r3 = engine.submit_action(
            builder.id,
            ActionRequest(request_id="g3", action="place_blueprint", params={"blueprint_id": "campfire", "x": gx3, "y": gy3}),
        )
        assert r3.status == "rejected"
        assert r3.reason_code == "ZONE_STRUCTURE_CAP"

        # Advance past SITE_DECAY_TICKS -> site decays and drops 50% of 3 logs (= 1 log)
        engine.meta.current_tick += SITE_DECAY_TICKS + 5
        engine._tick_resources_and_loot()
        assert site_id not in engine.structures
        assert site_id not in engine.world_map.objects
        assert any(
            loot.item_id == "logs" and loot.quantity == 1 and loot.x == gx1 and loot.y == gy1
            for loot in engine.ground_loot.values()
        )
    finally:
        await engine.db.close()


async def test_admin_blueprint_forge_crud_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "blueprint_forge.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=23)
    await engine.initialize()
    gm = GameConnectionManager(engine)
    app = create_observer_app(engine, gm)

    try:
        client = TestClient(app)
        resp = client.post(
            "/observer/api/admin/blueprints",
            json={
                "blueprint_id": "stone_hearth",
                "name": "Stone Hearth",
                "req_level": 8,
                "width": 2,
                "height": 1,
                "materials": {"plank": 4, "copper_bar": 2},
                "work_ticks": 3,
                "max_hp": 120,
                "rest_bonus": 3,
                "allowed_zones": ["guarded", "borderlands", "lawless"],
                "color": "#64748b",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["saved"] is True

        lst = client.get("/observer/api/admin/blueprints").json()["blueprints"]
        assert "stone_hearth" in lst
        assert lst["stone_hearth"]["width"] == 2
        assert lst["stone_hearth"]["rest_bonus"] == 3
    finally:
        await engine.db.close()

    # Reload from SQLite and verify custom blueprint persists, then delete it
    wm2 = WorldMap.load(cfg.map_path)
    engine2 = WorldEngine(cfg, wm2, WorldDatabase(db_path), rng_seed=23)
    await engine2.initialize()
    gm2 = GameConnectionManager(engine2)
    app2 = create_observer_app(engine2, gm2)
    try:
        assert engine2.blueprint_registry.get("stone_hearth") is not None
        client2 = TestClient(app2)
        dres = client2.delete("/observer/api/admin/blueprints/stone_hearth")
        assert dres.status_code == 200
        assert engine2.blueprint_registry.get("stone_hearth") is None
    finally:
        await engine2.db.close()
