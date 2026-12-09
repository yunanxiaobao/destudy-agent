"""Portal Automation Adapters Registry (Milestone 3: `UniAssistAdapter`, `HisInOneAdapter`, `GenericLlmBrowserAdapter`)."""
from __future__ import annotations

from typing import Any

from automation.contracts import SuspendReason


class AutomationPauseInterrupt(Exception):
    """Raised by an adapter when human takeover is required (`need_credential`, `need_profile_name`, `need_captcha`, `need_payment`)."""

    def __init__(self, reason: SuspendReason, message: str, *, step_cursor: str = "") -> None:
        super().__init__(message)
        self.reason: SuspendReason = reason
        self.message = message
        self.step_cursor = step_cursor


class AdapterNotAvailableInMilestoneError(NotImplementedError):
    """Raised when attempting browser execution for an unregistered adapter."""


from automation.adapters.generic_llm import GenericLlmBrowserAdapter  # noqa: E402
from automation.adapters.hisinone import HisInOneAdapter  # noqa: E402
from automation.adapters.uni_assist import UniAssistAdapter  # noqa: E402

_ADAPTER_REGISTRY: dict[str, Any] = {
    "uni-assist": UniAssistAdapter(),
    "hisinone": HisInOneAdapter(),
    "generic_llm": GenericLlmBrowserAdapter(),
}


def get_registered_adapter(adapter_id: str) -> Any:
    adapter = _ADAPTER_REGISTRY.get(adapter_id)
    if adapter is None:
        raise AdapterNotAvailableInMilestoneError(
            f"执行器 '{adapter_id}' 当前未注册或未启用。"
        )
    return adapter


def set_adapter_for_testing(adapter_id: str, adapter_instance: Any) -> Any:
    """Dependency-injection seam for offline tests (avoids exposing URL overrides on public REST APIs)."""
    prev = _ADAPTER_REGISTRY.get(adapter_id)
    if adapter_instance is None:
        _ADAPTER_REGISTRY.pop(adapter_id, None)
    else:
        _ADAPTER_REGISTRY[adapter_id] = adapter_instance
    return prev


__all__ = [
    "AdapterNotAvailableInMilestoneError",
    "AutomationPauseInterrupt",
    "GenericLlmBrowserAdapter",
    "HisInOneAdapter",
    "UniAssistAdapter",
    "get_registered_adapter",
    "set_adapter_for_testing",
]
