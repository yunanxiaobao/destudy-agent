"""Pluggable Embedding, Reranking & Multi-Vendor LLM compatibility providers.

Supports:
  1. CloudAPIProvider (`RAG_PROVIDER=api`) — SiliconFlow / Jina / DashScope / Cohere / OpenAI
     (0MB local download, ~250ms latency, laptop & cloud-demo friendly)
  2. LocalTorchProvider (`RAG_PROVIDER=local`) — SentenceTransformer + CrossEncoder with FP16
  3. Automatic graceful fallback (`RAG_PROVIDER=auto`) — uses API if configured, cached local
     model if already downloaded, or zero-dependency BM25 otherwise (never blocks unexpectedly).
"""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from typing import Any

import httpx
import numpy as np

from rag.resilience import CLIENT_POOL, EMBED_CACHE, RERANK_CACHE, retry_async
from settings import EMBED_MODEL, RERANK_MODEL, RuntimeConfig, pick_device

JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def extract_json_object(text: str | None) -> dict[str, Any]:
    """Robustly parse JSON object from LLM responses (strips markdown fences if present)."""
    if not text:
        return {}
    raw = text.strip()
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        m = JSON_BLOCK_RE.search(raw)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else {}
            except json.JSONDecodeError:
                pass
    return {}


async def create_json_completion_async(
    llm_client: Any,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float = 0.0,
    timeout: float = 20.0,
) -> tuple[dict[str, Any], Any]:
    """Call chat.completions with json_object + bounded retry, falling back cleanly if response_format is rejected."""
    async def _call():
        try:
            return await llm_client.chat.completions.create(
                model=model,
                temperature=temperature,
                response_format={"type": "json_object"},
                messages=messages,
            )
        except Exception as exc:
            msg = str(exc).lower()
            if any(k in msg for k in ("429", "timeout", "502", "503", "504", "connection")):
                raise
            return await llm_client.chat.completions.create(
                model=model,
                temperature=temperature,
                messages=messages,
            )

    resp = await retry_async(_call, retries=1, base_delay=0.3, timeout=timeout)
    data = extract_json_object(resp.choices[0].message.content if resp.choices else "")
    return data, getattr(resp, "usage", None)


def create_json_completion_sync(
    llm_client: Any,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float = 0.0,
) -> dict[str, Any]:
    try:
        resp = llm_client.chat.completions.create(
            model=model,
            temperature=temperature,
            response_format={"type": "json_object"},
            messages=messages,
        )
    except Exception:
        resp = llm_client.chat.completions.create(
            model=model,
            temperature=temperature,
            messages=messages,
        )
    return extract_json_object(resp.choices[0].message.content if resp.choices else "")


class CloudAPIProvider:
    """OpenAI-compatible /embeddings + SiliconFlow/Jina/Cohere-compatible /rerank over HTTP."""

    def __init__(self, api_key: str, base_url: str, embed_model: str, rerank_model: str):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.embed_model = embed_model
        self.rerank_model = rerank_model

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def embed(self, texts: list[str], batch_size: int = 32) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)

        resolved: dict[int, np.ndarray] = {}
        missing_idx: list[int] = []
        missing_texts: list[str] = []
        for idx, txt in enumerate(texts):
            ck = (self.base_url, self.embed_model, txt)
            hit, vec = EMBED_CACHE.get(ck)
            if hit and isinstance(vec, np.ndarray):
                resolved[idx] = vec
            else:
                missing_idx.append(idx)
                missing_texts.append(txt)

        if missing_texts:
            client = CLIENT_POOL.get_httpx_sync(f"rag_embed:{self.base_url}", timeout=20.0)
            fetched: list[list[float]] = []
            for i in range(0, len(missing_texts), batch_size):
                batch = missing_texts[i : i + batch_size]
                resp = client.post(
                    f"{self.base_url}/embeddings",
                    headers=self._headers(),
                    json={"model": self.embed_model, "input": batch},
                )
                resp.raise_for_status()
                payload = resp.json()
                items = sorted(payload.get("data", []), key=lambda d: d.get("index", 0))
                fetched.extend(item["embedding"] for item in items)

            arr_new = np.asarray(fetched, dtype=np.float32)
            norms = np.linalg.norm(arr_new, axis=1, keepdims=True)
            norms = np.where(norms > 1e-12, norms, 1.0)
            arr_new = arr_new / norms
            for orig_i, txt, row_vec in zip(missing_idx, missing_texts, arr_new):
                EMBED_CACHE.set((self.base_url, self.embed_model, txt), row_vec)
                resolved[orig_i] = row_vec

        return np.stack([resolved[i] for i in range(len(texts))], axis=0)

    def rerank(self, query: str, documents: list[str]) -> list[float] | None:
        if not documents or not self.rerank_model:
            return None
        doc_digest = hashlib.sha256("\x1f".join(documents).encode("utf-8")).hexdigest()[:16]
        rk = (self.base_url, self.rerank_model, query, doc_digest)
        hit, cached_scores = RERANK_CACHE.get(rk)
        if hit and isinstance(cached_scores, list) and len(cached_scores) == len(documents):
            return list(cached_scores)

        try:
            client = CLIENT_POOL.get_httpx_sync(f"rag_rerank:{self.base_url}", timeout=15.0)
            resp = client.post(
                f"{self.base_url}/rerank",
                headers=self._headers(),
                json={
                    "model": self.rerank_model,
                    "query": query,
                    "documents": documents,
                    "top_n": len(documents),
                },
            )
            resp.raise_for_status()
            data = resp.json()
            results = data.get("results") or data.get("data") or []
            scores = [0.0] * len(documents)
            for r in results:
                idx = int(r.get("index", 0))
                sc = float(r.get("relevance_score", r.get("score", 0.0)))
                if 0 <= idx < len(scores):
                    scores[idx] = sc
            RERANK_CACHE.set(rk, scores)
            return scores
        except Exception:
            return None


@lru_cache(maxsize=2)
def _cached_local_embedder(model_name: str, local_only: bool):
    from sentence_transformers import SentenceTransformer

    dev = pick_device()
    kwargs: dict[str, Any] = {"device": dev, "local_files_only": local_only}
    if dev in ("cuda", "mps"):
        kwargs["model_kwargs"] = {"torch_dtype": "float16"}
    return SentenceTransformer(model_name, **kwargs)


@lru_cache(maxsize=2)
def _cached_local_reranker(model_name: str, local_only: bool):
    from sentence_transformers import CrossEncoder

    dev = pick_device()
    kwargs: dict[str, Any] = {"device": dev, "max_length": 768, "local_files_only": local_only}
    if dev in ("cuda", "mps"):
        kwargs["model_kwargs"] = {"torch_dtype": "float16"}
    return CrossEncoder(model_name, **kwargs)


def has_local_hf_models_cached(embed_model: str = EMBED_MODEL) -> bool:
    """Fast <0.1ms filesystem check for cached HuggingFace weights (avoids importing PyTorch when uncached)."""
    import os
    from pathlib import Path

    hf_home = Path(os.getenv("HF_HOME") or (Path.home() / ".cache" / "huggingface"))
    hub_dir = Path(os.getenv("HUGGINGFACE_HUB_CACHE") or (hf_home / "hub"))
    folder = f"models--{embed_model.replace('/', '--')}"
    snapshots = hub_dir / folder / "snapshots"
    return snapshots.is_dir() and any(snapshots.iterdir())


class LocalTorchProvider:
    """Local SentenceTransformer + CrossEncoder provider (uses FP16 on CUDA/MPS)."""

    def __init__(self, embed_model: str = EMBED_MODEL, rerank_model: str = RERANK_MODEL, allow_download: bool = True):
        self.embed_model = embed_model
        self.rerank_model = rerank_model
        self.allow_download = allow_download

    def _get_embedder(self):
        try:
            return _cached_local_embedder(self.embed_model, True)
        except Exception:
            if not self.allow_download:
                raise
            return _cached_local_embedder(self.embed_model, False)

    def _get_reranker(self):
        try:
            return _cached_local_reranker(self.rerank_model, True)
        except Exception:
            if not self.allow_download:
                raise
            return _cached_local_reranker(self.rerank_model, False)

    def embed(self, texts: list[str], batch_size: int = 16) -> np.ndarray:
        vecs = self._get_embedder().encode(texts, normalize_embeddings=True, batch_size=batch_size)
        return np.asarray(vecs, dtype=np.float32)

    def rerank(self, query: str, documents: list[str]) -> list[float] | None:
        if not documents:
            return None
        pairs = [(query, d) for d in documents]
        scores = self._get_reranker().predict(pairs, batch_size=16)
        return [float(s) for s in scores]


def resolve_rag_provider(cfg: RuntimeConfig | None = None) -> tuple[str, CloudAPIProvider | LocalTorchProvider | None]:
    """Return `(mode_name, provider_or_None)`:
    - `"api"`: CloudAPIProvider
    - `"local"`: LocalTorchProvider
    - `"bm25"`: None (pure fast lexical retrieval, zero external/model calls)
    """
    cfg = cfg or RuntimeConfig.from_overrides()
    pref = cfg.rag_provider

    if pref == "bm25":
        return "bm25", None

    if pref == "api":
        if cfg.rag_api_key and cfg.rag_base_url:
            return "api", CloudAPIProvider(cfg.rag_api_key, cfg.rag_base_url, cfg.embed_model, cfg.rerank_model)
        return "bm25", None

    if pref == "local":
        return "local", LocalTorchProvider(cfg.embed_model, cfg.rerank_model, allow_download=True)

    # pref == "auto": prefer cloud API if key exists; else use local ONLY if already cached on disk
    if cfg.rag_api_key and cfg.rag_base_url:
        return "api", CloudAPIProvider(cfg.rag_api_key, cfg.rag_base_url, cfg.embed_model, cfg.rerank_model)
    if has_local_hf_models_cached(cfg.embed_model):
        return "local", LocalTorchProvider(cfg.embed_model, cfg.rerank_model, allow_download=False)
    return "bm25", None
