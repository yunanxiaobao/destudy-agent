"""Lightweight in-memory sliding-window rate limiter for server-default API key usage.

Visitors supplying their own BYOK `llm_api_key` bypass this limiter completely.
Configurable via environment variables:
  - FREE_TIER_RATE_LIMIT_PER_HOUR: max requests per client IP per rolling hour (default: 20, 0 = disabled)
  - FREE_TIER_DAILY_GLOBAL_LIMIT: max total default-key requests per rolling 24h (default: 300, 0 = disabled)
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Any

from fastapi import Request

from settings import is_placeholder_key

_LOCK = threading.Lock()
_IP_HITS: dict[str, deque[float]] = {}
_GLOBAL_HITS: deque[float] = deque()

_HOUR_SECONDS = 3600.0
_DAY_SECONDS = 86400.0


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(0, int(raw.strip()))
    except ValueError:
        return default


def extract_client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _prune(bucket: deque[float], cutoff: float) -> None:
    while bucket and bucket[0] < cutoff:
        bucket.popleft()


def check_default_key_rate_limit(
    request: Request,
    config_overrides: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Return `(allowed, error_message)`.

    Always allows requests that provide a non-placeholder BYOK `llm_api_key`.
    """
    ov = config_overrides or {}
    if not is_placeholder_key(ov.get("llm_api_key")):
        return True, None

    per_ip_hour = _env_int("FREE_TIER_RATE_LIMIT_PER_HOUR", 20)
    daily_global = _env_int("FREE_TIER_DAILY_GLOBAL_LIMIT", 300)
    if per_ip_hour <= 0 and daily_global <= 0:
        return True, None

    now = time.monotonic()
    ip = extract_client_ip(request)

    with _LOCK:
        if daily_global > 0:
            _prune(_GLOBAL_HITS, now - _DAY_SECONDS)
            if len(_GLOBAL_HITS) >= daily_global:
                return (
                    False,
                    f"演示站点今日免费公共体验额度（{daily_global} 次/天）已用完。"
                    "请点击右上角「模型与个人档案」填入你自己的 API Key（支持 SiliconFlow / DeepSeek / OpenAI / Gemini）继续无限制体验。",
                )

        if per_ip_hour > 0:
            bucket = _IP_HITS.get(ip)
            if bucket is None:
                bucket = deque()
                _IP_HITS[ip] = bucket
            _prune(bucket, now - _HOUR_SECONDS)
            if len(bucket) >= per_ip_hour:
                retry_mins = max(1, int((_HOUR_SECONDS - (now - bucket[0])) / 60) + 1)
                return (
                    False,
                    f"免费体验额度已达上限（每小时 {per_ip_hour} 次，预计约 {retry_mins} 分钟后恢复）。"
                    "你也可以点击右上角「模型与个人档案」填入自己的 API Key，立即解锁无限制对话。",
                )
            bucket.append(now)

        if daily_global > 0:
            _GLOBAL_HITS.append(now)

        # Prevent unbounded IP map growth under long uptimes
        if len(_IP_HITS) > 2048:
            cutoff = now - _HOUR_SECONDS
            stale = [k for k, dq in _IP_HITS.items() if not dq or dq[-1] < cutoff]
            for k in stale:
                _IP_HITS.pop(k, None)

    return True, None


def reset_rate_limits() -> None:
    """Clear in-memory counters (intended for unit tests)."""
    with _LOCK:
        _IP_HITS.clear()
        _GLOBAL_HITS.clear()
