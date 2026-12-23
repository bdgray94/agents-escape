from __future__ import annotations

from pathlib import Path
from fastapi.testclient import TestClient

from app.api.game_ws import GameConnectionManager, create_game_app
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.persistence.db import WorldDatabase
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


async def test_game_ws_and_isolated_observer_api(tmp_path: Path) -> None:
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=tmp_path / "api_world.db")
    world_map = WorldMap.from_json_file(cfg.map_path)
    engine = WorldEngine(cfg, world_map, WorldDatabase(cfg.db_path))
    await engine.initialize()

    game_mgr = GameConnectionManager(engine)
    game_app = create_game_app(engine, game_mgr)
    observer_app = create_observer_app(engine, game_mgr)

    try:
        game_client = TestClient(game_app)
        observer_client = TestClient(observer_app)

        # Strict isolation: Game server must NOT expose observer routes (§11.2–11.3)
        assert game_client.get("/observer").status_code == 404
        assert game_client.get("/observer/api/state").status_code == 404
        assert game_client.get("/health").status_code == 200

        # Observer dashboard and admin endpoints work on Observer app
        assert observer_client.get("/observer").status_code == 200
        obs_state = observer_client.get("/observer/api/state").json()
        assert obs_state["region_id"] == "ashbrook_vale"
        assert obs_state["paused"] is False

        # Connect player via WebSocket on Game app
        with game_client.websocket_connect("/game/ws?entity_id=player_1&name=Lyra") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "world_init"
            assert init_msg["self_entity_id"] == "player_1"
            # Public entity view must never expose internal kind or mortality_mode
            assert "kind" not in init_msg["entities"][0]
            assert "mortality_mode" not in init_msg["entities"][0]

            # Submit move_to through Shared Action Interface
            ws.send_json({
                "type": "action_request",
                "request_id": "ws_move_1",
                "action": "move_to",
                "params": {"x": 15, "y": 14},
            })
            res_msg = ws.receive_json()
            assert res_msg["type"] == "action_result"
            assert res_msg["status"] == "accepted"

            # Observer sees full entity metadata (including kind & mortality_mode)
            obs_after = observer_client.get("/observer/api/state").json()
            assert obs_after["connected_clients"] == 1
            player_obs = next(e for e in obs_after["entities"] if e["id"] == "player_1")
            assert player_obs["kind"] == "player"
            assert player_obs["mortality_mode"] == "normal"

        # Observer admin pause/resume and time_scale controls
        assert observer_client.post("/observer/api/pause").json()["paused"] is True
        assert observer_client.post("/observer/api/resume").json()["paused"] is False
        assert (
            observer_client.post("/observer/api/time_scale", json={"time_scale": 60.0}).json()[
                "time_scale"
            ]
            == 60.0
        )
    finally:
        await engine.shutdown()
