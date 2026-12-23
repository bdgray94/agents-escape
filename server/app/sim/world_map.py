from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.protocol import WorldObjectView


@dataclass(frozen=True)
class TileDef:
    code: str
    tile_type: str
    walkable: bool
    move_cost: float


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
    """Authoritative 2D tile grid and static/interactive world objects."""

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
        self._blocking_coords: set[tuple[int, int]] = {
            (obj.x, obj.y) for obj in objects.values() if obj.blocks_movement
        }
        self._objects_by_coord: dict[tuple[int, int], WorldObject] = {
            (obj.x, obj.y): obj for obj in objects.values()
        }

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
