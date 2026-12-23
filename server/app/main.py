from __future__ import annotations

import asyncio
import logging

import uvicorn

from app.agents.manager import AgentManager
from app.api.game_ws import GameConnectionManager, create_game_app
from app.api.observer_api import create_observer_app
from app.config import ServerConfig
from app.persistence.db import WorldDatabase
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("agents_escape")


async def run_servers(config: ServerConfig | None = None) -> None:
    """
    Boot the authoritative WorldEngine and AgentManager alongside two strictly separated ASGI servers:
      - Inhabitant Mode Game Server (default ws://127.0.0.1:8765/game/ws)
      - Isolated Observer Mode Server (default http://127.0.0.1:8766/observer)
    """
    cfg = config or ServerConfig()
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db)

    await engine.initialize()
    agent_manager = AgentManager(engine)
    await agent_manager.initialize(spawn_initial_if_empty=True)

    game_manager = GameConnectionManager(engine)
    game_app = create_game_app(engine, game_manager)
    observer_app = create_observer_app(engine, game_manager, agent_manager=agent_manager)

    await engine.start_loop()
    await agent_manager.start()

    game_server = uvicorn.Server(
        uvicorn.Config(
            game_app,
            host=cfg.host,
            port=cfg.game_port,
            log_level="warning",
        )
    )
    observer_server = uvicorn.Server(
        uvicorn.Config(
            observer_app,
            host=cfg.host,
            port=cfg.observer_port,
            log_level="warning",
        )
    )
    # Prevent duplicate signal handler registration when running two uvicorn servers
    observer_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    logger.info("Agent's Escape — Authoritative World Simulation Online (Stage 3)")
    logger.info("  Region         : %s (%dx%d)", world_map.region_name, world_map.width, world_map.height)
    logger.info("  World Clock    : %s (tick %d, %dms/tick, %.1fx)", engine.world_time.formatted, engine.current_tick, cfg.tick_duration_ms, engine.meta.time_scale)
    logger.info("  AI Inhabitants : %d active (LLM=%s, Embed=%s)", len(agent_manager.profiles), agent_manager.llm.provider_name, agent_manager.embedder.backend_name)
    logger.info("  Game WebSocket : ws://%s:%d/game/ws", cfg.host, cfg.game_port)
    logger.info("  Observer UI    : http://%s:%d/observer", cfg.host, cfg.observer_port)
    logger.info("  SQLite DB      : %s", cfg.db_path)

    try:
        await asyncio.gather(game_server.serve(), observer_server.serve())
    finally:
        logger.info("Shutting down AgentManager, WorldEngine, and saving final SQLite checkpoint...")
        await agent_manager.stop()
        await engine.shutdown()
        logger.info("Shutdown complete.")
