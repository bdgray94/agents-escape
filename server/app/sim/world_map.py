from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.protocol import SecurityLevel, SecurityZoneView, WorldObjectView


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

    def to_view(self) -> WorldObjectView:
        return WorldObjectView(
            id=self.id,
            kind=self.kind,
            name=self.name,
            x=self.x,
            y=self.y,
            blocks_movement=self.blocks_movement,
            interact_range=self.interact_range,
            tags=list(self.tags),
            description=self.description,
        )


class WorldMap:
    """Authoritative 2D tile grid, security zones, and static/interactive world objects."""

    def __init__(
        self,
        region_id: str,
        region_name: str,
        width: int,
        height: int,
        spawn_tile: tuple[int, int],
        tile_legend: dict[str, TileDef],
        raw_tile_legend: dict[str, dict[str, Any]],
        terrain_rows: list[str],
        objects: dict[str, WorldObject],
        security_zones: list[SecurityZoneDef] | None = None,
    ) -> None:
        self.region_id = region_id
        self.region_name = region_name
        self.width = width
        self.height = height
        self.spawn_tile = spawn_tile
        self.tile_legend = tile_legend
        self.raw_tile_legend = raw_tile_legend
        self.terrain_rows = terrain_rows
        self.objects = objects
        self._base_objects: dict[str, WorldObject] = {
            oid: WorldObject(
                id=obj.id,
                kind=obj.kind,
                name=obj.name,
                x=obj.x,
                y=obj.y,
                blocks_movement=obj.blocks_movement,
                interact_range=obj.interact_range,
                tags=list(obj.tags),
                description=obj.description,
                interact_message=obj.interact_message,
            )
            for oid, obj in objects.items()
        }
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
        self._blocking_coords: set[tuple[int, int]] = set()
        self._objects_by_coord: dict[tuple[int, int], WorldObject] = {}
        self._rebuild_object_indexes()

    def _rebuild_object_indexes(self) -> None:
        self._blocking_coords = {
            (obj.x, obj.y) for obj in self.objects.values() if obj.blocks_movement
        }
        self._objects_by_coord = {
            (obj.x, obj.y): obj for obj in self.objects.values()
        }

    def add_object(self, obj: WorldObject) -> None:
        if not self.in_bounds(obj.x, obj.y):
            raise ValueError(f"Coordinates ({obj.x}, {obj.y}) are out of bounds.")
        self.objects[obj.id] = obj
        self._rebuild_object_indexes()

    def remove_object(self, obj_id: str) -> WorldObject | None:
        removed = self.objects.pop(obj_id, None)
        if removed is not None:
            self._rebuild_object_indexes()
        return removed

    def is_base_object(self, obj_id: str) -> bool:
        return obj_id in self._base_objects

    def reset_to_base_objects(self) -> None:
        self.objects = {
            oid: WorldObject(
                id=obj.id,
                kind=obj.kind,
                name=obj.name,
                x=obj.x,
                y=obj.y,
                blocks_movement=obj.blocks_movement,
                interact_range=obj.interact_range,
                tags=list(obj.tags),
                description=obj.description,
                interact_message=obj.interact_message,
            )
            for oid, obj in self._base_objects.items()
        }
        self._rebuild_object_indexes()

    @classmethod
    def from_json_file(cls, path: Path) -> WorldMap:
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
        tile_legend: dict[str, TileDef] = {}
        for code, info in raw_legend.items():
            tile_legend[code] = TileDef(
                code=code,
                tile_type=str(info["type"]),
                walkable=bool(info["walkable"]),
                move_cost=float(info["move_cost"]),
            )

        objects: dict[str, WorldObject] = {}
        for raw_obj in data.get("objects", []):
            obj = WorldObject(
                id=str(raw_obj["id"]),
                kind=str(raw_obj["kind"]),
                name=str(raw_obj["name"]),
                x=int(raw_obj["x"]),
                y=int(raw_obj["y"]),
                blocks_movement=bool(raw_obj.get("blocks_movement", True)),
                interact_range=int(raw_obj.get("interact_range", 1)),
                tags=list(raw_obj.get("tags", [])),
                description=str(raw_obj.get("description", "")),
                interact_message=str(raw_obj.get("interact_message", "")),
            )
            if not (0 <= obj.x < width and 0 <= obj.y < height):
                raise ValueError(f"Object {obj.id} at ({obj.x}, {obj.y}) is out of bounds")
            objects[obj.id] = obj

        zones: list[SecurityZoneDef] = []
        for raw_z in data.get("security_zones", []):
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

    def in_bounds(self, x: int, y: int) -> bool:
        return 0 <= x < self.width and 0 <= y < self.height

    def get_tile(self, x: int, y: int) -> TileDef:
        code = self.terrain_rows[y][x]
        return self.tile_legend[code]

    def is_walkable(self, x: int, y: int) -> bool:
        if not self.in_bounds(x, y):
            return False
        if (x, y) in self._blocking_coords:
            return False
        return self.get_tile(x, y).walkable

    def move_cost(self, x: int, y: int) -> float:
        return self.get_tile(x, y).move_cost

    def get_object(self, obj_id: str) -> WorldObject | None:
        return self.objects.get(obj_id)

    def get_object_at(self, x: int, y: int) -> WorldObject | None:
        return self._objects_by_coord.get((x, y))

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

    def walkable_tiles_in_range(self, cx: int, cy: int, radius: int) -> list[tuple[int, int]]:
        """Return all walkable tiles within Chebyshev distance <= radius of (cx, cy)."""
        tiles: list[tuple[int, int]] = []
        for dy in range(-radius, radius + 1):
            for dx in range(-radius, radius + 1):
                nx, ny = cx + dx, cy + dy
                if self.is_walkable(nx, ny):
                    tiles.append((nx, ny))
        return tiles

    @staticmethod
    def chebyshev_distance(ax: int, ay: int, bx: int, by: int) -> int:
        return max(abs(ax - bx), abs(ay - by))
