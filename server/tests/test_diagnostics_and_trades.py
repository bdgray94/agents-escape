from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.agents.context_builder import FORBIDDEN_META_TERMS
from app.agents.manager import AgentManager
from app.api.game_ws import GameConnectionManager
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.llm.provider import BaseLLMProvider, _coerce_decision_dict
from app.llm.schemas import AgentDecisionOutput, ReflectionOutput
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


class _ScriptedLLMProvider(BaseLLMProvider):
    provider_name = "scripted-test"

    def __init__(self, decisions: list[AgentDecisionOutput]) -> None:
        self._decisions = list(decisions)

    async def probe(self) -> bool:
        return True

    async def decide(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> AgentDecisionOutput:
        if self._decisions:
            return self._decisions.pop(0)
        return AgentDecisionOutput(thought="Waiting", action="idle")

    async def reflect(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> ReflectionOutput:
        return ReflectionOutput(consolidated_summary="Reflected.")


def _make_config(tmp_path: Path) -> ServerConfig:
    return ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "diag_test.db",
        llm_provider="mock",
        initial_agent_count=0,
    )


def test_coerce_decision_dict_parses_blocked_reason_and_trade_id_aliases() -> None:
    coerced = _coerce_decision_dict(
        {
            "thought": "Accepting trade",
            "action": "trade_accept",
            "action_params": {"offer_id": "tr_123"},
            "blocked_reason": "Was unsure how to reply earlier",
        }
    )
    assert coerced["action"] == "trade_accept"
    assert coerced["action_params"]["trade_id"] == "tr_123"
    assert coerced["blocked_reason"] == "Was unsure how to reply earlier"


@pytest.mark.asyncio
async def test_diagnostics_records_rejections_ignored_trades_blocked_and_autowalk(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=42)
    await engine.initialize()

    try:
        # Spawn a human player and an AI inhabitant next to each other
        spawn_x, spawn_y = engine.world_map.spawn_tile
        player = engine.ensure_entity(
            entity_id="ent_tester",
            name="Tester",
            kind="player",
            spawn_xy=(spawn_x, spawn_y),
        )
        player.connected = True
        player.inv.add_item(engine.items, "coins", 50)

        decisions = [
            # 1. Agent ignores incoming trade and idles -> flagged as trade_ignored
            AgentDecisionOutput(thought="Just admiring the trees", action="idle"),
            # 2. Agent tries to accept trade while out of range -> auto_walk toward player
            AgentDecisionOutput(
                thought="Let me accept that trade",
                action="trade_accept",
                action_params={},
            ),
            # 3. Agent attempts impossible action (drop item they don't have) -> rejected
            AgentDecisionOutput(
                thought="Dropping phantom gold",
                action="drop",
                action_params={"item_id": "nonexistent_gem", "quantity": 1},
            ),
            # 4. Agent reports blocked_reason -> flagged as blocked
            AgentDecisionOutput(
                thought="Need an iron pickaxe",
                action="idle",
                blocked_reason="No iron pickaxe in my pack",
            ),
        ]
        llm = _ScriptedLLMProvider(decisions)
        manager = AgentManager(engine, llm_provider=llm, rng_seed=42)
        await manager.initialize(spawn_initial_if_empty=False)
        await manager.spawn_arrival_batch(count=1, names=["Alden"], spawn_xy=(spawn_x, spawn_y))
        aid = next(iter(manager.profiles.keys()))
        agent = engine.entities[aid]

        # Verify prompt still respects FORBIDDEN_META_TERMS
        _, sys_prompt, user_prompt = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="test",
        )
        combined_lower = (sys_prompt + "\n" + user_prompt).lower()
        for term in FORBIDDEN_META_TERMS:
            assert term not in combined_lower, f"Forbidden meta-term leaked: {term}"

        # Offer trade from player -> Alden
        offer_res = engine.submit_action(
            player.id,
            ActionRequest(
                request_id="req_offer_1",
                action="trade_offer",
                params={
                    "target_id": aid,
                    "offer_coins": 5,
                    "request_item_id": "bread",
                    "request_quantity": 1,
                },
            ),
        )
        assert offer_res.status == "completed"

        # Step 1: Agent ignores incoming trade
        res1 = await manager.step_agent_decision(aid, reason="trade_offer:Tester")
        assert res1["diagnostic"]["outcome"] == "trade_ignored"
        assert res1["diagnostic"]["reason_code"] == "INCOMING_TRADE_IGNORED"

        # Move agent 6 tiles away so trade_accept is OUT_OF_RANGE, then step 2 -> auto_walk
        far_tiles = [
            pt
            for pt in engine.world_map.walkable_tiles_in_range(spawn_x, spawn_y, 8)
            if engine.world_map.chebyshev_distance(spawn_x, spawn_y, pt[0], pt[1]) >= 5
        ]
        assert far_tiles
        agent.x, agent.y = far_tiles[0]
        res2 = await manager.step_agent_decision(aid, reason="trade_retry")
        assert res2["diagnostic"]["outcome"] == "auto_walk"
        assert res2["diagnostic"]["auto_walked"] is True

        # Cancel trade so steps 3 & 4 aren't classified as trade_ignored
        engine.pending_trades.clear()

        # Step 3: Rejected action
        res3 = await manager.step_agent_decision(aid, reason="test_reject")
        assert res3["diagnostic"]["outcome"] == "rejected"

        # Step 4: Agent-reported blocked_reason
        res4 = await manager.step_agent_decision(aid, reason="test_blocked")
        assert res4["diagnostic"]["outcome"] == "blocked"
        assert res4["diagnostic"]["blocked_reason"] == "No iron pickaxe in my pack"

        # Verify Observer API endpoints
        gm = GameConnectionManager(engine)
        app = create_observer_app(engine, gm, agent_manager=manager)
        client = TestClient(app)

        r_all = client.get("/observer/api/diagnostics?only_issues=true")
        assert r_all.status_code == 200
        payload = r_all.json()
        assert payload["total_matching"] == 3
        assert payload["total_buffered"] == 4
        assert payload["counts"]["trade_ignored"] == 1
        assert payload["counts"]["auto_walk"] == 1
        assert payload["counts"]["rejected"] == 1
        assert payload["counts"]["blocked"] == 1

        r_clear = client.delete("/observer/api/diagnostics")
        assert r_clear.status_code == 200
        assert r_clear.json()["cleared"] == 4

        r_after = client.get("/observer/api/diagnostics")
        assert r_after.json()["total_buffered"] == 0
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_move_to_blocked_bank_chest_auto_walks_adjacent_and_landmarks_are_walkable(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=42)
    await engine.initialize()
    try:
        bank_objs = [o for o in world_map.objects.values() if o.kind == "bank_chest"]
        assert bank_objs, "Default map must contain a bank_chest"
        bank = bank_objs[0]

        llm = _ScriptedLLMProvider(
            [
                AgentDecisionOutput(
                    thought="Heading to the bank chest to deposit logs",
                    action="move_to",
                    action_params={"x": bank.x, "y": bank.y},
                )
            ]
        )
        manager = AgentManager(engine, llm_provider=llm, rng_seed=42)
        await manager.initialize(spawn_initial_if_empty=False)
        await manager.spawn_arrival_batch(count=1, names=["Elin"])
        aid = next(iter(manager.profiles.keys()))
        agent = engine.entities[aid]

        # 1. All known_landmarks coordinates must be walkable stand tiles
        ctx, _, _ = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="test_landmarks",
        )
        for lm in ctx["known_landmarks"]:
            assert world_map.is_walkable(lm["x"], lm["y"], entity_id=aid), f"Landmark {lm} not walkable"

        # 2. Moving directly onto the blocked bank_chest tile auto-walks to an adjacent walkable tile
        res = await manager.step_agent_decision(aid, reason="deposit_logs")
        assert res["diagnostic"]["outcome"] == "auto_walk"
        assert res["diagnostic"]["auto_walked"] is True
        assert agent.activity == "moving" or world_map.chebyshev_distance(agent.x, agent.y, bank.x, bank.y) <= 1

        # 3. Calling store/retrieve targeting obj_bank_chest routes cleanly to bank_deposit/bank_withdraw
        adj_tiles = world_map.walkable_tiles_in_range(bank.x, bank.y, 1)
        assert adj_tiles
        agent.x, agent.y = adj_tiles[0]
        agent.inv.add_item(engine.items, "logs", 5)
        st_res = engine.submit_action(
            aid,
            ActionRequest(
                request_id="req_store_bank",
                action="store",
                params={"target_id": bank.id, "item_id": "logs", "quantity": 3},
            ),
        )
        assert st_res.status == "completed"
        assert agent.inv.bank.get("logs") == 3

        ret_res = engine.submit_action(
            aid,
            ActionRequest(
                request_id="req_retrieve_bank",
                action="retrieve",
                params={"target_id": bank.id, "item_id": "logs", "quantity": 2},
            ),
        )
        assert ret_res.status == "completed"
        assert agent.inv.bank.get("logs") == 1

        # 4. Shop stock is visible at sight range (4-12 tiles away) with in_range=False and sell_price
        shop_objs = [o for o in world_map.objects.values() if o.kind == "shop_counter"]
        if shop_objs:
            shop_obj = shop_objs[0]
            mid_tiles = [
                pt
                for pt in world_map.walkable_tiles_in_range(shop_obj.x, shop_obj.y, 8)
                if 4 <= world_map.chebyshev_distance(shop_obj.x, shop_obj.y, pt[0], pt[1]) <= 8
            ]
            if mid_tiles:
                agent.x, agent.y = mid_tiles[0]
                ctx_shop, _, _ = await manager.context_builder.build_decision_context(
                    agent=agent,
                    profile=manager.profiles[aid],
                    recent_heard_speech=[],
                    wake_reason="test_shop_sight",
                )
                assert ctx_shop["nearby_shops"], "Shop stock should be visible within sight range"
                assert ctx_shop["nearby_shops"][0]["in_range"] is False
                assert ctx_shop["nearby_shops"][0]["buys_any_surplus_item"] is True
                if ctx_shop["nearby_shops"][0]["stock"]:
                    assert "sell_price" in ctx_shop["nearby_shops"][0]["stock"][0]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_clamped_sell_and_crafting_and_banked_item_auto_walk(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=42)
    await engine.initialize()
    try:
        shop_objs = [o for o in world_map.objects.values() if o.kind == "shop_counter"]
        assert shop_objs
        shop_adj = world_map.walkable_tiles_in_range(shop_objs[0].x, shop_objs[0].y, 1)
        assert shop_adj

        # 1. Requesting sell quantity 10 when holding 5 sells all 5 instead of rejecting
        llm = _ScriptedLLMProvider(
            [
                # Agent has 0 logs in pack, 12 logs in bank, tries to sell logs at shop -> ITEM_IN_BANK -> auto-walk to bank
                AgentDecisionOutput(
                    thought="Selling my logs",
                    action="sell",
                    action_params={"shop_id": "barnaby_general", "item_id": "logs", "quantity": 10},
                )
            ]
        )
        manager = AgentManager(engine, llm_provider=llm, rng_seed=42)
        await manager.initialize(spawn_initial_if_empty=False)
        await manager.spawn_arrival_batch(count=1, names=["Faye"], spawn_xy=shop_adj[0])
        aid = next(iter(manager.profiles.keys()))
        agent = engine.entities[aid]
        agent.x, agent.y = shop_adj[0]

        agent.inv.add_item(engine.items, "logs", 5)
        sell_res = engine.submit_action(
            aid,
            ActionRequest(
                request_id="req_sell_clamp",
                action="sell",
                params={"shop_id": "barnaby_general", "item_id": "logs", "quantity": 10},
            ),
        )
        assert sell_res.status == "completed"
        assert sell_res.details["quantity"] == 5
        assert agent.inv.count_item("logs") == 0

        # 2. Requesting cook quantity 10 when holding 3 raw_shrimp cooks 3 instead of rejecting
        campfires = [o for o in world_map.objects.values() if o.kind == "campfire"]
        if campfires:
            cf_adj = world_map.walkable_tiles_in_range(campfires[0].x, campfires[0].y, 1)
            if cf_adj:
                agent.x, agent.y = cf_adj[0]
                agent.inv.add_item(engine.items, "raw_shrimp", 3)
                cook_res = engine.submit_action(
                    aid,
                    ActionRequest(
                        request_id="req_cook_clamp",
                        action="cook",
                        params={"recipe": "cooked_shrimp", "quantity": 10},
                    ),
                )
                assert cook_res.status == "completed"
                assert cook_res.details["quantity"] == 3
                assert agent.inv.count_item("raw_shrimp") == 0

        # 3. Trying to sell logs that are only in the bank triggers ITEM_IN_BANK + auto-walk to bank chest
        agent.x, agent.y = shop_adj[0]
        agent.inv.bank["logs"] = 12
        dec = await manager.step_agent_decision(aid, reason="sell_banked_logs")
        assert dec["diagnostic"]["reason_code"] == "ITEM_IN_BANK"
        if not engine._is_near_bank(agent):
            assert dec["diagnostic"]["outcome"] == "auto_walk"
            assert dec["diagnostic"]["auto_walked"] is True
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_gather_smart_target_resolution_and_full_bag_nudge(tmp_path: Path) -> None:
    from app.llm.provider import HeuristicMockLLMProvider

    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "gather_smart.db",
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
        await manager.spawn_arrival_batch(count=1, names=["Faye"])
        aid = next(iter(manager.profiles.keys()))
        agent = engine.entities[aid]

        # Ensure Faye has a bronze_pickaxe and stand next to a copper_rock
        if not agent.inv.has_tool_tag(engine.items, "pickaxe"):
            agent.inv.add_item(engine.items, "bronze_pickaxe", 1)
        copper_obj = next(o for o in engine.world_map.objects.values() if o.kind == "copper_rock")
        adj = engine.world_map.walkable_tiles_in_range(copper_obj.x, copper_obj.y, 1)
        assert adj
        agent.x, agent.y = adj[0]

        # 1. Passing item_id="copper_rocks" (no target_id) smart-resolves to the visible copper_rock
        res1 = engine.submit_action(
            aid,
            ActionRequest(
                request_id="g_item_id",
                action="gather",
                params={"item_id": "copper_rocks", "quantity": 1, "auto_approach": True},
            ),
        )
        assert res1.status in ("accepted", "completed")

        # 2. Passing generic target_id="rock" smart-resolves to a visible mineable rock
        engine._clear_active_tasks(agent)
        res2 = engine.submit_action(
            aid,
            ActionRequest(
                request_id="g_generic_rock",
                action="gather",
                params={"target_id": "rock", "auto_approach": True},
            ),
        )
        assert res2.status in ("accepted", "completed")

        # 3. When inventory is completely full (28/28), progression_horizon nudges to bank/sell/craft
        while agent.inv.free_slots() > 0:
            agent.inv.add_item(engine.items, "logs", 1)
        ctx, _, _ = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="test_full_bag",
        )
        nudge = ctx["progression_horizon"]["suggested_next_step"].lower()
        assert "full" in nudge and ("bank" in nudge or "sell" in nudge)
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_tool_less_agent_recovery_nudges(tmp_path: Path) -> None:
    from app.agents.context_builder import FORBIDDEN_META_TERMS
    from app.llm.provider import HeuristicMockLLMProvider

    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "tool_recovery.db",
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
        await manager.spawn_arrival_batch(count=1, names=["Bram"])
        aid = next(iter(manager.profiles.keys()))
        agent = engine.entities[aid]

        # Strip all starter items & coins to simulate the dropped-everything agent
        agent.inv.inventory.clear()
        agent.inv.bank.clear()
        agent.sync_coins()

        # 1. Broke + tool-less -> progression nudge tells them to stop gathering and fight/trade/earn coins
        ctx1, sys_p, usr_p = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="test_tool_less_broke",
        )
        nudge1 = ctx1["progression_horizon"]["suggested_next_step"].lower()
        assert "no gathering tools" in nudge1
        assert "stop trying to gather" in nudge1
        assert "never use 'drop' on your tools" in sys_p.lower()
        combined = (sys_p + "\n" + usr_p).lower()
        for term in FORBIDDEN_META_TERMS:
            assert term not in combined, f"Leaked forbidden term: {term}"

        # 2. Tool-less with an axe in the bank -> tells them to bank_withdraw it
        agent.inv.bank["bronze_axe"] = 1
        ctx2, _, _ = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="test_tool_in_bank",
        )
        nudge2 = ctx2["progression_horizon"]["suggested_next_step"].lower()
        assert "bank_withdraw" in nudge2 and "bronze_axe" in nudge2

        # 3. Attempting gather without an axe produces concrete MISSING_REQUIRED_TOOL recovery feedback
        agent.inv.bank.clear()
        tree_obj = next(o for o in engine.world_map.objects.values() if o.kind == "tree")
        adj = engine.world_map.walkable_tiles_in_range(tree_obj.x, tree_obj.y, 1)
        agent.x, agent.y = adj[0]
        res = engine.submit_action(
            aid, ActionRequest(request_id="g_no_axe", action="gather", params={"target_id": tree_obj.id})
        )
        assert res.reason_code == "MISSING_REQUIRED_TOOL"
        manager._try_auto_walk_for_rejection(agent, "gather", {"target_id": tree_obj.id}, res)
        fb = manager._last_action_feedback.get(aid) or {}
        assert fb.get("reason_code") == "MISSING_REQUIRED_TOOL"
        assert "stop trying to gather" in str(fb.get("message", "")).lower()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_agent_equip_upgrades_in_pack_and_fallback_params(tmp_path: Path) -> None:
    from app.agents.context_builder import FORBIDDEN_META_TERMS
    from app.llm.provider import HeuristicMockLLMProvider

    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "equip_upgrades.db",
        llm_provider="mock",
        initial_agent_count=0,
    )
    engine = WorldEngine(cfg, WorldMap.from_json_file(cfg.map_path), WorldDatabase(cfg.db_path), rng_seed=42)
    await engine.initialize()
    try:
        manager = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=42), rng_seed=42)
        await manager.initialize(spawn_initial_if_empty=False)
        await manager.spawn_arrival_batch(count=1, names=["Kael"])
        aid = next(iter(manager.profiles.keys()))
        agent = engine.entities[aid]

        # Give Kael leather_armor in pack while body slot is empty
        agent.inv.add_item(engine.items, "leather_armor", 1)

        ctx, sys_p, usr_p = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="test_pack_upgrade",
        )
        # 1. Inventory entry includes equip_slot and defense_bonus
        armor_view = next(i for i in ctx["self"]["inventory"] if i["item_id"] == "leather_armor")
        assert armor_view["equip_slot"] == "body"
        assert armor_view["defense_bonus"] > 0

        # 2. progression_horizon surfaces equippable_upgrades_in_pack and nudges equip
        upgrades = ctx["progression_horizon"]["equippable_upgrades_in_pack"]
        assert any(u["item_id"] == "leather_armor" and u["slot"] == "body" for u in upgrades)
        assert "equip" in ctx["progression_horizon"]["suggested_next_step"].lower()
        assert "use equip (item_id)" in sys_p.lower()

        # Zero forbidden meta-terms
        combined = (sys_p + "\n" + usr_p).lower()
        for term in FORBIDDEN_META_TERMS:
            assert term not in combined, f"Leaked forbidden term: {term}"

        # 3. Fallback param keys work for both equip ({item: ...}) and unequip ({equip_slot: ...})
        res_eq = engine.submit_action(
            aid, ActionRequest(request_id="eq_fb", action="equip", params={"item": "leather_armor"})
        )
        assert res_eq.status == "completed"
        assert agent.inv.equipment["body"] == "leather_armor"

        res_un = engine.submit_action(
            aid, ActionRequest(request_id="un_fb", action="unequip", params={"equip_slot": "body"})
        )
        assert res_un.status == "completed"
        assert agent.inv.equipment["body"] is None
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_skill_diversity_by_traits_and_surplus_selling_nudge(tmp_path: Path) -> None:
    from app.agents.context_builder import FORBIDDEN_META_TERMS
    from app.llm.provider import HeuristicMockLLMProvider

    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "skill_diversity.db",
        llm_provider="mock",
        initial_agent_count=0,
    )
    engine = WorldEngine(cfg, WorldMap.from_json_file(cfg.map_path), WorldDatabase(cfg.db_path), rng_seed=99)
    await engine.initialize()
    try:
        manager = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=99), rng_seed=99)
        await manager.initialize(spawn_initial_if_empty=False)
        await manager.spawn_arrival_batch(count=4, names=["Miner", "Fisher", "Woodsman", "Warrior"])
        agents_by_name = {engine.entities[aid].name: aid for aid in manager.profiles}

        # Assign distinct personality profiles
        manager.profiles[agents_by_name["Miner"]]["traits"] = {
            "caution_boldness": 0.0,
            "solitude_sociability": -0.5,
            "routine_curiosity": -0.3,
            "contentment_ambition": 0.9,
            "thrift_generosity": -0.2,
            "impulsivity_patience": 0.9,
        }
        manager.profiles[agents_by_name["Fisher"]]["traits"] = {
            "caution_boldness": -0.7,
            "solitude_sociability": 0.9,
            "routine_curiosity": -0.2,
            "contentment_ambition": -0.3,
            "thrift_generosity": 0.8,
            "impulsivity_patience": 0.8,
        }
        manager.profiles[agents_by_name["Woodsman"]]["traits"] = {
            "caution_boldness": -0.1,
            "solitude_sociability": -0.7,
            "routine_curiosity": 0.95,
            "contentment_ambition": -0.7,
            "thrift_generosity": -0.3,
            "impulsivity_patience": -0.4,
        }
        manager.profiles[agents_by_name["Warrior"]]["traits"] = {
            "caution_boldness": 0.9,
            "solitude_sociability": 0.0,
            "routine_curiosity": 0.1,
            "contentment_ambition": 0.4,
            "thrift_generosity": 0.0,
            "impulsivity_patience": -0.2,
        }

        preferred_skills: dict[str, str] = {}
        suggestions: dict[str, str] = {}
        for name, aid in agents_by_name.items():
            ctx, sys_p, usr_p = await manager.context_builder.build_decision_context(
                agent=engine.entities[aid],
                profile=manager.profiles[aid],
                recent_heard_speech=[],
                wake_reason="test_diversity",
            )
            preferred_skills[name] = ctx["progression_horizon"]["preferred_gather_skill"]
            suggestions[name] = ctx["progression_horizon"]["suggested_next_step"]
            combined = (sys_p + "\n" + usr_p).lower()
            for term in FORBIDDEN_META_TERMS:
                assert term not in combined, f"Leaked forbidden term: {term}"

        assert preferred_skills["Miner"] == "mining"
        assert "train mining" in suggestions["Miner"].lower()
        assert preferred_skills["Fisher"] == "fishing"
        assert "train fishing" in suggestions["Fisher"].lower()
        assert preferred_skills["Woodsman"] == "woodcutting"
        assert "train woodcutting" in suggestions["Woodsman"].lower()
        assert "train combat" in suggestions["Warrior"].lower()

        # Surplus-selling nudge: 20 banked logs -> bank_withdraw & sell nudge
        miner_id = agents_by_name["Miner"]
        miner = engine.entities[miner_id]
        miner.inv.bank["logs"] = 20
        ctx_bank, _, _ = await manager.context_builder.build_decision_context(
            agent=miner,
            profile=manager.profiles[miner_id],
            recent_heard_speech=[],
            wake_reason="test_surplus_bank",
        )
        assert ctx_bank["progression_horizon"]["surplus_sellable_resources"]
        assert "bank_withdraw" in ctx_bank["progression_horizon"]["suggested_next_step"].lower()
        assert "sell" in ctx_bank["progression_horizon"]["suggested_next_step"].lower()

        # Surplus-selling nudge: 15 logs directly in pack -> direct sell nudge
        miner.inv.bank.clear()
        miner.inv.add_item(engine.items, "logs", 15)
        ctx_pack, _, _ = await manager.context_builder.build_decision_context(
            agent=miner,
            profile=manager.profiles[miner_id],
            recent_heard_speech=[],
            wake_reason="test_surplus_pack",
        )
        step_pack = ctx_pack["progression_horizon"]["suggested_next_step"].lower()
        assert "sell" in step_pack
        assert "logs" in step_pack
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_equip_swap_never_drops_previous_item_and_starter_sword_persists(tmp_path: Path) -> None:
    from app.llm.provider import HeuristicMockLLMProvider

    db_path = tmp_path / "equip_persist.db"
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=db_path,
        llm_provider="mock",
        initial_agent_count=0,
    )
    wm = WorldMap.from_json_file(cfg.map_path)
    engine = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=7)
    await engine.initialize()
    try:
        manager = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=7), rng_seed=7)
        await manager.initialize(spawn_initial_if_empty=False)
        await manager.spawn_arrival_batch(count=1, names=["Aric"])
        aid = next(iter(manager.profiles.keys()))
        agent = engine.entities[aid]

        # Starter equipment includes bronze_sword in weapon slot
        assert agent.inv.equipment["weapon"] == "bronze_sword"

        # Register two stackable ammo items and test full-bag swap safety
        await engine.admin_upsert_item(
            "bronze_arrow",
            {"name": "Bronze Arrow", "category": "ammo", "stackable": True, "equip_slot": "ammo", "value": 2},
        )
        await engine.admin_upsert_item(
            "iron_arrow",
            {"name": "Iron Arrow", "category": "ammo", "stackable": True, "equip_slot": "ammo", "value": 5},
        )
        agent.inv.equipment["ammo"] = "bronze_arrow"
        agent.inv.add_item(engine.items, "iron_arrow", 10)
        # Fill remaining bag slots completely
        while agent.inv.free_slots() > 0:
            agent.inv.add_item(engine.items, "logs", 1)
        assert agent.inv.free_slots() == 0

        res_full = engine.submit_action(
            aid, ActionRequest(request_id="eq_full", action="equip", params={"item_id": "iron_arrow"})
        )
        assert res_full.status == "rejected"
        assert res_full.reason_code == "INVENTORY_FULL"
        # Neither item was lost
        assert agent.inv.equipment["ammo"] == "bronze_arrow"
        assert agent.inv.count_item("iron_arrow") == 10

        await engine.save_checkpoint()
    finally:
        await engine.shutdown()

    # Reload from SQLite and verify equipped bronze_sword persisted
    engine2 = WorldEngine(cfg, wm, WorldDatabase(db_path), rng_seed=7)
    await engine2.initialize()
    try:
        reloaded = engine2.entities[aid]
        assert reloaded.inv.equipment["weapon"] == "bronze_sword"
        assert reloaded.inv.equipment["ammo"] == "bronze_arrow"
    finally:
        await engine2.shutdown()





