from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from app.protocol import SecurityLevel, SecurityZoneView, WorldObjectView
from app.sim.chunks import CHUNK_SIZE, Chunk, ChunkStore


@dataclass(frozen=True)
class TileDef:
    code: str
    tile_type: str
    walkable: bool
    move_cost: float


@dataclass(frozen=True)
class SecurityZoneDef:
    id: str
    name: str
    level: SecurityLevel
    x_min: int
    y_min: int
    x_max: int
    y_max: int

    def contains(self, x: int, y: int) -> bool:
        return self.x_min <= x <= self.x_max and self.y_min <= y <= self.y_max

    def to_view(self) -> SecurityZoneView:
        return SecurityZoneView(
            id=self.id,
            name=self.name,
            level=self.level,
            x_min=self.x_min,
            y_min=self.y_min,
            x_max=self.x_max,
            y_max=self.y_max,
        )


@dataclass
class WorldObject:
    id: str
    kind: str
    name: str
    x: int
    y: int
    blocks_movement: bool
    interact_range: int
    tags: list[str] = field(default_factory=list)
    description: str = ""
    interact_message: str = ""
    width: int = 1
    height: int = 1
    passable_by: set[str] | None = None

    def occupied_tiles(self) -> list[tuple[int, int]]:
        if self.width == 1 and self.height == 1:
            return [(self.x, self.y)]
        return [
            (self.x + dx, self.y + dy)
            for dy in range(self.height)
            for dx in range(self.width)
        ]

    def clone(self) -> WorldObject:
        return WorldObject(
            id=self.id,
            kind=self.kind,
            name=self.name,
            x=self.x,
            y=self.y,
            blocks_movement=self.blocks_movement,
            interact_range=self.interact_range,
            tags=list(self.tags),
            description=self.description,
            interact_message=self.interact_message,
            width=self.width,
            height=self.height,
            passable_by=set(self.passable_by) if self.passable_by is not None else None,
        )

    def to_view(self) -> WorldObjectView:
        return WorldObjectView(
            id=self.id,
            kind=self.kind,
            name=self.name,
            x=self.x,
            y=self.y,
            width=self.width,
            height=self.height,
            blocks_movement=self.blocks_movement,
            interact_range=self.interact_range,
            tags=list(self.tags),
            description=self.description,
        )


ChunkDirtyCallback = Callable[[int, int], None]


class WorldMap:
    """
    Authoritative 2D chunked tile grid, security zones, and static/interactive world objects.
    Supports both legacy single-file maps (e.g. 32x32) and multi-chunk regions up to 2048x2048.
    """

    def __init__(
        self,
        region_id: str,
        region_name: str,
        width: int,
        height: int,
        spawn_tile: tuple[int, int],
        tile_legend: dict[str, TileDef],
        raw_tile_legend: dict[str, dict[str, Any]],
        terrain_rows: list[str] | None = None,
        objects: dict[str, WorldObject] | None = None,
        security_zones: list[SecurityZoneDef] | None = None,
        chunk_store: ChunkStore | None = None,
        chunk_size: int = CHUNK_SIZE,
        legacy_offset: tuple[int, int] = (0, 0),
        extra_npcs: list[dict[str, Any]] | None = None,
        landmarks: list[dict[str, Any]] | None = None,
    ) -> None:
        self.region_id = region_id
        self.region_name = region_name
        self.width = width
        self.height = height
        self.chunk_size = chunk_size
        self.spawn_tile = spawn_tile
        self.tile_legend = tile_legend
        self.raw_tile_legend = raw_tile_legend
        self.legacy_offset = legacy_offset
        self.extra_npcs: list[dict[str, Any]] = list(extra_npcs or [])
        self.landmarks: list[dict[str, Any]] = list(landmarks or [])

        if chunk_store is not None:
            self.chunk_store = chunk_store
        elif terrain_rows is not None:
            self.chunk_store = ChunkStore.from_terrain_rows(
                terrain_rows, width=width, height=height, chunk_size=chunk_size
            )
        else:
            self.chunk_store = ChunkStore(chunk_size=chunk_size)

        self.objects: dict[str, WorldObject] = {}
        self._base_objects: dict[str, WorldObject] = {}
        self.security_zones: list[SecurityZoneDef] = list(security_zones or [])
        self._default_wilds_zone = SecurityZoneDef(
            id=f"zone_{region_id}_wilds",
            name=f"Wilds of {region_name}",
            level="lawless",
            x_min=0,
            y_min=0,
            x_max=max(0, width - 1),
            y_max=max(0, height - 1),
        )

        # Incremental spatial indexes (O(w*h) updates instead of full-map rebuilds)
        self._blocking_by_coord: dict[tuple[int, int], set[str]] = {}
        self._objects_by_coord: dict[tuple[int, int], WorldObject] = {}
        self._objects_by_chunk: dict[tuple[int, int], set[str]] = {}
        self._chunk_dirty_callbacks: list[ChunkDirtyCallback] = []
        self._terrain_rows_cache: list[str] | None = None
        self._base_tile_backups: dict[tuple[int, int], str] = {}

        for obj in (objects or {}).values():
            self._base_objects[obj.id] = obj.clone()
            self._index_object(obj)

    @property
    def chunks_x(self) -> int:
        return (self.width + self.chunk_size - 1) // self.chunk_size

    @property
    def chunks_y(self) -> int:
        return (self.height + self.chunk_size - 1) // self.chunk_size

    @property
    def is_chunked_world(self) -> bool:
        return self.width > self.chunk_size or self.height > self.chunk_size

    @property
    def terrain_rows(self) -> list[str]:
        """Materialize full terrain rows on demand (cached until any tile mutates)."""
        if self._terrain_rows_cache is not None:
            return self._terrain_rows_cache
        cs = self.chunk_size
        rows: list[str] = []
        for y in range(self.height):
            cy = y // cs
            ly = y % cs
            parts: list[str] = []
            for cx in range(self.chunks_x):
                chunk = self.chunk_store.get_chunk(cx, cy)
                end_lx = min(cs, self.width - cx * cs)
                if chunk is None:
                    parts.append("~" * end_lx)
                else:
                    start = ly * cs
                    parts.append(chunk.tiles[start : start + end_lx].decode("ascii"))
            rows.append("".join(parts))
        self._terrain_rows_cache = rows
        return rows

    def add_chunk_dirty_callback(self, cb: ChunkDirtyCallback) -> None:
        self._chunk_dirty_callbacks.append(cb)

    def _notify_chunk_dirty(self, cx: int, cy: int) -> None:
        chunk = self.chunk_store.get_chunk(cx, cy)
        if chunk is not None:
            chunk.version += 1
        for cb in self._chunk_dirty_callbacks:
            cb(cx, cy)

    def _index_object(self, obj: WorldObject) -> set[tuple[int, int]]:
        self.objects[obj.id] = obj
        touched_chunks: set[tuple[int, int]] = set()
        cs = self.chunk_size
        for tx, ty in obj.occupied_tiles():
            self._objects_by_coord[(tx, ty)] = obj
            if obj.blocks_movement:
                self._blocking_by_coord.setdefault((tx, ty), set()).add(obj.id)
            ck = (tx // cs, ty // cs)
            touched_chunks.add(ck)
            self._objects_by_chunk.setdefault(ck, set()).add(obj.id)
            chunk = self.chunk_store.get_chunk(ck[0], ck[1])
            if chunk is not None:
                chunk.object_ids.add(obj.id)
        return touched_chunks

    def _unindex_object(self, obj: WorldObject) -> set[tuple[int, int]]:
        touched_chunks: set[tuple[int, int]] = set()
        cs = self.chunk_size
        for tx, ty in obj.occupied_tiles():
            if self._objects_by_coord.get((tx, ty)) is obj:
                del self._objects_by_coord[(tx, ty)]
            blockers = self._blocking_by_coord.get((tx, ty))
            if blockers is not None:
                blockers.discard(obj.id)
                if not blockers:
                    del self._blocking_by_coord[(tx, ty)]
            ck = (tx // cs, ty // cs)
            touched_chunks.add(ck)
            cset = self._objects_by_chunk.get(ck)
            if cset is not None:
                cset.discard(obj.id)
                if not cset:
                    del self._objects_by_chunk[ck]
            chunk = self.chunk_store.get_chunk(ck[0], ck[1])
            if chunk is not None:
                chunk.object_ids.discard(obj.id)
        return touched_chunks

    def add_object(self, obj: WorldObject) -> None:
        for tx, ty in obj.occupied_tiles():
            if not self.in_bounds(tx, ty):
                raise ValueError(f"Coordinates ({tx}, {ty}) are out of bounds.")
        existing = self.objects.get(obj.id)
        dirty_chunks: set[tuple[int, int]] = set()
        if existing is not None:
            dirty_chunks |= self._unindex_object(existing)
        dirty_chunks |= self._index_object(obj)
        for cx, cy in dirty_chunks:
            self._notify_chunk_dirty(cx, cy)

    def remove_object(self, obj_id: str) -> WorldObject | None:
        removed = self.objects.pop(obj_id, None)
        if removed is not None:
            dirty_chunks = self._unindex_object(removed)
            for cx, cy in dirty_chunks:
                self._notify_chunk_dirty(cx, cy)
        return removed

    def is_base_object(self, obj_id: str) -> bool:
        return obj_id in self._base_objects

    def reset_to_base_objects(self) -> None:
        dirty_chunks: set[tuple[int, int]] = set(self._objects_by_chunk.keys())
        self.objects.clear()
        self._blocking_by_coord.clear()
        self._objects_by_coord.clear()
        self._objects_by_chunk.clear()
        for chunk in self.chunk_store.chunks.values():
            chunk.object_ids.clear()
        for obj in self._base_objects.values():
            dirty_chunks |= self._index_object(obj.clone())
        for cx, cy in dirty_chunks:
            self._notify_chunk_dirty(cx, cy)

    @classmethod
    def load(cls, path: Path) -> WorldMap:
        """Load either a chunked region directory (region.json + c_x_y.json) or a single JSON map."""
        if path.is_dir():
            manifest = path / "region.json"
            if not manifest.exists():
                raise FileNotFoundError(f"Region directory '{path}' is missing region.json")
            return cls._from_region_manifest(manifest)
        if path.name == "region.json":
            return cls._from_region_manifest(path)
        return cls._from_single_json(path)

    @classmethod
    def from_json_file(cls, path: Path) -> WorldMap:
        """Backward-compatible loader supporting both single-file maps and chunked region directories."""
        return cls.load(path)

    @classmethod
    def _parse_legend(cls, raw_legend: dict[str, dict[str, Any]]) -> dict[str, TileDef]:
        tile_legend: dict[str, TileDef] = {}
        for code, info in raw_legend.items():
            tile_legend[code] = TileDef(
                code=code,
                tile_type=str(info["type"]),
                walkable=bool(info["walkable"]),
                move_cost=float(info["move_cost"]),
            )
        return tile_legend

    @classmethod
    def _parse_objects(
        cls, raw_objects: list[dict[str, Any]], width: int, height: int
    ) -> dict[str, WorldObject]:
        objects: dict[str, WorldObject] = {}
        for raw_obj in raw_objects:
            obj = WorldObject(
                id=str(raw_obj["id"]),
                kind=str(raw_obj["kind"]),
                name=str(raw_obj["name"]),
                x=int(raw_obj["x"]),
                y=int(raw_obj["y"]),
                width=max(1, int(raw_obj.get("width", 1))),
                height=max(1, int(raw_obj.get("height", 1))),
                blocks_movement=bool(raw_obj.get("blocks_movement", True)),
                interact_range=int(raw_obj.get("interact_range", 1)),
                tags=list(raw_obj.get("tags", [])),
                description=str(raw_obj.get("description", "")),
                interact_message=str(raw_obj.get("interact_message", "")),
            )
            for tx, ty in obj.occupied_tiles():
                if not (0 <= tx < width and 0 <= ty < height):
                    raise ValueError(f"Object {obj.id} at ({tx}, {ty}) is out of bounds")
            objects[obj.id] = obj
        return objects

    @classmethod
    def _parse_zones(cls, raw_zones: list[dict[str, Any]]) -> list[SecurityZoneDef]:
        zones: list[SecurityZoneDef] = []
        for raw_z in raw_zones:
            zones.append(
                SecurityZoneDef(
                    id=str(raw_z["id"]),
                    name=str(raw_z["name"]),
                    level=str(raw_z["level"]),  # type: ignore[arg-type]
                    x_min=int(raw_z["x_min"]),
                    y_min=int(raw_z["y_min"]),
                    x_max=int(raw_z["x_max"]),
                    y_max=int(raw_z["y_max"]),
                )
            )
        return zones

    @classmethod
    def _from_single_json(cls, path: Path) -> WorldMap:
        data = json.loads(path.read_text(encoding="utf-8"))
        width = int(data["width"])
        height = int(data["height"])
        terrain_rows: list[str] = list(data["terrain_rows"])

        if len(terrain_rows) != height:
            raise ValueError(f"Expected {height} terrain rows, got {len(terrain_rows)}")
        for idx, row in enumerate(terrain_rows):
            if len(row) != width:
                raise ValueError(f"Terrain row {idx} has width {len(row)}, expected {width}")

        raw_legend: dict[str, dict[str, Any]] = data["tile_legend"]
        tile_legend = cls._parse_legend(raw_legend)
        objects = cls._parse_objects(data.get("objects", []), width, height)
        zones = cls._parse_zones(data.get("security_zones", []))
        spawn = (int(data["spawn_tile"]["x"]), int(data["spawn_tile"]["y"]))

        world_map = cls(
            region_id=str(data["region_id"]),
            region_name=str(data["region_name"]),
            width=width,
            height=height,
            spawn_tile=spawn,
            tile_legend=tile_legend,
            raw_tile_legend=raw_legend,
            terrain_rows=terrain_rows,
            objects=objects,
            security_zones=zones,
        )
        if not world_map.is_walkable(spawn[0], spawn[1]):
            raise ValueError(f"Spawn tile {spawn} is not walkable!")
        return world_map

    @classmethod
    def _from_region_manifest(cls, manifest_path: Path) -> WorldMap:
        region_dir = manifest_path.parent
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        width = int(data["width"])
        height = int(data["height"])
        chunk_size = int(data.get("chunk_size", CHUNK_SIZE))
        raw_legend: dict[str, dict[str, Any]] = data["tile_legend"]
        tile_legend = cls._parse_legend(raw_legend)
        zones = cls._parse_zones(data.get("security_zones", []))
        spawn = (int(data["spawn_tile"]["x"]), int(data["spawn_tile"]["y"]))

        legacy_raw = data.get("legacy_offset", [0, 0])
        legacy_offset = (int(legacy_raw[0]), int(legacy_raw[1]))

        store = ChunkStore(chunk_size=chunk_size)
        raw_objects: list[dict[str, Any]] = list(data.get("objects", []))

        chunks_x = (width + chunk_size - 1) // chunk_size
        chunks_y = (height + chunk_size - 1) // chunk_size
        for cy in range(chunks_y):
            for cx in range(chunks_x):
                cpath = region_dir / f"c_{cx}_{cy}.json"
                if cpath.exists():
                    cdata = json.loads(cpath.read_text(encoding="utf-8"))
                    chunk = Chunk.from_dict(cdata)
                    store.set_chunk(chunk)
                    if "objects" in cdata:
                        raw_objects.extend(cdata["objects"])

        objects = cls._parse_objects(raw_objects, width, height)
        world_map = cls(
            region_id=str(data["region_id"]),
            region_name=str(data["region_name"]),
            width=width,
            height=height,
            spawn_tile=spawn,
            tile_legend=tile_legend,
            raw_tile_legend=raw_legend,
            objects=objects,
            security_zones=zones,
            chunk_store=store,
            chunk_size=chunk_size,
            legacy_offset=legacy_offset,
            extra_npcs=list(data.get("extra_npcs", [])),
            landmarks=list(data.get("landmarks", [])),
        )
        if not world_map.is_walkable(spawn[0], spawn[1]):
            raise ValueError(f"Spawn tile {spawn} is not walkable!")
        return world_map

    def in_bounds(self, x: int, y: int) -> bool:
        return 0 <= x < self.width and 0 <= y < self.height

    def get_chunk(self, cx: int, cy: int) -> Chunk | None:
        return self.chunk_store.get_chunk(cx, cy)

    def get_tile_code(self, x: int, y: int) -> str:
        code = self.chunk_store.get_tile_code(x, y)
        if code is None:
            return "~"
        return code

    def get_tile(self, x: int, y: int) -> TileDef:
        code = self.get_tile_code(x, y)
        return self.tile_legend[code]

    def set_tile(self, x: int, y: int, code: str) -> None:
        if not self.in_bounds(x, y):
            raise ValueError(f"Coordinates ({x}, {y}) are out of bounds.")
        if code not in self.tile_legend:
            raise ValueError(f"Unknown tile code {code!r}")
        if (x, y) not in self._base_tile_backups:
            self._base_tile_backups[(x, y)] = self.get_tile_code(x, y)
        cx, cy = self.chunk_store.set_tile_code(x, y, code)
        self._terrain_rows_cache = None
        self._notify_chunk_dirty(cx, cy)

    def reset_to_base_terrain(self) -> None:
        """Restore every overridden tile back to its original base map tile."""
        if not self._base_tile_backups:
            return
        dirty_chunks: set[tuple[int, int]] = set()
        for (x, y), orig_code in self._base_tile_backups.items():
            cx, cy = self.chunk_store.set_tile_code(x, y, orig_code)
            dirty_chunks.add((cx, cy))
        self._base_tile_backups.clear()
        self._terrain_rows_cache = None
        for cx, cy in dirty_chunks:
            self._notify_chunk_dirty(cx, cy)

    def is_walkable(self, x: int, y: int, entity_id: str | None = None) -> bool:
        if not self.in_bounds(x, y):
            return False
        blockers = self._blocking_by_coord.get((x, y))
        if blockers:
            if entity_id is None:
                return False
            for oid in blockers:
                obj = self.objects.get(oid)
                if obj is None:
                    continue
                if obj.passable_by is None or entity_id not in obj.passable_by:
                    return False
        return self.get_tile(x, y).walkable

    def move_cost(self, x: int, y: int) -> float:
        return self.get_tile(x, y).move_cost

    def get_object(self, obj_id: str) -> WorldObject | None:
        return self.objects.get(obj_id)

    def get_object_at(self, x: int, y: int) -> WorldObject | None:
        return self._objects_by_coord.get((x, y))

    def objects_in_chunk(self, cx: int, cy: int) -> list[WorldObject]:
        ids = self._objects_by_chunk.get((cx, cy))
        if not ids:
            return []
        return [self.objects[oid] for oid in ids if oid in self.objects]

    def objects_in_range(self, cx: int, cy: int, radius: int) -> list[WorldObject]:
        """Return all objects within Chebyshev distance <= radius using chunk spatial index."""
        x0 = max(0, cx - radius)
        y0 = max(0, cy - radius)
        x1 = min(self.width - 1, cx + radius)
        y1 = min(self.height - 1, cy + radius)
        cs = self.chunk_size
        seen: set[str] = set()
        result: list[WorldObject] = []
        for chy in range(y0 // cs, y1 // cs + 1):
            for chx in range(x0 // cs, x1 // cs + 1):
                ids = self._objects_by_chunk.get((chx, chy))
                if not ids:
                    continue
                for oid in ids:
                    if oid in seen:
                        continue
                    obj = self.objects.get(oid)
                    if obj is None:
                        continue
                    if self.chebyshev_distance(cx, cy, obj.x, obj.y) <= radius:
                        seen.add(oid)
                        result.append(obj)
        return result

    def get_security_zone(self, x: int, y: int) -> SecurityZoneDef:
        """Return the highest-priority security zone containing (x, y), defaulting to lawless wilds."""
        for zone in self.security_zones:
            if zone.contains(x, y):
                return zone
        return self._default_wilds_zone

    def security_level_at(self, x: int, y: int) -> SecurityLevel:
        return self.get_security_zone(x, y).level

    def security_zone_views(self) -> list[SecurityZoneView]:
        return [z.to_view() for z in self.security_zones]

    def walkable_tiles_in_range(
        self, cx: int, cy: int, radius: int, entity_id: str | None = None
    ) -> list[tuple[int, int]]:
        """Return all walkable tiles within Chebyshev distance <= radius of (cx, cy)."""
        tiles: list[tuple[int, int]] = []
        for dy in range(-radius, radius + 1):
            for dx in range(-radius, radius + 1):
                nx, ny = cx + dx, cy + dy
                if self.is_walkable(nx, ny, entity_id=entity_id):
                    tiles.append((nx, ny))
        return tiles

    @staticmethod
    def chebyshev_distance(ax: int, ay: int, bx: int, by: int) -> int:
        return max(abs(ax - bx), abs(ay - by))
