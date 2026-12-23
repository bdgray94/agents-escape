from __future__ import annotations

import heapq
from typing import Iterable

from app.sim.world_map import WorldMap


# 8-directional movement (OSRS-style diagonal support with corner-cutting prevention)
DIRECTIONS: tuple[tuple[int, int, float], ...] = (
    (0, -1, 1.0),   # N
    (0, 1, 1.0),    # S
    (1, 0, 1.0),    # E
    (-1, 0, 1.0),   # W
    (1, -1, 1.414), # NE
    (-1, -1, 1.414),# NW
    (1, 1, 1.414),  # SE
    (-1, 1, 1.414), # SW
)


def _octile_heuristic(ax: int, ay: int, bx: int, by: int) -> float:
    dx = abs(ax - bx)
    dy = abs(ay - by)
    return 0.85 * (max(dx, dy) + 0.414 * min(dx, dy))


def find_path(
    world_map: WorldMap,
    start: tuple[int, int],
    goal: tuple[int, int],
    max_nodes: int = 2048,
) -> list[tuple[int, int]] | None:
    """
    Deterministic A* grid pathfinder returning steps AFTER `start` up to `goal`.
    Returns [] if start == goal, or None if unreachable.
    """
    if start == goal:
        return []
    if not world_map.is_walkable(goal[0], goal[1]):
        return None

    open_heap: list[tuple[float, int, tuple[int, int]]] = []
    counter = 0
    heapq.heappush(open_heap, (0.0, counter, start))

    came_from: dict[tuple[int, int], tuple[int, int]] = {}
    g_score: dict[tuple[int, int], float] = {start: 0.0}
    expanded = 0

    while open_heap and expanded < max_nodes:
        _, _, current = heapq.heappop(open_heap)
        if current == goal:
            path: list[tuple[int, int]] = []
            node = current
            while node != start:
                path.append(node)
                node = came_from[node]
            path.reverse()
            return path

        expanded += 1
        cx, cy = current
        cur_g = g_score[current]

        for dx, dy, step_mult in DIRECTIONS:
            nx, ny = cx + dx, cy + dy
            if not world_map.is_walkable(nx, ny):
                continue
            # Prevent diagonal corner-cutting around walls/blocking objects
            if dx != 0 and dy != 0:
                if not (world_map.is_walkable(cx + dx, cy) and world_map.is_walkable(cx, cy + dy)):
                    continue

            tentative_g = cur_g + step_mult * world_map.move_cost(nx, ny)
            neighbor = (nx, ny)
            if tentative_g < g_score.get(neighbor, float("inf")):
                came_from[neighbor] = current
                g_score[neighbor] = tentative_g
                f_score = tentative_g + _octile_heuristic(nx, ny, goal[0], goal[1])
                counter += 1
                heapq.heappush(open_heap, (f_score, counter, neighbor))

    return None


def find_path_to_any(
    world_map: WorldMap,
    start: tuple[int, int],
    candidates: Iterable[tuple[int, int]],
) -> list[tuple[int, int]] | None:
    """Find the shortest valid path from `start` to the closest reachable tile in `candidates`."""
    candidate_list = [c for c in candidates if world_map.is_walkable(c[0], c[1])]
    if not candidate_list:
        return None
    if start in candidate_list:
        return []

    # Sort by Chebyshev proximity first to evaluate promising targets quickly
    candidate_list.sort(key=lambda c: (world_map.chebyshev_distance(start[0], start[1], c[0], c[1]), c[1], c[0]))

    best_path: list[tuple[int, int]] | None = None
    for goal in candidate_list:
        path = find_path(world_map, start, goal)
        if path is not None:
            if best_path is None or len(path) < len(best_path):
                best_path = path
    return best_path
