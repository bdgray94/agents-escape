from __future__ import annotations

import os
from pathlib import Path
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORLD_DATA_DIR = PROJECT_ROOT / "shared" / "world_data"
DEFAULT_MAP_PATH = WORLD_DATA_DIR / "ashbrook_vale.json"
DEFAULT_REGION_DIR = WORLD_DATA_DIR / "regions" / "ashbrook_vale"
DEFAULT_ITEMS_PATH = WORLD_DATA_DIR / "items.json"
DEFAULT_RESOURCES_PATH = WORLD_DATA_DIR / "resources.json"
DEFAULT_NPCS_PATH = WORLD_DATA_DIR / "npcs.json"
DEFAULT_STRUCTURES_PATH = WORLD_DATA_DIR / "structures.json"
DEFAULT_RECIPES_PATH = WORLD_DATA_DIR / "recipes.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "server" / "data" / "world.db"


def _load_dotenv_files() -> None:
    """Load simple KEY=VALUE lines from server/.env or .env without overriding shell env vars."""
    for env_path in (PROJECT_ROOT / "server" / ".env", PROJECT_ROOT / ".env"):
        if not env_path.is_file():
            continue
        try:
            for raw_line in env_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key:
                    os.environ.setdefault(key, val)
        except OSError:
            continue


_load_dotenv_files()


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

    # Security Gradient & Bank Sanctuary Timers (Stage 2.5)
    # 20 ticks * 0.6s = 12s AvA combat-tag cooldown before bank sanctuary / vault access
    bank_combat_cooldown_ticks: int = Field(
        default_factory=lambda: int(os.getenv("AE_BANK_COOLDOWN_TICKS", "20")),
        ge=0,
    )
    # 100 ticks * 0.6s = 60s outlaw flag when breaking peace in guarded town
    outlaw_duration_ticks: int = Field(
        default_factory=lambda: int(os.getenv("AE_OUTLAW_TICKS", "100")),
        ge=1,
    )
    guard_alert_radius: int = Field(default=12, ge=1)
    borderlands_witness_radius: int = Field(default=6, ge=1)

    # Visibility radii in tiles (§6.2)
    visible_radius: int = 40
    nearby_radius: int = 80

    # Stage 3: Autonomous AI Inhabitants, Local LLM & Scheduler (§7, §17 #9-10)
    # llm_provider: 'auto' (auto-detect Ollama / llama-server / LM Studio, fallback to mock),
    #               'ollama', 'openai_compat', or 'mock'
    llm_provider: str = Field(
        default_factory=lambda: os.getenv("AE_LLM_PROVIDER", "auto")
    )
    # Empty default auto-probes Ollama (:11434), llama-server (:8080/v1), and LM Studio (:1234/v1)
    llm_base_url: str = Field(
        default_factory=lambda: os.getenv("AE_LLM_BASE_URL", "")
    )
    # 'auto' picks the best loaded chat model (preferring qwen3.5/qwen3/qwen2.5/llama);
    # short prefixes like 'qwen3.5' automatically match tags like 'qwen3.5:9b' or 'qwen3.5:latest'
    llm_model: str = Field(
        default_factory=lambda: os.getenv("AE_LLM_MODEL", "auto")
    )
    llm_api_key: str = Field(
        default_factory=lambda: os.getenv("AE_LLM_API_KEY", "not-needed")
    )
    llm_timeout_seconds: float = Field(
        default_factory=lambda: float(os.getenv("AE_LLM_TIMEOUT", "60.0")),
        gt=1.0,
    )
    # Disable thinking mode by default on reasoning models (Qwen 3 / Qwen 3.5) for fast JSON decisions
    llm_disable_thinking: bool = Field(
        default_factory=lambda: os.getenv("AE_LLM_THINK", "0") != "1"
    )
    llm_max_concurrent: int = Field(
        default_factory=lambda: int(os.getenv("AE_LLM_MAX_CONCURRENT", "2")),
        ge=1,
        le=16,
    )
    # Initial AI arrival batch spawned automatically on a brand-new world (0 to disable)
    initial_agent_count: int = Field(
        default_factory=lambda: int(os.getenv("AE_INITIAL_AGENTS", "3")),
        ge=0,
        le=50,
    )
    agent_decision_cooldown_ticks: int = Field(
        default_factory=lambda: int(os.getenv("AE_AGENT_DECISION_COOLDOWN_TICKS", "8")),
        ge=1,
    )
    agent_reflection_interval_ticks: int = Field(
        default_factory=lambda: int(os.getenv("AE_AGENT_REFLECTION_TICKS", "150")),
        ge=5,
    )
    # Natural reading/response delay before an AI inhabitant replies to heard speech (5-9 ticks ≈ 3.0-5.4s)
    agent_speech_reply_delay_min_ticks: int = Field(
        default_factory=lambda: int(os.getenv("AE_SPEECH_DELAY_MIN_TICKS", "5")),
        ge=0,
        le=60,
    )
    agent_speech_reply_delay_max_ticks: int = Field(
        default_factory=lambda: int(os.getenv("AE_SPEECH_DELAY_MAX_TICKS", "9")),
        ge=0,
        le=60,
    )
    enable_fastembed: bool = Field(
        default_factory=lambda: os.getenv("AE_ENABLE_FASTEMBED", "0") == "1"
    )

    # Paths
    map_path: Path = Field(
        default_factory=lambda: Path(
            os.getenv(
                "AE_MAP_PATH",
                str(DEFAULT_REGION_DIR if DEFAULT_REGION_DIR.exists() else DEFAULT_MAP_PATH),
            )
        )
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
    structures_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AE_STRUCTURES_PATH", str(DEFAULT_STRUCTURES_PATH)))
    )
    recipes_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AE_RECIPES_PATH", str(DEFAULT_RECIPES_PATH)))
    )
    db_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AE_DB_PATH", str(DEFAULT_DB_PATH)))
    )
    snapshots_dir: Path | None = Field(
        default_factory=lambda: Path(os.getenv("AE_SNAPSHOTS_DIR")) if os.getenv("AE_SNAPSHOTS_DIR") else None
    )

    @property
    def resolved_snapshots_dir(self) -> Path:
        return self.snapshots_dir if self.snapshots_dir is not None else (self.db_path.parent / "snapshots")
