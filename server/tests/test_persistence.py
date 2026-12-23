from __future__ import annotations

from pathlib import Path

from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.persistence.db import WorldDatabase
from app.protocol import ActionRequest
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


async def test_shutdown_and_clean_recovery_preserves_state_without_fabrication(tmp_path: Path) -> None:
    db_path = tmp_path / "persist_world.db"
    cfg = ServerConfig(map_path=DEFAULT_MAP_PATH, db_path=db_path, time_scale=24.0)
    world_map = WorldMap.from_json_file(cfg.map_path)

    # First session: create entity, start walking, advance 3 ticks, shut down cleanly
    engine1 = WorldEngine(cfg, world_map, WorldDatabase(db_path))
    await engine1.initialize()
    ent = engine1.ensure_entity("agent_01", "Bram", kind="ai_inhabitant")
    engine1.submit_action(
        ent.id, ActionRequest(request_id="move1", action="move_to", params={"x": 15, "y": 22})
    )
    for _ in range(3):
        await engine1.step_tick()

    saved_tick = engine1.current_tick
    saved_minutes = engine1.meta.world_time_minutes
    saved_xy = (ent.x, ent.y)
    saved_remaining_len = len(ent.path)
    assert saved_tick == 3
    assert saved_remaining_len > 0
    await engine1.shutdown()

    # Second session: recover from exact same SQLite database
    engine2 = WorldEngine(cfg, world_map, WorldDatabase(db_path))
    await engine2.initialize()
    try:
        assert engine2.current_tick == saved_tick
        assert abs(engine2.meta.world_time_minutes - saved_minutes) < 1e-6
        recovered = engine2.entities["agent_01"]
        assert (recovered.x, recovered.y) == saved_xy
        assert len(recovered.path) == saved_remaining_len

        # Resuming ticks continues the remaining path seamlessly
        await engine2.step_tick()
        assert engine2.current_tick == saved_tick + 1
        assert len(recovered.path) == saved_remaining_len - 1
    finally:
        await engine2.shutdown()
