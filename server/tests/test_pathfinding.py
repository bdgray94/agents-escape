from __future__ import annotations

from app.config import DEFAULT_MAP_PATH
from app.sim.pathfinding import find_path, find_path_to_any
from app.sim.world_map import WorldMap


def test_ashbrook_map_loads_and_all_objects_are_reachable() -> None:
    world_map = WorldMap.from_json_file(DEFAULT_MAP_PATH)
    assert world_map.width == 32
    assert world_map.height == 32
    assert world_map.is_walkable(*world_map.spawn_tile)
    assert len(world_map.objects) >= 20

    # Every interactive world object must be reachable from spawn within its interact_range
    for obj in world_map.objects.values():
        candidates = world_map.walkable_tiles_in_range(obj.x, obj.y, obj.interact_range)
        assert candidates, f"Object {obj.id} has no walkable tiles within range {obj.interact_range}"
        path = find_path_to_any(world_map, world_map.spawn_tile, candidates)
        assert path is not None, f"Object {obj.id} at ({obj.x}, {obj.y}) is unreachable from spawn"


def test_pathfinding_crosses_bridge_and_avoids_water() -> None:
    world_map = WorldMap.from_json_file(DEFAULT_MAP_PATH)
    path = find_path(world_map, (15, 21), (15, 28))
    assert path is not None
    assert len(path) >= 7
    # Must cross Millstream Bridge at y=24..26 (x=14 or 15) and never step on water
    for x, y in path:
        tile = world_map.get_tile(x, y)
        assert tile.walkable
        assert tile.tile_type != "water"
    assert any(world_map.get_tile(x, y).tile_type == "bridge" for x, y in path)


def test_pathfinding_rejects_unwalkable_goal() -> None:
    world_map = WorldMap.from_json_file(DEFAULT_MAP_PATH)
    # Water tile at (5, 24) and wall tile at (9, 10)
    assert find_path(world_map, (15, 15), (5, 24)) is None
    assert find_path(world_map, (15, 15), (9, 10)) is None
