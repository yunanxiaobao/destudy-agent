"""Lock-free local vector store backed by compressed NumPy `.npz` (float16).

Eliminates Qdrant's single-process local folder lock so Web workers, CLI,
MCP subprocesses, and evaluation scripts can all read simultaneously in <5ms.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

import numpy as np

from settings import VECTORS_PATH


class NumpyVectorStore:
    def __init__(self, chunk_ids: list[str], embeddings: np.ndarray, model_name: str = ""):
        self.chunk_ids = list(chunk_ids)
        self.id_to_idx = {cid: i for i, cid in enumerate(self.chunk_ids)}
        # Keep float32 normalized view in RAM for fast & accurate matrix multiply (~2.4MB for 600x1024)
        vecs = np.asarray(embeddings, dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms = np.where(norms > 1e-12, norms, 1.0)
        self.embeddings = vecs / norms
        self.dim = int(self.embeddings.shape[1]) if self.embeddings.ndim == 2 and len(self.chunk_ids) else 0
        self.model_name = model_name

    @classmethod
    def save(cls, path: Path, chunk_ids: list[str], embeddings: np.ndarray, model_name: str = "") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        vecs = np.asarray(embeddings, dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms = np.where(norms > 1e-12, norms, 1.0)
        vecs_f16 = (vecs / norms).astype(np.float16)
        np.savez_compressed(
            path,
            chunk_ids=np.array(chunk_ids, dtype=np.str_),
            embeddings=vecs_f16,
            model_name=np.array([model_name], dtype=np.str_),
        )

    @classmethod
    def load(cls, path: Path = VECTORS_PATH) -> "NumpyVectorStore | None":
        if not path.exists():
            return None
        with np.load(path, allow_pickle=False) as data:
            cids = data["chunk_ids"].tolist()
            embs = data["embeddings"]
            mname = str(data["model_name"][0]) if "model_name" in data and len(data["model_name"]) else ""
        return cls(cids, embs, model_name=mname)

    def query(
        self,
        query_vec: list[float] | np.ndarray,
        limit: int = 20,
        allowed_ids: set[str] | None = None,
    ) -> list[str]:
        if self.dim == 0 or not len(self.chunk_ids):
            return []
        q = np.asarray(query_vec, dtype=np.float32).reshape(-1)
        if q.shape[0] != self.dim:
            return []
        q_norm = np.linalg.norm(q)
        if q_norm > 1e-12:
            q = q / q_norm

        scores = self.embeddings @ q
        if allowed_ids is not None:
            idx_list = [self.id_to_idx[cid] for cid in allowed_ids if cid in self.id_to_idx]
            if not idx_list:
                return []
            sub_idx = np.array(idx_list, dtype=np.int64)
            sub_scores = scores[sub_idx]
            k = min(limit, len(sub_idx))
            top_local = np.argpartition(-sub_scores, k - 1)[:k]
            top_local = top_local[np.argsort(-sub_scores[top_local])]
            return [self.chunk_ids[int(sub_idx[i])] for i in top_local]

        k = min(limit, len(self.chunk_ids))
        top_idx = np.argpartition(-scores, k - 1)[:k]
        top_idx = top_idx[np.argsort(-scores[top_idx])]
        return [self.chunk_ids[int(i)] for i in top_idx]


_store_cache: tuple[int, NumpyVectorStore] | None = None


def get_vector_store(path: Path = VECTORS_PATH) -> NumpyVectorStore | None:
    """Return cached NumpyVectorStore, auto-reloading if file mtime changes."""
    global _store_cache
    if not path.exists():
        return None
    mtime = path.stat().st_mtime_ns
    if _store_cache is not None and _store_cache[0] == mtime:
        return _store_cache[1]
    loaded = NumpyVectorStore.load(path)
    if loaded is not None:
        _store_cache = (mtime, loaded)
    return loaded
