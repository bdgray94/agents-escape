#!/usr/bin/env python3
"""
Deterministic 256x256 Ashbrook Vale chunked region generator (Stage 4A).

Stamps the hand-authored 32x32 Ashbrook Village at center offset (112, 112),
generates surrounding biomes (Whispering Woods, Western Pasture, Coppervein Hills,
Millstream River, Northern Ruins, Goblin Outpost, and outer Lawless Frontier),
and writes:
  shared/world_data/regions/ashbrook_vale/region.json
  shared/world_data/regions/ashbrook_vale/c_{cx}_{cy}.json  (8x8 = 64 chunks)
"""
from __future__ import annotations

import json
import math
import random
from pathlib import Path
from typing import Any

CHUNK_SIZE = 32
REGION_WIDTH = 256
REGION_HEIGHT = 256
LEGACY_OFFSET_X = 112
LEGACY_OFFSET_Y = 112


def _value_noise(x: float, y: float, seed: int = 42) -> float:
    """Simple deterministic 2D smooth value noise in [0, 1]."""
    ix = int(math.floor(x))
    iy = int(math.floor(y))
    fx = x - ix
    fy = y - iy
    u = fx * fx * (3.0 - 2.0 * fx)
    v = fy * fy * (3.0 - 2.0 * fy)

    def _hash(px: int, py: int) -> float:
        n = (px * 374761393 + py * 668265263 + seed * 1442695041) & 0xFFFFFFFF
        n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
        return ((n ^ (n >> 16)) & 0xFFFF) / 65535.0

    a = _hash(ix, iy)
    b = _hash(ix + 1, iy)
    c = _hash(ix, iy + 1)
    d = _hash(ix + 1, iy + 1)
    return a + (b - a) * u + (c - a) * v + (a - b - c + d) * u * v


def _fbm(x: float, y: float, seed: int = 42) -> float:
    return (
        0.55 * _value_noise(x, y, seed)
        + 0.30 * _value_noise(x * 2.1, y * 2.1, seed + 17)
        + 0.15 * _value_noise(x * 4.3, y * 4.3, seed + 53)
    )


def generate_ashbrook_vale(
    legacy_map_path: Path,
    output_dir: Path,
    seed: int = 202604,
) -> dict[str, Any]:
    rng = random.Random(seed)
    legacy = json.loads(legacy_map_path.read_text(encoding="utf-8"))
    leg_w = int(legacy["width"])
    leg_h = int(legacy["height"])
    leg_rows: list[str] = list(legacy["terrain_rows"])

    # Mutable 256x256 char grid initialized to grass '.'
    grid: list[list[str]] = [["." for _ in range(REGION_WIDTH)] for _ in range(REGION_HEIGHT)]

    ox, oy = LEGACY_OFFSET_X, LEGACY_OFFSET_Y

    # 1. Rocky highlands in East & Southeast (Coppervein Hills + Deep Quarry Fringe)
    for y in range(REGION_HEIGHT):
        for x in range(REGION_WIDTH):
            n = _fbm(x / 24.0, y / 24.0, seed=101)
            # Eastern rocky belt
            east_bias = (x - 140) / 85.0
            se_bias = ((x - 155) / 80.0 + (y - 150) / 80.0) * 0.6
            if (east_bias > 0.0 and n + east_bias * 0.45 > 0.78) or (se_bias > 0.1 and n + se_bias * 0.5 > 0.80):
                grid[y][x] = "r"
            # Scattered rocky outcrops in far NW/NE frontier
            elif (y < 52 or x > 218) and n > 0.76:
                grid[y][x] = "r"

    # 2. Meandering Millstream River running West -> through legacy bridge (y=136..138) -> East
    # At x in [ox, ox+leg_w-1], keep river centered at oy + 25 (137) so it joins seamlessly
    river_center_y: list[int] = [oy + 25] * REGION_WIDTH
    for x in range(REGION_WIDTH):
        if ox <= x < ox + leg_w:
            cy = oy + 25
        elif x < ox:
            dist = ox - x
            wave = math.sin(dist / 19.0) * 8.0 + math.sin(dist / 7.0) * 2.2
            drift = -dist * 0.06
            cy = int(round(oy + 25 + wave + drift))
        else:
            dist = x - (ox + leg_w - 1)
            wave = math.sin(dist / 21.0) * 9.0 + math.cos(dist / 8.5) * 2.0
            drift = dist * 0.10
            cy = int(round(oy + 25 + wave + drift))
        cy = max(12, min(REGION_HEIGHT - 13, cy))
        river_center_y[x] = cy
        for dy in (-1, 0, 1):
            grid[cy + dy][x] = "~"

    # Northern tributary stream in the NE frontier (creates a natural bridge-building opportunity!)
    for y in range(18, river_center_y[192]):
        tx = int(round(192 + math.sin(y / 14.0) * 6.0))
        for dx in (0, 1):
            if 2 <= tx + dx < REGION_WIDTH - 2:
                grid[y][tx + dx] = "~"

    # Small wilderness pond in the far SW frontier
    for y in range(198, 214):
        for x in range(42, 62):
            if ((x - 52) / 10.0) ** 2 + ((y - 206) / 7.5) ** 2 <= 1.0:
                grid[y][x] = "~"

    # 3. Cardinal dirt roads extending from the village out into the region
    # North-South road (x = ox+14..ox+15 = 126..127)
    for y in range(14, REGION_HEIGHT - 14):
        for dx in (0, 1):
            rx = ox + 14 + dx
            if grid[y][rx] == "~":
                grid[y][rx] = "b"
            else:
                grid[y][rx] = "p"

    # East-West road (y = oy+15..oy+16 = 127..128)
    for x in range(14, REGION_WIDTH - 14):
        for dy in (0, 1):
            ry = oy + 15 + dy
            if grid[ry][x] == "~":
                grid[ry][x] = "b"
            else:
                grid[ry][x] = "p"

    # Secondary borderlands loop trail (radius ~42 from village center)
    cx_mid, cy_mid = ox + 15, oy + 15
    for deg in range(0, 360, 1):
        rad = math.radians(deg)
        rx = int(round(cx_mid + math.cos(rad) * 44))
        ry = int(round(cy_mid + math.sin(rad) * 44))
        if 4 <= rx < REGION_WIDTH - 4 and 4 <= ry < REGION_HEIGHT - 4:
            if grid[ry][rx] == "~":
                grid[ry][rx] = "b"
            elif grid[ry][rx] != "#":
                grid[ry][rx] = "p"

    # 4. Ancient Northern Ruins (N borderlands/frontier around x=118..136, y=54..68)
    for y in range(54, 68):
        for x in range(118, 136):
            if x in (118, 135) or y in (54, 67):
                # Crumbling walls with gaps
                if (x + y) % 5 != 0 and x not in (126, 127):
                    grid[y][x] = "#"
            elif (x + y) % 3 != 0:
                grid[y][x] = "c"
    # Keep N-S road clear through ruins
    for y in range(52, 70):
        grid[y][126] = "p"
        grid[y][127] = "p"

    # 5. Stamp the exact legacy 32x32 Ashbrook Village over the center (112..143, 112..143)
    for ly in range(leg_h):
        for lx in range(leg_w):
            grid[oy + ly][ox + lx] = leg_rows[ly][lx]

    # 6. Collect objects: start with all 23 legacy objects shifted by (ox, oy)
    objects: list[dict[str, Any]] = []
    occupied: set[tuple[int, int]] = set()
    for raw_obj in legacy.get("objects", []):
        shifted = dict(raw_obj)
        shifted["x"] = int(raw_obj["x"]) + ox
        shifted["y"] = int(raw_obj["y"]) + oy
        objects.append(shifted)
        occupied.add((shifted["x"], shifted["y"]))

    def _in_legacy_box(x: int, y: int) -> bool:
        return ox <= x < ox + leg_w and oy <= y < oy + leg_h

    def _near_occupied(x: int, y: int, min_dist: int = 2) -> bool:
        for dy in range(-min_dist, min_dist + 1):
            for dx in range(-min_dist, min_dist + 1):
                if (x + dx, y + dy) in occupied:
                    return True
        return False

    def _place_resource(
        obj_id: str,
        kind: str,
        name: str,
        x: int,
        y: int,
        tags: list[str],
        desc: str,
        blocks: bool = True,
    ) -> bool:
        if not (2 <= x < REGION_WIDTH - 2 and 2 <= y < REGION_HEIGHT - 2):
            return False
        if _in_legacy_box(x, y):
            return False
        if _near_occupied(x, y, min_dist=2):
            return False
        objects.append(
            {
                "id": obj_id,
                "kind": kind,
                "name": name,
                "x": x,
                "y": y,
                "blocks_movement": blocks,
                "interact_range": 1,
                "tags": tags,
                "description": desc,
                "interact_message": f"You inspect the {name.lower()}.",
            }
        )
        occupied.add((x, y))
        return True

    # 7. Populate natural frontier resources deterministically
    # Pine trees in Whispering Woods (NW), Southern Glades, and outer forests
    tree_idx = 10
    for _ in range(1200):
        if tree_idx >= 170:
            break
        x = rng.randint(6, REGION_WIDTH - 7)
        y = rng.randint(6, REGION_HEIGHT - 7)
        if grid[y][x] != ".":
            continue
        forest_noise = _fbm(x / 18.0, y / 18.0, seed=303)
        # Denser in NW Whispering Woods & outer frontier ring
        dist_center = math.hypot(x - cx_mid, y - cy_mid)
        if dist_center < 22:
            continue
        nw_bonus = 0.14 if (x < 120 and y < 120) else 0.0
        if forest_noise + nw_bonus < 0.56:
            continue
        if _place_resource(
            f"obj_tree_{tree_idx:03d}",
            "tree",
            "Pine Tree",
            x,
            y,
            ["resource", "woodcutting", "tree"],
            "A tall pine tree with sturdy timber.",
        ):
            tree_idx += 1

    # Oak trees in deeper groves & frontier wilds
    oak_idx = 10
    for _ in range(700):
        if oak_idx >= 65:
            break
        x = rng.randint(8, REGION_WIDTH - 9)
        y = rng.randint(8, REGION_HEIGHT - 9)
        if grid[y][x] != ".":
            continue
        dist_center = math.hypot(x - cx_mid, y - cy_mid)
        if dist_center < 36:
            continue
        if _fbm(x / 20.0, y / 20.0, seed=505) < 0.58:
            continue
        if _place_resource(
            f"obj_oak_{oak_idx:03d}",
            "oak_tree",
            "Oak Tree",
            x,
            y,
            ["resource", "woodcutting", "oak"],
            "A broad-canopied oak tree yielding dense logs.",
        ):
            oak_idx += 1

    # Copper & Tin veins on rocky tiles in Coppervein Hills & Deep Quarry
    copper_idx = 10
    tin_idx = 10
    for _ in range(900):
        if copper_idx >= 36 and tin_idx >= 32:
            break
        x = rng.randint(6, REGION_WIDTH - 7)
        y = rng.randint(6, REGION_HEIGHT - 7)
        if grid[y][x] != "r":
            continue
        if rng.random() < 0.55 and copper_idx < 36:
            if _place_resource(
                f"obj_copper_{copper_idx:03d}",
                "copper_rock",
                "Copper Vein",
                x,
                y,
                ["resource", "mining", "copper"],
                "A craggy boulder streaked with rich copper ore.",
            ):
                copper_idx += 1
        elif tin_idx < 32:
            if _place_resource(
                f"obj_tin_{tin_idx:03d}",
                "tin_rock",
                "Tin Vein",
                x,
                y,
                ["resource", "mining", "tin"],
                "A pale granite outcrop veined with silvery tin.",
            ):
                tin_idx += 1

    # Fishing spots along the Millstream River banks (water tile adjacent to walkable land)
    fish_idx = 10
    for x in range(12, REGION_WIDTH - 12, 11):
        if _in_legacy_box(x, river_center_y[x]):
            continue
        cy = river_center_y[x]
        # North bank water tile (cy - 1) if (cy - 2) is walkable
        wy = cy - 1
        if grid[wy][x] == "~" and grid[wy - 1][x] in (".", "p", "r"):
            if _place_resource(
                f"obj_fish_{fish_idx:03d}",
                "fishing_spot",
                "Millstream Fishing Spot",
                x,
                wy,
                ["resource", "fishing"],
                "Rippling currents teeming with river shrimp.",
                blocks=False,
            ):
                fish_idx += 1

    # 8. Security zones (priority order: bank_safe -> guarded -> borderlands -> default lawless)
    security_zones = [
        {
            "id": "zone_ashbrook_bank",
            "name": "Ashbrook Bank Sanctuary",
            "level": "bank_safe",
            "x_min": ox + 10,
            "y_min": oy + 11,
            "x_max": ox + 12,
            "y_max": oy + 13,
        },
        {
            "id": "zone_ashbrook_village",
            "name": "Ashbrook Village",
            "level": "guarded",
            "x_min": ox + 7,
            "y_min": oy + 8,
            "x_max": ox + 22,
            "y_max": oy + 22,
        },
        {
            "id": "zone_ashbrook_outskirts",
            "name": "Ashbrook Borderlands",
            "level": "borderlands",
            "x_min": ox - 28,
            "y_min": oy - 28,
            "x_max": ox + leg_w + 27,
            "y_max": oy + leg_h + 27,
        },
    ]

    # 9. Frontier landmarks for agent discovery & exploration
    landmarks = [
        {"name": "Ashbrook Plaza", "x": ox + 15, "y": oy + 15},
        {"name": "Whispering Woods", "x": ox - 24, "y": oy - 20},
        {"name": "Western Pasture", "x": ox - 18, "y": oy + 16},
        {"name": "Coppervein Hills", "x": ox + 42, "y": oy + 6},
        {"name": "Millstream Crossing", "x": ox + 15, "y": oy + 22},
        {"name": "Northern Ruins", "x": 126, "y": 60},
        {"name": "Goblin Outpost", "x": 176, "y": 72},
        {"name": "Deep Quarry Fringe", "x": 188, "y": 182},
        {"name": "Southwest Pond", "x": 64, "y": 206},
        {"name": "Eastern Tributary", "x": 186, "y": 96},
    ]

    # 10. Extra frontier NPC spawns (beyond the 6 base village NPCs in npcs.json)
    def _nearest_walkable(tx: int, ty: int) -> tuple[int, int]:
        for r in range(0, 12):
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    nx, ny = tx + dx, ty + dy
                    if 2 <= nx < REGION_WIDTH - 2 and 2 <= ny < REGION_HEIGHT - 2:
                        if grid[ny][nx] in (".", "p", "c", "r") and (nx, ny) not in occupied:
                            return (nx, ny)
        return (ox + 15, oy + 15)

    extra_npcs: list[dict[str, Any]] = []
    cow_spots = [(ox - 16, oy + 12), (ox - 22, oy + 18), (ox - 12, oy + 32)]
    for idx, (cx, cy) in enumerate(cow_spots, start=3):
        wx, wy = _nearest_walkable(cx, cy)
        extra_npcs.append(
            {
                "id": f"npc_cow_{idx:02d}",
                "template": "cow",
                "name": "Pasture Cow",
                "x": wx,
                "y": wy,
                "behavior": "wander",
                "wander_radius": 4,
                "aggressive": False,
                "combat_capable": True,
                "max_hp": 8,
                "attack_lvl": 1,
                "defense_lvl": 1,
                "max_hit": 1,
                "attack_speed_ticks": 5,
                "respawn_ticks": 30,
                "description": "A placid cow grazing in the western pastures.",
                "drops": [
                    {"item_id": "raw_beef", "min_qty": 1, "max_qty": 1, "chance": 1.0},
                    {"item_id": "cowhide", "min_qty": 1, "max_qty": 1, "chance": 1.0},
                ],
            }
        )

    goblin_spots = [
        (174, 72, "Goblin Outrider"),
        (180, 68, "Goblin Raider"),
        (186, 178, "Quarry Goblin"),
        (66, 62, "Forest Goblin"),
        (126, 46, "Ruins Scavenger"),
    ]
    for idx, (gx, gy, gname) in enumerate(goblin_spots, start=3):
        wx, wy = _nearest_walkable(gx, gy)
        extra_npcs.append(
            {
                "id": f"npc_goblin_{idx:02d}",
                "template": "goblin",
                "name": gname,
                "x": wx,
                "y": wy,
                "behavior": "wander",
                "wander_radius": 3,
                "aggressive": True,
                "aggro_radius": 3,
                "combat_capable": True,
                "max_hp": 9,
                "attack_lvl": 4,
                "defense_lvl": 3,
                "max_hit": 2,
                "attack_speed_ticks": 4,
                "respawn_ticks": 40,
                "description": "A frontier goblin prowling outside Ashbrook's borders.",
                "drops": [
                    {"item_id": "coins", "min_qty": 5, "max_qty": 18, "chance": 0.95},
                    {"item_id": "goblin_mail", "min_qty": 1, "max_qty": 1, "chance": 0.25},
                    {"item_id": "bread", "min_qty": 1, "max_qty": 1, "chance": 0.25},
                ],
            }
        )

    # Second village guard patrolling the southern gate
    extra_npcs.append(
        {
            "id": "npc_guard_02",
            "template": "guard",
            "name": "Ashbrook Gatekeeper",
            "x": ox + 15,
            "y": oy + 21,
            "behavior": "patrol",
            "patrol_points": [
                [ox + 13, oy + 21],
                [ox + 17, oy + 21],
                [ox + 17, oy + 19],
                [ox + 13, oy + 19],
            ],
            "aggressive": False,
            "combat_capable": True,
            "max_hp": 22,
            "attack_lvl": 15,
            "defense_lvl": 14,
            "max_hit": 4,
            "attack_speed_ticks": 4,
            "respawn_ticks": 45,
            "description": "A vigilant Ashbrook guard watching the southern bridge approach.",
            "drops": [{"item_id": "coins", "min_qty": 8, "max_qty": 20, "chance": 1.0}],
        }
    )

    # 11. Write chunk files c_{cx}_{cy}.json and region.json manifest
    output_dir.mkdir(parents=True, exist_ok=True)
    chunks_x = REGION_WIDTH // CHUNK_SIZE
    chunks_y = REGION_HEIGHT // CHUNK_SIZE

    objs_by_chunk: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for obj in objects:
        ck = (int(obj["x"]) // CHUNK_SIZE, int(obj["y"]) // CHUNK_SIZE)
        objs_by_chunk.setdefault(ck, []).append(obj)

    for cy in range(chunks_y):
        for cx in range(chunks_x):
            y0 = cy * CHUNK_SIZE
            x0 = cx * CHUNK_SIZE
            rows = ["".join(grid[y0 + ly][x0 : x0 + CHUNK_SIZE]) for ly in range(CHUNK_SIZE)]
            chunk_payload = {
                "cx": cx,
                "cy": cy,
                "size": CHUNK_SIZE,
                "version": 1,
                "terrain_rows": rows,
                "objects": objs_by_chunk.get((cx, cy), []),
            }
            (output_dir / f"c_{cx}_{cy}.json").write_text(
                json.dumps(chunk_payload, separators=(",", ":")),
                encoding="utf-8",
            )

    manifest = {
        "region_id": "ashbrook_vale",
        "region_name": "Ashbrook Vale",
        "width": REGION_WIDTH,
        "height": REGION_HEIGHT,
        "chunk_size": CHUNK_SIZE,
        "chunks_x": chunks_x,
        "chunks_y": chunks_y,
        "legacy_offset": [LEGACY_OFFSET_X, LEGACY_OFFSET_Y],
        "spawn_tile": {"x": ox + 15, "y": oy + 15},
        "tile_legend": legacy["tile_legend"],
        "security_zones": security_zones,
        "landmarks": landmarks,
        "extra_npcs": extra_npcs,
    }
    (output_dir / "region.json").write_text(
        json.dumps(manifest, indent=2),
        encoding="utf-8",
    )
    return {
        "width": REGION_WIDTH,
        "height": REGION_HEIGHT,
        "chunks": chunks_x * chunks_y,
        "objects": len(objects),
        "extra_npcs": len(extra_npcs),
    }


if __name__ == "__main__":
    repo_root = Path(__file__).resolve().parents[2]
    legacy_path = repo_root / "shared" / "world_data" / "ashbrook_vale.json"
    out_dir = repo_root / "shared" / "world_data" / "regions" / "ashbrook_vale"
    stats = generate_ashbrook_vale(legacy_path, out_dir)
    print(f"Generated Ashbrook Vale region -> {out_dir}: {stats}")
