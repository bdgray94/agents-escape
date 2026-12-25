from __future__ import annotations

from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.agents.context_builder import FORBIDDEN_META_TERMS
from app.agents.manager import AgentManager
from app.agents.personality import TRAIT_KEYS, apply_trait_deltas
from app.api.game_ws import GameConnectionManager, create_game_app
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.llm.provider import HeuristicMockLLMProvider
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


@pytest.fixture
async def world_and_agents(tmp_path: Path) -> tuple[WorldEngine, AgentManager]:
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "stage3_world.db",
        snapshots_dir=tmp_path / "snapshots",
        llm_provider="mock",
        initial_agent_count=0,
        hp_regen_interval_ticks=2,
        agent_decision_cooldown_ticks=2,
        agent_reflection_interval_ticks=10,
        agent_speech_reply_delay_min_ticks=0,
        agent_speech_reply_delay_max_ticks=0,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=42)
    await engine.initialize()
    mgr = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=42), rng_seed=42)
    await mgr.initialize(spawn_initial_if_empty=False)
    yield engine, mgr
    await mgr.stop()
    await engine.shutdown()


async def test_stage3_social_actions_say_whisper_rest_and_give_item(
    world_and_agents: tuple[WorldEngine, AgentManager],
) -> None:
    engine, _ = world_and_agents
    alice = engine.ensure_entity("p_alice", "Alice", kind="player", spawn_xy=(15, 15))
    bob = engine.ensure_entity("a_bob", "Bob", kind="ai_inhabitant", spawn_xy=(15, 16))
    eve = engine.ensure_entity("a_eve", "Eve", kind="ai_inhabitant", spawn_xy=(16, 15))
    far = engine.ensure_entity("a_far", "Farley", kind="ai_inhabitant", spawn_xy=(2, 2))

    # 1. say is heard within 10 tiles, NOT 13+ tiles away
    res_say = engine.submit_action(
        alice.id, ActionRequest(request_id="s1", action="say", params={"message": "Good morning Ashbrook!"})
    )
    assert res_say.status == "completed"
    events_now = list(engine._tick_events)
    bob_delta = engine.build_tick_delta(bob.id, events_now)
    far_delta = engine.build_tick_delta(far.id, events_now)
    assert any(ev.event_type == "speech_said" for ev in bob_delta.events)
    assert not any(ev.event_type == "speech_said" for ev in far_delta.events)

    # 2. whisper is strictly private between speaker and target (bystander Eve must NOT receive it)
    engine._tick_events.clear()
    res_wh = engine.submit_action(
        alice.id,
        ActionRequest(
            request_id="w1",
            action="whisper",
            params={"target_id": bob.id, "message": "Meet me by the copper hills."},
        ),
    )
    assert res_wh.status == "completed"
    wh_events = list(engine._tick_events)
    assert any(ev.event_type == "speech_whispered" for ev in engine.build_tick_delta(bob.id, wh_events).events)
    assert any(ev.event_type == "speech_whispered" for ev in engine.build_tick_delta(alice.id, wh_events).events)
    assert not any(ev.event_type == "speech_whispered" for ev in engine.build_tick_delta(eve.id, wh_events).events)

    # 3. give_item enforces range and transfers items cleanly
    res_give_far = engine.submit_action(
        alice.id,
        ActionRequest(request_id="g1", action="give_item", params={"target_id": far.id, "item_id": "bread", "quantity": 1}),
    )
    assert res_give_far.status == "rejected"
    assert res_give_far.reason_code == "OUT_OF_RANGE"

    bob_bread_before = bob.inv.count_item("bread")
    res_give = engine.submit_action(
        alice.id,
        ActionRequest(request_id="g2", action="give_item", params={"target_id": bob.id, "item_id": "bread", "quantity": 1}),
    )
    assert res_give.status == "completed"
    assert bob.inv.count_item("bread") == bob_bread_before + 1

    # 4. rest accelerates passive HP regen (+2 per regen tick)
    alice.hp = 4
    res_rest = engine.submit_action(alice.id, ActionRequest(request_id="r1", action="rest", params={}))
    assert res_rest.status == "completed"
    assert alice.activity == "resting"
    await engine.step_tick()
    await engine.step_tick()
    assert alice.hp == 6


async def test_epistemic_isolation_no_creator_awareness_and_origin_groups(
    world_and_agents: tuple[WorldEngine, AgentManager],
) -> None:
    engine, mgr = world_and_agents
    # Spawn an arrival batch of 2 inhabitants sharing an arrival group
    batch = await mgr.spawn_arrival_batch(count=2, names=["Alden", "Maren"], spawn_xy=(15, 15))
    alden_id = batch["agents"][0]["id"]
    maren_id = batch["agents"][1]["id"]

    # §10 Origin Groups must NEVER inject artificial starting trust or relationships
    alden_rels = await engine.db.load_agent_relationships(alden_id)
    assert alden_rels == []
    assert mgr.profiles[alden_id]["arrival_history"]["arrival_group_id"] == batch["arrival_group_id"]
    for key in TRAIT_KEYS:
        assert -0.65 <= mgr.profiles[alden_id]["traits"][key] <= 0.65

    # Add a private memory to Alden and confirm strict DB isolation from Maren (§8)
    await mgr.memory.add_memory(alden_id, sim_tick=1, summary="Found a secret berry patch near the north ruins.", importance=0.9)
    maren_mems = await mgr.memory.retrieve_relevant_memories(maren_id, "secret berry patch", current_tick=2)
    assert all("berry patch" not in m["summary"] for m in maren_mems)

    # Spawn a distant entity (dist 14 > 12) and an admin QC-tagged ground item next to Alden
    far_player = engine.ensure_entity("p_far", "DistantVisitor", kind="player", spawn_xy=(29, 29))
    near_player = engine.ensure_entity("p_near", "NearVisitor", kind="player", spawn_xy=(15, 16))
    engine.set_entity_connected(far_player.id, True)
    engine.set_entity_connected(near_player.id, True)
    engine.admin_spawn_item("iron_axe", 1, 15, 14, qc_tag="secret_qc_tag_99", require_stealth=False)

    # Build epistemic context + prompts for Alden
    alden = engine.entities[alden_id]
    context, sys_prompt, user_prompt = await mgr.context_builder.build_decision_context(
        agent=alden,
        profile=mgr.profiles[alden_id],
        recent_heard_speech=[],
        wake_reason="test_audit",
    )

    # §11.3 No Creator Awareness: zero forbidden meta-terms in prompts
    combined_lower = (sys_prompt + "\n" + user_prompt).lower()
    for term in FORBIDDEN_META_TERMS:
        assert term not in combined_lower, f"Forbidden meta-term '{term}' leaked into agent prompt!"

    # Locality & zero leak: DistantVisitor not visible, NearVisitor has no 'kind', loot has no 'qc_tag'
    visible_ids = {e["id"] for e in context["visible_entities"]}
    assert near_player.id in visible_ids
    assert far_player.id not in visible_ids
    near_view = next(e for e in context["visible_entities"] if e["id"] == near_player.id)
    assert "kind" not in near_view
    assert "mortality_mode" not in near_view

    axe_view = next(l for l in context["visible_loot"] if l["item_id"] == "iron_axe")
    assert "qc_tag" not in axe_view
    assert "secret_qc_tag_99" not in combined_lower


async def test_memory_retrieval_failure_learning_speech_response_and_reflection(
    world_and_agents: tuple[WorldEngine, AgentManager],
) -> None:
    engine, mgr = world_and_agents
    batch = await mgr.spawn_arrival_batch(count=1, names=["Sera"], spawn_xy=(15, 15))
    sera_id = batch["agents"][0]["id"]
    visitor = engine.ensure_entity("p_vis", "Rowan", kind="player", spawn_xy=(15, 16))

    # 1. Learning mechanical knowledge from failure (§7.4): attempting Oak Tree at lvl 1
    fail_res = engine.submit_action(
        sera_id,
        ActionRequest(request_id="oak_fail", action="gather", params={"target_id": "obj_oak_01", "auto_approach": True}),
    )
    assert fail_res.status == "rejected"
    await mgr._on_action_result(fail_res)
    mech = await engine.db.load_agent_knowledge(sera_id, category="mechanical")
    assert any("woodcutting level 15" in k["statement"].lower() for k in mech)

    # 2. Player speaks to Sera -> Sera hears it on tick, updates relationship, and responds naturally!
    engine.submit_action(
        visitor.id,
        ActionRequest(request_id="greet_sera", action="say", params={"message": "Hello Sera, nice day in Ashbrook!"}),
    )
    await engine.step_tick()

    decision_res = await mgr.step_agent_decision(sera_id, reason="heard_speech:Rowan")
    assert decision_res["decision"]["speech"] is not None
    assert "Rowan" in decision_res["decision"]["speech"]
    rels = await engine.db.load_agent_relationships(sera_id)
    assert any(r["target_entity_id"] == visitor.id and r["interaction_count"] >= 2 for r in rels)

    # 3. Hybrid retrieval ranks semantically matching high-importance memories first
    await mgr.memory.add_memory(sera_id, sim_tick=1, summary="Watched clouds drift over the western pasture.", importance=0.2)
    await mgr.memory.add_memory(sera_id, sim_tick=1, summary="Fled from a fierce goblin near Coppervein Hills.", importance=0.9)
    top = await mgr.memory.retrieve_relevant_memories(sera_id, "goblin danger near coppervein hills", current_tick=5, top_k=2)
    assert "goblin" in top[0]["summary"].lower()

    # 4. Periodic reflection consolidates memory and applies bounded trait drift (±0.05 max)
    before_caution = mgr.profiles[sera_id]["traits"]["caution_boldness"]
    await mgr.memory.add_memory(sera_id, sim_tick=4, summary="Retreated from a goblin while injured.", importance=0.85, valence=-0.6)
    refl = await mgr.step_agent_reflection(sera_id)
    after_caution = refl["updated_traits"]["caution_boldness"]
    assert after_caution <= before_caution
    assert abs(after_caution - before_caution) <= 0.051
    # Verify trait delta clamping explicitly
    clamped = apply_trait_deltas({"caution_boldness": 0.0}, {"caution_boldness": 0.9})
    assert clamped["caution_boldness"] == 0.05


async def test_stealth_qc_item_discovery_observer_inspector_and_snapshot_rollback(tmp_path: Path) -> None:
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "stage3_api.db",
        snapshots_dir=tmp_path / "snapshots",
        llm_provider="mock",
        initial_agent_count=0,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    engine = WorldEngine(cfg, world_map, WorldDatabase(cfg.db_path), rng_seed=55)
    await engine.initialize()
    mgr = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=55), rng_seed=55)
    await mgr.initialize(spawn_initial_if_empty=False)

    game_mgr = GameConnectionManager(engine)
    game_app = create_game_app(engine, game_mgr)
    obs_app = create_observer_app(engine, game_mgr, agent_manager=mgr)

    try:
        game_client = TestClient(game_app)
        obs_client = TestClient(obs_app)

        # Strict isolation: agent inspector routes NEVER exposed on gameplay server (§11.2)
        assert game_client.get("/observer/api/agents").status_code == 404

        # Take baseline snapshot BEFORE spawning arrival batch
        snap = obs_client.post("/observer/api/admin/snapshots", json={"label": "before_stage3_batch"}).json()
        snap_file = snap["snapshot"]["filename"]

        # Trigger arrival batch via Observer Mode
        arr = obs_client.post("/observer/api/agents/arrive", json={"count": 2, "names": ["Cael", "Lyra"]})
        assert arr.status_code == 200
        cael_id = arr.json()["agents"][0]["id"]

        # Inspect Cael's mind through Observer API
        insp = obs_client.get(f"/observer/api/agents/{cael_id}")
        assert insp.status_code == 200
        insp_data = insp.json()
        assert insp_data["entity"]["name"] == "Cael"
        assert len(insp_data["knowledge"]["general"]) >= 5
        assert len(insp_data["goals"]) >= 1

        # Drop a hidden QC-tagged wooden shield next to Cael -> wake Cael -> Cael picks it up & equips it!
        cael = engine.entities[cael_id]
        obs_client.post(
            "/observer/api/admin/spawn_item",
            json={
                "item_id": "wooden_shield",
                "quantity": 1,
                "x": cael.x,
                "y": cael.y,
                "qc_tag": "qc_shield_test",
                "require_stealth": False,
            },
        )
        # First wake: Cael spots and picks up the shield
        w1 = obs_client.post(f"/observer/api/agents/{cael_id}/wake", json={"mode": "decide"})
        assert w1.status_code == 200
        assert cael.inv.count_item("wooden_shield") == 1

        # Second wake: Cael equips the shield -> Observer QC telemetry tracks it to 'equipped'
        w2 = obs_client.post(f"/observer/api/agents/{cael_id}/wake", json={"mode": "decide"})
        assert w2.status_code == 200
        assert cael.inv.equipment["shield"] == "wooden_shield"
        obs_state = obs_client.get("/observer/api/state").json()
        tracked = next(t for t in obs_state["qc_tracked_items"] if t["qc_tag"] == "qc_shield_test")
        assert tracked["status"] == "equipped"
        assert tracked["holder_name"] == "Cael"

        # Restore pre-experiment snapshot -> Cael & Lyra cleanly rolled back in BOTH WorldEngine and AgentManager
        rest = obs_client.post("/observer/api/admin/snapshots/restore", json={"filename": snap_file})
        assert rest.status_code == 200
        assert len(mgr.profiles) == 0
        assert cael_id not in engine.entities
    finally:
        await mgr.stop()
        await engine.shutdown()


async def test_speech_addressee_awareness_and_no_reply_loop(
    world_and_agents: tuple[WorldEngine, AgentManager],
) -> None:
    """
    Regression test:
    1. When Alden addresses Maren, bystander Rowan knows it was overheard (NOT addressed to Rowan)
       and is NOT woken to reply.
    2. When Maren replies to Alden, Maren also takes a real task action (not stuck idle),
       and Alden does NOT enter an infinite ping-pong reply loop.
    """
    engine, mgr = world_and_agents
    batch = await mgr.spawn_arrival_batch(count=3, names=["Alden", "Maren", "Rowan"], spawn_xy=(15, 15))
    alden_id = batch["agents"][0]["id"]
    maren_id = batch["agents"][1]["id"]
    rowan_id = batch["agents"][2]["id"]

    # Clear initial arrival wakes so we can assert exact speech-triggered wakes
    mgr._heap.clear()
    mgr._pending_priority.clear()

    # 1. Alden greets Maren by name (without explicit target_id -> engine infers addressee!)
    res = engine.submit_action(
        alden_id,
        ActionRequest(request_id="greet_maren", action="say", params={"message": "Hello Maren—having any luck out there?"}),
    )
    assert res.status == "completed"
    assert res.details["addressed_to_id"] == maren_id
    assert res.details["addressed_to_name"] == "Maren"

    await engine.step_tick()

    # Maren SHOULD be woken at P0; bystander Rowan must NOT be woken!
    assert maren_id in mgr._pending_priority
    assert rowan_id not in mgr._pending_priority

    # Rowan's passive buffer marks the speech as overheard and NOT addressed to Rowan
    rowan_heard = list(mgr._recent_speech_by_agent.get(rowan_id, ()))
    assert len(rowan_heard) == 1
    assert rowan_heard[0]["overheard"] is True
    assert rowan_heard[0]["addressed_to_you"] is False
    assert rowan_heard[0]["expects_reply"] is False

    # Even if Rowan decides on their own, Rowan does NOT reply to Alden's remark to Maren
    mgr.profiles[rowan_id]["traits"]["solitude_sociability"] = -0.3  # suppress unrelated spontaneous greet
    rowan_dec = await mgr.step_agent_decision(rowan_id, reason="idle_task_complete")
    assert rowan_dec["decision"]["speech"] is None
    assert rowan_dec["decision"]["action"] != "idle"

    # 2. Maren replies to Alden AND starts a real task (not stuck idle!)
    mgr._heap.clear()
    mgr._pending_priority.clear()
    maren_dec = await mgr.step_agent_decision(maren_id, reason="heard_speech:Alden")
    assert maren_dec["decision"]["speech"] is not None
    assert maren_dec["decision"]["speech_target_id"] == alden_id
    assert "Alden" in maren_dec["decision"]["speech"]
    assert maren_dec["decision"]["action"] != "idle"

    # Tick delivers Maren's closing reply to Alden -> Alden must NOT be P0-woken into a ping-pong loop!
    await engine.step_tick()
    assert mgr._pending_priority.get(alden_id) != 0
    assert rowan_id not in mgr._pending_priority
    alden_heard = list(mgr._recent_speech_by_agent.get(alden_id, ()))
    assert len(alden_heard) == 1
    assert alden_heard[0]["addressed_to_you"] is True
    assert alden_heard[0]["expects_reply"] is False

    # When Alden takes their normal task-boundary decision, Alden does NOT reply again and starts a real task
    mgr.profiles[alden_id]["traits"]["solitude_sociability"] = -0.3
    alden_dec = await mgr.step_agent_decision(alden_id, reason="idle_task_complete")
    assert alden_dec["decision"]["speech"] is None
    assert alden_dec["decision"]["action"] != "idle"


async def test_ollama_qwen35_discovery_think_disable_and_json_coercion() -> None:
    """Verify native Ollama auto-discovery, Qwen 3.5 tag resolution, think=False, and JSON coercion."""
    import httpx
    from app.llm.provider import OpenAICompatibleLLMProvider

    captured_requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "nomic-embed-text:latest"},
                        {"name": "qwen3.5:9b"},
                    ]
                },
            )
        if request.url.path == "/api/chat":
            import json as _json
            body = _json.loads(request.content.decode("utf-8"))
            captured_requests.append((str(request.url), body))
            # Simulate a model emitting a <think> block + minor alias/null quirks
            content = (
                "<think>considering heading to the woods</think>"
                '{"thought": "Time to chop logs.", "speech": "", "action": "walk", '
                '"action_params": {"x": "7", "y": "8"}, "social_impression": {"target_id": ""}}'
            )
            return httpx.Response(200, json={"message": {"role": "assistant", "content": content}})
        return httpx.Response(404)

    # 1. Auto-selects qwen3.5:9b over embedding model and detects native Ollama even when /v1 URL is passed
    provider = OpenAICompatibleLLMProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="auto",
        disable_thinking=True,
    )
    await provider._client.aclose()
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        assert await provider.probe() is True
        assert provider.provider_name == "ollama:qwen3.5:9b"

        decision = await provider.decide({}, "sys", "usr")
        assert decision.action == "move_to"
        assert decision.action_params == {"x": 7, "y": 8}
        assert decision.speech is None
        assert decision.social_impression is None
        assert len(captured_requests) == 1
        assert captured_requests[0][0].endswith("/api/chat")
        assert captured_requests[0][1]["think"] is False
        assert captured_requests[0][1]["model"] == "qwen3.5:9b"
    finally:
        await provider.close()

    # 2. Short prefix "qwen3.5" automatically resolves to "qwen3.5:9b"
    assert OpenAICompatibleLLMProvider._select_model("qwen3.5", ["llama3:8b", "qwen3.5:9b"]) == "qwen3.5:9b"


async def test_speech_pacing_agent_remove_reset_world_assets_and_item_forge(tmp_path: Path) -> None:
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "stage3_admin_tools.db",
        snapshots_dir=tmp_path / "snapshots",
        llm_provider="mock",
        initial_agent_count=0,
        agent_speech_reply_delay_min_ticks=4,
        agent_speech_reply_delay_max_ticks=4,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    engine = WorldEngine(cfg, world_map, WorldDatabase(cfg.db_path), rng_seed=77)
    await engine.initialize()
    mgr = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=77), rng_seed=77)
    await mgr.initialize(spawn_initial_if_empty=False)

    game_mgr = GameConnectionManager(engine)
    obs_app = create_observer_app(engine, game_mgr, agent_manager=mgr)

    try:
        obs_client = TestClient(obs_app)

        # 1. Natural speech reply delay: listener is NOT woken immediately on the very next tick!
        batch = await mgr.spawn_arrival_batch(count=2, names=["Alden", "Maren"], spawn_xy=(15, 15))
        alden_id = batch["agents"][0]["id"]
        maren_id = batch["agents"][1]["id"]
        mgr._heap.clear()
        mgr._pending_priority.clear()

        engine.submit_action(
            alden_id,
            ActionRequest(request_id="pace1", action="say", params={"message": "Hey Maren!"}),
        )
        await engine.step_tick()  # Tick 1: speech heard -> delayed by 4 ticks (ready at tick 5)
        assert maren_id not in mgr._pending_priority
        assert any(w[2] == maren_id for w in mgr._delayed_wakes)

        for _ in range(4):
            await engine.step_tick()  # Advance to tick 5 -> delayed wake promotes!
        assert mgr._pending_priority.get(maren_id) == 0

        # 2. Observer Inspector returns full self_state (skills, equipment, inventory, bank, bonuses)
        insp = obs_client.get(f"/observer/api/agents/{alden_id}").json()
        assert "skills" in insp["self_state"]
        assert "inventory" in insp["self_state"]
        assert "bank" in insp["self_state"]
        assert insp["self_state"]["attack_bonus"] == 8  # Bronze Sword starter weapon

        # 3. Item Forge: create a custom Steel Sword with Atk +16, Str +15 -> spawn -> equip -> stats update!
        forge_res = obs_client.post(
            "/observer/api/admin/items",
            json={
                "item_id": "steel_sword",
                "name": "Steel Sword",
                "category": "weapon",
                "equip_slot": "weapon",
                "attack_bonus": 16,
                "strength_bonus": 15,
                "speed_ticks": 4,
                "description": "Tempered steel blade forged in Observer Mode.",
            },
        )
        assert forge_res.status_code == 200
        assert engine.items.get("steel_sword") is not None

        alden = engine.entities[alden_id]
        alden.inv.add_item(engine.items, "steel_sword", 1)
        eq_res = engine.submit_action(
            alden_id, ActionRequest(request_id="eq_steel", action="equip", params={"item_id": "steel_sword"})
        )
        assert eq_res.status == "completed"
        insp_after = obs_client.get(f"/observer/api/agents/{alden_id}").json()
        assert insp_after["self_state"]["attack_bonus"] == 16
        assert insp_after["self_state"]["strength_bonus"] == 15

        # 4. World Assets Placer: add a new Copper Vein on an empty tile and then remove it cleanly
        add_obj = obs_client.post(
            "/observer/api/admin/objects",
            json={"kind": "copper_rock", "x": 17, "y": 15, "name": "Rich Copper Vein"},
        )
        assert add_obj.status_code == 200
        new_obj_id = add_obj.json()["object"]["id"]
        assert engine.world_map.get_object(new_obj_id) is not None
        assert new_obj_id in engine.resource_states

        del_obj = obs_client.delete(f"/observer/api/admin/objects/{new_obj_id}")
        assert del_obj.status_code == 200
        assert engine.world_map.get_object(new_obj_id) is None

        # 5. Remove single agent & reset all agents with fresh respawn
        rm_res = obs_client.delete(f"/observer/api/agents/{alden_id}")
        assert rm_res.status_code == 200
        assert alden_id not in mgr.profiles
        assert alden_id not in engine.entities

        rst_res = obs_client.post("/observer/api/agents/reset", json={"respawn_count": 2})
        assert rst_res.status_code == 200
        assert rst_res.json()["removed_count"] == 1
        assert len(mgr.profiles) == 2

        # 6. Delete custom item from catalog
        del_item = obs_client.delete("/observer/api/admin/items/steel_sword")
        assert del_item.status_code == 200
        assert engine.items.get("steel_sword") is None
    finally:
        await mgr.stop()
        await engine.shutdown()


@pytest.mark.asyncio
async def test_two_way_trade_barter_coins_ai_evaluation_and_observer_visibility(
    world_and_agents: tuple[WorldEngine, AgentManager],
) -> None:
    """Verify two-way Player <-> AI trading: starter coins, range check, Observer visibility,
    fair AI acceptance + atomic swap + trust boost, unfair/unaffordable AI decline, and expiry.
    """
    from app.sim.engine import STARTER_COINS, TRADE_EXPIRY_TICKS

    engine, mgr = world_and_agents
    player = engine.ensure_entity(
        entity_id="ent_player_trader",
        name="Bryn",
        kind="player",
        spawn_xy=(15, 15),
    )
    batch = await mgr.spawn_arrival_batch(count=1, names=["Alden"], spawn_xy=(22, 15))
    alden_id = batch["agents"][0]["id"]
    alden = engine.entities[alden_id]

    # 1. Both human players and AI inhabitants start with starter coins identically (§11.3)
    assert player.coins == STARTER_COINS
    assert player.inv.count_item("coins") == STARTER_COINS
    assert alden.coins == STARTER_COINS
    assert alden.inv.count_item("coins") == STARTER_COINS

    # 2. Out-of-range trade (> 3 tiles) is rejected
    far_res = engine.submit_action(
        player.id,
        ActionRequest(
            request_id="trd_far",
            action="trade_offer",
            params={
                "target_id": alden_id,
                "offer_coins": 12,
                "request_item_id": "bread",
                "request_quantity": 1,
            },
        ),
    )
    assert far_res.status == "rejected"
    assert far_res.reason_code == "OUT_OF_RANGE"

    # 3. Move adjacent and propose a fair coin-for-bread trade (12 coins for 1 bread worth 8)
    alden.x, alden.y = 16, 15
    player_bread_before = player.inv.count_item("bread")
    alden_bread_before = alden.inv.count_item("bread")
    assert alden_bread_before >= 1

    fair_res = engine.submit_action(
        player.id,
        ActionRequest(
            request_id="trd_fair",
            action="trade_offer",
            params={
                "target_id": alden_id,
                "offer_coins": 12,
                "request_item_id": "bread",
                "request_quantity": 1,
            },
        ),
    )
    assert fair_res.status == "completed"
    trade_id = fair_res.details["trade_id"]

    # Visible in Observer snapshot and recipient's pending trades
    snap = engine.build_observer_snapshot(connected_clients=0)
    assert any(t.trade_id == trade_id for t in snap.active_trades)
    assert len(engine.pending_trades_for(alden_id)) == 1

    # Tick processes trade_offered event -> wakes Alden (immediate or delayed)
    await engine.step_tick()
    assert alden_id in mgr._pending_priority or any(w[2] == alden_id for w in mgr._delayed_wakes)

    # AI evaluates fair incoming offer and accepts atomically
    decision = await mgr.step_agent_decision(alden_id, reason="trade_offer:Bryn")
    assert decision["decision"]["action"] == "trade_accept"
    assert any(r["status"] == "completed" for r in decision["action_results"])

    # Atomic inventory & coin verification
    assert player.coins == STARTER_COINS - 12
    assert alden.coins == STARTER_COINS + 12
    assert player.inv.count_item("bread") == player_bread_before + 1
    assert alden.inv.count_item("bread") == alden_bread_before - 1
    assert trade_id not in engine.pending_trades
    assert engine.inhabitant_stats.get(player.id, {}).get("trades_completed") == 1
    assert engine.inhabitant_stats.get(alden_id, {}).get("trades_completed") == 1

    # Tick delivers trade_completed event -> relationship trust & affinity improve
    await engine.step_tick()
    rels = await engine.db.load_agent_relationships(alden_id)
    player_rel = next((r for r in rels if r["target_entity_id"] == player.id), None)
    assert player_rel is not None
    assert player_rel["trust"] > 0.0
    assert player_rel["affinity"] > 0.0

    # 4. Unfair/lopsided offer (1 coin for 1 bread) -> AI politely declines, no balances change
    alden.inv.add_item(engine.items, "bread", 1)
    coins_p_before, coins_a_before = player.coins, alden.coins
    unfair_res = engine.submit_action(
        player.id,
        ActionRequest(
            request_id="trd_unfair",
            action="trade_offer",
            params={
                "target_id": alden_id,
                "offer_coins": 1,
                "request_item_id": "bread",
                "request_quantity": 1,
            },
        ),
    )
    assert unfair_res.status == "completed"
    unfair_tid = unfair_res.details["trade_id"]

    unfair_decision = await mgr.step_agent_decision(alden_id, reason="trade_offer:Bryn")
    assert unfair_decision["decision"]["action"] == "trade_decline"
    assert unfair_tid not in engine.pending_trades
    assert player.coins == coins_p_before
    assert alden.coins == coins_a_before

    # 5. Unaffordable request (asking AI for copper_ore they don't own) -> AI declines cleanly
    missing_res = engine.submit_action(
        player.id,
        ActionRequest(
            request_id="trd_missing",
            action="trade_offer",
            params={
                "target_id": alden_id,
                "offer_coins": 5,
                "request_item_id": "copper_ore",
                "request_quantity": 1,
            },
        ),
    )
    assert missing_res.status == "completed"
    missing_tid = missing_res.details["trade_id"]
    missing_decision = await mgr.step_agent_decision(alden_id, reason="trade_offer:Bryn")
    assert missing_decision["decision"]["action"] == "trade_decline"
    assert missing_tid not in engine.pending_trades

    # 6. Unanswered trade offer automatically expires after TRADE_EXPIRY_TICKS ticks
    exp_res = engine.submit_action(
        player.id,
        ActionRequest(
            request_id="trd_expire",
            action="trade_offer",
            params={
                "target_id": alden_id,
                "offer_coins": 5,
                "request_item_id": "bread",
                "request_quantity": 1,
            },
        ),
    )
    assert exp_res.status == "completed"
    exp_tid = exp_res.details["trade_id"]
    assert exp_tid in engine.pending_trades
    for _ in range(TRADE_EXPIRY_TICKS):
        await engine.step_tick()
    assert exp_tid not in engine.pending_trades




