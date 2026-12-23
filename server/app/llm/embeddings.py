from __future__ import annotations

import hashlib
import logging
import math
import re
import struct
from typing import Sequence

logger = logging.getLogger("agents_escape.embeddings")

EMBEDDING_DIM = 384
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def pack_f32(vec: Sequence[float]) -> bytes:
    """Serialize a float vector into compact little-endian float32 BLOB bytes."""
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_f32(blob: bytes | None) -> list[float]:
    """Deserialize a float32 BLOB back into a Python list of floats."""
    if not blob:
        return []
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob[: count * 4]))


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute normalized cosine similarity mapped safely to [0.0, 1.0]."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    sim = dot / (na * nb)
    return max(0.0, min(1.0, (sim + 1.0) * 0.5 if sim < 0.0 else sim))


def _hashed_semantic_embed(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """
    Fast, deterministic, zero-dependency 384-dim CPU feature-hashed embedding
    using words, word bigrams, and character trigrams.
    """
    vec = [0.0] * dim
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        return vec

    features: list[tuple[str, float]] = []
    for tok in tokens:
        features.append((f"w:{tok}", 2.0))
        if len(tok) >= 4:
            padded = f"<{tok}>"
            for i in range(len(padded) - 2):
                features.append((f"c:{padded[i:i+3]}", 0.5))
    for i in range(len(tokens) - 1):
        features.append((f"b:{tokens[i]}_{tokens[i+1]}", 1.5))

    for feat, weight in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        val = int.from_bytes(digest, "little")
        idx = val % dim
        sign = 1.0 if ((val >> 16) & 1) == 0 else -1.0
        vec[idx] += sign * weight

    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 1e-12:
        inv = 1.0 / norm
        vec = [v * inv for v in vec]
    return vec


class LocalEmbeddingEngine:
    """
    CPU embedding engine (§6.3, §7.1).
    Uses `fastembed` (BAAI/bge-small-en-v1.5) when explicitly enabled & installed,
    falling back seamlessly to deterministic 384-dim local feature hashing so tests
    and lightweight hosts run with zero VRAM overhead.
    """

    def __init__(self, enable_fastembed: bool = False) -> None:
        self._model: object | None = None
        self.backend_name = "local_hash_384"
        if enable_fastembed:
            try:
                from fastembed import TextEmbedding  # type: ignore[import-not-found]

                self._model = TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
                self.backend_name = "fastembed:BAAI/bge-small-en-v1.5"
                logger.info("Loaded CPU ONNX embedding model: %s", self.backend_name)
            except Exception as exc:
                logger.warning(
                    "fastembed unavailable (%s); falling back to %s", exc, self.backend_name
                )

    def embed(self, text: str) -> list[float]:
        if self._model is not None:
            try:
                vecs = list(self._model.embed([text]))  # type: ignore[attr-defined]
                if vecs:
                    return [float(x) for x in vecs[0]]
            except Exception as exc:
                logger.warning("fastembed runtime error (%s); falling back to hash", exc)
        return _hashed_semantic_embed(text, EMBEDDING_DIM)

    def embed_bytes(self, text: str) -> bytes:
        return pack_f32(self.embed(text))
