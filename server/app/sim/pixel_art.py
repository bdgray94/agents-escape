"""
Procedural 16x16 pixel-art generator for Agent's Escape (Stage 4A+).

Zero external dependencies (pure Python PNG encoder via zlib + struct):
  1. Generates the 16x16 terrain tileset atlas (client/assets/tiles/ashbrook_16px.png).
  2. Generates 16x16 pixel-art sprites on demand for Admin QC (NPCs such as dragons,
     goblins, cows, guards; items such as swords, seeds, planks, potions; and world
     assets such as trees, ore veins, and structures) returned as PNG data URLs.
"""
from __future__ import annotations

import base64
import hashlib
import struct
import zlib
from pathlib import Path
from typing import Iterable

RGBA = tuple[int, int, int, int]

TILE_ORDER: tuple[str, ...] = (".", "p", "c", "f", "b", "r", "~", "#")


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_rgba_png(width: int, height: int, pixels: list[list[RGBA]]) -> bytes:
    """Encode a 2D [y][x] list of (r, g, b, a) tuples into a valid RGBA PNG."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # Filter type 0 (None)
        row = pixels[y]
        for x in range(width):
            r, g, b, a = row[x]
            raw.extend((r & 255, g & 255, b & 255, a & 255))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def parse_hex_color(hex_str: str, fallback: tuple[int, int, int] = (210, 160, 70)) -> tuple[int, int, int]:
    s = (hex_str or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return fallback
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return fallback


def _shade(rgb: tuple[int, int, int], factor: float, alpha: int = 255) -> RGBA:
    return (
        max(0, min(255, int(rgb[0] * factor))),
        max(0, min(255, int(rgb[1] * factor))),
        max(0, min(255, int(rgb[2] * factor))),
        alpha,
    )


def _draw_terrain_tile(code: str) -> list[list[RGBA]]:
    """Render one crisp 16x16 pixel-art terrain tile."""
    px: list[list[RGBA]] = [[(0, 0, 0, 255) for _ in range(16)] for _ in range(16)]

    if code == ".":  # Grass
        base = (61, 108, 58)
        for y in range(16):
            for x in range(16):
                h = (x * 37 + y * 91) & 15
                f = 0.94 if h < 3 else (1.07 if h > 12 else 1.0)
                px[y][x] = _shade(base, f)
        # Pixel grass tufts
        for tx, ty in ((3, 4), (11, 2), (6, 11), (13, 12)):
            px[ty][tx] = _shade(base, 1.24)
            px[ty - 1][tx] = _shade(base, 1.15)
            px[ty][tx + 1] = _shade(base, 0.80)

    elif code == "p":  # Dirt path
        base = (145, 120, 84)
        for y in range(16):
            for x in range(16):
                h = (x * 53 + y * 29) & 15
                f = 0.91 if h < 3 else (1.09 if h > 13 else 1.0)
                px[y][x] = _shade(base, f)
        for tx, ty in ((4, 5), (10, 9), (2, 13), (12, 3)):
            px[ty][tx] = _shade(base, 0.76)
            px[ty][tx + 1] = _shade(base, 1.14)

    elif code == "c":  # Cobblestone
        base = (126, 133, 144)
        mortar = _shade(base, 0.62)
        for y in range(16):
            for x in range(16):
                row_band = y // 4
                off = 4 if (row_band % 2 == 1) else 0
                if y % 4 == 0 or (x + off) % 8 == 0:
                    px[y][x] = mortar
                else:
                    stone_id = ((x + off) // 8 + row_band * 3) % 3
                    f = (0.94, 1.02, 1.09)[stone_id]
                    if y % 4 == 1:
                        f *= 1.07
                    px[y][x] = _shade(base, f)

    elif code == "f":  # Wood floor
        base = (118, 84, 54)
        for y in range(16):
            for x in range(16):
                if y % 4 == 0:
                    px[y][x] = _shade(base, 0.65)
                elif (y // 4) % 2 == 0 and x == 8:
                    px[y][x] = _shade(base, 0.72)
                elif (y // 4) % 2 == 1 and x == 3:
                    px[y][x] = _shade(base, 0.72)
                else:
                    grain = 1.04 if ((x + y * 2) % 5 == 0) else 0.98
                    px[y][x] = _shade(base, grain)

    elif code == "b":  # Wooden bridge
        base = (158, 117, 74)
        for y in range(16):
            for x in range(16):
                if y in (0, 15):
                    px[y][x] = _shade(base, 0.52)
                elif x % 4 == 0:
                    px[y][x] = _shade(base, 0.68)
                else:
                    f = 1.06 if y in (2, 13) else 1.0
                    px[y][x] = _shade(base, f)
        for x in (2, 6, 10, 14):
            px[2][x] = (68, 52, 40, 255)
            px[13][x] = (68, 52, 40, 255)

    elif code == "r":  # Rocky ground
        base = (92, 96, 102)
        for y in range(16):
            for x in range(16):
                h = (x * 41 + y * 67) & 15
                f = 0.86 if h < 3 else (1.12 if h > 13 else 1.0)
                px[y][x] = _shade(base, f)
        # Diagonal crack
        for i in range(5):
            px[5 + i][4 + i] = _shade(base, 0.64)
            px[5 + i][5 + i] = _shade(base, 1.15)

    elif code == "~":  # Water
        base = (40, 96, 142)
        for y in range(16):
            for x in range(16):
                f = 0.95 if (y % 4 == 0) else 1.02
                px[y][x] = _shade(base, f)
        # Crisp pixel wave crests
        for wx, wy in ((2, 4), (3, 4), (4, 5), (5, 5), (9, 10), (10, 10), (11, 11), (12, 11)):
            px[wy][wx] = (126, 188, 228, 255)

    elif code == "#":  # Stone wall
        base = (52, 56, 66)
        for y in range(16):
            for x in range(16):
                if y == 0 or x == 0:
                    px[y][x] = _shade(base, 1.38)
                elif y == 15 or x == 15:
                    px[y][x] = _shade(base, 0.55)
                elif y in (5, 10) or (y < 5 and x == 8) or (5 < y < 10 and x == 4) or (y > 10 and x == 11):
                    px[y][x] = _shade(base, 0.65)
                else:
                    px[y][x] = _shade(base, 1.04)

    return px


def generate_terrain_atlas_png() -> bytes:
    """Generate the 128x16 (8 tiles x 16px) terrain tileset atlas PNG."""
    width = len(TILE_ORDER) * 16
    height = 16
    canvas: list[list[RGBA]] = [[(0, 0, 0, 0) for _ in range(width)] for _ in range(height)]
    for idx, code in enumerate(TILE_ORDER):
        tile = _draw_terrain_tile(code)
        x0 = idx * 16
        for y in range(16):
            for x in range(16):
                canvas[y][x0 + x] = tile[y][x]
    return encode_rgba_png(width, height, canvas)


# ---------------------------------------------------------------------------
# 16x16 Pixel Sprite Templates for Admin QC (NPCs, Items, Assets)
# Legend:
#   '.' = transparent
#   'O' = dark outline
#   'P' = primary color
#   'L' = light highlight (primary * 1.28)
#   'D' = dark shadow (primary * 0.68)
#   'S' = secondary / accent color
#   'E' = bright eye / glow
# ---------------------------------------------------------------------------
SPRITE_TEMPLATES: dict[str, list[str]] = {
    "dragon": [
        "....OO....OO....",
        "...OSOO..OOSO...",
        "..OOPLOOOOPLOO..",
        ".OPPPPLPPLPPPPO.",
        "OPPLPPLLLLPPLPPO",
        "OPD..OPLLP..ODPO",
        ".OO..OEPPE...OO.",
        "....OOPLLP......",
        "...OPLPPPPO.....",
        "..OPLPSSLPPPO...",
        "..OPPPSSLPPPPO..",
        "...OODPPPPDOOO..",
        "....OODPPDO..OO.",
        "...OO..OO....OSO",
        "..OO....OO...OO.",
        "................",
    ],
    "goblin": [
        "................",
        ".....OOOOOO.....",
        ".OO.OPLLLLPO.OO.",
        "OPLOOPLLLLPOOLPO",
        ".OO.OPEPPPEO.OO.",
        "....OPLLLLPO....",
        ".....OODDOO.....",
        "....OOSLLSOO....",
        "...OPOSLLSOPO...",
        "...OPOSSSSOPO...",
        "....OOSSSOOO....",
        ".....OODDOO.....",
        "....OOD..DOO....",
        "....OO....OO....",
        "................",
        "................",
    ],
    "cow": [
        "................",
        "................",
        "..OO........OO..",
        ".OSSO......OSSO.",
        "..OO.OOOOOO.OO..",
        "..OOPLLLLLLPPO..",
        ".OPLLPSSPLLLPPO.",
        ".OEPPSSSSPPPLPO.",
        ".OPLLPSSPLLLPPO.",
        "..OODDDDDDDPDO..",
        "..OOPP....PPPO..",
        "..OOPP....PPPO..",
        "..OODD....DDDO..",
        "...OO......OO...",
        "................",
        "................",
    ],
    "guard": [
        ".....OOOOOO.....",
        "....OLLLLLLO....",
        "...OLLSSSSLLO...",
        "...OOPLLLLPPO...",
        "...OOPEPPPEPO...",
        "....OOPLLPPO....",
        "...OOSLLLLSOO...",
        "..OPLOSLLSOPLO..",
        "..OPLOSLLSOPLO..",
        "..OODOSLLSODDO..",
        "....OODPPDOO....",
        "....OOD..DOO....",
        "....OOD..DOO....",
        "...OOO....OOO...",
        "................",
        "................",
    ],
    "humanoid": [
        ".....OOOOOO.....",
        "....OSSSSSSO....",
        "....OPLLLLPO....",
        "....OPEPPPEO....",
        "....OPLLLLPO....",
        ".....OOOOOO.....",
        "...OOPLLLLPPO...",
        "..OPOPLLLLPOPO..",
        "..OPOPLSSLPOPO..",
        "..OODPLLLLPDOO..",
        "....OODPPDOO....",
        "....OOD..DOO....",
        "....OOD..DOO....",
        "...OOO....OOO...",
        "................",
        "................",
    ],
    "wolf": [
        "................",
        "................",
        "..OO....OO......",
        ".OPLO..OPLO.....",
        ".OPLLOOPLLO.....",
        ".OPPEPPPEPO.....",
        "..OPLLLLPOOOO...",
        "..OOSLLPPPLLPO..",
        "...OPLLLLLLPPO..",
        "...OPPLLLPPPOO..",
        "....OODPPDO.OO..",
        "...OOD..DOO.....",
        "...OO....OO.....",
        "................",
        "................",
        "................",
    ],
    "slime": [
        "................",
        "................",
        "................",
        ".....OOOOOO.....",
        "...OOLLLLLLOO...",
        "..OLLLPPPPLLLO..",
        ".OLLPPPPPPPPLLO.",
        ".OLPPEPPPPEPLLO.",
        ".OLPPPPPPPPPLLO.",
        ".OPPPPPPSSPPPDO.",
        ".OPPPPPPPPPPDDO.",
        "..ODDDDDDDDDDO..",
        "...OOOOOOOOOO...",
        "................",
        "................",
        "................",
    ],
    "sword": [
        "............OO..",
        "...........OLLO.",
        "..........OLLPO.",
        ".........OLLPO..",
        "........OLLPO...",
        ".......OLLPO....",
        "......OLLPO.....",
        "..OO.OLLPO......",
        "...OOSLPO.......",
        "....OSSO........",
        "...OSSOO........",
        "..OSSO.OO.......",
        ".OSSO...........",
        ".OOO............",
        "................",
        "................",
    ],
    "axe": [
        ".......OOOOO....",
        "......OLLLLPO...",
        ".....OLLLLPPPO..",
        ".....OLLPPPDPO..",
        "......OOSSPPDO..",
        ".......OSSO.OO..",
        "......OSSO......",
        ".....OSSO.......",
        "....OSSO........",
        "...OSSO.........",
        "..OSSO..........",
        ".OSSO...........",
        ".OOO............",
        "................",
        "................",
        "................",
    ],
    "pickaxe": [
        "....OOOOOOOO....",
        "..OOLLLLLLLLOO..",
        ".OLLPPOSSOPLLLO.",
        ".OO...OSSO...OO.",
        "......OSSO......",
        "......OSSO......",
        "......OSSO......",
        "......OSSO......",
        "......OSSO......",
        "......OSSO......",
        "......OSSO......",
        "......OSSO......",
        "......OOOO......",
        "................",
        "................",
        "................",
    ],
    "seed": [
        "................",
        ".......OO.......",
        "......OLLO......",
        ".....OLLPPO.....",
        "....OLLPPPPO....",
        "....OLPPSSPO....",
        "...OPLPPSSPPO...",
        "...OPPPPPPPOO...",
        "...OPPPPPPDDO...",
        "....OPPPDDDO....",
        ".....ODDDDO.....",
        "......OOOO......",
        "................",
        "................",
        "................",
        "................",
    ],
    "potion": [
        "......OOOO......",
        "......OSSO......",
        ".....OOSSOO.....",
        "......OOOO......",
        ".....OPLPPO.....",
        "....OPLLLLPO....",
        "...OPLLLLLLPO...",
        "...OPLPPPPLPO...",
        "...OPPPPPPPPO...",
        "...OPPPPPPDPO...",
        "...OPPPPPDDPO...",
        "....ODDDDDDO....",
        ".....OOOOOO.....",
        "................",
        "................",
        "................",
    ],
    "plank": [
        "................",
        "................",
        "..OOOOOOOOOOOO..",
        ".OLLLLLLLLLLLLO.",
        ".OPPPPPPSSPPPPO.",
        ".OPPPPPPPPPPPDO.",
        ".ODDDDDDDDDDDDO.",
        "..OOOOOOOOOOOO..",
        ".OLLLLLLLLLLLLO.",
        ".OPPPSSPPPPPPPO.",
        ".OPPPPPPPPPPPDO.",
        ".ODDDDDDDDDDDDO.",
        "..OOOOOOOOOOOO..",
        "................",
        "................",
        "................",
    ],
    "tree": [
        ".....OOOOOO.....",
        "...OOLLLLLLOO...",
        "..OLLLPPPPLLLO..",
        ".OLLPPPPPPPPLLO.",
        ".OPLPPPPPPPPDPO.",
        ".OPPPPPPPPPDDPO.",
        "..OPPPPPPDDDPO..",
        "...OODDDDDDOO...",
        ".....OOSSOO.....",
        "......OSSO......",
        "......OSSO......",
        "......OSSO......",
        ".....OOSSOO.....",
        "....OOOOOOOO....",
        "................",
        "................",
    ],
    "ore": [
        "................",
        "................",
        ".....OOOOOO.....",
        "...OODDDDDDOO...",
        "..ODDDSSDDDDDO..",
        ".ODDDSSSDDDPPDO.",
        ".ODDDDDDDDPPPDO.",
        ".ODDPLDDDDPPDDO.",
        ".ODDPLDDDDDDDDO.",
        "..ODDDDDSSDDDO..",
        "..OODDDDDDDDOO..",
        "...OOOOOOOOOO...",
        "................",
        "................",
        "................",
        "................",
    ],
    "structure": [
        ".......OO.......",
        "......OSSO......",
        ".....OSSSSO.....",
        "....OSSSSSSO....",
        "...OSSSSSSSSO...",
        "..OSSSSSSSSSSO..",
        ".OOOOOOOOOOOOOO.",
        "..OPLLLLLLLLPO..",
        "..OPLPPOOPLPPO..",
        "..OPLPOSSOPLPO..",
        "..OPLPOSSOPLPO..",
        "..OPLPOSSOPLPO..",
        "..ODDDODDODDDO..",
        "..OOOOOOOOOOOO..",
        "................",
        "................",
    ],
}

DEFAULT_SECONDARY: dict[str, str] = {
    "dragon": "#f59e0b",
    "goblin": "#92400e",
    "cow": "#f8fafc",
    "guard": "#fbbf24",
    "humanoid": "#92400e",
    "wolf": "#cbd5e1",
    "slime": "#ffffff",
    "sword": "#b45309",
    "axe": "#92400e",
    "pickaxe": "#92400e",
    "seed": "#86efac",
    "potion": "#d6d3d1",
    "plank": "#64748b",
    "tree": "#78350f",
    "ore": "#94a3b8",
    "structure": "#b45309",
}


def infer_archetype(category: str, name_or_hint: str) -> str:
    """Pick the closest built-in 16x16 pixel template from a freeform name or category."""
    text = f"{category} {name_or_hint}".lower()
    keywords: list[tuple[Iterable[str], str]] = [
        (("dragon", "wyvern", "drake"), "dragon"),
        (("goblin", "orc", "imp", "troll"), "goblin"),
        (("cow", "bull", "ox", "sheep", "boar"), "cow"),
        (("guard", "knight", "paladin", "soldier"), "guard"),
        (("wolf", "dog", "hound", "fox", "bear"), "wolf"),
        (("slime", "ooze", "blob", "jelly"), "slime"),
        (("sword", "dagger", "blade", "scimitar"), "sword"),
        (("axe", "hatchet"), "axe"),
        (("pick", "hammer", "saw"), "pickaxe"),
        (("seed", "sapling", "acorn", "herb", "wheat"), "seed"),
        (("potion", "vial", "elixir", "brew"), "potion"),
        (("plank", "log", "wood", "timber", "nail"), "plank"),
        (("tree", "pine", "oak", "willow", "yew"), "tree"),
        (("ore", "rock", "vein", "bar", "copper", "tin", "iron"), "ore"),
        (("house", "hut", "cottage", "tower", "bridge", "wall", "gate", "crate", "shrine", "anvil", "furnace"), "structure"),
    ]
    for words, tmpl in keywords:
        if any(w in text for w in words):
            return tmpl
    if category == "npc":
        return "humanoid"
    if category == "asset":
        return "structure"
    return "sword"


def list_sprite_archetypes() -> list[str]:
    return sorted(SPRITE_TEMPLATES.keys())


def generate_pixel_sprite_png(
    category: str = "npc",
    archetype: str = "",
    primary_color: str = "#ef4444",
    secondary_color: str | None = None,
    seed: str = "",
    scale: int = 1,
) -> bytes:
    """Render a 16x16 (or integer-upscaled) pixel-art sprite as RGBA PNG bytes."""
    tmpl_key = archetype.strip().lower()
    if tmpl_key not in SPRITE_TEMPLATES:
        tmpl_key = infer_archetype(category, tmpl_key or seed)

    grid = SPRITE_TEMPLATES[tmpl_key]
    prim = parse_hex_color(primary_color, (210, 70, 60))
    sec = parse_hex_color(secondary_color or DEFAULT_SECONDARY.get(tmpl_key, "#f59e0b"), (245, 158, 11))

    # Deterministic subtle hue/brightness shift from seed so variants look distinct
    digest = hashlib.sha256(f"{tmpl_key}:{seed}".encode("utf-8")).digest()
    jitter = ((digest[0] % 11) - 5) * 0.015  # +/- 7.5%

    outline: RGBA = (18, 20, 26, 255)
    eye_col: RGBA = (254, 240, 138, 255) if tmpl_key != "cow" else (24, 24, 28, 255)

    palette: dict[str, RGBA] = {
        ".": (0, 0, 0, 0),
        "O": outline,
        "P": _shade(prim, 1.0 + jitter),
        "L": _shade(prim, 1.28 + jitter),
        "D": _shade(prim, 0.66 + jitter),
        "S": _shade(sec, 1.0 - jitter),
        "E": eye_col,
    }

    s = max(1, min(8, int(scale)))
    out_w = 16 * s
    out_h = 16 * s
    pixels: list[list[RGBA]] = [[(0, 0, 0, 0) for _ in range(out_w)] for _ in range(out_h)]
    for y in range(16):
        row = grid[y]
        for x in range(16):
            col = palette.get(row[x], (0, 0, 0, 0))
            if s == 1:
                pixels[y][x] = col
            else:
                for dy in range(s):
                    for dx in range(s):
                        pixels[y * s + dy][x * s + dx] = col

    return encode_rgba_png(out_w, out_h, pixels)


def generate_pixel_sprite_data_url(
    category: str = "npc",
    archetype: str = "",
    primary_color: str = "#ef4444",
    secondary_color: str | None = None,
    seed: str = "",
    scale: int = 4,
) -> dict[str, object]:
    """Generate a sprite and return both metadata and a data:image/png;base64 URI."""
    resolved = archetype.strip().lower()
    if resolved not in SPRITE_TEMPLATES:
        resolved = infer_archetype(category, resolved or seed)
    png_bytes = generate_pixel_sprite_png(
        category=category,
        archetype=resolved,
        primary_color=primary_color,
        secondary_color=secondary_color,
        seed=seed,
        scale=scale,
    )
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return {
        "archetype": resolved,
        "width": 16 * max(1, min(8, int(scale))),
        "height": 16 * max(1, min(8, int(scale))),
        "native_size": 16,
        "data_url": f"data:image/png;base64,{b64}",
    }


def write_client_tileset(repo_root: Path) -> Path:
    out_path = repo_root / "client" / "assets" / "tiles" / "ashbrook_16px.png"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(generate_terrain_atlas_png())
    return out_path


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[3]
    path = write_client_tileset(root)
    print(f"Wrote 16px terrain atlas -> {path} ({path.stat().st_size} bytes)")
