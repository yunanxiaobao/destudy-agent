"""Unit tests for default-key sliding-window rate limiting and BYOK bypass."""
from __future__ import annotations

from types import SimpleNamespace

from backend.rate_limit import check_default_key_rate_limit, reset_rate_limits


def _fake_request(ip: str = "1.2.3.4", xff: str | None = None):
    headers = {}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=ip))


def test_per_ip_rate_limit_and_byok_bypass(monkeypatch):
    reset_rate_limits()
    monkeypatch.setenv("FREE_TIER_RATE_LIMIT_PER_HOUR", "2")
    monkeypatch.setenv("FREE_TIER_DAILY_GLOBAL_LIMIT", "10")

    req = _fake_request(xff="203.0.113.5, 10.0.0.1")
    assert check_default_key_rate_limit(req, {}) == (True, None)
    assert check_default_key_rate_limit(req, {}) == (True, None)

    allowed, msg = check_default_key_rate_limit(req, {})
    assert not allowed
    assert msg and "2" in msg

    # Visitor bringing their own API key must bypass the limiter
    assert check_default_key_rate_limit(req, {"llm_api_key": "sk-user-byok-key"}) == (True, None)

    # A different IP still has its own quota
    other_req = _fake_request(xff="198.51.100.9")
    assert check_default_key_rate_limit(other_req, {}) == (True, None)
    reset_rate_limits()


def test_global_daily_rate_limit(monkeypatch):
    reset_rate_limits()
    monkeypatch.setenv("FREE_TIER_RATE_LIMIT_PER_HOUR", "10")
    monkeypatch.setenv("FREE_TIER_DAILY_GLOBAL_LIMIT", "2")

    assert check_default_key_rate_limit(_fake_request("1.1.1.1"), {}) == (True, None)
    assert check_default_key_rate_limit(_fake_request("2.2.2.2"), {}) == (True, None)

    allowed, msg = check_default_key_rate_limit(_fake_request("3.3.3.3"), {})
    assert not allowed
    assert msg and "今日免费公共体验额度" in msg
    reset_rate_limits()
