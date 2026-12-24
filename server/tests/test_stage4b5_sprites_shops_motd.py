from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.api.game_ws import GameConnectionManager, create_game_app
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import WorldEngine
from app.sim.pixel_art import generate_pixel_sprite_data_url
from app.sim.world_map import WorldMap


async def test_sprite_assignment_multi_skin_pool_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "sprites.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    engine = WorldEngine(cfg, WorldMap.load(cfg.map_path), WorldDatabase(db_path))
    await engine.initialize()

    game_mgr = GameConnectionManager(engine)
    game_app = create_game_app(engine, game_mgr)
    obs_app = create_observer_app(engine, game_mgr)
    obs_client = TestClient(obs_app)
    game_client = TestClient(game_app)

    try:
        gob_spr = generate_pixel_sprite_data_url("npc", "goblin", "#65a30d", "#92400e", scale=2)
        tree_spr = generate_pixel_sprite_data_url("asset", "tree", "#1e5428", "#78350f", scale=2)
        skin1 = generate_pixel_sprite_data_url("npc", "humanoid", "#3b82f6", "#92400e", seed="s1", scale=2)
        skin2 = generate_pixel_sprite_data_url("npc", "humanoid", "#10b981", "#78350f", seed="s2", scale=2)

        assert obs_client.post(
            "/observer/api/admin/sprites/assign",
            json={"target_kind": "npc", "target_id": "goblin", "data_url": gob_spr["data_url"], "archetype": "goblin"},
        ).status_code == 200
        assert obs_client.post(
            "/observer/api/admin/sprites/assign",
            json={"target_kind": "asset", "target_id": "tree", "data_url": tree_spr["data_url"], "archetype": "tree"},
        ).status_code == 200
        assert obs_client.post(
            "/observer/api/admin/sprites/assign",
            json={"target_kind": "agent_skin", "target_id": "villager_1", "data_url": skin1["data_url"], "archetype": "humanoid"},
        ).status_code == 200
        assert obs_client.post(
            "/observer/api/admin/sprites/assign",
            json={"target_kind": "agent_skin", "target_id": "villager_2", "data_url": skin2["data_url"], "archetype": "humanoid"},
        ).status_code == 200

        # Gameplay client receives sprite_catalog in world_init
        with game_client.websocket_connect("/game/ws?entity_id=p_vis&name=Lyra") as ws:
            init_msg = ws.receive_json()
            sc = init_msg["sprite_catalog"]
            assert "goblin" in sc["npcs"]
            assert "tree" in sc["assets"]
            assert len(sc["agent_skins"]) == 2
    finally:
        await engine.shutdown()

    # Reload from SQLite and verify persistence + deletion
    engine2 = WorldEngine(cfg, WorldMap.load(cfg.map_path), WorldDatabase(db_path))
    await engine2.initialize()
    try:
        assert "goblin" in engine2.sprite_catalog["npcs"]
        assert "tree" in engine2.sprite_catalog["assets"]
        assert len(engine2.sprite_catalog["agent_skins"]) == 2
        await engine2.admin_delete_sprite("agent_skin", "villager_1")
        assert len(engine2.sprite_catalog["agent_skins"]) == 1
    finally:
        await engine2.shutdown()


async def test_shopkeeper_stock_editor_and_buy_sell_actions(tmp_path: Path) -> None:
    db_path = tmp_path / "shops.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    engine = WorldEngine(cfg, WorldMap.load(cfg.map_path), WorldDatabase(db_path))
    await engine.initialize()

    game_mgr = GameConnectionManager(engine)
    obs_app = create_observer_app(engine, game_mgr)
    obs_client = TestClient(obs_app)

    try:
        # Stock oak_seed in Barnaby's General Store via Admin QC API
        res_up = obs_client.post(
            "/observer/api/admin/shops/stock",
            json={
                "shop_id": "barnaby_general",
                "shop_name": "Barnaby's General Store",
                "item_id": "oak_seed",
                "buy_price": 40,
                "sell_price": 15,
                "quantity": 3,
                "max_quantity": 5,
            },
        )
        assert res_up.status_code == 200

        # Far from shop -> NOT_NEAR_SHOP
        buyer = engine.ensure_entity("buyer_1", "Rowan", kind="player", spawn_xy=(2, 2))
        buyer.inv.add_item(engine.items, "coins", 200)
        buyer.sync_coins()
        r_far = engine.submit_action(
            buyer.id, ActionRequest(request_id="b_far", action="buy", params={"item_id": "oak_seed", "quantity": 1})
        )
        assert r_far.status == "rejected"
        assert r_far.reason_code == "NOT_NEAR_SHOP"

        # Move next to shop_counter (11, 18) -> buy 2 oak_seeds
        buyer.x, buyer.y = 12, 18
        r_buy = engine.submit_action(
            buyer.id, ActionRequest(request_id="b_ok", action="buy", params={"item_id": "oak_seed", "quantity": 2})
        )
        assert r_buy.status == "completed"
        assert buyer.inv.count_item("oak_seed") == 2
        assert engine.shops["barnaby_general"]["stock"]["oak_seed"]["quantity"] == 1

        # Sell 1 oak_seed back -> receives 15 coins and stock increments to 2
        coins_before = buyer.inv.count_item("coins")
        r_sell = engine.submit_action(
            buyer.id, ActionRequest(request_id="s_ok", action="sell", params={"item_id": "oak_seed", "quantity": 1})
        )
        assert r_sell.status == "completed"
        assert buyer.inv.count_item("coins") == coins_before + 15
        assert engine.shops["barnaby_general"]["stock"]["oak_seed"]["quantity"] == 2
    finally:
        await engine.shutdown()


async def test_notice_board_motd_diegetic_bulletin_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "motd.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    engine = WorldEngine(cfg, WorldMap.load(cfg.map_path), WorldDatabase(db_path))
    await engine.initialize()

    game_mgr = GameConnectionManager(engine)
    obs_app = create_observer_app(engine, game_mgr)
    obs_client = TestClient(obs_app)

    try:
        res_post = obs_client.post(
            "/observer/api/admin/notice_board",
            json={"author": "Barnaby", "message": "Rich tin veins sighted past the Eastern Tributary!"},
        )
        assert res_post.status_code == 200

        # Reader walks up to obj_notice_board at (18, 18) and interacts -> sees the bulletin
        reader = engine.ensure_entity("reader_1", "Maren", kind="player", spawn_xy=(17, 18))
        r_read = engine.submit_action(
            reader.id, ActionRequest(request_id="read_1", action="interact", params={"target_id": "obj_notice_board"})
        )
        assert r_read.status == "completed"
        assert "Barnaby" in r_read.message
        assert "Eastern Tributary" in r_read.message
        assert r_read.details["notice_motd"]["message"] == "Rich tin veins sighted past the Eastern Tributary!"
    finally:
        await engine.shutdown()

    # Verify MOTD survives restart
    engine2 = WorldEngine(cfg, WorldMap.load(cfg.map_path), WorldDatabase(db_path))
    await engine2.initialize()
    try:
        assert engine2.notice_motd["author"] == "Barnaby"
        assert "Eastern Tributary" in engine2.notice_motd["message"]
    finally:
        await engine2.shutdown()
