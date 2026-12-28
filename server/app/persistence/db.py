from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS world_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    current_tick INTEGER NOT NULL DEFAULT 0,
    world_time_minutes REAL NOT NULL DEFAULT 480.0,
    time_scale REAL NOT NULL DEFAULT 24.0,
    paused INTEGER NOT NULL DEFAULT 0,
    last_wall_clock_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('player', 'ai_inhabitant', 'npc')),
    name TEXT NOT NULL,
    mortality_mode TEXT NOT NULL DEFAULT 'normal' CHECK (mortality_mode IN ('normal', 'hardcore_oath')),
    arrival_group_id TEXT,
    tile_x INTEGER NOT NULL,
    tile_y INTEGER NOT NULL,
    facing TEXT NOT NULL DEFAULT 's',
    processing_tier TEXT NOT NULL DEFAULT 'distant' CHECK (processing_tier IN ('visible', 'nearby', 'distant')),
    hp INTEGER NOT NULL DEFAULT 10,
    max_hp INTEGER NOT NULL DEFAULT 10,
    coins INTEGER NOT NULL DEFAULT 0,
    activity TEXT NOT NULL DEFAULT 'idle',
    active_task_json TEXT NOT NULL DEFAULT '{}',
    travel_state_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS entity_skills (
    entity_id TEXT NOT NULL,
    skill TEXT NOT NULL,
    xp INTEGER NOT NULL DEFAULT 0,
    level INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (entity_id, skill),
    FOREIGN KEY (entity_id) REFERENCES entities(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS inhabitant_stats (
    entity_id TEXT NOT NULL,
    stat_key TEXT NOT NULL,
    value INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (entity_id, stat_key),
    FOREIGN KEY (entity_id) REFERENCES entities(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS inventory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id TEXT NOT NULL,
    location TEXT NOT NULL CHECK (location IN ('inventory', 'equipped', 'bank')),
    slot_key TEXT NOT NULL,
    item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (entity_id) REFERENCES entities(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_inventory_entity ON inventory_items (entity_id, location);

CREATE TABLE IF NOT EXISTS world_resources (
    object_id TEXT PRIMARY KEY,
    depleted INTEGER NOT NULL DEFAULT 0,
    respawn_at_tick INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ground_loot (
    id TEXT PRIMARY KEY,
    tile_x INTEGER NOT NULL,
    tile_y INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 1,
    exclusive_entity_id TEXT,
    public_at_tick INTEGER NOT NULL,
    despawn_at_tick INTEGER NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'drop',
    qc_tag TEXT
);

CREATE TABLE IF NOT EXISTS world_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    actor_id TEXT,
    x INTEGER,
    y INTEGER,
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    wall_clock_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_world_events_tick ON world_events (tick DESC);

CREATE TABLE IF NOT EXISTS arrival_groups (
    id TEXT PRIMARY KEY,
    created_tick INTEGER NOT NULL DEFAULT 0,
    arrival_day INTEGER NOT NULL DEFAULT 1,
    arrival_location TEXT NOT NULL,
    member_ids_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS agent_profiles (
    entity_id TEXT PRIMARY KEY,
    traits_json TEXT NOT NULL DEFAULT '{}',
    arrival_history_json TEXT NOT NULL DEFAULT '{}',
    last_decision_tick INTEGER NOT NULL DEFAULT 0,
    last_reflection_tick INTEGER NOT NULL DEFAULT 0,
    last_thought TEXT NOT NULL DEFAULT '',
    last_dialogue TEXT NOT NULL DEFAULT '',
    decision_count INTEGER NOT NULL DEFAULT 0,
    llm_provider_used TEXT NOT NULL DEFAULT 'mock',
    FOREIGN KEY (entity_id) REFERENCES entities(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS agent_goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed', 'abandoned')),
    priority INTEGER NOT NULL DEFAULT 5,
    created_tick INTEGER NOT NULL DEFAULT 0,
    updated_tick INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (agent_id) REFERENCES entities(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_goals_agent ON agent_goals (agent_id, status);

CREATE TABLE IF NOT EXISTS agent_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    sim_tick INTEGER NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('personal', 'consolidated')),
    summary TEXT NOT NULL,
    importance REAL NOT NULL DEFAULT 0.5,
    valence REAL NOT NULL DEFAULT 0.0,
    embedding_f32 BLOB,
    FOREIGN KEY (agent_id) REFERENCES entities(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_memories_agent ON agent_memories (agent_id, sim_tick DESC);

CREATE TABLE IF NOT EXISTS agent_knowledge (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('general', 'mechanical', 'discovered', 'social')),
    subject_key TEXT NOT NULL,
    statement TEXT NOT NULL,
    source_agent_id TEXT,
    confidence REAL NOT NULL DEFAULT 1.0,
    hops INTEGER NOT NULL DEFAULT 0,
    last_verified_tick INTEGER NOT NULL DEFAULT 0,
    UNIQUE (agent_id, category, subject_key),
    FOREIGN KEY (agent_id) REFERENCES entities(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_knowledge_agent ON agent_knowledge (agent_id, category);

CREATE TABLE IF NOT EXISTS agent_relationships (
    agent_id TEXT NOT NULL,
    target_entity_id TEXT NOT NULL,
    target_name TEXT NOT NULL,
    first_met_tick INTEGER NOT NULL DEFAULT 0,
    last_interaction_tick INTEGER NOT NULL DEFAULT 0,
    interaction_count INTEGER NOT NULL DEFAULT 0,
    familiarity REAL NOT NULL DEFAULT 0.0,
    trust REAL NOT NULL DEFAULT 0.0,
    affinity REAL NOT NULL DEFAULT 0.0,
    known_facts_json TEXT NOT NULL DEFAULT '[]',
    recent_notes_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (agent_id, target_entity_id),
    FOREIGN KEY (agent_id) REFERENCES entities(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS custom_world_objects (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    tile_x INTEGER NOT NULL,
    tile_y INTEGER NOT NULL,
    blocks_movement INTEGER NOT NULL DEFAULT 1,
    interact_range INTEGER NOT NULL DEFAULT 1,
    tags_json TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    interact_message TEXT NOT NULL DEFAULT '',
    removed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS custom_items (
    id TEXT PRIMARY KEY,
    item_json TEXT NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS custom_asset_types (
    id TEXT PRIMARY KEY,
    asset_json TEXT NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS custom_npc_types (
    id TEXT PRIMARY KEY,
    npc_type_json TEXT NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS planted_trees (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    seed_item_id TEXT NOT NULL,
    tree_kind TEXT NOT NULL,
    growth_type TEXT NOT NULL DEFAULT 'tree',
    tile_x INTEGER NOT NULL,
    tile_y INTEGER NOT NULL,
    planted_at_tick INTEGER NOT NULL,
    mature_at_tick INTEGER NOT NULL,
    stage TEXT NOT NULL DEFAULT 'seedling',
    health_checked INTEGER NOT NULL DEFAULT 0,
    remaining_yield INTEGER NOT NULL DEFAULT 0,
    max_yield INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sprite_assignments (
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    data_url TEXT NOT NULL,
    archetype TEXT NOT NULL DEFAULT '',
    primary_color TEXT NOT NULL DEFAULT '#ef4444',
    secondary_color TEXT NOT NULL DEFAULT '#f59e0b',
    PRIMARY KEY (target_kind, target_id)
);

CREATE TABLE IF NOT EXISTS shop_stock (
    shop_id TEXT NOT NULL,
    shop_name TEXT NOT NULL DEFAULT 'General Store',
    item_id TEXT NOT NULL,
    buy_price INTEGER NOT NULL DEFAULT 10,
    sell_price INTEGER NOT NULL DEFAULT 5,
    quantity INTEGER NOT NULL DEFAULT 10,
    max_quantity INTEGER NOT NULL DEFAULT 10,
    PRIMARY KEY (shop_id, item_id)
);

CREATE TABLE IF NOT EXISTS notice_board_motd (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    message TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT 'Town Crier',
    updated_tick INTEGER NOT NULL DEFAULT 0,
    urgent INTEGER NOT NULL DEFAULT 0,
    notice_id INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS named_areas (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    x INTEGER NOT NULL,
    y INTEGER NOT NULL,
    radius INTEGER NOT NULL DEFAULT 14,
    description TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS world_wishlist (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    target_key TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 1,
    agents_json TEXT NOT NULL DEFAULT '[]',
    first_tick INTEGER NOT NULL DEFAULT 0,
    last_tick INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open'
);

CREATE TABLE IF NOT EXISTS structures (
    id TEXT PRIMARY KEY,
    blueprint_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    co_owners_json TEXT NOT NULL DEFAULT '[]',
    tile_x INTEGER NOT NULL,
    tile_y INTEGER NOT NULL,
    width INTEGER NOT NULL DEFAULT 1,
    height INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'site',
    hp INTEGER NOT NULL DEFAULT 10,
    max_hp INTEGER NOT NULL DEFAULT 80,
    work_done INTEGER NOT NULL DEFAULT 0,
    work_required INTEGER NOT NULL DEFAULT 3,
    materials_delivered_json TEXT NOT NULL DEFAULT '{}',
    contributors_json TEXT NOT NULL DEFAULT '{}',
    created_tick INTEGER NOT NULL DEFAULT 0,
    last_worked_tick INTEGER NOT NULL DEFAULT 0,
    decay_at_tick INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS structure_storage (
    structure_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (structure_id, item_id),
    FOREIGN KEY (structure_id) REFERENCES structures(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS custom_structures (
    id TEXT PRIMARY KEY,
    blueprint_json TEXT NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS settlements (
    id TEXT PRIMARY KEY,
    hall_structure_id TEXT NOT NULL,
    name TEXT NOT NULL,
    founder_id TEXT NOT NULL,
    member_ids_json TEXT NOT NULL DEFAULT '[]',
    center_x INTEGER NOT NULL,
    center_y INTEGER NOT NULL,
    claim_radius INTEGER NOT NULL DEFAULT 16,
    created_tick INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS market_orders (
    id TEXT PRIMARY KEY,
    seller_id TEXT NOT NULL,
    seller_name TEXT NOT NULL,
    item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    price_per_unit INTEGER NOT NULL,
    created_tick INTEGER NOT NULL DEFAULT 0,
    expires_at_tick INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS world_notes (
    id TEXT PRIMARY KEY,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tile_x INTEGER NOT NULL,
    tile_y INTEGER NOT NULL,
    created_tick INTEGER NOT NULL DEFAULT 0,
    read_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS custom_recipes (
    id TEXT PRIMARY KEY,
    recipe_json TEXT NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS terrain_overrides (
    tile_x INTEGER NOT NULL,
    tile_y INTEGER NOT NULL,
    tile_code TEXT NOT NULL,
    PRIMARY KEY (tile_x, tile_y)
);

CREATE TABLE IF NOT EXISTS admin_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass
class PersistedWorldMeta:
    current_tick: int = 0
    world_time_minutes: float = 480.0
    time_scale: float = 24.0
    paused: bool = False
    last_wall_clock_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


@dataclass
class PersistedEntity:
    id: str
    kind: str
    name: str
    tile_x: int
    tile_y: int
    mortality_mode: str = "normal"
    arrival_group_id: str | None = None
    facing: str = "s"
    processing_tier: str = "distant"
    hp: int = 10
    max_hp: int = 10
    coins: int = 0
    activity: str = "idle"
    active_task: dict[str, Any] = field(default_factory=dict)
    travel_state: dict[str, Any] = field(default_factory=dict)


@dataclass
class PersistedSkill:
    entity_id: str
    skill: str
    xp: int
    level: int


@dataclass
class PersistedStat:
    entity_id: str
    stat_key: str
    value: int


@dataclass
class PersistedItem:
    entity_id: str
    location: str  # 'inventory' | 'equipped' | 'bank'
    slot_key: str
    item_id: str
    quantity: int


@dataclass
class PersistedResourceState:
    object_id: str
    depleted: bool
    respawn_at_tick: int


@dataclass
class PersistedGroundLoot:
    id: str
    tile_x: int
    tile_y: int
    item_id: str
    quantity: int
    exclusive_entity_id: str | None
    public_at_tick: int
    despawn_at_tick: int
    source_kind: str = "drop"
    qc_tag: str | None = None


@dataclass
class PersistedPlantedTree:
    id: str
    owner_id: str
    seed_item_id: str
    tree_kind: str
    growth_type: str
    tile_x: int
    tile_y: int
    planted_at_tick: int
    mature_at_tick: int
    stage: str = "seedling"
    health_checked: bool = False
    remaining_yield: int = 0
    max_yield: int = 0


@dataclass
class PersistedStructure:
    id: str
    blueprint_id: str
    owner_id: str
    co_owners: list[str]
    tile_x: int
    tile_y: int
    width: int
    height: int
    state: str
    hp: int
    max_hp: int
    work_done: int
    work_required: int
    materials_delivered: dict[str, int]
    contributors: dict[str, int]
    created_tick: int
    last_worked_tick: int
    decay_at_tick: int
    storage: dict[str, int] = field(default_factory=dict)


@dataclass
class PersistedSettlement:
    id: str
    hall_structure_id: str
    name: str
    founder_id: str
    member_ids: list[str]
    center_x: int
    center_y: int
    claim_radius: int = 16
    created_tick: int = 0


@dataclass
class PersistedMarketOrder:
    id: str
    seller_id: str
    seller_name: str
    item_id: str
    quantity: int
    price_per_unit: int
    created_tick: int = 0
    expires_at_tick: int = 0


@dataclass
class PersistedWorldNote:
    id: str
    author_id: str
    author_name: str
    title: str
    body: str
    tile_x: int
    tile_y: int
    created_tick: int = 0
    read_count: int = 0


@dataclass
class PersistedEvent:
    tick: int
    event_type: str
    summary: str
    actor_id: str | None = None
    x: int | None = None
    y: int | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    id: int | None = None
    wall_clock_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


def _sqlite_backup_sync(src_path: Path, dst_path: Path) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists():
        dst_path.unlink()
    src = sqlite3.connect(str(src_path))
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _read_snapshot_tick_sync(snapshot_path: Path) -> int | None:
    try:
        conn = sqlite3.connect(str(snapshot_path))
        try:
            row = conn.execute("SELECT current_tick FROM world_meta WHERE id = 1").fetchone()
            return int(row[0]) if row is not None else None
        finally:
            conn.close()
    except Exception:
        return None


class WorldDatabase:
    """Async SQLite (WAL) repository for authoritative world state & recovery (§5.3)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(SCHEMA_SQL)
        # Safe idempotent migration for pre-Stage-2.5 SQLite databases
        cursor = await self._conn.execute("PRAGMA table_info(ground_loot)")
        cols = {str(r["name"]) for r in await cursor.fetchall()}
        if "qc_tag" not in cols:
            await self._conn.execute("ALTER TABLE ground_loot ADD COLUMN qc_tag TEXT")

        # Safe idempotent migration for Stage 4A map dimensions & coordinate offset tracking
        cursor = await self._conn.execute("PRAGMA table_info(world_meta)")
        meta_cols = {str(r["name"]) for r in await cursor.fetchall()}
        if "map_width" not in meta_cols:
            await self._conn.execute("ALTER TABLE world_meta ADD COLUMN map_width INTEGER NOT NULL DEFAULT 32")
        if "map_height" not in meta_cols:
            await self._conn.execute("ALTER TABLE world_meta ADD COLUMN map_height INTEGER NOT NULL DEFAULT 32")
        if "coord_offset_x" not in meta_cols:
            await self._conn.execute("ALTER TABLE world_meta ADD COLUMN coord_offset_x INTEGER NOT NULL DEFAULT 0")
        if "coord_offset_y" not in meta_cols:
            await self._conn.execute("ALTER TABLE world_meta ADD COLUMN coord_offset_y INTEGER NOT NULL DEFAULT 0")

        # Safe idempotent migration for urgent notice board flags
        cursor = await self._conn.execute("PRAGMA table_info(notice_board_motd)")
        motd_cols = {str(r["name"]) for r in await cursor.fetchall()}
        if "urgent" not in motd_cols:
            await self._conn.execute("ALTER TABLE notice_board_motd ADD COLUMN urgent INTEGER NOT NULL DEFAULT 0")
        if "notice_id" not in motd_cols:
            await self._conn.execute("ALTER TABLE notice_board_motd ADD COLUMN notice_id INTEGER NOT NULL DEFAULT 0")
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("WorldDatabase is not connected.")
        return self._conn

    async def load_or_init_meta(
        self,
        default_time_scale: float = 24.0,
        map_width: int = 32,
        map_height: int = 32,
        coord_offset: tuple[int, int] = (0, 0),
    ) -> tuple[PersistedWorldMeta, bool]:
        cursor = await self.conn.execute("SELECT * FROM world_meta WHERE id = 1")
        row = await cursor.fetchone()
        if row is not None:
            return (
                PersistedWorldMeta(
                    current_tick=int(row["current_tick"]),
                    world_time_minutes=float(row["world_time_minutes"]),
                    time_scale=float(row["time_scale"]),
                    paused=bool(row["paused"]),
                    last_wall_clock_utc=str(row["last_wall_clock_utc"]),
                ),
                True,
            )

        now_utc = datetime.now(timezone.utc).isoformat()
        meta = PersistedWorldMeta(
            current_tick=0,
            world_time_minutes=480.0,
            time_scale=default_time_scale,
            paused=False,
            last_wall_clock_utc=now_utc,
        )
        await self.conn.execute(
            """
            INSERT INTO world_meta (
                id, current_tick, world_time_minutes, time_scale, paused,
                last_wall_clock_utc, map_width, map_height, coord_offset_x, coord_offset_y
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                meta.current_tick,
                meta.world_time_minutes,
                meta.time_scale,
                int(meta.paused),
                meta.last_wall_clock_utc,
                map_width,
                map_height,
                coord_offset[0],
                coord_offset[1],
            ),
        )
        await self.conn.commit()
        return meta, False

    async def migrate_legacy_coordinates_if_needed(
        self,
        target_width: int,
        target_height: int,
        legacy_offset: tuple[int, int],
    ) -> bool:
        """
        One-time migration shifting a legacy 32x32 save into a larger chunked region
        using its legacy_offset (e.g., (112, 112) for 256x256 Ashbrook Vale).
        """
        ox, oy = legacy_offset
        if (ox == 0 and oy == 0) or (target_width <= 32 and target_height <= 32):
            return False

        cursor = await self.conn.execute(
            "SELECT map_width, map_height, coord_offset_x, coord_offset_y FROM world_meta WHERE id = 1"
        )
        row = await cursor.fetchone()
        if row is None:
            return False
        cur_w = int(row["map_width"])
        cur_h = int(row["map_height"])
        cur_ox = int(row["coord_offset_x"])
        cur_oy = int(row["coord_offset_y"])

        if cur_w > 32 or cur_h > 32 or cur_ox != 0 or cur_oy != 0:
            return False

        # Shift entities and any embedded custom NPC coordinates / stale paths
        ent_cursor = await self.conn.execute("SELECT id, tile_x, tile_y, active_task_json, travel_state_json FROM entities")
        ent_rows = await ent_cursor.fetchall()
        for er in ent_rows:
            nx = int(er["tile_x"]) + ox
            ny = int(er["tile_y"]) + oy
            active_task = json.loads(er["active_task_json"] or "{}")
            npc_def = active_task.get("npc_def")
            if isinstance(npc_def, dict):
                if "x" in npc_def:
                    npc_def["x"] = int(npc_def["x"]) + ox
                if "y" in npc_def:
                    npc_def["y"] = int(npc_def["y"]) + oy
                if isinstance(npc_def.get("patrol_points"), list):
                    npc_def["patrol_points"] = [
                        [int(pt[0]) + ox, int(pt[1]) + oy]
                        for pt in npc_def["patrol_points"]
                        if isinstance(pt, list) and len(pt) == 2
                    ]
            travel_state = json.loads(er["travel_state_json"] or "{}")
            if "path" in travel_state:
                travel_state["path"] = []
            await self.conn.execute(
                """
                UPDATE entities
                SET tile_x = ?, tile_y = ?, active_task_json = ?, travel_state_json = ?
                WHERE id = ?
                """,
                (nx, ny, json.dumps(active_task), json.dumps(travel_state), str(er["id"])),
            )

        await self.conn.execute(
            "UPDATE ground_loot SET tile_x = tile_x + ?, tile_y = tile_y + ?",
            (ox, oy),
        )
        await self.conn.execute(
            "UPDATE custom_world_objects SET tile_x = tile_x + ?, tile_y = tile_y + ?",
            (ox, oy),
        )
        await self.conn.execute(
            "UPDATE planted_trees SET tile_x = tile_x + ?, tile_y = tile_y + ?",
            (ox, oy),
        )
        await self.conn.execute(
            "UPDATE structures SET tile_x = tile_x + ?, tile_y = tile_y + ?",
            (ox, oy),
        )
        await self.conn.execute(
            """
            UPDATE world_meta
            SET map_width = ?, map_height = ?, coord_offset_x = ?, coord_offset_y = ?
            WHERE id = 1
            """,
            (target_width, target_height, ox, oy),
        )
        await self.conn.commit()
        return True

    async def load_entities(self) -> list[PersistedEntity]:
        cursor = await self.conn.execute("SELECT * FROM entities")
        rows = await cursor.fetchall()
        return [
            PersistedEntity(
                id=str(row["id"]),
                kind=str(row["kind"]),
                name=str(row["name"]),
                mortality_mode=str(row["mortality_mode"]),
                arrival_group_id=row["arrival_group_id"],
                tile_x=int(row["tile_x"]),
                tile_y=int(row["tile_y"]),
                facing=str(row["facing"]),
                processing_tier=str(row["processing_tier"]),
                hp=int(row["hp"]),
                max_hp=int(row["max_hp"]),
                coins=int(row["coins"]),
                activity=str(row["activity"]),
                active_task=json.loads(row["active_task_json"] or "{}"),
                travel_state=json.loads(row["travel_state_json"] or "{}"),
            )
            for row in rows
        ]

    async def load_skills(self) -> dict[str, dict[str, tuple[int, int]]]:
        cursor = await self.conn.execute("SELECT entity_id, skill, xp, level FROM entity_skills")
        rows = await cursor.fetchall()
        out: dict[str, dict[str, tuple[int, int]]] = {}
        for row in rows:
            out.setdefault(str(row["entity_id"]), {})[str(row["skill"])] = (
                int(row["xp"]),
                int(row["level"]),
            )
        return out

    async def load_items(self) -> dict[str, list[PersistedItem]]:
        cursor = await self.conn.execute(
            "SELECT entity_id, location, slot_key, item_id, quantity FROM inventory_items ORDER BY id ASC"
        )
        rows = await cursor.fetchall()
        out: dict[str, list[PersistedItem]] = {}
        for row in rows:
            item = PersistedItem(
                entity_id=str(row["entity_id"]),
                location=str(row["location"]),
                slot_key=str(row["slot_key"]),
                item_id=str(row["item_id"]),
                quantity=int(row["quantity"]),
            )
            out.setdefault(item.entity_id, []).append(item)
        return out

    async def load_resources(self) -> dict[str, PersistedResourceState]:
        cursor = await self.conn.execute("SELECT object_id, depleted, respawn_at_tick FROM world_resources")
        rows = await cursor.fetchall()
        return {
            str(row["object_id"]): PersistedResourceState(
                object_id=str(row["object_id"]),
                depleted=bool(row["depleted"]),
                respawn_at_tick=int(row["respawn_at_tick"]),
            )
            for row in rows
        }

    async def load_inhabitant_stats(self) -> dict[str, dict[str, int]]:
        cursor = await self.conn.execute("SELECT entity_id, stat_key, value FROM inhabitant_stats")
        rows = await cursor.fetchall()
        out: dict[str, dict[str, int]] = {}
        for row in rows:
            out.setdefault(str(row["entity_id"]), {})[str(row["stat_key"])] = int(row["value"])
        return out

    async def load_ground_loot(self) -> list[PersistedGroundLoot]:
        cursor = await self.conn.execute("SELECT * FROM ground_loot")
        rows = await cursor.fetchall()
        return [
            PersistedGroundLoot(
                id=str(row["id"]),
                tile_x=int(row["tile_x"]),
                tile_y=int(row["tile_y"]),
                item_id=str(row["item_id"]),
                quantity=int(row["quantity"]),
                exclusive_entity_id=row["exclusive_entity_id"],
                public_at_tick=int(row["public_at_tick"]),
                despawn_at_tick=int(row["despawn_at_tick"]),
                source_kind=str(row["source_kind"]),
                qc_tag=row["qc_tag"] if "qc_tag" in row.keys() else None,
            )
            for row in rows
        ]

    async def load_planted_trees(self) -> list[PersistedPlantedTree]:
        cursor = await self.conn.execute("SELECT * FROM planted_trees")
        rows = await cursor.fetchall()
        return [
            PersistedPlantedTree(
                id=str(row["id"]),
                owner_id=str(row["owner_id"]),
                seed_item_id=str(row["seed_item_id"]),
                tree_kind=str(row["tree_kind"]),
                growth_type=str(row["growth_type"]),
                tile_x=int(row["tile_x"]),
                tile_y=int(row["tile_y"]),
                planted_at_tick=int(row["planted_at_tick"]),
                mature_at_tick=int(row["mature_at_tick"]),
                stage=str(row["stage"]),
                health_checked=bool(row["health_checked"]),
                remaining_yield=int(row["remaining_yield"]),
                max_yield=int(row["max_yield"]),
            )
            for row in rows
        ]

    async def load_structures(self) -> list[PersistedStructure]:
        cursor = await self.conn.execute("SELECT * FROM structures")
        rows = await cursor.fetchall()
        st_cur = await self.conn.execute("SELECT structure_id, item_id, quantity FROM structure_storage")
        storage_map: dict[str, dict[str, int]] = {}
        for sr in await st_cur.fetchall():
            storage_map.setdefault(str(sr["structure_id"]), {})[str(sr["item_id"])] = int(sr["quantity"])
        return [
            PersistedStructure(
                id=str(row["id"]),
                blueprint_id=str(row["blueprint_id"]),
                owner_id=str(row["owner_id"]),
                co_owners=list(json.loads(row["co_owners_json"] or "[]")),
                tile_x=int(row["tile_x"]),
                tile_y=int(row["tile_y"]),
                width=int(row["width"]),
                height=int(row["height"]),
                state=str(row["state"]),
                hp=int(row["hp"]),
                max_hp=int(row["max_hp"]),
                work_done=int(row["work_done"]),
                work_required=int(row["work_required"]),
                materials_delivered={
                    str(k): int(v) for k, v in json.loads(row["materials_delivered_json"] or "{}").items()
                },
                contributors={
                    str(k): int(v) for k, v in json.loads(row["contributors_json"] or "{}").items()
                },
                created_tick=int(row["created_tick"]),
                last_worked_tick=int(row["last_worked_tick"]),
                decay_at_tick=int(row["decay_at_tick"]),
                storage=storage_map.get(str(row["id"]), {}),
            )
            for row in rows
        ]

    async def load_settlements(self) -> list[PersistedSettlement]:
        cursor = await self.conn.execute("SELECT * FROM settlements")
        rows = await cursor.fetchall()
        return [
            PersistedSettlement(
                id=str(row["id"]),
                hall_structure_id=str(row["hall_structure_id"]),
                name=str(row["name"]),
                founder_id=str(row["founder_id"]),
                member_ids=list(json.loads(row["member_ids_json"] or "[]")),
                center_x=int(row["center_x"]),
                center_y=int(row["center_y"]),
                claim_radius=int(row["claim_radius"]),
                created_tick=int(row["created_tick"]),
            )
            for row in rows
        ]

    async def load_market_orders(self) -> list[PersistedMarketOrder]:
        cursor = await self.conn.execute("SELECT * FROM market_orders ORDER BY created_tick ASC")
        rows = await cursor.fetchall()
        return [
            PersistedMarketOrder(
                id=str(row["id"]),
                seller_id=str(row["seller_id"]),
                seller_name=str(row["seller_name"]),
                item_id=str(row["item_id"]),
                quantity=int(row["quantity"]),
                price_per_unit=int(row["price_per_unit"]),
                created_tick=int(row["created_tick"]),
                expires_at_tick=int(row["expires_at_tick"]),
            )
            for row in rows
        ]

    async def load_world_notes(self) -> list[PersistedWorldNote]:
        cursor = await self.conn.execute("SELECT * FROM world_notes ORDER BY created_tick ASC")
        rows = await cursor.fetchall()
        return [
            PersistedWorldNote(
                id=str(row["id"]),
                author_id=str(row["author_id"]),
                author_name=str(row["author_name"]),
                title=str(row["title"]),
                body=str(row["body"]),
                tile_x=int(row["tile_x"]),
                tile_y=int(row["tile_y"]),
                created_tick=int(row["created_tick"]),
                read_count=int(row["read_count"]),
            )
            for row in rows
        ]

    async def delete_entity(self, entity_id: str) -> None:
        await self.conn.execute("DELETE FROM entities WHERE id = ?", (entity_id,))
        await self.conn.commit()

    async def load_recent_events(self, limit: int = 50) -> list[PersistedEvent]:
        cursor = await self.conn.execute(
            "SELECT * FROM world_events ORDER BY id DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        events = [
            PersistedEvent(
                id=int(row["id"]),
                tick=int(row["tick"]),
                event_type=str(row["event_type"]),
                actor_id=row["actor_id"],
                x=row["x"],
                y=row["y"],
                summary=str(row["summary"]),
                payload=json.loads(row["payload_json"] or "{}"),
                wall_clock_utc=str(row["wall_clock_utc"]),
            )
            for row in rows
        ]
        events.reverse()
        return events

    async def save_checkpoint(
        self,
        meta: PersistedWorldMeta,
        entities: list[PersistedEntity],
        pending_events: list[PersistedEvent],
        skills: list[PersistedSkill] | None = None,
        items: list[PersistedItem] | None = None,
        resources: list[PersistedResourceState] | None = None,
        ground_loot: list[PersistedGroundLoot] | None = None,
        stats: list[PersistedStat] | None = None,
        planted_trees: list[PersistedPlantedTree] | None = None,
        structures: list[PersistedStructure] | None = None,
        settlements: list[PersistedSettlement] | None = None,
        market_orders: list[PersistedMarketOrder] | None = None,
        world_notes: list[PersistedWorldNote] | None = None,
    ) -> list[PersistedEvent]:
        """Atomically persist world clock, entities, skills, stats, items/bank, resources, loot, and events."""
        now_utc = datetime.now(timezone.utc).isoformat()
        meta.last_wall_clock_utc = now_utc

        await self.conn.execute(
            """
            UPDATE world_meta
            SET current_tick = ?, world_time_minutes = ?, time_scale = ?, paused = ?, last_wall_clock_utc = ?
            WHERE id = 1
            """,
            (
                meta.current_tick,
                meta.world_time_minutes,
                meta.time_scale,
                int(meta.paused),
                meta.last_wall_clock_utc,
            ),
        )

        for ent in entities:
            await self.conn.execute(
                """
                INSERT INTO entities (
                    id, kind, name, mortality_mode, arrival_group_id,
                    tile_x, tile_y, facing, processing_tier,
                    hp, max_hp, coins, activity, active_task_json, travel_state_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind = excluded.kind,
                    name = excluded.name,
                    mortality_mode = excluded.mortality_mode,
                    arrival_group_id = excluded.arrival_group_id,
                    tile_x = excluded.tile_x,
                    tile_y = excluded.tile_y,
                    facing = excluded.facing,
                    processing_tier = excluded.processing_tier,
                    hp = excluded.hp,
                    max_hp = excluded.max_hp,
                    coins = excluded.coins,
                    activity = excluded.activity,
                    active_task_json = excluded.active_task_json,
                    travel_state_json = excluded.travel_state_json
                """,
                (
                    ent.id,
                    ent.kind,
                    ent.name,
                    ent.mortality_mode,
                    ent.arrival_group_id,
                    ent.tile_x,
                    ent.tile_y,
                    ent.facing,
                    ent.processing_tier,
                    ent.hp,
                    ent.max_hp,
                    ent.coins,
                    ent.activity,
                    json.dumps(ent.active_task),
                    json.dumps(ent.travel_state),
                ),
            )

        if skills is not None:
            for sk in skills:
                await self.conn.execute(
                    """
                    INSERT INTO entity_skills (entity_id, skill, xp, level)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(entity_id, skill) DO UPDATE SET
                        xp = excluded.xp,
                        level = excluded.level
                    """,
                    (sk.entity_id, sk.skill, sk.xp, sk.level),
                )

        if stats is not None:
            for st in stats:
                await self.conn.execute(
                    """
                    INSERT INTO inhabitant_stats (entity_id, stat_key, value)
                    VALUES (?, ?, ?)
                    ON CONFLICT(entity_id, stat_key) DO UPDATE SET
                        value = excluded.value
                    """,
                    (st.entity_id, st.stat_key, st.value),
                )

        if items is not None:
            entity_ids = [e.id for e in entities if e.kind != "npc"]
            for eid in entity_ids:
                await self.conn.execute(
                    "DELETE FROM inventory_items WHERE entity_id = ?", (eid,)
                )
            for it in items:
                await self.conn.execute(
                    """
                    INSERT INTO inventory_items (entity_id, location, slot_key, item_id, quantity)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (it.entity_id, it.location, it.slot_key, it.item_id, it.quantity),
                )

        if resources is not None:
            for res in resources:
                await self.conn.execute(
                    """
                    INSERT INTO world_resources (object_id, depleted, respawn_at_tick)
                    VALUES (?, ?, ?)
                    ON CONFLICT(object_id) DO UPDATE SET
                        depleted = excluded.depleted,
                        respawn_at_tick = excluded.respawn_at_tick
                    """,
                    (res.object_id, int(res.depleted), res.respawn_at_tick),
                )

        if ground_loot is not None:
            await self.conn.execute("DELETE FROM ground_loot")
            for loot in ground_loot:
                await self.conn.execute(
                    """
                    INSERT INTO ground_loot (
                        id, tile_x, tile_y, item_id, quantity,
                        exclusive_entity_id, public_at_tick, despawn_at_tick, source_kind, qc_tag
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        loot.id,
                        loot.tile_x,
                        loot.tile_y,
                        loot.item_id,
                        loot.quantity,
                        loot.exclusive_entity_id,
                        loot.public_at_tick,
                        loot.despawn_at_tick,
                        loot.source_kind,
                        loot.qc_tag,
                    ),
                )

        if planted_trees is not None:
            await self.conn.execute("DELETE FROM planted_trees")
            for pt in planted_trees:
                await self.conn.execute(
                    """
                    INSERT INTO planted_trees (
                        id, owner_id, seed_item_id, tree_kind, growth_type,
                        tile_x, tile_y, planted_at_tick, mature_at_tick,
                        stage, health_checked, remaining_yield, max_yield
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pt.id,
                        pt.owner_id,
                        pt.seed_item_id,
                        pt.tree_kind,
                        pt.growth_type,
                        pt.tile_x,
                        pt.tile_y,
                        pt.planted_at_tick,
                        pt.mature_at_tick,
                        pt.stage,
                        int(pt.health_checked),
                        pt.remaining_yield,
                        pt.max_yield,
                    ),
                )

        if structures is not None:
            await self.conn.execute("DELETE FROM structure_storage")
            await self.conn.execute("DELETE FROM structures")
            for st in structures:
                await self.conn.execute(
                    """
                    INSERT INTO structures (
                        id, blueprint_id, owner_id, co_owners_json,
                        tile_x, tile_y, width, height, state, hp, max_hp,
                        work_done, work_required, materials_delivered_json,
                        contributors_json, created_tick, last_worked_tick, decay_at_tick
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        st.id,
                        st.blueprint_id,
                        st.owner_id,
                        json.dumps(st.co_owners),
                        st.tile_x,
                        st.tile_y,
                        st.width,
                        st.height,
                        st.state,
                        st.hp,
                        st.max_hp,
                        st.work_done,
                        st.work_required,
                        json.dumps(st.materials_delivered),
                        json.dumps(st.contributors),
                        st.created_tick,
                        st.last_worked_tick,
                        st.decay_at_tick,
                    ),
                )
                for iid, qty in st.storage.items():
                    if qty > 0:
                        await self.conn.execute(
                            """
                            INSERT INTO structure_storage (structure_id, item_id, quantity)
                            VALUES (?, ?, ?)
                            """,
                            (st.id, iid, qty),
                        )

        if settlements is not None:
            await self.conn.execute("DELETE FROM settlements")
            for sm in settlements:
                await self.conn.execute(
                    """
                    INSERT INTO settlements (
                        id, hall_structure_id, name, founder_id, member_ids_json,
                        center_x, center_y, claim_radius, created_tick
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sm.id,
                        sm.hall_structure_id,
                        sm.name,
                        sm.founder_id,
                        json.dumps(sm.member_ids),
                        sm.center_x,
                        sm.center_y,
                        sm.claim_radius,
                        sm.created_tick,
                    ),
                )

        if market_orders is not None:
            await self.conn.execute("DELETE FROM market_orders")
            for mo in market_orders:
                await self.conn.execute(
                    """
                    INSERT INTO market_orders (
                        id, seller_id, seller_name, item_id, quantity, price_per_unit,
                        created_tick, expires_at_tick
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mo.id,
                        mo.seller_id,
                        mo.seller_name,
                        mo.item_id,
                        mo.quantity,
                        mo.price_per_unit,
                        mo.created_tick,
                        mo.expires_at_tick,
                    ),
                )

        if world_notes is not None:
            await self.conn.execute("DELETE FROM world_notes")
            for wn in world_notes:
                await self.conn.execute(
                    """
                    INSERT INTO world_notes (
                        id, author_id, author_name, title, body,
                        tile_x, tile_y, created_tick, read_count
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        wn.id,
                        wn.author_id,
                        wn.author_name,
                        wn.title,
                        wn.body,
                        wn.tile_x,
                        wn.tile_y,
                        wn.created_tick,
                        wn.read_count,
                    ),
                )

        saved_events: list[PersistedEvent] = []
        for ev in pending_events:
            cur = await self.conn.execute(
                """
                INSERT INTO world_events (tick, event_type, actor_id, x, y, summary, payload_json, wall_clock_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev.tick,
                    ev.event_type,
                    ev.actor_id,
                    ev.x,
                    ev.y,
                    ev.summary,
                    json.dumps(ev.payload),
                    ev.wall_clock_utc,
                ),
            )
            ev.id = cur.lastrowid
            saved_events.append(ev)

        await self.conn.commit()
        return saved_events

    async def create_snapshot(self, snapshots_dir: Path, label: str = "snapshot") -> dict[str, Any]:
        """Create a consistent SQLite online backup snapshot safe for WAL mode."""
        clean_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label.strip()).strip("_")[:48] or "snapshot"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        filename = f"{stamp}_{clean_label}.db"
        snapshot_path = snapshots_dir / filename

        await self.conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        await self.conn.commit()
        await asyncio.to_thread(_sqlite_backup_sync, self.db_path, snapshot_path)

        stat = snapshot_path.stat()
        tick = await asyncio.to_thread(_read_snapshot_tick_sync, snapshot_path)
        return {
            "name": clean_label,
            "filename": filename,
            "created_at_utc": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            "size_bytes": stat.st_size,
            "tick": tick,
        }

    def list_snapshots(self, snapshots_dir: Path) -> list[dict[str, Any]]:
        if not snapshots_dir.exists():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(snapshots_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True):
            stat = path.stat()
            parts = path.stem.split("_", 3)
            display_name = parts[3] if len(parts) >= 4 else path.stem
            entries.append(
                {
                    "name": display_name,
                    "filename": path.name,
                    "created_at_utc": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                    "size_bytes": stat.st_size,
                    "tick": _read_snapshot_tick_sync(path),
                }
            )
        return entries

    async def restore_snapshot(self, snapshot_path: Path) -> None:
        """Close active WAL connection, atomically restore snapshot via SQLite backup API, and reconnect."""
        if not snapshot_path.exists():
            raise FileNotFoundError(f"Snapshot '{snapshot_path.name}' does not exist.")
        await self.close()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.db_path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()
        await asyncio.to_thread(_sqlite_backup_sync, snapshot_path, self.db_path)
        await self.connect()

    # ------------------------------------------------------------------
    # Stage 3: Strictly Per-Agent Epistemic Persistence (§8, §10)
    # ------------------------------------------------------------------
    async def save_arrival_group(
        self,
        group_id: str,
        created_tick: int,
        arrival_day: int,
        arrival_location: str,
        member_ids: list[str],
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO arrival_groups (id, created_tick, arrival_day, arrival_location, member_ids_json)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET member_ids_json = excluded.member_ids_json
            """,
            (group_id, created_tick, arrival_day, arrival_location, json.dumps(member_ids)),
        )
        await self.conn.commit()

    async def upsert_agent_profile(
        self,
        entity_id: str,
        traits: dict[str, float],
        arrival_history: dict[str, Any],
        last_decision_tick: int = 0,
        last_reflection_tick: int = 0,
        last_thought: str = "",
        last_dialogue: str = "",
        decision_count: int = 0,
        llm_provider_used: str = "mock",
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO agent_profiles (
                entity_id, traits_json, arrival_history_json,
                last_decision_tick, last_reflection_tick,
                last_thought, last_dialogue, decision_count, llm_provider_used
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_id) DO UPDATE SET
                traits_json = excluded.traits_json,
                arrival_history_json = excluded.arrival_history_json,
                last_decision_tick = excluded.last_decision_tick,
                last_reflection_tick = excluded.last_reflection_tick,
                last_thought = excluded.last_thought,
                last_dialogue = excluded.last_dialogue,
                decision_count = excluded.decision_count,
                llm_provider_used = excluded.llm_provider_used
            """,
            (
                entity_id,
                json.dumps(traits),
                json.dumps(arrival_history),
                last_decision_tick,
                last_reflection_tick,
                last_thought,
                last_dialogue,
                decision_count,
                llm_provider_used,
            ),
        )
        await self.conn.commit()

    async def load_agent_profiles(self) -> dict[str, dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM agent_profiles")
        rows = await cursor.fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            out[str(row["entity_id"])] = {
                "entity_id": str(row["entity_id"]),
                "traits": json.loads(row["traits_json"] or "{}"),
                "arrival_history": json.loads(row["arrival_history_json"] or "{}"),
                "last_decision_tick": int(row["last_decision_tick"]),
                "last_reflection_tick": int(row["last_reflection_tick"]),
                "last_thought": str(row["last_thought"]),
                "last_dialogue": str(row["last_dialogue"]),
                "decision_count": int(row["decision_count"]),
                "llm_provider_used": str(row["llm_provider_used"]),
            }
        return out

    async def add_agent_goal(
        self,
        agent_id: str,
        title: str,
        priority: int,
        tick: int,
        status: str = "active",
    ) -> int:
        cur = await self.conn.execute(
            """
            INSERT INTO agent_goals (agent_id, title, status, priority, created_tick, updated_tick)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (agent_id, title, status, priority, tick, tick),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def update_agent_goal_status(
        self, agent_id: str, goal_id: int, status: str, tick: int
    ) -> None:
        await self.conn.execute(
            """
            UPDATE agent_goals SET status = ?, updated_tick = ?
            WHERE id = ? AND agent_id = ?
            """,
            (status, tick, goal_id, agent_id),
        )
        await self.conn.commit()

    async def load_agent_goals(
        self, agent_id: str, active_only: bool = False
    ) -> list[dict[str, Any]]:
        if active_only:
            cursor = await self.conn.execute(
                """
                SELECT * FROM agent_goals
                WHERE agent_id = ? AND status = 'active'
                ORDER BY priority DESC, updated_tick DESC
                """,
                (agent_id,),
            )
        else:
            cursor = await self.conn.execute(
                """
                SELECT * FROM agent_goals
                WHERE agent_id = ?
                ORDER BY status ASC, priority DESC, updated_tick DESC
                LIMIT 25
                """,
                (agent_id,),
            )
        rows = await cursor.fetchall()
        return [
            {
                "id": int(r["id"]),
                "agent_id": str(r["agent_id"]),
                "title": str(r["title"]),
                "status": str(r["status"]),
                "priority": int(r["priority"]),
                "created_tick": int(r["created_tick"]),
                "updated_tick": int(r["updated_tick"]),
            }
            for r in rows
        ]

    async def add_agent_memory(
        self,
        agent_id: str,
        sim_tick: int,
        category: str,
        summary: str,
        importance: float,
        valence: float,
        embedding_bytes: bytes | None,
    ) -> int:
        cur = await self.conn.execute(
            """
            INSERT INTO agent_memories (
                agent_id, sim_tick, category, summary, importance, valence, embedding_f32
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (agent_id, sim_tick, category, summary, importance, valence, embedding_bytes),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def load_agent_memories(
        self, agent_id: str, limit: int = 80
    ) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            """
            SELECT * FROM agent_memories
            WHERE agent_id = ?
            ORDER BY sim_tick DESC, id DESC
            LIMIT ?
            """,
            (agent_id, limit),
        )
        rows = await cursor.fetchall()
        return [
            {
                "id": int(r["id"]),
                "agent_id": str(r["agent_id"]),
                "sim_tick": int(r["sim_tick"]),
                "category": str(r["category"]),
                "summary": str(r["summary"]),
                "importance": float(r["importance"]),
                "valence": float(r["valence"]),
                "embedding_f32": r["embedding_f32"],
            }
            for r in rows
        ]

    async def upsert_agent_knowledge(
        self,
        agent_id: str,
        category: str,
        subject_key: str,
        statement: str,
        last_verified_tick: int,
        source_agent_id: str | None = None,
        confidence: float = 1.0,
        hops: int = 0,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO agent_knowledge (
                agent_id, category, subject_key, statement,
                source_agent_id, confidence, hops, last_verified_tick
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_id, category, subject_key) DO UPDATE SET
                statement = excluded.statement,
                source_agent_id = excluded.source_agent_id,
                confidence = excluded.confidence,
                hops = excluded.hops,
                last_verified_tick = excluded.last_verified_tick
            """,
            (
                agent_id,
                category,
                subject_key,
                statement,
                source_agent_id,
                confidence,
                hops,
                last_verified_tick,
            ),
        )
        await self.conn.commit()

    async def load_agent_knowledge(
        self, agent_id: str, category: str | None = None
    ) -> list[dict[str, Any]]:
        if category is not None:
            cursor = await self.conn.execute(
                """
                SELECT * FROM agent_knowledge
                WHERE agent_id = ? AND category = ?
                ORDER BY last_verified_tick DESC, id DESC
                """,
                (agent_id, category),
            )
        else:
            cursor = await self.conn.execute(
                """
                SELECT * FROM agent_knowledge
                WHERE agent_id = ?
                ORDER BY category ASC, last_verified_tick DESC, id DESC
                """,
                (agent_id,),
            )
        rows = await cursor.fetchall()
        return [
            {
                "id": int(r["id"]),
                "agent_id": str(r["agent_id"]),
                "category": str(r["category"]),
                "subject_key": str(r["subject_key"]),
                "statement": str(r["statement"]),
                "source_agent_id": r["source_agent_id"],
                "confidence": float(r["confidence"]),
                "hops": int(r["hops"]),
                "last_verified_tick": int(r["last_verified_tick"]),
            }
            for r in rows
        ]

    async def upsert_agent_relationship(
        self,
        agent_id: str,
        target_entity_id: str,
        target_name: str,
        first_met_tick: int,
        last_interaction_tick: int,
        interaction_count: int,
        familiarity: float,
        trust: float,
        affinity: float,
        known_facts: list[str],
        recent_notes: list[str],
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO agent_relationships (
                agent_id, target_entity_id, target_name,
                first_met_tick, last_interaction_tick, interaction_count,
                familiarity, trust, affinity, known_facts_json, recent_notes_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_id, target_entity_id) DO UPDATE SET
                target_name = excluded.target_name,
                last_interaction_tick = excluded.last_interaction_tick,
                interaction_count = excluded.interaction_count,
                familiarity = excluded.familiarity,
                trust = excluded.trust,
                affinity = excluded.affinity,
                known_facts_json = excluded.known_facts_json,
                recent_notes_json = excluded.recent_notes_json
            """,
            (
                agent_id,
                target_entity_id,
                target_name,
                first_met_tick,
                last_interaction_tick,
                interaction_count,
                familiarity,
                trust,
                affinity,
                json.dumps(known_facts[-10:]),
                json.dumps(recent_notes[-10:]),
            ),
        )
        await self.conn.commit()

    async def load_agent_relationships(self, agent_id: str) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            """
            SELECT * FROM agent_relationships
            WHERE agent_id = ?
            ORDER BY last_interaction_tick DESC
            """,
            (agent_id,),
        )
        rows = await cursor.fetchall()
        return [
            {
                "agent_id": str(r["agent_id"]),
                "target_entity_id": str(r["target_entity_id"]),
                "target_name": str(r["target_name"]),
                "first_met_tick": int(r["first_met_tick"]),
                "last_interaction_tick": int(r["last_interaction_tick"]),
                "interaction_count": int(r["interaction_count"]),
                "familiarity": float(r["familiarity"]),
                "trust": float(r["trust"]),
                "affinity": float(r["affinity"]),
                "known_facts": json.loads(r["known_facts_json"] or "[]"),
                "recent_notes": json.loads(r["recent_notes_json"] or "[]"),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Dynamic World Assets & Custom Item Forge Persistence
    # ------------------------------------------------------------------
    async def upsert_custom_world_object(
        self,
        *,
        obj_id: str,
        kind: str,
        name: str,
        x: int,
        y: int,
        blocks_movement: bool = True,
        interact_range: int = 1,
        tags: list[str] | None = None,
        description: str = "",
        interact_message: str = "",
        removed: bool = False,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO custom_world_objects (
                id, kind, name, tile_x, tile_y, blocks_movement, interact_range,
                tags_json, description, interact_message, removed
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                kind = excluded.kind,
                name = excluded.name,
                tile_x = excluded.tile_x,
                tile_y = excluded.tile_y,
                blocks_movement = excluded.blocks_movement,
                interact_range = excluded.interact_range,
                tags_json = excluded.tags_json,
                description = excluded.description,
                interact_message = excluded.interact_message,
                removed = excluded.removed
            """,
            (
                obj_id,
                kind,
                name,
                x,
                y,
                1 if blocks_movement else 0,
                interact_range,
                json.dumps(tags or []),
                description,
                interact_message,
                1 if removed else 0,
            ),
        )
        await self.conn.commit()

    async def delete_custom_world_object(self, obj_id: str) -> None:
        await self.conn.execute("DELETE FROM custom_world_objects WHERE id = ?", (obj_id,))
        await self.conn.commit()

    async def load_custom_world_objects(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM custom_world_objects")
        rows = await cursor.fetchall()
        return [
            {
                "id": str(r["id"]),
                "kind": str(r["kind"]),
                "name": str(r["name"]),
                "x": int(r["tile_x"]),
                "y": int(r["tile_y"]),
                "blocks_movement": bool(r["blocks_movement"]),
                "interact_range": int(r["interact_range"]),
                "tags": json.loads(r["tags_json"] or "[]"),
                "description": str(r["description"]),
                "interact_message": str(r["interact_message"]),
                "removed": bool(r["removed"]),
            }
            for r in rows
        ]

    async def upsert_custom_item(
        self, item_id: str, item_info: dict[str, Any], removed: bool = False
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO custom_items (id, item_json, removed)
            VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                item_json = excluded.item_json,
                removed = excluded.removed
            """,
            (item_id, json.dumps(item_info), 1 if removed else 0),
        )
        await self.conn.commit()

    async def delete_custom_item(self, item_id: str) -> None:
        await self.conn.execute("DELETE FROM custom_items WHERE id = ?", (item_id,))
        await self.conn.commit()

    async def load_custom_items(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM custom_items")
        rows = await cursor.fetchall()
        return [
            {
                "id": str(r["id"]),
                "item": json.loads(r["item_json"] or "{}"),
                "removed": bool(r["removed"]),
            }
            for r in rows
        ]

    async def upsert_custom_asset_type(
        self, kind: str, asset_info: dict[str, Any], removed: bool = False
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO custom_asset_types (id, asset_json, removed)
            VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                asset_json = excluded.asset_json,
                removed = excluded.removed
            """,
            (kind, json.dumps(asset_info), 1 if removed else 0),
        )
        await self.conn.commit()

    async def delete_custom_asset_type(self, kind: str) -> None:
        await self.conn.execute("DELETE FROM custom_asset_types WHERE id = ?", (kind,))
        await self.conn.commit()

    async def load_custom_asset_types(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM custom_asset_types")
        rows = await cursor.fetchall()
        return [
            {
                "id": str(r["id"]),
                "asset": json.loads(r["asset_json"] or "{}"),
                "removed": bool(r["removed"]),
            }
            for r in rows
        ]

    async def upsert_custom_npc_type(
        self, type_id: str, npc_type_info: dict[str, Any], removed: bool = False
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO custom_npc_types (id, npc_type_json, removed)
            VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                npc_type_json = excluded.npc_type_json,
                removed = excluded.removed
            """,
            (type_id, json.dumps(npc_type_info), 1 if removed else 0),
        )
        await self.conn.commit()

    async def delete_custom_npc_type(self, type_id: str) -> None:
        await self.conn.execute("DELETE FROM custom_npc_types WHERE id = ?", (type_id,))
        await self.conn.commit()

    async def load_custom_npc_types(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM custom_npc_types")
        rows = await cursor.fetchall()
        return [
            {
                "id": str(r["id"]),
                "npc_type": json.loads(r["npc_type_json"] or "{}"),
                "removed": bool(r["removed"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Stage 4B.5: Sprite Assignments, Shopkeeper Stock & Notice Board MOTD
    # ------------------------------------------------------------------
    async def upsert_sprite_assignment(
        self,
        target_kind: str,
        target_id: str,
        data_url: str,
        archetype: str = "",
        primary_color: str = "#ef4444",
        secondary_color: str = "#f59e0b",
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO sprite_assignments (
                target_kind, target_id, data_url, archetype, primary_color, secondary_color
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(target_kind, target_id) DO UPDATE SET
                data_url = excluded.data_url,
                archetype = excluded.archetype,
                primary_color = excluded.primary_color,
                secondary_color = excluded.secondary_color
            """,
            (target_kind, target_id, data_url, archetype, primary_color, secondary_color),
        )
        await self.conn.commit()

    async def delete_sprite_assignment(self, target_kind: str, target_id: str) -> None:
        await self.conn.execute(
            "DELETE FROM sprite_assignments WHERE target_kind = ? AND target_id = ?",
            (target_kind, target_id),
        )
        await self.conn.commit()

    async def load_sprite_assignments(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM sprite_assignments ORDER BY target_kind, target_id")
        rows = await cursor.fetchall()
        return [
            {
                "target_kind": str(r["target_kind"]),
                "target_id": str(r["target_id"]),
                "data_url": str(r["data_url"]),
                "archetype": str(r["archetype"]),
                "primary_color": str(r["primary_color"]),
                "secondary_color": str(r["secondary_color"]),
            }
            for r in rows
        ]

    async def upsert_shop_stock(
        self,
        shop_id: str,
        shop_name: str,
        item_id: str,
        buy_price: int,
        sell_price: int,
        quantity: int,
        max_quantity: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO shop_stock (
                shop_id, shop_name, item_id, buy_price, sell_price, quantity, max_quantity
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shop_id, item_id) DO UPDATE SET
                shop_name = excluded.shop_name,
                buy_price = excluded.buy_price,
                sell_price = excluded.sell_price,
                quantity = excluded.quantity,
                max_quantity = excluded.max_quantity
            """,
            (shop_id, shop_name, item_id, buy_price, sell_price, quantity, max_quantity),
        )
        await self.conn.commit()

    async def delete_shop_stock(self, shop_id: str, item_id: str) -> None:
        await self.conn.execute(
            "DELETE FROM shop_stock WHERE shop_id = ? AND item_id = ?",
            (shop_id, item_id),
        )
        await self.conn.commit()

    async def load_shop_stock(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM shop_stock ORDER BY shop_id, item_id")
        rows = await cursor.fetchall()
        return [
            {
                "shop_id": str(r["shop_id"]),
                "shop_name": str(r["shop_name"]),
                "item_id": str(r["item_id"]),
                "buy_price": int(r["buy_price"]),
                "sell_price": int(r["sell_price"]),
                "quantity": int(r["quantity"]),
                "max_quantity": int(r["max_quantity"]),
            }
            for r in rows
        ]

    async def upsert_notice_motd(
        self,
        message: str,
        author: str,
        updated_tick: int,
        urgent: bool = False,
        notice_id: int = 0,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO notice_board_motd (id, message, author, updated_tick, urgent, notice_id)
            VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                message = excluded.message,
                author = excluded.author,
                updated_tick = excluded.updated_tick,
                urgent = excluded.urgent,
                notice_id = excluded.notice_id
            """,
            (message, author, updated_tick, 1 if urgent else 0, int(notice_id)),
        )
        await self.conn.commit()

    async def load_notice_motd(self) -> dict[str, Any]:
        cursor = await self.conn.execute("SELECT * FROM notice_board_motd WHERE id = 1")
        row = await cursor.fetchone()
        if row is None:
            return {"message": "", "author": "Town Crier", "updated_tick": 0, "urgent": False, "notice_id": 0}
        return {
            "message": str(row["message"]),
            "author": str(row["author"]),
            "updated_tick": int(row["updated_tick"]),
            "urgent": bool(row["urgent"]) if "urgent" in row.keys() else False,
            "notice_id": int(row["notice_id"]) if "notice_id" in row.keys() else 0,
        }

    # ------------------------------------------------------------------
    # Named Map Areas & World Wish List / Bottleneck Alerts
    # ------------------------------------------------------------------
    async def upsert_named_area(
        self,
        area_id: str,
        name: str,
        x: int,
        y: int,
        radius: int = 14,
        description: str = "",
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO named_areas (id, name, x, y, radius, description)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                x = excluded.x,
                y = excluded.y,
                radius = excluded.radius,
                description = excluded.description
            """,
            (area_id, name, int(x), int(y), int(radius), description),
        )
        await self.conn.commit()

    async def delete_named_area(self, area_id: str) -> None:
        await self.conn.execute("DELETE FROM named_areas WHERE id = ?", (area_id,))
        await self.conn.commit()

    async def load_named_areas(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM named_areas ORDER BY name ASC")
        rows = await cursor.fetchall()
        return [
            {
                "id": str(r["id"]),
                "name": str(r["name"]),
                "x": int(r["x"]),
                "y": int(r["y"]),
                "radius": int(r["radius"]),
                "description": str(r["description"]),
            }
            for r in rows
        ]

    async def upsert_wishlist_entry(self, entry: dict[str, Any]) -> None:
        await self.conn.execute(
            """
            INSERT INTO world_wishlist
                (id, category, target_key, title, detail, count, agents_json, first_tick, last_tick, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                detail = excluded.detail,
                count = excluded.count,
                agents_json = excluded.agents_json,
                last_tick = excluded.last_tick,
                status = excluded.status
            """,
            (
                str(entry["id"]),
                str(entry.get("category", "general")),
                str(entry.get("target_key", "")),
                str(entry.get("title", "")),
                str(entry.get("detail", "")),
                int(entry.get("count", 1)),
                json.dumps(list(entry.get("agents") or [])),
                int(entry.get("first_tick", 0)),
                int(entry.get("last_tick", 0)),
                str(entry.get("status", "open")),
            ),
        )
        await self.conn.commit()

    async def delete_wishlist_entry(self, entry_id: str) -> None:
        await self.conn.execute("DELETE FROM world_wishlist WHERE id = ?", (entry_id,))
        await self.conn.commit()

    async def clear_wishlist(self, status: str | None = None) -> None:
        if status:
            await self.conn.execute("DELETE FROM world_wishlist WHERE status = ?", (status,))
        else:
            await self.conn.execute("DELETE FROM world_wishlist")
        await self.conn.commit()

    async def load_wishlist(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM world_wishlist ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, count DESC, last_tick DESC"
        )
        rows = await cursor.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                agents = json.loads(str(r["agents_json"] or "[]"))
                if not isinstance(agents, list):
                    agents = []
            except Exception:
                agents = []
            out.append(
                {
                    "id": str(r["id"]),
                    "category": str(r["category"]),
                    "target_key": str(r["target_key"]),
                    "title": str(r["title"]),
                    "detail": str(r["detail"]),
                    "count": int(r["count"]),
                    "agents": agents,
                    "first_tick": int(r["first_tick"]),
                    "last_tick": int(r["last_tick"]),
                    "status": str(r["status"]),
                }
            )
        return out

    # ------------------------------------------------------------------
    # Stage 4C: Custom Construction Structure Blueprints (Admin QC)
    # ------------------------------------------------------------------
    async def upsert_custom_structure(
        self, bp_id: str, blueprint_info: dict[str, Any], removed: bool = False
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO custom_structures (id, blueprint_json, removed)
            VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                blueprint_json = excluded.blueprint_json,
                removed = excluded.removed
            """,
            (bp_id, json.dumps(blueprint_info), 1 if removed else 0),
        )
        await self.conn.commit()

    async def delete_custom_structure(self, bp_id: str) -> None:
        await self.conn.execute("DELETE FROM custom_structures WHERE id = ?", (bp_id,))
        await self.conn.commit()

    async def load_custom_structures(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM custom_structures")
        rows = await cursor.fetchall()
        return [
            {
                "id": str(r["id"]),
                "blueprint": json.loads(r["blueprint_json"] or "{}"),
                "removed": bool(r["removed"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Stage 5: Custom Crafting / Cooking / Smithing Recipes (Admin QC)
    # ------------------------------------------------------------------
    async def upsert_custom_recipe(
        self, rid: str, recipe_info: dict[str, Any], removed: bool = False
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO custom_recipes (id, recipe_json, removed)
            VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                recipe_json = excluded.recipe_json,
                removed = excluded.removed
            """,
            (rid, json.dumps(recipe_info), 1 if removed else 0),
        )
        await self.conn.commit()

    async def delete_custom_recipe(self, rid: str) -> None:
        await self.conn.execute("DELETE FROM custom_recipes WHERE id = ?", (rid,))
        await self.conn.commit()

    async def load_custom_recipes(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM custom_recipes")
        rows = await cursor.fetchall()
        return [
            {
                "id": str(r["id"]),
                "recipe": json.loads(r["recipe_json"] or "{}"),
                "removed": bool(r["removed"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Persistent Terrain Painter Overrides
    # ------------------------------------------------------------------
    async def upsert_terrain_overrides(self, tiles: list[tuple[int, int, str]]) -> None:
        if not tiles:
            return
        await self.conn.executemany(
            """
            INSERT INTO terrain_overrides (tile_x, tile_y, tile_code)
            VALUES (?, ?, ?)
            ON CONFLICT(tile_x, tile_y) DO UPDATE SET
                tile_code = excluded.tile_code
            """,
            tiles,
        )
        await self.conn.commit()

    async def load_terrain_overrides(self) -> list[tuple[int, int, str]]:
        cursor = await self.conn.execute("SELECT tile_x, tile_y, tile_code FROM terrain_overrides")
        rows = await cursor.fetchall()
        return [(int(r["tile_x"]), int(r["tile_y"]), str(r["tile_code"])) for r in rows]

    async def clear_terrain_overrides(self) -> None:
        await self.conn.execute("DELETE FROM terrain_overrides")
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Persistent Admin Settings & Snapshot Retention Pruning
    # ------------------------------------------------------------------
    async def get_admin_setting(self, key: str, default: str = "") -> str:
        cursor = await self.conn.execute(
            "SELECT value FROM admin_settings WHERE key = ?",
            (key,),
        )
        row = await cursor.fetchone()
        return str(row["value"]) if row is not None else default

    async def set_admin_setting(self, key: str, value: str) -> None:
        await self.conn.execute(
            """
            INSERT INTO admin_settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )
        await self.conn.commit()

    def prune_snapshots(self, snapshots_dir: Path, max_keep: int) -> list[str]:
        """Delete oldest .db snapshot files beyond max_keep and return removed filenames."""
        keep = max(1, int(max_keep))
        snaps = self.list_snapshots(snapshots_dir)
        if len(snaps) <= keep:
            return []
        # list_snapshots returns newest-first
        to_delete = snaps[keep:]
        removed: list[str] = []
        for meta in to_delete:
            fname = str(meta.get("filename", ""))
            if not fname:
                continue
            target = (snapshots_dir / fname).resolve()
            if target.parent == snapshots_dir.resolve() and target.suffix == ".db" and target.is_file():
                try:
                    target.unlink()
                    removed.append(fname)
                except OSError:
                    pass
        return removed

    # ------------------------------------------------------------------
    # Simulation Timeline Reset (Keep Built World) & Factory Reset
    # ------------------------------------------------------------------
    async def reset_simulation_keep_world(self) -> None:
        """Reset tick/day to Day 1 and clear agents/memories/loot/events while keeping all world edits."""
        for tbl in (
            "entity_skills",
            "inhabitant_stats",
            "inventory_items",
            "world_resources",
            "ground_loot",
            "world_events",
            "arrival_groups",
            "agent_profiles",
            "agent_goals",
            "agent_memories",
            "agent_knowledge",
            "agent_relationships",
            "market_orders",
            "world_notes",
        ):
            await self.conn.execute(f"DELETE FROM {tbl}")
        await self.conn.execute("DELETE FROM entities WHERE kind != 'npc'")
        await self.conn.execute(
            """
            UPDATE world_meta
            SET current_tick = 0,
                world_time_minutes = 480.0,
                paused = 0
            WHERE id = 1
            """
        )
        await self.conn.commit()

    async def factory_reset_world(self) -> None:
        """Reset the entire world database back to a fresh Day 1 default map (keeping admin_settings)."""
        for tbl in (
            "entities",
            "entity_skills",
            "inhabitant_stats",
            "inventory_items",
            "world_resources",
            "ground_loot",
            "world_events",
            "arrival_groups",
            "agent_profiles",
            "agent_goals",
            "agent_memories",
            "agent_knowledge",
            "agent_relationships",
            "custom_world_objects",
            "custom_items",
            "custom_asset_types",
            "custom_npc_types",
            "planted_trees",
            "sprite_assignments",
            "shop_stock",
            "notice_board_motd",
            "structures",
            "structure_storage",
            "custom_structures",
            "settlements",
            "market_orders",
            "world_notes",
            "custom_recipes",
            "terrain_overrides",
            "named_areas",
            "world_wishlist",
        ):
            await self.conn.execute(f"DELETE FROM {tbl}")
        await self.conn.execute(
            """
            UPDATE world_meta
            SET current_tick = 0,
                world_time_minutes = 480.0,
                paused = 0
            WHERE id = 1
            """
        )
        await self.conn.commit()




