from __future__ import annotations

from pathlib import Path
import pytest

from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest, ActionResult
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


@pytest.fixture
async def engine(tmp_path: Path) -> WorldEngine:
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "test_world.db",
        tick_duration_ms=600,
        time_scale=24.0,
        checkpoint_interval_ticks=10,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    eng = WorldEngine(cfg, world_map, db)
    await eng.initialize()
    yield eng
    await eng.shutdown()


async def test_world_clock_advances_at_24x_without_connected_players(engine: WorldEngine) -> None:
    start_minutes = engine.meta.world_time_minutes
    # 250 ticks * 0.6s = 150 real seconds = 2.5 real minutes * 24x = 60 in-game minutes (1 hour)
    for _ in range(250):
        await engine.step_tick()

    assert engine.current_tick == 250
    assert abs((engine.meta.world_time_minutes - start_minutes) - 60.0) < 1e-6
    assert engine.world_time.hour == 9
    assert engine.world_time.minute == 0


async def test_shared_action_interface_validation_and_movement(engine: WorldEngine) -> None:
    actor = engine.ensure_entity("agent_01", "Alden", kind="ai_inhabitant")
    assert (actor.x, actor.y) == (15, 15)

    # Reject out-of-bounds and water tiles authoritatively
    res_oob = engine.submit_action(
        actor.id, ActionRequest(request_id="r1", action="move_to", params={"x": 99, "y": 99})
    )
    assert res_oob.status == "rejected"
    assert res_oob.reason_code == "TARGET_OUT_OF_BOUNDS"

    res_water = engine.submit_action(
        actor.id, ActionRequest(request_id="r2", action="move_to", params={"x": 3, "y": 24})
    )
    assert res_water.status == "rejected"
    assert res_water.reason_code == "TARGET_NOT_WALKABLE"

    # Valid move_to walks 1 tile per tick deterministically
    res_move = engine.submit_action(
        actor.id, ActionRequest(request_id="r3", action="move_to", params={"x": 15, "y": 13})
    )
    assert res_move.status == "accepted"
    assert actor.activity == "moving"

    await engine.step_tick()
    assert (actor.x, actor.y) == (15, 14)
    await engine.step_tick()
    assert (actor.x, actor.y) == (15, 13)
    assert actor.activity == "idle"


async def test_interact_enforces_range_and_auto_approach(engine: WorldEngine) -> None:
    actor = engine.ensure_entity("player_1", "Rowan", kind="player")
    completed_results: list[ActionResult] = []

    async def capture(res: ActionResult) -> None:
        completed_results.append(res)

    engine.add_action_result_listener(capture)

    # Shrine is at (15, 11); actor is at (15, 15) => distance 4 > interact_range 1
    strict_res = engine.submit_action(
        actor.id,
        ActionRequest(
            request_id="strict_1",
            action="interact",
            params={"target_id": "obj_oath_shrine", "auto_approach": False},
        ),
    )
    assert strict_res.status == "rejected"
    assert strict_res.reason_code == "OUT_OF_RANGE"

    # Auto-approach walks into range and completes on arrival tick
    approach_res = engine.submit_action(
        actor.id,
        ActionRequest(
            request_id="approach_1",
            action="interact",
            params={"target_id": "obj_oath_shrine", "auto_approach": True},
        ),
    )
    assert approach_res.status == "accepted"

    for _ in range(10):
        await engine.step_tick()
        if completed_results:
            break

    assert len(completed_results) == 1
    assert completed_results[0].status == "completed"
    assert completed_results[0].request_id == "approach_1"
    assert "Shrine of the Oath" in completed_results[0].message


async def test_inspect_enforces_sight_range_and_hides_entity_kind(engine: WorldEngine) -> None:
    visitor = engine.ensure_entity("player_1", "Rowan", kind="player", spawn_xy=(15, 15))
    inhabitant = engine.ensure_entity("agent_1", "Maren", kind="ai_inhabitant", spawn_xy=(15, 13))

    # Inspecting another inhabitant within range must never reveal AI vs player kind (§11.3)
    res_near = engine.submit_action(
        visitor.id,
        ActionRequest(request_id="i1", action="inspect", params={"target_id": inhabitant.id}),
    )
    assert res_near.status == "completed"
    assert "kind" not in res_near.details
    assert "ai_inhabitant" not in res_near.message

    # Far-away object (Copper Vein at 28, 10 -> Chebyshev distance 13 > 12) must be rejected
    res_far = engine.submit_action(
        visitor.id,
        ActionRequest(request_id="i2", action="inspect", params={"target_id": "obj_copper_02"}),
    )
    assert res_far.status == "rejected"
    assert res_far.reason_code == "OUT_OF_SIGHT_RANGE"


async def test_stop_cancels_movement_and_visibility_tiers_update(engine: WorldEngine) -> None:
    player = engine.ensure_entity("player_1", "Rowan", kind="player")
    assert player.processing_tier == "distant"

    engine.set_entity_connected(player.id, True)
    assert player.processing_tier == "visible"

    engine.submit_action(
        player.id, ActionRequest(request_id="m1", action="move_to", params={"x": 15, "y": 20})
    )
    await engine.step_tick()
    assert len(player.path) > 0

    stop_res = engine.submit_action(
        player.id, ActionRequest(request_id="s1", action="stop", params={})
    )
    assert stop_res.status == "completed"
    assert player.path == []
    assert player.activity == "idle"

    engine.set_entity_connected(player.id, False)
    assert player.processing_tier == "distant"
