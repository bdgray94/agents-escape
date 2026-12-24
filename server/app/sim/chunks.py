from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterator

CHUNK_SIZE: int = 32
MAX_WORLD_CHUNKS: int = 64  # 64 x 64 chunks = 2048 x 2048 tile address space


@dataclass
class Chunk:
    """A single 32x32 tile chunk stored compactly as an ASCII bytearray."""

    cx: int
    cy: int
    size: int = CHUNK_SIZE
    tiles: bytearray = field(default_factory=bytearray)
    object_ids: set[str] = field(default_factory=set)
    version: int = 1

    def __post_init__(self) -> None:
        expected = self.size * self.size
        if not self.tiles:
            self.tiles = bytearray(b"." * expected)
        elif len(self.tiles) != expected:
            raise ValueError(
                f"Chunk ({self.cx}, {self.cy}) tile buffer has {len(self.tiles)} bytes, expected {expected}"
            )

    def get_code(self, lx: int, ly: int) -> str:
        return chr(self.tiles[ly * self.size + lx])

    def set_code(self, lx: int, ly: int, code: str) -> None:
        if len(code) != 1:
            raise ValueError(f"Tile code must be a single ASCII character, got {code!r}")
        idx = ly * self.size + lx
        byte_val = ord(code)
        if self.tiles[idx] != byte_val:
            self.tiles[idx] = byte_val
            self.version += 1

    def terrain_rows(self) -> list[str]:
        raw = self.tiles.decode("ascii")
        s = self.size
        return [raw[i * s : (i + 1) * s] for i in range(s)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cx": self.cx,
            "cy": self.cy,
            "size": self.size,
            "version": self.version,
            "terrain_rows": self.terrain_rows(),
        }

    @classmethod
    def from_rows(cls, cx: int, cy: int, rows: list[str], size: int = CHUNK_SIZE, version: int = 1) -> Chunk:
        if len(rows) != size:
            raise ValueError(f"Chunk ({cx}, {cy}) expected {size} rows, got {len(rows)}")
        buf = bytearray(size * size)
        for y, row in enumerate(rows):
            if len(row) != size:
                raise ValueError(f"Chunk ({cx}, {cy}) row {y} has length {len(row)}, expected {size}")
            row_bytes = row.encode("ascii")
            buf[y * size : (y + 1) * size] = row_bytes
        return cls(cx=cx, cy=cy, size=size, tiles=buf, version=version)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Chunk:
        return cls.from_rows(
            cx=int(data["cx"]),
            cy=int(data["cy"]),
            rows=list(data["terrain_rows"]),
            size=int(data.get("size", CHUNK_SIZE)),
            version=int(data.get("version", 1)),
        )


class ChunkStore:
    """Sparse 2D chunk grid supporting up to 64x64 chunks (2048x2048 tiles)."""

    def __init__(self, chunk_size: int = CHUNK_SIZE) -> None:
        self.chunk_size = chunk_size
        self.chunks: dict[tuple[int, int], Chunk] = {}

    def tile_to_chunk(self, x: int, y: int) -> tuple[int, int]:
        return (x // self.chunk_size, y // self.chunk_size)

    def get_chunk(self, cx: int, cy: int) -> Chunk | None:
        return self.chunks.get((cx, cy))

    def set_chunk(self, chunk: Chunk) -> None:
        self.chunks[(chunk.cx, chunk.cy)] = chunk

    def get_or_create_chunk(self, cx: int, cy: int, fill_code: str = ".") -> Chunk:
        key = (cx, cy)
        chunk = self.chunks.get(key)
        if chunk is None:
            fill_byte = fill_code.encode("ascii")
            chunk = Chunk(
                cx=cx,
                cy=cy,
                size=self.chunk_size,
                tiles=bytearray(fill_byte * (self.chunk_size * self.chunk_size)),
            )
            self.chunks[key] = chunk
        return chunk

    def get_tile_code(self, x: int, y: int) -> str | None:
        cs = self.chunk_size
        chunk = self.chunks.get((x // cs, y // cs))
        if chunk is None:
            return None
        return chunk.get_code(x % cs, y % cs)

    def set_tile_code(self, x: int, y: int, code: str) -> tuple[int, int]:
        cs = self.chunk_size
        cx, cy = x // cs, y // cs
        chunk = self.get_or_create_chunk(cx, cy)
        chunk.set_code(x % cs, y % cs, code)
        return (cx, cy)

    def iter_chunks_in_tile_rect(
        self, x_min: int, y_min: int, x_max: int, y_max: int
    ) -> Iterator[Chunk]:
        cs = self.chunk_size
        cx0 = x_min // cs
        cy0 = y_min // cs
        cx1 = x_max // cs
        cy1 = y_max // cs
        for cy in range(cy0, cy1 + 1):
            for cx in range(cx0, cx1 + 1):
                chunk = self.chunks.get((cx, cy))
                if chunk is not None:
                    yield chunk

    def chunk_coords(self) -> list[tuple[int, int]]:
        return sorted(self.chunks.keys())

    @classmethod
    def from_terrain_rows(
        cls, terrain_rows: list[str], width: int, height: int, chunk_size: int = CHUNK_SIZE
    ) -> ChunkStore:
        """Slice a flat terrain_rows grid into padded 32x32 chunks."""
        store = cls(chunk_size=chunk_size)
        chunks_x = (width + chunk_size - 1) // chunk_size
        chunks_y = (height + chunk_size - 1) // chunk_size
        for cy in range(chunks_y):
            for cx in range(chunks_x):
                buf = bytearray(b"~" * (chunk_size * chunk_size))
                y0 = cy * chunk_size
                x0 = cx * chunk_size
                for ly in range(chunk_size):
                    wy = y0 + ly
                    if wy >= height:
                        break
                    row = terrain_rows[wy]
                    end_lx = min(chunk_size, width - x0)
                    buf[ly * chunk_size : ly * chunk_size + end_lx] = row[x0 : x0 + end_lx].encode("ascii")
                store.set_chunk(Chunk(cx=cx, cy=cy, size=chunk_size, tiles=buf))
        return store
