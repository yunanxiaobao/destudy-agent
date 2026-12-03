"""Embed chunks into lock-free `data/vectors.npz` via Cloud API or local bge-m3.

Usage:
    python -m data_pipeline.index                    # auto-detect API or local model
    python -m data_pipeline.index --provider api     # use RAG_API_KEY / SiliconFlow API (0MB download)
    python -m data_pipeline.index --provider local   # use local SentenceTransformer (FP16 on GPU/MPS)
"""
from __future__ import annotations

import argparse
import json

from rag.providers import CloudAPIProvider, LocalTorchProvider
from rag.vector_store import NumpyVectorStore
from settings import CHUNKS_PATH, RuntimeConfig, VECTORS_PATH


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", choices=["auto", "api", "local"], default="auto")
    ap.add_argument("--batch-size", type=int, default=24)
    args = ap.parse_args()

    if not CHUNKS_PATH.exists():
        from data_pipeline.seed_knowledge import build_seed_chunks

        build_seed_chunks()

    chunks = [json.loads(l) for l in CHUNKS_PATH.read_text(encoding="utf-8").splitlines() if l.strip()]
    cfg = RuntimeConfig.from_overrides({"rag_provider": args.provider})

    if args.provider == "api" or (args.provider == "auto" and cfg.rag_api_key):
        if not cfg.rag_api_key:
            raise RuntimeError("RAG_API_KEY is not set in .env for --provider api")
        prov = CloudAPIProvider(cfg.rag_api_key, cfg.rag_base_url, cfg.embed_model, cfg.rerank_model)
        mode_label = f"api ({cfg.embed_model})"
    else:
        prov = LocalTorchProvider(cfg.embed_model, cfg.rerank_model, allow_download=True)
        mode_label = f"local ({cfg.embed_model})"

    print(f"Encoding {len(chunks)} chunks with {mode_label}...")
    texts = [c["embed_text"] for c in chunks]
    vecs = prov.embed(texts, batch_size=args.batch_size)
    cids = [c["chunk_id"] for c in chunks]

    NumpyVectorStore.save(VECTORS_PATH, cids, vecs, model_name=cfg.embed_model)
    print(f"Saved {len(chunks)} float16 vectors (dim={vecs.shape[1]}) -> {VECTORS_PATH}")


if __name__ == "__main__":
    main()
