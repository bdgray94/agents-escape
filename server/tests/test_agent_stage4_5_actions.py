from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest

from app.agents.context_builder import FORBIDDEN_META_TERMS
from app.agents.manager import AgentManager
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.llm.provider import HeuristicMockLLMProvider
from app.llm.schemas import DecisionAction
from app.persistence.db import WorldDatabase
from app.protocol import ActionName
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


def test_decision_action_covers_all_protocol_actions() -> None:
    protocol_actions = set(get_args(ActionName))
    agent_actions = set(get_args(DecisionAction))
    missing = protocol_actions - agent_actions
    assert not missing, f"DecisionAction is missing protocol actions: {sorted(missing)}"


@pytest.mark.asyncio
async def test_agent_cooks_raw_shrimp_and_buys_at_shop(tmp_path: Path) -> None:
    cfg = ServerConfig(
        db_path=tmp_path / "agent_stage45.db",
        snapshots_dir=tmp_path / "snapshots",
        map_path=DEFAULT_MAP_PATH,
        llm_provider="mock",
        initial_agent_count=1,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=42)
    await engine.initialize()
    mgr = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=42), rng_seed=42)
    await mgr.initialize(spawn_initial_if_empty=True)

    try:
        agent_id = next(iter(mgr.profiles.keys()))
        agent = engine.entities[agent_id]

        # 1. Place agent next to a campfire/furnace with raw_shrimp
        campfire = next(
            (o for o in engine.world_map.objects.values() if o.kind in ("campfire", "furnace")),
            None,
        )
        assert campfire is not None, "Expected a campfire or furnace on default map"
        agent.x = campfire.x
        agent.y = campfire.y + 1
        agent.inv.add_item(engine.items, "raw_shrimp", 2)

        ctx, sys_prompt, _ = await mgr.context_builder.build_decision_context(
            agent, mgr.profiles[agent_id], [], "test_cook"
        )
        # Verify no forbidden meta terms leaked into the expanded system prompt
        lower_sys = sys_prompt.lower()
        for term in FORBIDDEN_META_TERMS:
            assert term not in lower_sys, f"Forbidden meta term '{term}' leaked into system prompt"

        assert any(
            c["recipe"] == "cooked_shrimp" and c["action"] == "cook" and c["station_in_range"]
            for c in ctx["craftable_now"]
        )

        # Clear ground loot so cooking priority triggers cleanly
        engine.ground_loot.clear()
        res = await mgr.step_agent_decision(agent_id, reason="test_cook")
        assert res["decision"]["action"] == "cook"
        assert res["decision"]["action_params"]["recipe"] == "cooked_shrimp"
        assert any(r["status"] == "completed" for r in res["action_results"])
        assert agent.inv.count_item("cooked_shrimp") >= 1

        # 2. Place agent next to shop counter with coins and no food -> buys bread
        shop_counter = next(
            (o for o in engine.world_map.objects.values() if o.kind == "shop_counter"),
            None,
        )
        assert shop_counter is not None, "Expected shop_counter on default map"
        agent.x = shop_counter.x
        agent.y = shop_counter.y + 1
        for iid in ("bread", "cooked_shrimp", "raw_shrimp", "cooked_beef", "raw_beef"):
            cnt = agent.inv.count_item(iid)
            if cnt > 0:
                agent.inv.remove_item(iid, cnt)
        agent.inv.add_item(engine.items, "coins", 50)
        agent.sync_coins()

        ctx2, _, _ = await mgr.context_builder.build_decision_context(
            agent, mgr.profiles[agent_id], [], "test_shop"
        )
        assert len(ctx2["nearby_shops"]) >= 1
        shopkeeper_vis = next(
            (e for e in ctx2["visible_entities"] if e["visual_role"] == "shopkeeper"),
            None,
        )
        assert shopkeeper_vis is not None
        assert shopkeeper_vis["can_barter"] is False

        # trade_offer against a shopkeeper must be rejected with USE_SHOP_ACTIONS
        from app.protocol import ActionRequest
        bad_trade = engine.submit_action(
            agent_id,
            ActionRequest(
                request_id="bad_shop_trade",
                action="trade_offer",
                params={"target_id": shopkeeper_vis["id"], "offer_coins": 5, "request_item_id": "bread", "request_quantity": 1},
            ),
        )
        assert bad_trade.status == "rejected"
        assert bad_trade.reason_code == "USE_SHOP_ACTIONS"

        res2 = await mgr.step_agent_decision(agent_id, reason="test_shop")
        assert res2["decision"]["action"] == "buy"
        assert res2["decision"]["action_params"]["item_id"] == "bread"
        assert any(r["status"] == "completed" for r in res2["action_results"])
        assert agent.inv.count_item("bread") >= 1
    finally:
        await mgr.stop()
        await engine.shutdown()


@pytest.mark.asyncio
async def test_offline_player_hidden_and_removable(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from app.api.game_ws import GameConnectionManager, create_game_app
    from app.api.observer_api import create_observer_app

    cfg = ServerConfig(
        db_path=tmp_path / "visitor_cleanup.db",
        snapshots_dir=tmp_path / "snapshots",
        map_path=DEFAULT_MAP_PATH,
        llm_provider="mock",
        initial_agent_count=1,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=7)
    await engine.initialize()
    mgr = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=7), rng_seed=7)
    await mgr.initialize(spawn_initial_if_empty=True)

    try:
        agent_id = next(iter(mgr.profiles.keys()))
        agent = engine.entities[agent_id]

        # Create a player right next to the agent and connect them
        visitor = engine.ensure_entity("player_dupe1", "Visitor", kind="player", spawn_xy=(agent.x, agent.y))
        assert visitor.connected is False
        engine.set_entity_connected("player_dupe1", True)
        assert visitor.connected is True

        # Online player IS visible to the agent
        ctx_online, _, _ = await mgr.context_builder.build_decision_context(
            agent, mgr.profiles[agent_id], [], "check_online"
        )
        assert any(e["id"] == "player_dupe1" for e in ctx_online["visible_entities"])

        # Disconnecting immediately hides the player from AI agents & live world
        engine.set_entity_connected("player_dupe1", False)
        ctx_offline, _, _ = await mgr.context_builder.build_decision_context(
            agent, mgr.profiles[agent_id], [], "check_offline"
        )
        assert not any(e["id"] == "player_dupe1" for e in ctx_offline["visible_entities"])

        # Game API lists human players only; Observer API can permanently delete duplicates
        game_mgr = GameConnectionManager(engine)
        game_client = TestClient(create_game_app(engine, game_mgr))
        obs_client = TestClient(create_observer_app(engine, game_mgr, mgr))

        plist = game_client.get("/game/players").json()["players"]
        assert [p["id"] for p in plist] == ["player_dupe1"]
        assert plist[0]["connected"] is False

        del_res = obs_client.delete("/observer/api/players/player_dupe1")
        assert del_res.status_code == 200
        assert del_res.json()["ok"] is True
        assert "player_dupe1" not in engine.entities
        assert game_client.get("/game/players").json()["players"] == []

        # Verify liveliness context: known_landmarks, day_rhythm, voice style, and auto-walk fallback
        ctx_live, sys_p, user_p = await mgr.context_builder.build_decision_context(
            agent, mgr.profiles[agent_id], [], "check_liveliness"
        )
        assert len(ctx_live["known_landmarks"]) >= 1
        assert "known_landmarks" in user_p
        assert "day_rhythm" in user_p
        assert "Voice:" in sys_p
        for term in FORBIDDEN_META_TERMS:
            assert term not in (sys_p + "\n" + user_p).lower()

        # Move agent far from campfire and verify NOT_NEAR_STATION triggers auto-walk
        from app.protocol import ActionRequest
        agent.x, agent.y = 2, 2
        agent.inv.add_item(engine.items, "raw_shrimp", 1)
        rej = engine.submit_action(
            agent_id,
            ActionRequest(request_id="far_cook", action="cook", params={"recipe": "cooked_shrimp", "quantity": 1}),
        )
        assert rej.status == "rejected" and rej.reason_code == "NOT_NEAR_STATION"
        walk_res = mgr._try_auto_walk_for_rejection(agent, "cook", {"recipe": "cooked_shrimp"}, rej)
        assert walk_res is not None
        assert walk_res.status in ("accepted", "completed")
        assert mgr._last_action_feedback[agent_id]["status"] == "approaching"
    finally:
        await mgr.stop()
        await engine.shutdown()
