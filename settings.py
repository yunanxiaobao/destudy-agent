"""Global settings and per-request RuntimeConfig (supports .env defaults + BYOK overrides)."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
CHUNKS_PATH = DATA_DIR / "chunks.jsonl"
VECTORS_PATH = DATA_DIR / "vectors.npz"
QDRANT_PATH = DATA_DIR / "qdrant"  # kept for legacy compatibility
PROGRAMS_PATH = DATA_DIR / "programs.yaml"
PROGRAMS_DB_PATH = DATA_DIR / "programs.db"
DAAD_PATH = DATA_DIR / "daad_programs.json"
EXTRACTED_PROGRAMS_PATH = DATA_DIR / "extracted_programs.json"
FACTS_PATH = DATA_DIR / "facts.yaml"
PROFILE_PATH = DATA_DIR / "profile.json"
TRACES_PATH = DATA_DIR / "traces.jsonl"
SESSIONS_DB_PATH = DATA_DIR / "sessions.db"
DOCUMENTS_DIR = DATA_DIR / "documents"
VAULT_DIR = DATA_DIR / "vault"
AUTOMATION_SNAPSHOTS_DIR = DATA_DIR / "automation_snapshots"
BROWSER_PROFILES_DIR = DATA_DIR / "browser_profiles"
DESTUDY_HEADLESS = os.getenv("DESTUDY_HEADLESS", "false").strip().lower() in ("1", "true", "yes")
DESTUDY_BROWSER_CHANNEL = os.getenv("DESTUDY_BROWSER_CHANNEL", "auto").strip().lower()
MAX_DOCUMENT_UPLOAD_MB = float(os.getenv("DESTUDY_MAX_DOC_UPLOAD_MB", "25.0"))
DEFAULT_PORTAL_MAX_PDF_MB = 10.0
GENERIC_AGENT_MAX_STEPS = max(1, min(30, int(os.getenv("DESTUDY_GENERIC_AGENT_MAX_STEPS", "18"))))
GENERIC_AGENT_MAX_TOKENS = max(1000, int(os.getenv("DESTUDY_GENERIC_AGENT_MAX_TOKENS", "24000")))
GENERIC_AGENT_STAGNATION_LIMIT = max(2, min(8, int(os.getenv("DESTUDY_GENERIC_AGENT_STAGNATION_LIMIT", "3"))))
STATUS_POLL_INTERVAL_HOURS = max(0.5, min(168.0, float(os.getenv("DESTUDY_STATUS_POLL_INTERVAL_HOURS", "12.0"))))
_DEFAULT_SCHED_ENABLED = "false" if ("pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ) else "true"
ENABLE_STATUS_SCHEDULER = os.getenv("DESTUDY_ENABLE_STATUS_SCHEDULER", _DEFAULT_SCHED_ENABLED).strip().lower() in (
    "1",
    "true",
    "yes",
)
STATUS_SCHEDULER_TICK_SECONDS = max(5.0, float(os.getenv("DESTUDY_STATUS_SCHEDULER_TICK_SECONDS", "300.0")))
IMAP_SOCKET_TIMEOUT_SECONDS = max(3.0, float(os.getenv("DESTUDY_IMAP_TIMEOUT_SECONDS", "15.0")))
IMAP_INITIAL_LOOKBACK_DAYS = max(1, int(os.getenv("DESTUDY_IMAP_INITIAL_LOOKBACK_DAYS", "30")))
IMAP_INITIAL_MAX_MESSAGES = max(1, int(os.getenv("DESTUDY_IMAP_INITIAL_MAX_MESSAGES", "100")))
PROMPTS_DIR = ROOT / "prompts"
FRONTEND_DIST_DIR = ROOT / "frontend" / "dist"

COLLECTION = "destudy_chunks"

# LLM defaults
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_BASE_URL = (os.getenv("OPENAI_BASE_URL") or "").strip() or None
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip()
OPENAI_FAST_MODEL = (os.getenv("OPENAI_FAST_MODEL") or "").strip()

# RAG (Embedding + Reranker) defaults
# RAG_PROVIDER: "auto" | "api" | "local" | "bm25"
RAG_PROVIDER = os.getenv("RAG_PROVIDER", "auto").strip().lower()
RAG_API_KEY = (os.getenv("RAG_API_KEY") or "").strip()
RAG_BASE_URL = (os.getenv("RAG_BASE_URL") or "https://api.siliconflow.cn/v1").strip()
EMBED_MODEL = os.getenv("EMBED_MODEL", "BAAI/bge-m3").strip()
RERANK_MODEL = os.getenv("RERANK_MODEL", "BAAI/bge-reranker-v2-m3").strip()
DEVICE = os.getenv("DEVICE", "").strip()  # "", "mps", "cuda", "cpu" ("" = auto)

USER_AGENT = "DeStudyAgentBot/2.0 (open-source study assistant; respects robots.txt)"

# Built-in provider presets surfaced to the Web UI for 1-click configuration
PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "siliconflow",
        "name": "SiliconFlow 硅基流动（推荐：一站式支持 DeepSeek + 免费 bge-m3 检索重排）",
        "llm_base_url": "https://api.siliconflow.cn/v1",
        "llm_model": "deepseek-ai/DeepSeek-V3",
        "fast_llm_model": "Qwen/Qwen2.5-7B-Instruct",
        "rag_base_url": "https://api.siliconflow.cn/v1",
        "embed_model": "BAAI/bge-m3",
        "rerank_model": "BAAI/bge-reranker-v2-m3",
        "supports_rag_api": True,
    },
    {
        "id": "deepseek",
        "name": "DeepSeek 官方 API",
        "llm_base_url": "https://api.deepseek.com/v1",
        "llm_model": "deepseek-chat",
        "fast_llm_model": "deepseek-chat",
        "rag_base_url": "https://api.siliconflow.cn/v1",
        "embed_model": "BAAI/bge-m3",
        "rerank_model": "BAAI/bge-reranker-v2-m3",
        "supports_rag_api": False,
    },
    {
        "id": "dashscope",
        "name": "阿里云百炼（通义千问 Qwen）",
        "llm_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "llm_model": "qwen-plus",
        "fast_llm_model": "qwen-turbo",
        "rag_base_url": "https://api.siliconflow.cn/v1",
        "embed_model": "BAAI/bge-m3",
        "rerank_model": "BAAI/bge-reranker-v2-m3",
        "supports_rag_api": False,
    },
    {
        "id": "openai",
        "name": "OpenAI 官方 / 兼容代理",
        "llm_base_url": "https://api.openai.com/v1",
        "llm_model": "gpt-4.1-mini",
        "fast_llm_model": "gpt-4.1-nano",
        "rag_base_url": "https://api.jina.ai/v1",
        "embed_model": "BAAI/bge-m3",
        "rerank_model": "jina-reranker-v2-base-multilingual",
        "supports_rag_api": False,
    },
    {
        "id": "gemini",
        "name": "Google Gemini（单 Key 一站式支持 Gemini 3.8 Flash + 原生 Embedding 向量检索）",
        "llm_base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "llm_model": "gemini-3.8-flash",
        "fast_llm_model": "gemini-3.5-flash-lite",
        "rag_base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "embed_model": "gemini-embedding-001",
        "rerank_model": "",
        "supports_rag_api": True,
    },
    {
        "id": "ollama",
        "name": "Ollama 本地模型",
        "llm_base_url": "http://127.0.0.1:11434/v1",
        "llm_model": "qwen2.5:7b",
        "fast_llm_model": "qwen2.5:7b",
        "rag_base_url": "",
        "embed_model": "BAAI/bge-m3",
        "rerank_model": "BAAI/bge-reranker-v2-m3",
        "supports_rag_api": False,
    },
]


def is_placeholder_key(key: str | None) -> bool:
    if not key:
        return True
    k = key.strip()
    return not k or k in ("sk-...", "your-api-key", "changeme")


def server_has_default_llm_key() -> bool:
    if not is_placeholder_key(OPENAI_API_KEY):
        return True
    # Local Ollama does not strictly require a real key when base_url is localhost
    if OPENAI_BASE_URL and ("127.0.0.1" in OPENAI_BASE_URL or "localhost" in OPENAI_BASE_URL):
        return True
    return False


@dataclass(frozen=True)
class RuntimeConfig:
    """Immutable per-request runtime configuration (never persisted to trace logs)."""

    llm_api_key: str = ""
    llm_base_url: str | None = None
    llm_model: str = OPENAI_MODEL
    fast_llm_model: str = ""
    rag_provider: str = RAG_PROVIDER  # "auto" | "api" | "local" | "bm25"
    rag_api_key: str = ""
    rag_base_url: str = RAG_BASE_URL
    embed_model: str = EMBED_MODEL
    rerank_model: str = RERANK_MODEL

    @classmethod
    def from_overrides(cls, overrides: dict[str, Any] | None = None) -> "RuntimeConfig":
        ov = overrides or {}
        raw_llm_key = (ov.get("llm_api_key") or "").strip()
        llm_key = raw_llm_key if not is_placeholder_key(raw_llm_key) else (
            "" if is_placeholder_key(OPENAI_API_KEY) else OPENAI_API_KEY
        )
        llm_base = (ov.get("llm_base_url") or "").strip() or OPENAI_BASE_URL
        if not llm_key and llm_base and ("127.0.0.1" in llm_base or "localhost" in llm_base):
            llm_key = "ollama"

        llm_model = (ov.get("llm_model") or "").strip() or OPENAI_MODEL
        fast_model = (ov.get("fast_llm_model") or "").strip() or OPENAI_FAST_MODEL
        # Auto-upgrade retired gemini-2.5-flash cached in older browser localStorage
        if llm_base and "generativelanguage.googleapis.com" in llm_base:
            if llm_model == "gemini-2.5-flash":
                llm_model = "gemini-3.8-flash"
            if fast_model == "gemini-2.5-flash":
                fast_model = "gemini-3.5-flash-lite"
        rag_prov = (ov.get("rag_provider") or "").strip().lower() or RAG_PROVIDER

        raw_rag_key = (ov.get("rag_api_key") or "").strip()
        rag_base = (ov.get("rag_base_url") or "").strip() or RAG_BASE_URL
        # When LLM points to Gemini and no dedicated third-party RAG key is given, reuse Gemini's native Embeddings API!
        is_gemini_llm = bool(llm_base and "generativelanguage.googleapis.com" in llm_base)
        if is_gemini_llm and is_placeholder_key(raw_rag_key) and is_placeholder_key(RAG_API_KEY):
            rag_base = llm_base

        if not is_placeholder_key(raw_rag_key):
            rag_key = raw_rag_key
        elif not is_placeholder_key(RAG_API_KEY):
            rag_key = RAG_API_KEY
        elif llm_base and rag_base and llm_base.rstrip("/") == rag_base.rstrip("/") and not is_placeholder_key(llm_key):
            # Convenient auto-reuse when both LLM & RAG point to SiliconFlow or Google Gemini
            rag_key = llm_key
        else:
            rag_key = ""

        embed_m = (ov.get("embed_model") or "").strip() or EMBED_MODEL
        rerank_m = (ov.get("rerank_model") if ov.get("rerank_model") is not None else RERANK_MODEL).strip()
        if "generativelanguage.googleapis.com" in rag_base:
            if embed_m == "BAAI/bge-m3":
                embed_m = "gemini-embedding-001"
            rerank_m = ""
        return cls(
            llm_api_key=llm_key,
            llm_base_url=llm_base,
            llm_model=llm_model,
            fast_llm_model=fast_model,
            rag_provider=rag_prov,
            rag_api_key=rag_key,
            rag_base_url=rag_base,
            embed_model=embed_m,
            rerank_model=rerank_m,
        )

    @property
    def has_llm_key(self) -> bool:
        return not is_placeholder_key(self.llm_api_key)

    @property
    def effective_fast_model(self) -> str:
        return self.fast_llm_model or self.llm_model


def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")


def pick_device() -> str:
    if DEVICE:
        return DEVICE
    try:
        import torch

        if torch.backends.mps.is_available():
            return "mps"
        if torch.cuda.is_available():
            return "cuda"
    except Exception:
        pass
    return "cpu"
