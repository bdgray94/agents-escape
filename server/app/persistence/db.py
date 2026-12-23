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

    async def load_or_init_meta(self, default_time_scale: float = 24.0) -> tuple[PersistedWorldMeta, bool]:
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
            INSERT INTO world_meta (id, current_tick, world_time_minutes, time_scale, paused, last_wall_clock_utc)
            VALUES (1, ?, ?, ?, ?, ?)
            """,
            (meta.current_tick, meta.world_time_minutes, meta.time_scale, int(meta.paused), meta.last_wall_clock_utc),
        )
        await self.conn.commit()
        return meta, False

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
