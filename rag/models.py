"""Lazy model / client helpers (preserves compatibility with evaluation & pipeline scripts)."""
from __future__ import annotations

from openai import AsyncOpenAI, OpenAI

from rag.providers import LocalTorchProvider
from rag.resilience import CLIENT_POOL
from settings import RuntimeConfig


def get_embedder():
    return LocalTorchProvider(allow_download=True)._get_embedder()


def get_reranker():
    return LocalTorchProvider(allow_download=True)._get_reranker()


def get_llm(cfg: RuntimeConfig | None = None) -> OpenAI:
    rc = cfg or RuntimeConfig.from_overrides()
    if not rc.has_llm_key:
        raise RuntimeError("未配置大模型 API Key（请在网页右上角「设置」或项目根目录 .env 中填入 API Key）")
    return CLIENT_POOL.get_sync_openai(api_key=rc.llm_api_key, base_url=rc.llm_base_url)


def get_async_llm(cfg: RuntimeConfig | None = None) -> AsyncOpenAI:
    rc = cfg or RuntimeConfig.from_overrides()
    if not rc.has_llm_key:
        raise RuntimeError("未配置大模型 API Key（请在网页右上角「设置」或项目根目录 .env 中填入 API Key）")
    return CLIENT_POOL.get_async_openai(api_key=rc.llm_api_key, base_url=rc.llm_base_url)
