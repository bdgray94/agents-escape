from __future__ import annotations

import asyncio
import logging
import uuid

import uvicorn

from app.agents.manager import AgentManager
from app.api.game_ws import GameConnectionManager, create_game_app
from app.api.observer_api import create_observer_app
from app.config import ServerConfig
from app.persistence.db import WorldDatabase
from app.sim.engine import WorldEngine
from app.sim.world_map import WorldMap


RESTART_EXIT_CODE = 42

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("agents_escape")


async def run_servers(config: ServerConfig | None = None) -> int:
    """
    Boot the authoritative WorldEngine and AgentManager alongside two strictly separated ASGI servers:
      - Inhabitant Mode Game Server (default ws://127.0.0.1:8765/game/ws)
      - Isolated Observer Mode Server (default http://127.0.0.1:8766/observer)

    Returns RESTART_EXIT_CODE (42) when a remote update & reboot was requested from the
    Observer UI so Start_Server.bat / Start_Server.command can run git pull and restart.
    """
    cfg = config or ServerConfig()
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db)

    await engine.initialize()
    agent_manager = AgentManager(engine)
    await agent_manager.initialize(spawn_initial_if_empty=True)

    boot_id = uuid.uuid4().hex[:12]
    restart_requested = False
    shutdown_task: asyncio.Task[None] | None = None

    game_server_ref: list[uvicorn.Server] = []
    observer_server_ref: list[uvicorn.Server] = []

    def request_reboot() -> None:
        nonlocal restart_requested, shutdown_task
        if restart_requested:
            return
        restart_requested = True
        logger.info("Remote Update & Reboot requested via Observer UI — scheduling graceful shutdown...")

        async def _trigger_shutdown() -> None:
            # Brief delay so the HTTP response finishes cleanly to the Observer browser
            await asyncio.sleep(0.35)
            for srv in (*game_server_ref, *observer_server_ref):
                srv.should_exit = True

        shutdown_task = asyncio.create_task(_trigger_shutdown())

    game_manager = GameConnectionManager(engine)
    game_app = create_game_app(engine, game_manager)
    observer_app = create_observer_app(
        engine,
        game_manager,
        agent_manager=agent_manager,
        on_reboot_requested=request_reboot,
        boot_id=boot_id,
    )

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
    game_server_ref.append(game_server)
    observer_server_ref.append(observer_server)

    # Prevent duplicate signal handler registration when running two uvicorn servers
    observer_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    logger.info("Agent's Escape — Authoritative World Simulation Online (Stage 3)")
    logger.info("  Region         : %s (%dx%d)", world_map.region_name, world_map.width, world_map.height)
    logger.info("  World Clock    : %s (tick %d, %dms/tick, %.1fx)", engine.world_time.formatted, engine.current_tick, cfg.tick_duration_ms, engine.meta.time_scale)
    logger.info("  AI Inhabitants : %d active (LLM=%s, Embed=%s)", len(agent_manager.profiles), agent_manager.llm.provider_name, agent_manager.embedder.backend_name)
    logger.info("  Game WebSocket : ws://%s:%d/game/ws", cfg.host, cfg.game_port)
    logger.info("  Web Play (UI)  : http://%s:%d/play", cfg.host, cfg.game_port)
    logger.info("  Observer UI    : http://%s:%d/observer", cfg.host, cfg.observer_port)
    logger.info("  SQLite DB      : %s", cfg.db_path)

    try:
        await asyncio.gather(game_server.serve(), observer_server.serve())
    finally:
        if shutdown_task is not None and not shutdown_task.done():
            shutdown_task.cancel()
        logger.info("Shutting down AgentManager, WorldEngine, and saving final SQLite checkpoint...")
        await agent_manager.stop()
        await engine.shutdown()
        logger.info("Shutdown complete.")

    return RESTART_EXIT_CODE if restart_requested else 0
