"""Local deterministic embedding model (no external service), versioned: local-hash-v1 / 384 dims.

Production can swap in a real embedding provider; the version + dimension are stored on every chunk so a
model change can be dual-indexed and evaluated before switching (see docs/ARCHITECTURE.md).
"""
from __future__ import annotations

import hashlib
import math
import re

EMBEDDING_MODEL = "local-hash-v1"
EMBEDDING_DIM = 384
_WORD_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+", re.I)


def tokenize(text: str) -> list[str]:
    """English words + Chinese character bigrams (single chars kept when isolated)."""
    out: list[str] = []
    for m in _WORD_RE.finditer((text or "").lower()):
        tok = m.group(0)
        if re.match(r"[\u4e00-\u9fff]", tok):
            if len(tok) == 1:
                out.append(tok)
            else:
                out.extend(tok[i:i + 2] for i in range(len(tok) - 1))
                out.append(tok)  # keep whole run too for short phrases
        else:
            out.append(tok)
    return out


def embed_text(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    vec = [0.0] * dim
    toks = tokenize(text)
    if not toks:
        return vec
    tf: dict[str, int] = {}
    for t in toks:
        tf[t] = tf.get(t, 0) + 1
    for tok, cnt in tf.items():
        h = hashlib.sha256(tok.encode("utf-8")).digest()
        idx = int.from_bytes(h[:4], "big") % dim
        sign = 1.0 if h[4] & 1 else -1.0
        vec[idx] += sign * (1.0 + math.log(cnt))
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


def vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"
