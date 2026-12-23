from __future__ import annotations

from pathlib import Path
import pytest

from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import SHRINE_RESPAWN_TILE, WorldEngine
from app.sim.skills import level_for_xp, xp_for_level
from app.sim.world_map import WorldMap


@pytest.fixture
async def engine(tmp_path: Path) -> WorldEngine:
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "stage2_world.db",
        tick_duration_ms=600,
        time_scale=24.0,
        loot_private_ticks=10,
        loot_despawn_ticks=30,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    eng = WorldEngine(cfg, world_map, db, rng_seed=42)
    await eng.initialize()
    yield eng
    await eng.shutdown()


def test_osrs_xp_curve_milestones() -> None:
    assert xp_for_level(1) == 0
    assert xp_for_level(10) == 1154
    assert xp_for_level(40) == 37224
    assert level_for_xp(0) == 1
    assert level_for_xp(1154) == 10
    assert level_for_xp(37224) == 40
    assert level_for_xp(xp_for_level(99)) == 99


async def test_gathering_validation_harvest_depletion_and_respawn(engine: WorldEngine) -> None:
    # Spawn right next to Copper Vein at (25, 7) -> stand at (24, 7)
    miner = engine.ensure_entity("miner_1", "Cael", kind="player", spawn_xy=(24, 7))

    # Oak tree requires Woodcutting level 15 -> rejected for lvl 1
    res_oak = engine.submit_action(
        miner.id,
        ActionRequest(request_id="g_oak", action="gather", params={"target_id": "obj_oak_01", "auto_approach": True}),
    )
    assert res_oak.status == "rejected"
    assert res_oak.reason_code == "INSUFFICIENT_SKILL_LEVEL"

    # Drop pickaxe -> mining must be rejected with MISSING_REQUIRED_TOOL
    engine.submit_action(
        miner.id, ActionRequest(request_id="d_pick", action="drop", params={"item_id": "bronze_pickaxe", "quantity": 1})
    )
    res_notool = engine.submit_action(
        miner.id, ActionRequest(request_id="g_notool", action="gather", params={"target_id": "obj_copper_01"})
    )
    assert res_notool.status == "rejected"
    assert res_notool.reason_code == "MISSING_REQUIRED_TOOL"

    # Pick pickaxe back up and mine copper until harvested & depleted (copper has 100% deplete on harvest)
    pick_loot_id = next(iter(engine.ground_loot.keys()))
    engine.submit_action(
        miner.id, ActionRequest(request_id="p_pick", action="pickup", params={"loot_id": pick_loot_id})
    )
    res_start = engine.submit_action(
        miner.id, ActionRequest(request_id="g_cu", action="gather", params={"target_id": "obj_copper_01"})
    )
    assert res_start.status == "accepted"

    for _ in range(30):
        await engine.step_tick()
        if miner.inv.count_item("copper_ore") >= 1:
            break

    assert miner.inv.count_item("copper_ore") >= 1
    assert miner.skills.xp("mining") >= 18
    assert engine.resource_states["obj_copper_01"].depleted is True

    # Attempting to gather a depleted node is authoritatively rejected
    res_dep = engine.submit_action(
        miner.id, ActionRequest(request_id="g_dep", action="gather", params={"target_id": "obj_copper_01"})
    )
    assert res_dep.status == "rejected"
    assert res_dep.reason_code == "RESOURCE_DEPLETED"

    # Advance past respawn_ticks (20) -> node replenishes automatically
    for _ in range(25):
        await engine.step_tick()
    assert engine.resource_states["obj_copper_01"].depleted is False


async def test_bank_range_enforcement_and_eat_equip(engine: WorldEngine) -> None:
    actor = engine.ensure_entity("banker_1", "Sera", kind="player", spawn_xy=(15, 15))
    # Too far from Bank Chest at (11, 12)
    far_dep = engine.submit_action(
        actor.id, ActionRequest(request_id="b1", action="bank_deposit", params={"item_id": "bread", "quantity": 1})
    )
    assert far_dep.status == "rejected"
    assert far_dep.reason_code == "NOT_NEAR_BANK"

    # Move adjacent to Bank Chest (11, 13)
    actor.x, actor.y = 11, 13
    dep = engine.submit_action(
        actor.id, ActionRequest(request_id="b2", action="bank_deposit", params={"item_id": "bread", "quantity": 2})
    )
    assert dep.status == "completed"
    assert actor.inv.bank["bread"] == 2
    assert actor.inv.count_item("bread") == 1

    # Eat remaining bread when injured
    actor.hp = 4
    eat_res = engine.submit_action(
        actor.id, ActionRequest(request_id="eat1", action="eat", params={"item_id": "bread"})
    )
    assert eat_res.status == "completed"
    assert actor.hp == 9

    # Withdraw bread back from bank
    wd = engine.submit_action(
        actor.id, ActionRequest(request_id="b3", action="bank_withdraw", params={"item_id": "bread", "quantity": 1})
    )
    assert wd.status == "completed"
    assert actor.inv.bank["bread"] == 1
    assert actor.inv.count_item("bread") == 1


async def test_traditional_npcs_and_non_combat_shopkeeper(engine: WorldEngine) -> None:
    assert "npc_cow_01" in engine.entities
    assert "npc_goblin_01" in engine.entities
    assert "npc_guard_01" in engine.entities
    assert "npc_shopkeeper_01" in engine.entities

    actor = engine.ensure_entity("p1", "Kael", kind="player", spawn_xy=(11, 18))
    res = engine.submit_action(
        actor.id, ActionRequest(request_id="atk_barnaby", action="attack", params={"target_id": "npc_shopkeeper_01"})
    )
    assert res.status == "rejected"
    assert res.reason_code == "TARGET_NON_COMBAT"


async def test_pve_death_drops_inventory_keeps_gear_and_bank_with_owner_timer(engine: WorldEngine) -> None:
    victim = engine.ensure_entity("pve_victim", "Toren", kind="player", spawn_xy=(22, 6))
    bystander = engine.ensure_entity("bystander", "Nyx", kind="ai_inhabitant", spawn_xy=(22, 6))
    goblin = engine.entities["npc_goblin_01"]

    # Store bread safely in personal bank before death
    victim.inv.bank["bread"] = 5
    assert victim.inv.equipment["weapon"] == "bronze_sword"
    initial_inv_count = len(victim.inv.inventory)
    assert initial_inv_count > 0

    # Trigger PvE death directly via authoritative death handler
    engine._handle_entity_death(victim=victim, killer=goblin)

    # Respawned at Shrine with full HP; equipped sword kept; bank untouched; inventory dropped
    assert (victim.x, victim.y) == SHRINE_RESPAWN_TILE
    assert victim.hp == victim.max_hp
    assert victim.inv.equipment["weapon"] == "bronze_sword"
    assert victim.inv.bank["bread"] == 5
    assert len(victim.inv.inventory) == 0
    assert len(engine.ground_loot) == initial_inv_count

    sample_loot_id = next(iter(engine.ground_loot.keys()))
    # Bystander is blocked during owner-only retrieval window
    steal_early = engine.submit_action(
        bystander.id, ActionRequest(request_id="steal1", action="pickup", params={"loot_id": sample_loot_id})
    )
    assert steal_early.status == "rejected"
    assert steal_early.reason_code == "LOOT_PROTECTED"

    # After loot_private_ticks (10), loot becomes public and bystander can take it
    for _ in range(10):
        await engine.step_tick()
    steal_late = engine.submit_action(
        bystander.id, ActionRequest(request_id="steal2", action="pickup", params={"loot_id": sample_loot_id})
    )
    assert steal_late.status == "completed"


async def test_ava_death_drops_inventory_and_gear_for_victor_while_bank_stays_safe(engine: WorldEngine) -> None:
    victim = engine.ensure_entity("ava_victim", "Orin", kind="ai_inhabitant", spawn_xy=(15, 16))
    victor = engine.ensure_entity("ava_victor", "Vex", kind="ai_inhabitant", spawn_xy=(15, 16))
    bystander = engine.ensure_entity("ava_bystander", "Mira", kind="player", spawn_xy=(15, 16))

    victim.inv.bank["copper_ore"] = 12
    assert victim.inv.equipment["weapon"] == "bronze_sword"

    # Trigger AvA defeat
    engine._handle_entity_death(victim=victim, killer=victor)

    # Both inventory AND equipped weapon dropped; bank untouched
    assert victim.inv.equipment["weapon"] is None
    assert len(victim.inv.inventory) == 0
    assert victim.inv.bank["copper_ore"] == 12
    dropped_item_ids = {l.item_id for l in engine.ground_loot.values()}
    assert "bronze_sword" in dropped_item_ids

    sword_loot_id = next(lid for lid, l in engine.ground_loot.items() if l.item_id == "bronze_sword")

    # Bystander cannot steal during victor window
    bystander_early = engine.submit_action(
        bystander.id, ActionRequest(request_id="b_early", action="pickup", params={"loot_id": sword_loot_id})
    )
    assert bystander_early.status == "rejected"
    assert bystander_early.reason_code == "LOOT_PROTECTED"

    # Victor CAN immediately loot the dropped bronze_sword
    victor_loot = engine.submit_action(
        victor.id, ActionRequest(request_id="v_loot", action="pickup", params={"loot_id": sword_loot_id})
    )
    assert victor_loot.status == "completed"
    assert victor.inv.count_item("bronze_sword") >= 1


async def test_stage2_state_persists_across_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "stage2_persist.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    world_map = WorldMap.from_json_file(cfg.map_path)

    eng1 = WorldEngine(cfg, world_map, WorldDatabase(db_path), rng_seed=7)
    await eng1.initialize()
    ent = eng1.ensure_entity("hero_1", "Elin", kind="player", spawn_xy=(11, 13))
    ent.skills.add_xp("woodcutting", 200)
    eng1.submit_action(ent.id, ActionRequest(request_id="bk1", action="bank_deposit", params={"item_id": "bread", "quantity": 2}))
    eng1.resource_states["obj_tree_01"].depleted = True
    eng1.resource_states["obj_tree_01"].respawn_at_tick = 50
    eng1.submit_action(ent.id, ActionRequest(request_id="dr1", action="drop", params={"item_id": "fishing_net", "quantity": 1}))
    await eng1.shutdown()

    eng2 = WorldEngine(cfg, world_map, WorldDatabase(db_path), rng_seed=7)
    await eng2.initialize()
    try:
        recovered = eng2.entities["hero_1"]
        assert recovered.skills.xp("woodcutting") == 200
        assert recovered.skills.level("woodcutting") == level_for_xp(200)
        assert recovered.inv.bank["bread"] == 2
        assert eng2.resource_states["obj_tree_01"].depleted is True
        assert eng2.resource_states["obj_tree_01"].respawn_at_tick == 50
        assert any(l.item_id == "fishing_net" for l in eng2.ground_loot.values())
    finally:
        await eng2.shutdown()
