"""Bounded HTTP/OpenAI connection pools, thread-safe TTL caches, and retry/timeout guards.

Security invariant:
  - Raw API keys are NEVER logged or exposed in cache/pool stats. Pool keys use SHA-256 digests.
"""
from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, TypeVar

import httpx
from openai import AsyncOpenAI, OpenAI

T = TypeVar("T")


def _key_fingerprint(api_key: str | None) -> str:
    if not api_key:
        return "anon"
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


class TTLCache:
    """Thread-safe bounded LRU cache with monotonic TTL expiration and hit/miss telemetry."""

    def __init__(self, maxsize: int = 256, ttl_seconds: float = 900.0):
        self.maxsize = max(1, maxsize)
        self.ttl_seconds = ttl_seconds
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: Any) -> tuple[bool, Any]:
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                self.misses += 1
                return False, None
            exp, val = item
            if now >= exp:
                self._data.pop(key, None)
                self.misses += 1
                return False, None
            self._data.move_to_end(key)
            self.hits += 1
            return True, val

    def set(self, key: Any, value: Any, ttl_seconds: float | None = None) -> None:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        exp = time.monotonic() + ttl
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = (exp, value)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self.hits = 0
            self.misses = 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self.hits + self.misses
            return {
                "size": len(self._data),
                "maxsize": self.maxsize,
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate": round(self.hits / total, 4) if total > 0 else 0.0,
            }


class ClientPool:
    """Bounded LRU connection pool for AsyncOpenAI, OpenAI, and httpx.Client."""

    def __init__(self, max_clients: int = 32):
        self.max_clients = max(4, max_clients)
        self._async_llm: OrderedDict[tuple[str, str], AsyncOpenAI] = OrderedDict()
        self._sync_llm: OrderedDict[tuple[str, str], OpenAI] = OrderedDict()
        self._http_sync: OrderedDict[tuple[str, float], httpx.Client] = OrderedDict()
        self._lock = threading.Lock()

    def get_async_openai(self, api_key: str, base_url: str | None = None, timeout: float = 45.0) -> AsyncOpenAI:
        norm_base = (base_url or "https://api.openai.com/v1").rstrip("/")
        pool_key = (norm_base, _key_fingerprint(api_key))
        with self._lock:
            client = self._async_llm.get(pool_key)
            if client is not None:
                self._async_llm.move_to_end(pool_key)
                return client
            client = AsyncOpenAI(
                api_key=api_key or "sk-placeholder",
                base_url=base_url,
                timeout=timeout,
                max_retries=1,
            )
            self._async_llm[pool_key] = client
            while len(self._async_llm) > self.max_clients:
                self._async_llm.popitem(last=False)
            return client

    def get_sync_openai(self, api_key: str, base_url: str | None = None, timeout: float = 45.0) -> OpenAI:
        norm_base = (base_url or "https://api.openai.com/v1").rstrip("/")
        pool_key = (norm_base, _key_fingerprint(api_key))
        with self._lock:
            client = self._sync_llm.get(pool_key)
            if client is not None:
                self._sync_llm.move_to_end(pool_key)
                return client
            client = OpenAI(
                api_key=api_key or "sk-placeholder",
                base_url=base_url,
                timeout=timeout,
                max_retries=1,
            )
            self._sync_llm[pool_key] = client
            while len(self._sync_llm) > self.max_clients:
                _, evicted = self._sync_llm.popitem(last=False)
                try:
                    evicted.close()
                except Exception:
                    pass
            return client

    def get_httpx_sync(self, scope: str, timeout: float = 20.0, headers: dict[str, str] | None = None) -> httpx.Client:
        pool_key = (scope, float(timeout))
        with self._lock:
            client = self._http_sync.get(pool_key)
            if client is not None and not client.is_closed:
                self._http_sync.move_to_end(pool_key)
                return client
            client = httpx.Client(
                timeout=timeout,
                headers=headers,
                limits=httpx.Limits(max_keepalive_connections=16, max_connections=32),
            )
            self._http_sync[pool_key] = client
            while len(self._http_sync) > self.max_clients:
                _, evicted = self._http_sync.popitem(last=False)
                try:
                    evicted.close()
                except Exception:
                    pass
            return client

    async def aclose_all(self) -> None:
        with self._lock:
            async_clients = list(self._async_llm.values())
            sync_clients = list(self._sync_llm.values())
            http_clients = list(self._http_sync.values())
            self._async_llm.clear()
            self._sync_llm.clear()
            self._http_sync.clear()
        for c in sync_clients:
            try:
                c.close()
            except Exception:
                pass
        for c in http_clients:
            try:
                c.close()
            except Exception:
                pass
        for ac in async_clients:
            try:
                await ac.close()
            except Exception:
                pass

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "async_llm_clients": len(self._async_llm),
                "sync_llm_clients": len(self._sync_llm),
                "sync_http_clients": len(self._http_sync),
            }


def is_retriable_exception(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
        return False
    msg = str(exc).lower()
    if any(code in msg for code in ("401", "403", "invalid_api_key", "authentication")):
        return False
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException, httpx.TransportError)):
        return True
    return any(tok in msg for tok in ("429", "rate limit", "500", "502", "503", "504", "connection", "timeout"))


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    retries: int = 2,
    base_delay: float = 0.35,
    timeout: float | None = 25.0,
) -> T:
    """Execute async callable with per-attempt timeout and exponential backoff; never swallows CancelledError."""
    last_exc: BaseException | None = None
    for attempt in range(retries + 1):
        try:
            if timeout is not None:
                return await asyncio.wait_for(fn(), timeout=timeout)
            return await fn()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt >= retries or not is_retriable_exception(exc):
                raise
            await asyncio.sleep(base_delay * (2**attempt))
    assert last_exc is not None
    raise last_exc


# Process-wide shared instances
CLIENT_POOL = ClientPool(max_clients=32)
EMBED_CACHE = TTLCache(maxsize=512, ttl_seconds=900.0)
RERANK_CACHE = TTLCache(maxsize=256, ttl_seconds=900.0)
ROBOTS_CACHE = TTLCache(maxsize=128, ttl_seconds=1800.0)
LIVE_PAGE_CACHE = TTLCache(maxsize=128, ttl_seconds=900.0)


def get_resilience_stats() -> dict[str, Any]:
    return {
        "client_pool": CLIENT_POOL.stats(),
        "caches": {
            "embed": EMBED_CACHE.stats(),
            "rerank": RERANK_CACHE.stats(),
            "live_page": LIVE_PAGE_CACHE.stats(),
        },
    }
