"""Shared deterministic & BYOK LLM utilities across DeStudy v3 portal adapters.

Security invariants enforced here:
  1. Every outbound LLM message payload is unconditionally passed through `SECRET_REDACTOR.scrub_obj`
     before leaving the process, guaranteeing zero plaintext credential exposure.
  2. Token accounting (`prompt_tokens`, `completion_tokens`, `total_tokens`) is normalized across
     OpenAI-compatible providers so `GenericLlmBrowserAdapter` enforces hard token budgets reliably.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Mapping

from automation.adapters import AutomationPauseInterrupt
from automation.browser_manager import SafePageDriver
from automation.vault import SECRET_REDACTOR
from rag.providers import create_json_completion_async
from rag.resilience import CLIENT_POOL
from settings import RuntimeConfig

StepProgressCallback = Callable[[str, str], Awaitable[None] | None]

COMMON_CAPTCHA_SELECTORS: tuple[str, ...] = (
    "[data-captcha-active='true']",
    "[data-2fa-active='true']",
    "[data-email-verification-active='true']",
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "iframe[src*='turnstile']",
    ".cf-turnstile",
    ".g-recaptcha",
    ".h-captcha",
)

COMMON_PAYMENT_GATE_SELECTORS: tuple[str, ...] = (
    "[data-payment-gate='active']",
    "#uni-assist-payment-gate",
    "#portal-payment-gate",
    "form[data-checkout-payment='required']",
)


class GenericAgentCircuitBreakerError(RuntimeError):
    """Raised when the Generic LLM Browser Agent trips step, token, or stagnation safety limits."""

    def __init__(
        self,
        reason_code: str,
        message: str,
        *,
        steps_used: int = 0,
        tokens_used: int = 0,
        keep_window_open: bool = True,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.steps_used = steps_used
        self.tokens_used = tokens_used
        self.keep_window_open = keep_window_open


async def notify_step(cb: StepProgressCallback | None, step_id: str, msg: str) -> None:
    if cb is None:
        return
    res = cb(step_id, msg)
    if res is not None and hasattr(res, "__await__"):
        await res  # type: ignore[misc]


async def wait_page_settled(driver: SafePageDriver, *, expect_url_part: str = "") -> None:
    """Wait for page navigation and async page boot hooks (fast no-op on server-rendered pages)."""
    for _ in range(40):
        try:
            state = await driver.evaluate(
                """(urlPart) => {
                    if (urlPart && !window.location.href.toLowerCase().includes(urlPart)) {
                        return false;
                    }
                    if (document.readyState === 'loading') return false;
                    if (document.body && document.body.dataset && document.body.dataset.awaitInit === 'true') {
                        return document.body.dataset.initDone === 'true';
                    }
                    return true;
                }""",
                expect_url_part.lower(),
            )
            if state:
                return
        except Exception:
            pass
        await asyncio.sleep(0.05)


async def check_captcha_or_2fa(
    driver: SafePageDriver,
    step_cursor: str,
    *,
    selectors: tuple[str, ...] = COMMON_CAPTCHA_SELECTORS,
    custom_message: str = "",
) -> None:
    for sel in selectors:
        if await driver.is_visible(sel):
            msg = custom_message or (
                "检测到门户验证码、邮件激活码或双因素认证 (CAPTCHA / 2FA)，自动化已立即暂停。"
                "请在已打开的浏览器窗口中亲自完成验证，完成后点击「继续执行」。"
            )
            raise AutomationPauseInterrupt("need_captcha", msg, step_cursor=step_cursor)


async def check_payment_gate(
    driver: SafePageDriver,
    step_cursor: str,
    *,
    selectors: tuple[str, ...] = COMMON_PAYMENT_GATE_SELECTORS,
    custom_message: str = "",
) -> None:
    for sel in selectors:
        if await driver.is_visible(sel):
            msg = custom_message or (
                "检测到网申费用结算步骤，系统严禁自动扣款。"
                "请在已打开的浏览器窗口自行完成缴费或免缴确认，完成后点击「继续执行」以生成提交前核对报告。"
            )
            raise AutomationPauseInterrupt("need_payment", msg, step_cursor=step_cursor)


def match_select_option_deterministically(target_val: str, options: list[dict[str, str]]) -> str | None:
    low = (target_val or "").strip().lower()
    if not low:
        return None
    for opt in options:
        ov = str(opt.get("value") or "")
        ot = str(opt.get("text") or opt.get("label") or "")
        if not ov:
            continue
        if ov.lower() == low or ot.lower() == low or low in ot.lower() or (ot and ot.lower() in low):
            return ov
    return None


def sanitize_profile_for_llm(profile: Mapping[str, Any]) -> dict[str, Any]:
    forbidden_keys = {"password", "secret", "llm_api_key", "rag_api_key", "token", "credential_id"}
    filtered = {
        k: v
        for k, v in dict(profile).items()
        if str(k).strip().lower() not in forbidden_keys and v not in (None, "")
    }
    return SECRET_REDACTOR.scrub_obj(filtered)


def sanitize_program_for_llm(program: Mapping[str, Any]) -> dict[str, Any]:
    return SECRET_REDACTOR.scrub_obj(
        {
            "id": program.get("id"),
            "university": program.get("university"),
            "name": program.get("name"),
            "degree": program.get("degree") or "M.Sc.",
            "field": program.get("field"),
            "notes": str(program.get("notes") or "")[:400],
        }
    )


def extract_usage_tokens(usage: Any, *, estimated_prompt_chars: int = 0) -> dict[str, int]:
    """Normalize token usage object or dict; estimate conservatively if provider omits usage."""
    if isinstance(usage, dict):
        p = int(usage.get("prompt_tokens") or 0)
        c = int(usage.get("completion_tokens") or 0)
        t = int(usage.get("total_tokens") or (p + c))
        if t > 0:
            return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": t}
    elif usage is not None:
        p = int(getattr(usage, "prompt_tokens", 0) or 0)
        c = int(getattr(usage, "completion_tokens", 0) or 0)
        t = int(getattr(usage, "total_tokens", 0) or (p + c))
        if t > 0:
            return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": t}

    est_p = max(1, estimated_prompt_chars // 4) if estimated_prompt_chars > 0 else 0
    return {"prompt_tokens": est_p, "completion_tokens": 60 if est_p else 0, "total_tokens": est_p + (60 if est_p else 0)}


async def call_byok_json_llm(
    runtime_config: RuntimeConfig,
    messages: list[dict[str, Any]],
    *,
    use_fast_model: bool = True,
    timeout: float = 20.0,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Scrub outbound messages with `SECRET_REDACTOR` and execute a structured JSON completion via BYOK."""
    if not runtime_config or not runtime_config.has_llm_key:
        raise ValueError("Missing BYOK LLM API key in RuntimeConfig")

    clean_messages: list[dict[str, Any]] = SECRET_REDACTOR.scrub_obj(messages)
    est_chars = sum(len(str(m.get("content") or "")) for m in clean_messages)

    model = runtime_config.effective_fast_model if use_fast_model else runtime_config.llm_model
    client = CLIENT_POOL.get_async_openai(
        runtime_config.llm_api_key,
        runtime_config.llm_base_url,
        timeout=timeout,
    )
    parsed, raw_usage = await create_json_completion_async(
        llm_client=client,
        model=model,
        messages=clean_messages,
        temperature=0.0,
        timeout=timeout,
    )
    usage_dict = extract_usage_tokens(raw_usage, estimated_prompt_chars=est_chars)
    return parsed, usage_dict
