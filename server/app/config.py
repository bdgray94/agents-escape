from __future__ import annotations

import os
from pathlib import Path
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORLD_DATA_DIR = PROJECT_ROOT / "shared" / "world_data"
DEFAULT_MAP_PATH = WORLD_DATA_DIR / "ashbrook_vale.json"
DEFAULT_ITEMS_PATH = WORLD_DATA_DIR / "items.json"
DEFAULT_RESOURCES_PATH = WORLD_DATA_DIR / "resources.json"
DEFAULT_NPCS_PATH = WORLD_DATA_DIR / "npcs.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "server" / "data" / "world.db"


class ServerConfig(BaseModel):
    """Runtime settings for the headless World Simulation Server."""

    # Network — Game and Observer stay strictly separated (§11.2–11.3)
    host: str = Field(default_factory=lambda: os.getenv("AE_HOST", "127.0.0.1"))
    game_port: int = Field(default_factory=lambda: int(os.getenv("AE_GAME_PORT", "8765")))
    observer_port: int = Field(default_factory=lambda: int(os.getenv("AE_OBSERVER_PORT", "8766")))

    # Authoritative Simulation Timing (§5.1–5.2, §17 #3)
    tick_duration_ms: int = Field(
        default_factory=lambda: int(os.getenv("AE_TICK_MS", "600")),
        ge=50,
        le=5000,
    )
    # 24.0 => 1 in-game day (1440 min) = 1 real hour (60 real min)
    time_scale: float = Field(
        default_factory=lambda: float(os.getenv("AE_TIME_SCALE", "24.0")),
        gt=0.0,
        le=1440.0,
    )
    checkpoint_interval_ticks: int = Field(
        default_factory=lambda: int(os.getenv("AE_CHECKPOINT_TICKS", "50")),
        ge=1,
    )

    # Progression & Loot Protection Timers (Stage 2)
    xp_rate_multiplier: float = Field(
        default_factory=lambda: float(os.getenv("AE_XP_RATE", "1.0")),
        gt=0.0,
    )
    # 300 ticks * 0.6s = 3 real minutes owner/victor protection before bystanders can loot
    loot_private_ticks: int = Field(
        default_factory=lambda: int(os.getenv("AE_LOOT_PRIVATE_TICKS", "300")),
        ge=1,
    )
    loot_despawn_ticks: int = Field(
        default_factory=lambda: int(os.getenv("AE_LOOT_DESPAWN_TICKS", "600")),
        ge=2,
    )
    hp_regen_interval_ticks: int = Field(default=30, ge=1)

    # Visibility radii in tiles (§6.2)
    visible_radius: int = 24
    nearby_radius: int = 64

    # Paths
    map_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AE_MAP_PATH", str(DEFAULT_MAP_PATH)))
    )
    items_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AE_ITEMS_PATH", str(DEFAULT_ITEMS_PATH)))
    )
    resources_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AE_RESOURCES_PATH", str(DEFAULT_RESOURCES_PATH)))
    )
    npcs_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AE_NPCS_PATH", str(DEFAULT_NPCS_PATH)))
    )
    db_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AE_DB_PATH", str(DEFAULT_DB_PATH)))
    )
