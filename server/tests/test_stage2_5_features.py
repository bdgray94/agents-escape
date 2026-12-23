from __future__ import annotations

from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.api.game_ws import GameConnectionManager, create_game_app
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


@pytest.fixture
async def engine(tmp_path: Path) -> WorldEngine:
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "stage2_5_world.db",
        tick_duration_ms=600,
        time_scale=24.0,
        loot_private_ticks=10,
        loot_despawn_ticks=30,
        bank_combat_cooldown_ticks=5,
        outlaw_duration_ticks=20,
        guard_alert_radius=12,
        borderlands_witness_radius=5,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    eng = WorldEngine(cfg, world_map, db, rng_seed=123)
    await eng.initialize()
    yield eng
    await eng.shutdown()


async def test_village_notice_board_goofy_chronicle_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "chronicle.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path)
    world_map = WorldMap.from_json_file(cfg.map_path)

    eng1 = WorldEngine(cfg, world_map, WorldDatabase(db_path), rng_seed=9)
    await eng1.initialize()

    # Stand right next to Village Notice Board at (18, 18) -> (17, 18)
    hero = eng1.ensure_entity("p_hero", "Pip", kind="player", spawn_xy=(17, 18))
    clumsy = eng1.ensure_entity("a_clumsy", "Barnaby Jr", kind="ai_inhabitant", spawn_xy=(17, 18))

    # Fresh board has no entries yet
    res_blank = eng1.submit_action(
        hero.id, ActionRequest(request_id="nb0", action="interact", params={"target_id": "obj_notice_board"})
    )
    assert res_blank.status == "completed"
    assert res_blank.details["chronicle"] == []
    assert "freshly wiped" in res_blank.message

    # Generate goofy deeds: eating, dropping, dying to a cow, and leveling up
    hero.hp = 4
    eng1.submit_action(hero.id, ActionRequest(request_id="eat1", action="eat", params={"item_id": "bread"}))
    eng1.submit_action(
        clumsy.id, ActionRequest(request_id="dr1", action="drop", params={"item_id": "bread", "quantity": 2})
    )
    cow = eng1.entities["npc_cow_01"]
    eng1._handle_entity_death(victim=clumsy, killer=cow)
    eng1._handle_entity_death(victim=cow, killer=hero)
    hero.skills.add_xp("woodcutting", 400)

    # Also simulate an AvA death — must NOT appear as a murder-hobo kill trophy on the Notice Board
    eng1._handle_entity_death(victim=clumsy, killer=hero)

    res_full = eng1.submit_action(
        hero.id, ActionRequest(request_id="nb1", action="interact", params={"target_id": "obj_notice_board"})
    )
    assert res_full.status == "completed"
    categories = {c["category"]: c for c in res_full.details["chronicle"]}
    assert categories["shrine_regular"]["holder_name"] == "Barnaby Jr"
    assert categories["shrine_regular"]["value"] == 2
    assert categories["heartiest_appetite"]["holder_name"] == "Pip"
    assert categories["butterfingers"]["holder_name"] == "Barnaby Jr"
    assert categories["cow_scourge"]["holder_name"] == "Pip"
    assert categories["village_polymath"]["holder_name"] == "Pip"
    assert "ava_victories" not in categories
    await eng1.shutdown()

    # Verify stats persist cleanly across restart
    eng2 = WorldEngine(cfg, world_map, WorldDatabase(db_path), rng_seed=9)
    await eng2.initialize()
    try:
        chronicle_after = {c.category: c for c in eng2.build_chronicle()}
        assert chronicle_after["shrine_regular"].value == 2
        assert chronicle_after["cow_scourge"].holder_name == "Pip"
    finally:
        await eng2.shutdown()


async def test_bank_sanctuary_and_combat_tag_cooldown(engine: WorldEngine) -> None:
    # Verify map zone classification
    assert engine.world_map.security_level_at(11, 13) == "bank_safe"
    assert engine.world_map.security_level_at(15, 15) == "guarded"
    assert engine.world_map.security_level_at(6, 15) == "borderlands"
    assert engine.world_map.security_level_at(2, 2) == "lawless"

    # Inside bank sanctuary: cannot initiate attack or be attacked while sheltered
    sheltered = engine.ensure_entity("p_safe", "Sera", kind="player", spawn_xy=(11, 13))
    outsider = engine.ensure_entity("a_out", "Vex", kind="ai_inhabitant", spawn_xy=(11, 14))

    r_from_bank = engine.submit_action(
        sheltered.id, ActionRequest(request_id="atk_from_bank", action="attack", params={"target_id": outsider.id})
    )
    assert r_from_bank.status == "rejected"
    assert r_from_bank.reason_code == "BANK_SANCTUARY_NO_COMBAT"

    r_into_bank = engine.submit_action(
        outsider.id, ActionRequest(request_id="atk_into_bank", action="attack", params={"target_id": sheltered.id})
    )
    assert r_into_bank.status == "rejected"
    assert r_into_bank.reason_code == "TARGET_IN_BANK_SANCTUARY"

    # Engage in AvA combat outside the bank -> combat-tag cooldown activates
    sheltered.x, sheltered.y = 12, 14
    r_ava = engine.submit_action(
        sheltered.id, ActionRequest(request_id="ava_start", action="attack", params={"target_id": outsider.id})
    )
    assert r_ava.status == "accepted"

    # Ducking back into bank immediately while combat-tagged blocks banking during cooldown
    sheltered.x, sheltered.y = 11, 13
    r_bank_cd = engine.submit_action(
        sheltered.id,
        ActionRequest(request_id="bank_cd", action="bank_deposit", params={"item_id": "bread", "quantity": 1}),
    )
    assert r_bank_cd.status == "rejected"
    assert r_bank_cd.reason_code == "BANK_COMBAT_COOLDOWN"

    # And outsider can still attack sheltered while sheltered's combat-tag cooldown is active
    r_chase = engine.submit_action(
        outsider.id, ActionRequest(request_id="chase_cd", action="attack", params={"target_id": sheltered.id})
    )
    assert r_chase.status == "accepted"

    # Wait out both combat cooldown (5t) and outlaw timer (20t), clear combat, then sanctuary & banking work again
    outsider.combat_target_id = None
    sheltered.combat_target_id = None
    for _ in range(21):
        await engine.step_tick()

    r_safe_again = engine.submit_action(
        outsider.id, ActionRequest(request_id="safe_again", action="attack", params={"target_id": sheltered.id})
    )
    assert r_safe_again.status == "rejected"
    assert r_safe_again.reason_code == "TARGET_IN_BANK_SANCTUARY"

    r_bank_ok = engine.submit_action(
        sheltered.id,
        ActionRequest(request_id="bank_ok", action="bank_deposit", params={"item_id": "bread", "quantity": 1}),
    )
    assert r_bank_ok.status == "completed"


async def test_guard_enforced_security_gradient_loosens_with_distance(engine: WorldEngine) -> None:
    guard = engine.entities["npc_guard_01"]
    guard.x, guard.y = 14, 14

    # 1. Lawless Wilds (2, 2): zero outlaw flag, zero guard intervention
    wild_a = engine.ensure_entity("wild_a", "Kael", kind="ai_inhabitant", spawn_xy=(2, 2))
    wild_b = engine.ensure_entity("wild_b", "Orin", kind="ai_inhabitant", spawn_xy=(2, 3))
    res_wild = engine.submit_action(
        wild_a.id, ActionRequest(request_id="w_atk", action="attack", params={"target_id": wild_b.id})
    )
    assert res_wild.status == "accepted"
    assert wild_a.is_outlaw_at(engine.current_tick) is False
    assert guard.combat_target_id is None

    # 2. Borderlands out of guard witness range (6, 15 -> distance 8 > witness_radius 5): no outlaw flag
    bord_a = engine.ensure_entity("bord_a", "Nyx", kind="ai_inhabitant", spawn_xy=(6, 15))
    bord_b = engine.ensure_entity("bord_b", "Toren", kind="ai_inhabitant", spawn_xy=(6, 16))
    engine.submit_action(
        bord_a.id, ActionRequest(request_id="b_atk", action="attack", params={"target_id": bord_b.id})
    )
    assert bord_a.is_outlaw_at(engine.current_tick) is False
    assert guard.combat_target_id is None

    # 3. Guarded Ashbrook Plaza (15, 15): aggressor is flagged Outlaw and guard immediately pursues!
    town_a = engine.ensure_entity("town_a", "Maren", kind="ai_inhabitant", spawn_xy=(15, 15))
    town_b = engine.ensure_entity("town_b", "Elin", kind="player", spawn_xy=(15, 16))
    engine.submit_action(
        town_a.id, ActionRequest(request_id="t_atk", action="attack", params={"target_id": town_b.id})
    )
    assert town_a.is_outlaw_at(engine.current_tick) is True
    assert guard.combat_target_id == town_a.id

    # Defender fighting back against an Outlaw does NOT become an Outlaw
    engine.submit_action(
        town_b.id, ActionRequest(request_id="t_defend", action="attack", params={"target_id": town_a.id})
    )
    assert town_b.is_outlaw_at(engine.current_tick) is False

    # Dying clears the Outlaw flag upon awakening at the Shrine of the Oath
    engine._handle_entity_death(victim=town_a, killer=guard)
    assert town_a.is_outlaw_at(engine.current_tick) is False


async def test_observer_admin_qc_stealth_spawners_zero_leak_and_snapshots(tmp_path: Path) -> None:
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "qc_world.db",
        snapshots_dir=tmp_path / "snapshots",
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    engine = WorldEngine(cfg, world_map, WorldDatabase(cfg.db_path), rng_seed=77)
    await engine.initialize()

    game_mgr = GameConnectionManager(engine)
    game_app = create_game_app(engine, game_mgr)
    observer_app = create_observer_app(engine, game_mgr)

    try:
        game_client = TestClient(game_app)
        obs_client = TestClient(observer_app)

        # Strict isolation: admin QC endpoints NEVER exist on gameplay server (§11.2–11.3)
        assert game_client.get("/observer/api/admin/snapshots").status_code == 404
        assert game_client.post("/observer/api/admin/spawn_item", json={}).status_code == 404

        # Connect a player standing in Ashbrook Plaza (15, 15)
        with game_client.websocket_connect("/game/ws?entity_id=player_qc&name=Lyra") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "world_init"
            assert "security_zones" in init_msg
            assert init_msg["self_state"]["security_zone"] == "guarded"

            # Take a pre-experiment backup snapshot at tick 0
            snap_res = obs_client.post("/observer/api/admin/snapshots", json={"label": "pre_qc_axe"})
            assert snap_res.status_code == 200
            snap_filename = snap_res.json()["snapshot"]["filename"]

            # Sightline check: (15, 16) is seen by Lyra (dist 1), while (2, 2) is out of sight (dist 13 > 12)
            seen = obs_client.get("/observer/api/admin/sightline?x=15&y=16").json()
            assert seen["stealth_safe"] is False
            assert seen["observed_by"][0]["name"] == "Lyra"

            hidden = obs_client.get("/observer/api/admin/sightline?x=2&y=2").json()
            assert hidden["stealth_safe"] is True

            # Stealth-enforced spawn right in front of Lyra is blocked with 409
            blocked_spawn = obs_client.post(
                "/observer/api/admin/spawn_item",
                json={"item_id": "iron_axe", "quantity": 1, "x": 15, "y": 16, "qc_tag": "axe_v1", "require_stealth": True},
            )
            assert blocked_spawn.status_code == 409

            # Stealth spawn out of sight succeeds cleanly
            ok_spawn = obs_client.post(
                "/observer/api/admin/spawn_item",
                json={"item_id": "iron_axe", "quantity": 1, "x": 2, "y": 2, "qc_tag": "axe_v1", "require_stealth": True},
            )
            assert ok_spawn.status_code == 200
            loot_id = ok_spawn.json()["loot"]["id"]

            # Also spawn a custom experimental NPC via Observer Admin
            npc_res = obs_client.post(
                "/observer/api/admin/spawn_npc",
                json={
                    "x": 2,
                    "y": 3,
                    "template": "goblin",
                    "name": "Ironclad Test Goblin",
                    "max_hp": 25,
                    "max_hit": 4,
                    "aggressive": False,
                    "require_stealth": True,
                },
            )
            assert npc_res.status_code == 200
            qc_npc_id = npc_res.json()["npc"]["id"]
            assert qc_npc_id in engine.entities

            # Move Lyra next to the spawned iron_axe and step a tick — verify ZERO leakage in tick_delta (§11.3)
            lyra = engine.entities["player_qc"]
            lyra.x, lyra.y = 2, 2
            await engine.step_tick()
            delta = ws.receive_json()
            assert delta["type"] == "tick_delta"
            # No admin_* events ever reach gameplay WebSocket
            assert all(not ev["event_type"].startswith("admin_") for ev in delta["events"])
            # Ground loot sent to gameplay client NEVER contains qc_tag or source_kind
            loot_view = next(l for l in delta["ground_loot"] if l["id"] == loot_id)
            assert "qc_tag" not in loot_view
            assert "source_kind" not in loot_view

            # Lyra picks up the axe -> Observer silently tracks discovery under qc_tracked_items
            ws.send_json({
                "type": "action_request",
                "request_id": "pick_qc",
                "action": "pickup",
                "params": {"loot_id": loot_id},
            })
            pick_res = ws.receive_json()
            assert pick_res["status"] == "completed"

            obs_state = obs_client.get("/observer/api/state").json()
            tracked = next(t for t in obs_state["qc_tracked_items"] if t["qc_tag"] == "axe_v1")
            assert tracked["status"] == "picked_up"
            assert tracked["holder_name"] == "Lyra"

            # Despawn the experimental NPC cleanly
            del_res = obs_client.delete(f"/observer/api/admin/npc/{qc_npc_id}")
            assert del_res.status_code == 200
            assert qc_npc_id not in engine.entities

            # Restore the pre-experiment snapshot -> Lyra returns to (15, 15) without the iron_axe and tick resets to 0
            restore_res = obs_client.post(
                "/observer/api/admin/snapshots/restore",
                json={"filename": snap_filename},
            )
            assert restore_res.status_code == 200
            assert restore_res.json()["tick"] == 0
            assert engine.current_tick == 0
            restored_lyra = engine.entities["player_qc"]
            assert (restored_lyra.x, restored_lyra.y) == (15, 15)
            assert restored_lyra.inv.count_item("iron_axe") == 0
            assert len(engine.qc_tracked_items) == 0

            # Resynced world_init was pushed to the connected Godot client
            resync_init = ws.receive_json()
            assert resync_init["type"] == "world_init"
            assert resync_init["tick"] == 0
    finally:
        await engine.shutdown()
