from __future__ import annotations

import heapq
from typing import Iterable

from app.sim.world_map import WorldMap


# 8-directional movement (OSRS-style diagonal support with corner-cutting prevention)
DIRECTIONS: tuple[tuple[int, int, float], ...] = (
    (0, -1, 1.0),    # N
    (0, 1, 1.0),     # S
    (1, 0, 1.0),     # E
    (-1, 0, 1.0),    # W
    (1, -1, 1.414),  # NE
    (-1, -1, 1.414), # NW
    (1, 1, 1.414),   # SE
    (-1, 1, 1.414),  # SW
)

# Trips within this Chebyshev distance use direct local A* for exact optimal paths
HPA_DIRECT_THRESHOLD: int = 48
MAX_PORTAL_RUN_SPAN: int = 12


def _octile_heuristic(ax: int, ay: int, bx: int, by: int) -> float:
    dx = abs(ax - bx)
    dy = abs(ay - by)
    return 0.85 * (max(dx, dy) + 0.414 * min(dx, dy))


def _local_astar(
    world_map: WorldMap,
    start: tuple[int, int],
    goal: tuple[int, int],
    max_nodes: int = 2048,
    entity_id: str | None = None,
    bounds: tuple[int, int, int, int] | None = None,
) -> list[tuple[int, int]] | None:
    """
    Deterministic A* grid pathfinder returning steps AFTER `start` up to `goal`.
    Optionally restricted to a tile bounding box (x_min, y_min, x_max, y_max).
    """
    if start == goal:
        return []
    if not world_map.is_walkable(goal[0], goal[1], entity_id=entity_id):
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
            if bounds is not None:
                if not (bounds[0] <= nx <= bounds[2] and bounds[1] <= ny <= bounds[3]):
                    continue
            if not world_map.is_walkable(nx, ny, entity_id=entity_id):
                continue
            # Prevent diagonal corner-cutting around walls/blocking objects
            if dx != 0 and dy != 0:
                if not (
                    world_map.is_walkable(cx + dx, cy, entity_id=entity_id)
                    and world_map.is_walkable(cx, cy + dy, entity_id=entity_id)
                ):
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


def _chunk_dijkstra_to_targets(
    world_map: WorldMap,
    start: tuple[int, int],
    targets: set[tuple[int, int]],
    bounds: tuple[int, int, int, int],
    entity_id: str | None = None,
) -> dict[tuple[int, int], float]:
    """Compute shortest paths inside a single chunk from `start` to all reachable `targets`."""
    found: dict[tuple[int, int], float] = {}
    if not targets:
        return found
    if start in targets:
        found[start] = 0.0
        if len(found) == len(targets):
            return found

    bx0, by0, bx1, by1 = bounds
    heap: list[tuple[float, tuple[int, int]]] = [(0.0, start)]
    dist: dict[tuple[int, int], float] = {start: 0.0}

    while heap:
        cur_g, current = heapq.heappop(heap)
        if cur_g > dist.get(current, float("inf")):
            continue
        if current in targets and current not in found:
            found[current] = cur_g
            if len(found) == len(targets):
                break
        cx, cy = current
        for dx, dy, step_mult in DIRECTIONS:
            nx, ny = cx + dx, cy + dy
            if not (bx0 <= nx <= bx1 and by0 <= ny <= by1):
                continue
            if not world_map.is_walkable(nx, ny, entity_id=entity_id):
                continue
            if dx != 0 and dy != 0:
                if not (
                    world_map.is_walkable(cx + dx, cy, entity_id=entity_id)
                    and world_map.is_walkable(cx, cy + dy, entity_id=entity_id)
                ):
                    continue
            ng = cur_g + step_mult * world_map.move_cost(nx, ny)
            nb = (nx, ny)
            if ng < dist.get(nb, float("inf")):
                dist[nb] = ng
                heapq.heappush(heap, (ng, nb))
    return found


class HierarchicalPathfinder:
    """
    Lazy HPA* (Hierarchical Pathfinding A*) over 32x32 chunks.
    Builds chunk border portals and intra-chunk edges on demand and invalidates only
    affected chunks when tiles or blocking objects mutate.
    """

    def __init__(self, world_map: WorldMap) -> None:
        self.world_map = world_map
        self.chunk_size = world_map.chunk_size
        # Built chunks cache: (cx, cy) -> set of portal tile coords inside this chunk
        self._chunk_portals: dict[tuple[int, int], set[tuple[int, int]]] = {}
        # Intra-chunk edges: (cx, cy) -> {portal_a: [(portal_b, cost), ...]}
        self._intra_edges: dict[tuple[int, int], dict[tuple[int, int], list[tuple[tuple[int, int], float]]]] = {}
        # Inter-chunk border edges: portal_tile -> [(neighbor_portal_tile, cost), ...]
        self._inter_edges: dict[tuple[int, int], list[tuple[tuple[int, int], float]]] = {}
        # Scanned borders: ((cx1, cy1), (cx2, cy2)) with ordered tuple
        self._scanned_borders: set[tuple[tuple[int, int], tuple[int, int]]] = set()

        world_map.add_chunk_dirty_callback(self.invalidate_chunk)

    def invalidate_chunk(self, cx: int, cy: int) -> None:
        """Invalidate cached portals and intra-chunk edges for (cx, cy) and its 4 borders."""
        key = (cx, cy)
        neighbors = [(cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)]

        # Remove inter-chunk edges touching this chunk
        for nkey in neighbors:
            bkey = (key, nkey) if key < nkey else (nkey, key)
            self._scanned_borders.discard(bkey)

        old_portals = self._chunk_portals.pop(key, set())
        self._intra_edges.pop(key, None)
        for p in old_portals:
            # Remove reverse links from neighbor chunks
            for nb, _ in self._inter_edges.pop(p, []):
                nb_edges = self._inter_edges.get(nb)
                if nb_edges is not None:
                    self._inter_edges[nb] = [e for e in nb_edges if e[0] != p]
                    if not self._inter_edges[nb]:
                        del self._inter_edges[nb]

        # Neighbor chunks also need their intra-chunk edges refreshed since shared portals may change
        for nkey in neighbors:
            self._intra_edges.pop(nkey, None)
            if nkey in self._chunk_portals:
                # Keep only portals that still have live inter-edges
                self._chunk_portals[nkey] = {
                    p for p in self._chunk_portals[nkey] if p in self._inter_edges
                }

    def _chunk_bounds(self, cx: int, cy: int) -> tuple[int, int, int, int]:
        cs = self.chunk_size
        x0 = cx * cs
        y0 = cy * cs
        x1 = min(self.world_map.width - 1, x0 + cs - 1)
        y1 = min(self.world_map.height - 1, y0 + cs - 1)
        return (x0, y0, x1, y1)

    def _scan_border(self, c1: tuple[int, int], c2: tuple[int, int]) -> None:
        """Identify walkable portal pairs across the shared border of two adjacent chunks."""
        bkey = (c1, c2) if c1 < c2 else (c2, c1)
        if bkey in self._scanned_borders:
            return
        self._scanned_borders.add(bkey)

        wm = self.world_map
        cs = self.chunk_size
        (cx1, cy1), (cx2, cy2) = bkey

        if not (0 <= cx1 < wm.chunks_x and 0 <= cy1 < wm.chunks_y):
            return
        if not (0 <= cx2 < wm.chunks_x and 0 <= cy2 < wm.chunks_y):
            return

        pairs: list[tuple[tuple[int, int], tuple[int, int]]] = []
        if cx2 == cx1 + 1 and cy2 == cy1:
            # Vertical border between east edge of c1 and west edge of c2
            x1 = (cx1 + 1) * cs - 1
            x2 = cx2 * cs
            y_start = cy1 * cs
            y_end = min(wm.height, y_start + cs)
            for y in range(y_start, y_end):
                if wm.is_walkable(x1, y) and wm.is_walkable(x2, y):
                    pairs.append(((x1, y), (x2, y)))
        elif cy2 == cy1 + 1 and cx2 == cx1:
            # Horizontal border between south edge of c1 and north edge of c2
            y1 = (cy1 + 1) * cs - 1
            y2 = cy2 * cs
            x_start = cx1 * cs
            x_end = min(wm.width, x_start + cs)
            for x in range(x_start, x_end):
                if wm.is_walkable(x, y1) and wm.is_walkable(x, y2):
                    pairs.append(((x, y1), (x, y2)))
        else:
            return

        if not pairs:
            return

        # Group into contiguous walkable runs
        runs: list[list[tuple[tuple[int, int], tuple[int, int]]]] = []
        cur_run: list[tuple[tuple[int, int], tuple[int, int]]] = [pairs[0]]
        for prev, nxt in zip(pairs, pairs[1:]):
            # Contiguous if coordinate differs by 1
            if abs(nxt[0][0] - prev[0][0]) + abs(nxt[0][1] - prev[0][1]) == 1:
                cur_run.append(nxt)
            else:
                runs.append(cur_run)
                cur_run = [nxt]
        runs.append(cur_run)

        p1_set = self._chunk_portals.setdefault(bkey[0], set())
        p2_set = self._chunk_portals.setdefault(bkey[1], set())

        for run in runs:
            # Place 1 portal for short runs, or split long open borders every MAX_PORTAL_RUN_SPAN tiles
            if len(run) <= MAX_PORTAL_RUN_SPAN:
                chosen = [run[len(run) // 2]]
            else:
                step = max(1, len(run) // ((len(run) + MAX_PORTAL_RUN_SPAN - 1) // MAX_PORTAL_RUN_SPAN))
                chosen = [run[min(len(run) - 1, i + step // 2)] for i in range(0, len(run), step)]

            for a, b in chosen:
                p1_set.add(a)
                p2_set.add(b)
                cost_ab = wm.move_cost(b[0], b[1])
                cost_ba = wm.move_cost(a[0], a[1])
                self._inter_edges.setdefault(a, [])
                if not any(nb == b for nb, _ in self._inter_edges[a]):
                    self._inter_edges[a].append((b, cost_ab))
                self._inter_edges.setdefault(b, [])
                if not any(nb == a for nb, _ in self._inter_edges[b]):
                    self._inter_edges[b].append((a, cost_ba))

    def _uniform_open_cost(self, cx: int, cy: int) -> float | None:
        """
        Return the uniform tile move_cost if every tile in chunk (cx, cy) is the same
        walkable terrain with zero blocking objects; otherwise None.
        """
        wm = self.world_map
        chunk = wm.get_chunk(cx, cy)
        if chunk is None:
            return None
        for obj in wm.objects_in_chunk(cx, cy):
            if obj.blocks_movement:
                return None
        first_b = chunk.tiles[0]
        if chunk.tiles.count(first_b) != len(chunk.tiles):
            return None
        tdef = wm.tile_legend.get(chr(first_b))
        if tdef is None or not tdef.walkable:
            return None
        return tdef.move_cost

    @staticmethod
    def _octile_cost(a: tuple[int, int], b: tuple[int, int], tile_cost: float) -> float:
        dx = abs(a[0] - b[0])
        dy = abs(a[1] - b[1])
        return tile_cost * (max(dx, dy) + 0.414 * min(dx, dy))

    @staticmethod
    def _straight_octile_path(a: tuple[int, int], b: tuple[int, int]) -> list[tuple[int, int]]:
        """Exact shortest 8-directional path across a uniformly open chunk."""
        x, y = a
        gx, gy = b
        steps: list[tuple[int, int]] = []
        while (x, y) != (gx, gy):
            if x < gx:
                x += 1
            elif x > gx:
                x -= 1
            if y < gy:
                y += 1
            elif y > gy:
                y -= 1
            steps.append((x, y))
        return steps

    def _ensure_chunk_built(self, cx: int, cy: int) -> None:
        key = (cx, cy)
        wm = self.world_map
        # Always ensure all 4 borders of this chunk are scanned
        for ncx, ncy in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
            if 0 <= ncx < wm.chunks_x and 0 <= ncy < wm.chunks_y:
                self._scan_border(key, (ncx, ncy))

        if key in self._intra_edges:
            return

        portals = self._chunk_portals.get(key, set())
        adj: dict[tuple[int, int], list[tuple[tuple[int, int], float]]] = {}
        uniform_cost = self._uniform_open_cost(cx, cy)
        if uniform_cost is not None:
            plist = list(portals)
            for p in plist:
                adj[p] = [
                    (q, self._octile_cost(p, q, uniform_cost))
                    for q in plist
                    if q != p
                ]
        else:
            bounds = self._chunk_bounds(cx, cy)
            for p in portals:
                dists = _chunk_dijkstra_to_targets(wm, p, portals, bounds)
                adj[p] = [(q, d) for q, d in dists.items() if q != p]
        self._intra_edges[key] = adj

    def find_path(
        self,
        start: tuple[int, int],
        goal: tuple[int, int],
        max_abstract_nodes: int = 8192,
    ) -> list[tuple[int, int]] | None:
        """Find a full tile-by-tile path using HPA* abstract routing + local chunk refinement."""
        wm = self.world_map
        cs = self.chunk_size
        start_ck = (start[0] // cs, start[1] // cs)
        goal_ck = (goal[0] // cs, goal[1] // cs)

        if start_ck == goal_ck:
            if self._uniform_open_cost(*start_ck) is not None:
                return self._straight_octile_path(start, goal)
            return _local_astar(wm, start, goal, max_nodes=2048, bounds=self._chunk_bounds(*start_ck))

        self._ensure_chunk_built(*start_ck)
        self._ensure_chunk_built(*goal_ck)

        start_portals = self._chunk_portals.get(start_ck, set())
        goal_portals = self._chunk_portals.get(goal_ck, set())
        if not start_portals or not goal_portals:
            return None

        start_uniform = self._uniform_open_cost(*start_ck)
        if start_uniform is not None:
            start_dists = {p: self._octile_cost(start, p, start_uniform) for p in start_portals}
        else:
            start_dists = _chunk_dijkstra_to_targets(wm, start, start_portals, self._chunk_bounds(*start_ck))
        if not start_dists:
            return None

        goal_uniform = self._uniform_open_cost(*goal_ck)
        if goal_uniform is not None:
            goal_dists = {p: self._octile_cost(goal, p, goal_uniform) for p in goal_portals}
        else:
            goal_dists = _chunk_dijkstra_to_targets(wm, goal, goal_portals, self._chunk_bounds(*goal_ck))
        if not goal_dists:
            return None

        # Abstract A* search from `start` through portal graph to `goal`
        open_heap: list[tuple[float, int, tuple[int, int]]] = []
        counter = 0
        g_score: dict[tuple[int, int], float] = {start: 0.0}
        came_from: dict[tuple[int, int], tuple[int, int]] = {}

        for p, d in start_dists.items():
            g_score[p] = d
            came_from[p] = start
            counter += 1
            heapq.heappush(open_heap, (d + _octile_heuristic(p[0], p[1], goal[0], goal[1]), counter, p))

        expanded = 0
        reached_goal = False

        while open_heap and expanded < max_abstract_nodes:
            _, _, current = heapq.heappop(open_heap)
            if current == goal:
                reached_goal = True
                break

            expanded += 1
            cur_g = g_score[current]

            # Direct connection to goal if current is a portal in goal's chunk
            if current in goal_dists:
                tg = cur_g + goal_dists[current]
                if tg < g_score.get(goal, float("inf")):
                    g_score[goal] = tg
                    came_from[goal] = current
                    counter += 1
                    heapq.heappush(open_heap, (tg, counter, goal))

            ck = (current[0] // cs, current[1] // cs)
            self._ensure_chunk_built(*ck)

            # Intra-chunk portal neighbors
            for nb, cost in self._intra_edges.get(ck, {}).get(current, ()):
                tg = cur_g + cost
                if tg < g_score.get(nb, float("inf")):
                    g_score[nb] = tg
                    came_from[nb] = current
                    counter += 1
                    heapq.heappush(open_heap, (tg + _octile_heuristic(nb[0], nb[1], goal[0], goal[1]), counter, nb))

            # Inter-chunk border neighbors
            for nb, cost in self._inter_edges.get(current, ()):
                tg = cur_g + cost
                if tg < g_score.get(nb, float("inf")):
                    g_score[nb] = tg
                    came_from[nb] = current
                    counter += 1
                    heapq.heappush(open_heap, (tg + _octile_heuristic(nb[0], nb[1], goal[0], goal[1]), counter, nb))

        if not reached_goal:
            return None

        # Reconstruct abstract waypoint chain [start, p1, p2, ..., goal]
        waypoints: list[tuple[int, int]] = []
        node = goal
        while node != start:
            waypoints.append(node)
            node = came_from[node]
        waypoints.append(start)
        waypoints.reverse()

        # Refine each waypoint segment into concrete tile steps
        full_path: list[tuple[int, int]] = []
        for a, b in zip(waypoints, waypoints[1:]):
            if a == b:
                continue
            if max(abs(a[0] - b[0]), abs(a[1] - b[1])) == 1:
                full_path.append(b)
                continue
            ack = (a[0] // cs, a[1] // cs)
            if self._uniform_open_cost(*ack) is not None and (b[0] // cs, b[1] // cs) == ack:
                full_path.extend(self._straight_octile_path(a, b))
                continue
            seg = _local_astar(wm, a, b, max_nodes=2048, bounds=self._chunk_bounds(*ack))
            if seg is None:
                # Fallback without chunk bounds if a dynamic change occurred mid-query
                seg = _local_astar(wm, a, b, max_nodes=4096)
                if seg is None:
                    return None
            full_path.extend(seg)

        return full_path


def _get_hpa(world_map: WorldMap) -> HierarchicalPathfinder:
    hpa = getattr(world_map, "_hpa_pathfinder", None)
    if hpa is None:
        hpa = HierarchicalPathfinder(world_map)
        setattr(world_map, "_hpa_pathfinder", hpa)
    return hpa


def find_path(
    world_map: WorldMap,
    start: tuple[int, int],
    goal: tuple[int, int],
    max_nodes: int = 2048,
    entity_id: str | None = None,
) -> list[tuple[int, int]] | None:
    """
    Deterministic grid pathfinder returning steps AFTER `start` up to `goal`.
    Uses direct local A* for short trips / small maps, and lazy HPA* for long trips on chunked maps.
    Returns [] if start == goal, or None if unreachable.
    """
    if start == goal:
        return []
    if not world_map.is_walkable(goal[0], goal[1], entity_id=entity_id):
        return None

    dist = world_map.chebyshev_distance(start[0], start[1], goal[0], goal[1])
    if not world_map.is_chunked_world or dist <= HPA_DIRECT_THRESHOLD:
        result = _local_astar(world_map, start, goal, max_nodes=max_nodes, entity_id=entity_id)
        if result is not None or not world_map.is_chunked_world:
            return result
        # If a nearby obstacle forced a detour > max_nodes on a large map, fall through to HPA*

    if entity_id is not None:
        # Entity-specific passable doors/gates: try HPA* first, else wider local A*
        hpa_path = _get_hpa(world_map).find_path(start, goal)
        if hpa_path is not None:
            return hpa_path
        return _local_astar(world_map, start, goal, max_nodes=max(max_nodes, 8192), entity_id=entity_id)

    return _get_hpa(world_map).find_path(start, goal)


def find_path_to_any(
    world_map: WorldMap,
    start: tuple[int, int],
    candidates: Iterable[tuple[int, int]],
    entity_id: str | None = None,
) -> list[tuple[int, int]] | None:
    """Find the shortest valid path from `start` to the closest reachable tile in `candidates`."""
    candidate_list = [c for c in candidates if world_map.is_walkable(c[0], c[1], entity_id=entity_id)]
    if not candidate_list:
        return None
    if start in candidate_list:
        return []

    # Sort by Chebyshev proximity first to evaluate promising targets quickly
    candidate_list.sort(
        key=lambda c: (world_map.chebyshev_distance(start[0], start[1], c[0], c[1]), c[1], c[0])
    )

    best_path: list[tuple[int, int]] | None = None
    for goal in candidate_list:
        # Prune candidates that cannot beat our best path length
        if best_path is not None:
            min_possible = world_map.chebyshev_distance(start[0], start[1], goal[0], goal[1])
            if min_possible >= len(best_path):
                break
        path = find_path(world_map, start, goal, entity_id=entity_id)
        if path is not None:
            if best_path is None or len(path) < len(best_path):
                best_path = path
    return best_path
