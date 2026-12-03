"""Hybrid retriever: dense (lock-free NumpyVectorStore) + sparse (BM25), fused with RRF,
then re-ranked by Cloud API or local Cross-Encoder (with automatic zero-crash fallback).

Modes (used by eval ablation & runtime):
    dense | bm25 | hybrid | hybrid_rerank
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from rank_bm25 import BM25Okapi

from rag.providers import resolve_rag_provider
from rag.vector_store import NumpyVectorStore, get_vector_store
from settings import CHUNKS_PATH, RuntimeConfig, VECTORS_PATH

TOKEN_RE = re.compile(r"[a-zA-Z0-9äöüßÄÖÜ]+|[\u4e00-\u9fff]")
RRF_K = 60


def tokenize(text: str) -> list[str]:
    toks = [t.lower() for t in TOKEN_RE.findall(text)]
    # CJK: add character bigrams so Chinese queries get strong BM25 matches too
    cjk = [t for t in toks if "\u4e00" <= t <= "\u9fff"]
    return toks + [a + b for a, b in zip(cjk, cjk[1:])]


@dataclass
class Hit:
    chunk: dict
    score: float
    sources: list[str] = field(default_factory=list)

    def to_dict(self, max_chars: int | None = None) -> dict:
        c = self.chunk
        text = c["text"] if not max_chars else c["text"][:max_chars]
        return {
            "chunk_id": c["chunk_id"],
            "title": c["title"],
            "section": c.get("section", ""),
            "url": c["url"],
            "university": c.get("university", ""),
            "lang": c.get("lang", ""),
            "crawled_at": c.get("crawled_at", ""),
            "score": round(float(self.score), 4),
            "text": text,
        }


def _ensure_chunks_loaded() -> list[dict]:
    if not CHUNKS_PATH.exists():
        from data_pipeline.seed_knowledge import build_seed_chunks

        build_seed_chunks()
    if not CHUNKS_PATH.exists():
        return []
    return [json.loads(l) for l in CHUNKS_PATH.read_text(encoding="utf-8").splitlines() if l.strip()]


class HybridRetriever:
    def __init__(self):
        self.chunks = _ensure_chunks_loaded()
        self.by_id = {c["chunk_id"]: c for c in self.chunks}
        self.bm25 = BM25Okapi([tokenize(c["embed_text"]) for c in self.chunks]) if self.chunks else None

    def close(self) -> None:
        pass

    def _allowed_ids(self, university: str | None) -> set[str] | None:
        if not university:
            return None
        u_low = university.lower()
        return {
            cid
            for cid, c in self.by_id.items()
            if c.get("category") == "general" or u_low in c.get("university", "").lower()
        }

    def _filter(self, cid: str, university: str | None) -> bool:
        if not university:
            return True
        c = self.by_id[cid]
        return c.get("category") == "general" or university.lower() in c.get("university", "").lower()

    def dense(
        self,
        query: str,
        limit: int,
        university: str | None = None,
        provider=None,
    ) -> list[str]:
        vstore = get_vector_store()
        if vstore is None or provider is None:
            return []
        try:
            q_vec = provider.embed([query])[0]
        except Exception:
            return []
        allowed = self._allowed_ids(university)
        # Keep only chunk_ids present in current chunks.jsonl
        raw_ids = vstore.query(q_vec, limit=limit, allowed_ids=allowed)
        return [cid for cid in raw_ids if cid in self.by_id]

    def sparse(self, query: str, limit: int, university: str | None = None) -> list[str]:
        if self.bm25 is None:
            return []
        scores = self.bm25.get_scores(tokenize(query))
        out = []
        for i in scores.argsort()[::-1]:
            if scores[i] <= 0:
                break
            cid = self.chunks[int(i)]["chunk_id"]
            if self._filter(cid, university):
                out.append(cid)
                if len(out) >= limit:
                    break
        return out

    @staticmethod
    def rrf(ranked_lists: dict[str, list[str]]) -> dict[str, tuple[float, list[str]]]:
        fused: dict[str, tuple[float, list[str]]] = {}
        for name, ids in ranked_lists.items():
            for rank, cid in enumerate(ids):
                s, src = fused.get(cid, (0.0, []))
                fused[cid] = (s + 1.0 / (RRF_K + rank + 1), src + [name])
        return fused

    def search(
        self,
        query: str,
        extra_queries: list[str] | None = None,
        top_k: int = 5,
        mode: str = "hybrid_rerank",
        university: str | None = None,
        candidates: int = 15,
        cfg: RuntimeConfig | None = None,
    ) -> list[Hit]:
        if not self.chunks:
            return []

        prov_name, provider = resolve_rag_provider(cfg)
        vstore = get_vector_store()
        active_embed_model = getattr(provider, "embed_model", "") if provider is not None else ""

        # Auto-build or refresh compact `vectors.npz` on the fly when API/local provider is ready
        # and vectors.npz is missing or built with a different embedding model/dimension!
        if (
            provider is not None
            and mode in ("dense", "hybrid", "hybrid_rerank")
            and (vstore is None or (active_embed_model and vstore.model_name != active_embed_model) or len(vstore.chunk_ids) != len(self.chunks))
        ):
            try:
                chunk_vecs = provider.embed([c["embed_text"] for c in self.chunks])
                cids = [c["chunk_id"] for c in self.chunks]
                NumpyVectorStore.save(VECTORS_PATH, cids, chunk_vecs, model_name=active_embed_model)
                vstore = get_vector_store()
            except Exception:
                pass

        can_dense = vstore is not None and provider is not None

        # Deduplicate non-empty queries while preserving order
        seen_q: set[str] = set()
        queries: list[str] = []
        for q in [query] + list(extra_queries or []):
            q_clean = (q or "").strip()
            if q_clean and q_clean.lower() not in seen_q:
                seen_q.add(q_clean.lower())
                queries.append(q_clean)

        lists: dict[str, list[str]] = {}
        # Batch embed all queries in ONE network/model call when dense retrieval is active!
        query_vecs = None
        if can_dense and mode in ("dense", "hybrid", "hybrid_rerank"):
            try:
                query_vecs = provider.embed(queries)
            except Exception:
                query_vecs = None

        allowed = self._allowed_ids(university) if query_vecs is not None else None
        for i, q in enumerate(queries):
            if query_vecs is not None and mode in ("dense", "hybrid", "hybrid_rerank"):
                d_ids = [cid for cid in vstore.query(query_vecs[i], limit=candidates, allowed_ids=allowed) if cid in self.by_id]
                if d_ids:
                    lists[f"dense{i}"] = d_ids
            if mode in ("bm25", "hybrid", "hybrid_rerank") or not lists:
                s_ids = self.sparse(q, candidates, university=university)
                if s_ids:
                    lists[f"bm25{i}"] = s_ids

        if not lists:
            return []

        fused = sorted(self.rrf(lists).items(), key=lambda kv: kv[1][0], reverse=True)[:candidates]
        hits = [Hit(self.by_id[cid], score, src) for cid, (score, src) in fused]

        reranked = False
        if mode == "hybrid_rerank" and hits and provider is not None:
            docs = [h.chunk["embed_text"] for h in hits]
            scores = provider.rerank(query, docs)
            if scores is not None and len(scores) == len(hits):
                for h, s in zip(hits, scores):
                    h.score = float(s)
                hits.sort(key=lambda h: h.score, reverse=True)
                reranked = True

        if not reranked and hits:
            # Normalize RRF scores onto [0.0, 0.85] scale so CRAG confidence grading stays consistent
            # when running in zero-model BM25 fallback mode!
            max_rrf = max(h.score for h in hits) or 1.0
            # Multi-query / multi-token overlap indicator for lexical confidence
            q_toks = set(tokenize(" ".join(queries)))
            for h in hits:
                doc_toks = set(tokenize(h.chunk["embed_text"]))
                overlap = len(q_toks & doc_toks) / max(1, min(len(q_toks), 6))
                norm_score = min(0.92, 0.25 * (h.score / max_rrf) + 0.65 * min(1.0, overlap))
                h.score = round(norm_score, 4)
            hits.sort(key=lambda h: h.score, reverse=True)

        return hits[:top_k]


_retriever: HybridRetriever | None = None
_retriever_mtime: int | None = None


def get_retriever() -> HybridRetriever:
    global _retriever, _retriever_mtime
    mtime = CHUNKS_PATH.stat().st_mtime_ns if CHUNKS_PATH.exists() else None
    if _retriever is None or _retriever_mtime != mtime:
        _retriever = HybridRetriever()
        _retriever_mtime = CHUNKS_PATH.stat().st_mtime_ns if CHUNKS_PATH.exists() else None
    return _retriever
