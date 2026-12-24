from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.api.game_ws import GameConnectionManager
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import MARKET_ORDER_EXPIRY_TICKS, WorldEngine
from app.sim.skills import xp_for_level
from app.sim.world_map import WorldMap


async def test_cooking_crafting_and_expanded_smithing(tmp_path: Path) -> None:
    db_path = tmp_path / "stage5_crafting.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=51)
    await engine.initialize()

    try:
        # Stand at (19, 12) next to Stone Furnace (19, 11) and Village Anvil (18, 12)
        artisan = engine.ensure_entity("art_1", "Talia", kind="player")
        artisan.x, artisan.y = 19, 12
        artisan.inv.add_item(engine.items, "raw_shrimp", 2)
        artisan.inv.add_item(engine.items, "raw_beef", 1)

        # Cook shrimp & beef at furnace
        r_cook1 = engine.submit_action(
            artisan.id, ActionRequest(request_id="ck1", action="cook", params={"recipe": "cooked_shrimp", "quantity": 2})
        )
        assert r_cook1.status == "completed"
        assert artisan.inv.count_item("cooked_shrimp") == 2
        assert artisan.skills.xp("cooking") >= 60

        r_cook2 = engine.submit_action(
            artisan.id, ActionRequest(request_id="ck2", action="cook", params={"recipe": "cooked_beef", "quantity": 1})
        )
        assert r_cook2.status == "completed"
        assert artisan.inv.count_item("cooked_beef") == 1

        # Craft leather anywhere (no station required), then craft leather_armor at sawmill_bench (13, 18)
        artisan.inv.add_item(engine.items, "cowhide", 3)
        r_lth = engine.submit_action(
            artisan.id, ActionRequest(request_id="cr1", action="craft", params={"recipe": "leather", "quantity": 3})
        )
        assert r_lth.status == "completed"
        assert artisan.inv.count_item("leather") == 3

        artisan.skills.add_xp("crafting", xp_for_level(5), 1.0)
        artisan.x, artisan.y = 13, 17
        r_arm = engine.submit_action(
            artisan.id, ActionRequest(request_id="cr2", action="craft", params={"recipe": "leather_armor", "quantity": 1})
        )
        assert r_arm.status == "completed"
        assert artisan.inv.count_item("leather_armor") == 1

        # Expanded Smithing: iron_bar (L15) -> iron_sword (L15)
        artisan.x, artisan.y = 19, 12
        artisan.skills.add_xp("smithing", xp_for_level(15), 1.0)
        artisan.inv.add_item(engine.items, "iron_ore", 2)
        artisan.inv.add_item(engine.items, "hammer", 1)
        r_ibar = engine.submit_action(
            artisan.id, ActionRequest(request_id="sm1", action="smith", params={"recipe": "iron_bar", "quantity": 2})
        )
        assert r_ibar.status == "completed"
        assert artisan.inv.count_item("iron_bar") == 2

        r_iswd = engine.submit_action(
            artisan.id, ActionRequest(request_id="sm2", action="smith", params={"recipe": "iron_sword", "quantity": 1})
        )
        assert r_iswd.status == "completed"
        assert artisan.inv.count_item("iron_sword") == 1

        chronicle = engine.build_chronicle()
        assert any(c.category == "master_chef" and c.holder_id == artisan.id for c in chronicle)
        assert any(c.category == "artisan" and c.holder_id == artisan.id for c in chronicle)
    finally:
        await engine.db.close()


async def test_market_order_book_expiry_and_economy_metrics(tmp_path: Path) -> None:
    db_path = tmp_path / "stage5_market.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=53)
    await engine.initialize()

    try:
        # Stand near Bank Chest / Shop in Ashbrook Village
        seller = engine.ensure_entity("seller_1", "Milo", kind="player")
        buyer = engine.ensure_entity("buyer_1", "Nora", kind="player")
        # Place both near Barnaby's shop counter / bank chest
        bank_obj = next(o for o in engine.world_map.objects.values() if o.kind == "bank_chest")
        seller.x, seller.y = bank_obj.x + 1, bank_obj.y
        buyer.x, buyer.y = bank_obj.x + 1, bank_obj.y + 1

        seller.inv.add_item(engine.items, "plank", 10)
        buyer.inv.add_item(engine.items, "coins", 200)

        # List 10 planks at 15c each
        r_list = engine.submit_action(
            seller.id,
            ActionRequest(request_id="ml1", action="market_list", params={"item_id": "plank", "quantity": 10, "price_per_unit": 15}),
        )
        assert r_list.status == "completed"
        order_id = r_list.details["order_id"]
        assert seller.inv.count_item("plank") == 0

        # Buyer buys 4 planks -> 60 coins credited to seller's personal bank, 6 remain
        r_buy = engine.submit_action(
            buyer.id,
            ActionRequest(request_id="mb1", action="market_buy", params={"order_id": order_id, "quantity": 4}),
        )
        assert r_buy.status == "completed"
        assert buyer.inv.count_item("plank") == 4
        assert seller.inv.bank.get("coins") == 60
        assert engine.market_orders[order_id].quantity == 6

        metrics = engine.build_economy_metrics()
        assert metrics["market_volume_coins"] == 60
        assert metrics["market_trade_count"] == 1
        assert metrics["active_orders"] == 1

        # Expire the remaining 6 planks -> auto-refunded to seller's personal bank!
        engine.meta.current_tick += MARKET_ORDER_EXPIRY_TICKS + 5
        engine._tick_resources_and_loot()
        assert order_id not in engine.market_orders
        assert seller.inv.bank.get("plank") == 6
    finally:
        await engine.db.close()


async def test_persistent_notes_and_admin_recipe_forge(tmp_path: Path) -> None:
    db_path = tmp_path / "stage5_notes_recipes.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=59)
    await engine.initialize()
    gm = GameConnectionManager(engine)
    app = create_observer_app(engine, gm)

    try:
        scribe = engine.ensure_entity("scribe_1", "Elin", kind="player")
        reader = engine.ensure_entity("reader_1", "Dax", kind="player")
        scribe.x, scribe.y = 14, 15
        reader.x, reader.y = 15, 15
        scribe.inv.add_item(engine.items, "parchment", 1)

        r_w = engine.submit_action(
            scribe.id,
            ActionRequest(
                request_id="wn1",
                action="write_note",
                params={"title": "Iron Vein Warning", "body": "Watch out for goblins east of the hills."},
            ),
        )
        assert r_w.status == "completed"
        note_id = r_w.details["note_id"]

        r_r = engine.submit_action(
            reader.id, ActionRequest(request_id="rn1", action="read_note", params={"target_id": note_id})
        )
        assert r_r.status == "completed"
        assert "goblins" in r_r.message
        assert engine.world_notes[note_id].read_count == 1

        # Admin QC Recipe Forge CRUD
        client = TestClient(app)
        resp = client.post(
            "/observer/api/admin/recipes",
            json={
                "recipe_id": "trail_rations",
                "name": "Trail Rations",
                "skill": "cooking",
                "req_level": 1,
                "station_kinds": [],
                "inputs": {"cooked_shrimp": 1, "bread": 1},
                "output_item": "cooked_beef",
                "output_qty": 1,
                "xp": 40,
            },
        )
        assert resp.status_code == 200
        assert "trail_rations" in client.get("/observer/api/admin/recipes").json()["recipes"]

        await engine.save_checkpoint()
    finally:
        await engine.db.close()

    # Reload from SQLite and verify both note and custom recipe survive restart
    wm2 = WorldMap.load(cfg.map_path)
    engine2 = WorldEngine(cfg, wm2, WorldDatabase(db_path), rng_seed=59)
    await engine2.initialize()
    gm2 = GameConnectionManager(engine2)
    app2 = create_observer_app(engine2, gm2)
    try:
        assert note_id in engine2.world_notes
        assert engine2.world_notes[note_id].title == "Iron Vein Warning"
        assert note_id in engine2.world_map.objects
        assert engine2.recipes.get("trail_rations") is not None

        client2 = TestClient(app2)
        dres = client2.delete("/observer/api/admin/recipes/trail_rations")
        assert dres.status_code == 200
        assert engine2.recipes.get("trail_rations") is None
    finally:
        await engine2.db.close()


async def test_observer_unclaimed_structure_and_claim(tmp_path: Path) -> None:
    db_path = tmp_path / "unclaimed_struct.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    wm = WorldMap.load(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=61)
    await engine.initialize()
    gm = GameConnectionManager(engine)
    app = create_observer_app(engine, gm)

    try:
        client = TestClient(app)
        resp = client.post(
            "/observer/api/admin/place_structure",
            json={"blueprint_id": "small_hut", "x": 14, "y": 15, "state": "complete"},
        )
        assert resp.status_code == 200
        sid = resp.json()["structure_id"]
        assert engine.structures[sid].owner_id == ""
        assert "unclaimed" in engine.world_map.objects[sid].tags

        # Verify WorldInitPayload exposes shops, recipe_catalog, and structure_catalog for Play mode
        p1 = engine.ensure_entity("p1", "Kael", kind="player")
        p2 = engine.ensure_entity("p2", "Mira", kind="player")
        winit = engine.build_world_init(p1.id)
        assert "barnaby_general" in winit.shops
        assert "cooked_shrimp" in winit.recipe_catalog
        assert "small_hut" in winit.structure_catalog

        # p1 claims the observer-placed unclaimed Small Hut
        p1.x, p1.y = 13, 15
        r_claim = engine.submit_action(
            p1.id, ActionRequest(request_id="cl1", action="claim_structure", params={"target_id": sid})
        )
        assert r_claim.status == "completed"
        assert engine.structures[sid].owner_id == p1.id
        assert "unclaimed" not in engine.world_map.objects[sid].tags
        assert engine.world_map.is_walkable(14, 15, entity_id=p1.id) is True
        assert engine.world_map.is_walkable(14, 15, entity_id=p2.id) is False

        # p2 cannot claim an already-claimed structure
        p2.x, p2.y = 13, 16
        r_claim2 = engine.submit_action(
            p2.id, ActionRequest(request_id="cl2", action="claim_structure", params={"target_id": sid})
        )
        assert r_claim2.status == "rejected"
        assert r_claim2.reason_code == "ALREADY_CLAIMED"
    finally:
        await engine.db.close()

