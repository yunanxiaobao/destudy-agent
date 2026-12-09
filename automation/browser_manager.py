"""Playwright Persistent Browser Context Manager & Submission-Gated `SafePageDriver`.

Responsibilities (DeStudy v3 Milestone 2):
  1. Long-lived dedicated background event loop (`WindowsProactorEventLoopPolicy` on Windows) so live
     `BrowserContext` and `Page` instances survive across multiple FastAPI / TestClient requests
     during `need_captcha`, `need_payment`, and `ready_for_user_submit` human handoffs.
  2. Workspace- and portal-isolated persistent profile directories:
     `data/browser_profiles/<workspace_id>/<portal_key>/`
  3. Automatic browser binary fallback: bundled Playwright Chromium -> native `chrome` -> native `msedge`.
  4. Per-`(workspace_id, portal_key)` concurrency lock + window `close` event listener:
     if the user manually closes the headed browser window while paused or at `ready_for_user_submit`,
     immediately releases the portal mutex lock and notifies the runner to mark the run `cancelled`.
  5. `SafePageDriver`: inspects both selector metadata AND live DOM button text/attributes via
     `SubmissionSafetyGate.assert_action_allowed(...)` BEFORE executing any click or Enter key press,
     making accidental final submission impossible.
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
import threading
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from agent.state_store import sanitize_id
from automation.contracts import (
    ForbiddenAutoSubmitError,
    ReadOnlyStatusGuard,
    SubmissionSafetyGate,
)
from automation.vault import CompositeCredentialVault, get_credential_vault
from settings import (
    AUTOMATION_SNAPSHOTS_DIR,
    BROWSER_PROFILES_DIR,
    DESTUDY_BROWSER_CHANNEL,
    DESTUDY_HEADLESS,
)

T = TypeVar("T")


class PortalSessionBusyError(RuntimeError):
    """Raised when the same `(workspace_id, portal_key)` already holds an active browser session."""


def sanitize_portal_dir_name(portal_key: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "__", (portal_key or "portal").strip()).strip("_.")
    return cleaned[:80] or "portal"


def resolve_browser_profile_dir(
    workspace_id: str,
    portal_key: str,
    *,
    profiles_root: Path = BROWSER_PROFILES_DIR,
) -> Path:
    ws_id = sanitize_id(workspace_id, "ws")
    p_dir = sanitize_portal_dir_name(portal_key)
    root_resolved = Path(profiles_root).resolve()
    target = (root_resolved / ws_id / p_dir).resolve()
    if not target.is_relative_to(root_resolved):
        raise PermissionError("Browser profile path escapes profiles_root")
    return target


def resolve_snapshot_file_path(
    workspace_id: str,
    relpath: str,
    *,
    snapshots_root: Path = AUTOMATION_SNAPSHOTS_DIR,
) -> Path:
    ws_id = sanitize_id(workspace_id, "ws")
    clean = (relpath or "").strip().replace("\\", "/")
    if not clean or clean.startswith("/") or ":" in clean:
        raise PermissionError("Invalid snapshot relative path")
    parts = [p for p in clean.split("/") if p]
    if any(p in (".", "..") for p in parts) or len(parts) != 2 or parts[0] != ws_id:
        raise PermissionError("Snapshot path escapes workspace scope")
    root_resolved = Path(snapshots_root).resolve()
    ws_resolved = (root_resolved / ws_id).resolve()
    target = (root_resolved / Path(*parts)).resolve()
    if not target.is_relative_to(ws_resolved):
        raise PermissionError("Snapshot path traversal blocked")
    return target


class SafePageDriver:
    """Security-gated wrapper around a Playwright `Page` enforcing `SubmissionSafetyGate` & Vault isolation.

    Transparently dispatches all Playwright async calls onto the owning `BrowserSessionManager` loop
    so callers from FastAPI, `TestClient`, or standalone `asyncio.run()` never hit cross-loop errors.
    """

    def __init__(
        self,
        page: Any,
        browser_loop: asyncio.AbstractEventLoop | None = None,
        *,
        read_only_status_mode: bool = False,
    ) -> None:
        self._page = page
        self._browser_loop = browser_loop
        self.read_only_status_mode = read_only_status_mode

    async def _dispatch(self, coro: Coroutine[Any, Any, T]) -> T:
        if self._browser_loop is None:
            return await coro
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._browser_loop:
            return await coro
        fut = asyncio.run_coroutine_threadsafe(coro, self._browser_loop)
        return await asyncio.wrap_future(fut)

    @property
    def raw_page(self) -> Any:
        """Read-only access for benign DOM inspection on the browser loop."""
        return self._page

    @property
    def url(self) -> str:
        return str(self._page.url or "")

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        async def _op() -> Any:
            if arg is None:
                return await self._page.evaluate(expression)
            return await self._page.evaluate(expression, arg)

        return await self._dispatch(_op())

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout: float = 20000) -> None:
        async def _op() -> None:
            await self._page.goto(url, wait_until=wait_until, timeout=timeout)

        await self._dispatch(_op())

    async def _describe_locator_from_dom(self, loc: Any, selector: str, description: str) -> str:
        parts = [selector, description]
        try:
            meta = await loc.evaluate(
                """(el) => ({
                    tag: (el.tagName || '').toLowerCase(),
                    type: (el.getAttribute('type') || '').toLowerCase(),
                    text: (el.innerText || el.textContent || '').trim().slice(0, 200),
                    value: (el.value || el.getAttribute('value') || '').trim().slice(0, 200),
                    aria: (el.getAttribute('aria-label') || '').trim().slice(0, 200),
                    id: el.id || '',
                    name: el.getAttribute('name') || '',
                    testid: el.getAttribute('data-testid') || '',
                })"""
            )
            if isinstance(meta, dict):
                if meta.get("text"):
                    parts.append(str(meta["text"]))
                if meta.get("value"):
                    parts.append(str(meta["value"]))
                if meta.get("aria"):
                    parts.append(str(meta["aria"]))
                if meta.get("id"):
                    parts.append(f"id={meta['id']}")
                if meta.get("name"):
                    parts.append(f"name={meta['name']}")
                if meta.get("testid"):
                    parts.append(f"data-testid={meta['testid']}")
        except Exception:
            pass
        return " | ".join(p for p in parts if p)

    async def click(self, selector: str, *, description: str = "", timeout: float = 10000) -> None:
        # Gate 1: static selector & caller description check
        static_desc = f"{selector} {description}".strip()
        if self.read_only_status_mode:
            ReadOnlyStatusGuard.assert_readonly_click_allowed(static_desc)
        else:
            SubmissionSafetyGate.assert_action_allowed("click", static_desc)

        async def _op() -> None:
            loc = self._page.locator(selector).first
            await loc.wait_for(state="visible", timeout=timeout)
            # Gate 2: live DOM inspection of actual button label, value, id, and data-testid BEFORE clicking!
            live_desc = await self._describe_locator_from_dom(loc, selector, description)
            if self.read_only_status_mode:
                ReadOnlyStatusGuard.assert_readonly_click_allowed(live_desc)
            else:
                SubmissionSafetyGate.assert_action_allowed("click", live_desc)
            await loc.click(timeout=timeout)

        await self._dispatch(_op())

    async def fill(self, selector: str, value: str, *, timeout: float = 10000) -> None:
        async def _op() -> None:
            loc = self._page.locator(selector).first
            await loc.wait_for(state="visible", timeout=timeout)
            await loc.fill(str(value), timeout=timeout)

        await self._dispatch(_op())

    async def select_option(self, selector: str, value: str, *, timeout: float = 10000) -> str:
        async def _op() -> str:
            loc = self._page.locator(selector).first
            await loc.wait_for(state="visible", timeout=timeout)
            selected = await loc.select_option(value, timeout=timeout)
            return selected[0] if selected else value

        return await self._dispatch(_op())

    async def check(self, selector: str, *, timeout: float = 10000) -> None:
        async def _op() -> None:
            loc = self._page.locator(selector).first
            await loc.wait_for(state="visible", timeout=timeout)
            await loc.check(timeout=timeout)

        await self._dispatch(_op())

    async def press(self, selector: str, key: str, *, description: str = "", timeout: float = 10000) -> None:
        async def _op() -> None:
            loc = self._page.locator(selector).first
            await loc.wait_for(state="visible", timeout=timeout)
            if key.strip().lower() in ("enter", "return", " "):
                live_desc = await self._describe_locator_from_dom(loc, selector, description)
                if self.read_only_status_mode:
                    ReadOnlyStatusGuard.assert_readonly_click_allowed(live_desc)
                else:
                    SubmissionSafetyGate.assert_action_allowed("press", live_desc)
            await loc.press(key, timeout=timeout)

        await self._dispatch(_op())

    async def fill_secret_from_vault(
        self,
        selector: str,
        *,
        credential_id: str,
        vault: CompositeCredentialVault | None = None,
        timeout: float = 10000,
    ) -> None:
        """Inject plaintext secret directly from local Vault into `<input type='password'>` — zero logs/LLM."""
        active_vault = vault or get_credential_vault()
        secret = active_vault.retrieve_secret_for_executor(
            credential_id,
            caller="playwright_adapter",
        )
        if not secret:
            raise ValueError(f"Missing secret in local vault for credential_id={credential_id!r}")

        async def _op() -> None:
            loc = self._page.locator(selector).first
            await loc.wait_for(state="visible", timeout=timeout)
            await loc.fill(secret, timeout=timeout)
            try:
                await loc.evaluate("(el) => { el.setAttribute('data-destudy-secret-injected', 'true'); }")
            except Exception:
                pass

        await self._dispatch(_op())

    async def upload_files(
        self,
        selector: str,
        file_paths: str | Path | list[str | Path],
        *,
        timeout: float = 15000,
    ) -> None:
        async def _op() -> None:
            loc = self._page.locator(selector).first
            await loc.wait_for(state="attached", timeout=timeout)
            if isinstance(file_paths, (str, Path)):
                payload: Any = str(file_paths)
            else:
                payload = [str(p) for p in file_paths]
            await loc.set_input_files(payload, timeout=timeout)

        await self._dispatch(_op())

    async def is_visible(self, selector: str) -> bool:
        async def _op() -> bool:
            try:
                loc = self._page.locator(selector).first
                return bool(await loc.is_visible())
            except Exception:
                return False

        return await self._dispatch(_op())

    async def inner_text(self, selector: str, *, default: str = "") -> str:
        async def _op() -> str:
            try:
                loc = self._page.locator(selector).first
                if await loc.count() == 0:
                    return default
                return str(await loc.inner_text()).strip()
            except Exception:
                return default

        return await self._dispatch(_op())

    async def capture_snapshot(
        self,
        workspace_id: str,
        run_id: str,
        *,
        snapshots_root: Path = AUTOMATION_SNAPSHOTS_DIR,
    ) -> str:
        ws_id = sanitize_id(workspace_id, "ws")
        rid = sanitize_id(run_id, "run")
        relpath = f"{ws_id}/{rid}.png"
        dest = resolve_snapshot_file_path(ws_id, relpath, snapshots_root=snapshots_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.parent / f".{rid}.{uuid.uuid4().hex[:6]}.png"

        async def _op() -> None:
            await self._page.screenshot(path=str(tmp_dest), full_page=True)

        await self._dispatch(_op())
        os.replace(tmp_dest, dest)
        return relpath


@dataclass
class LiveBrowserSession:
    run_id: str
    workspace_id: str
    portal_key: str
    profile_dir: Path
    headless: bool
    channel_used: str
    context: Any
    page: Any
    driver: SafePageDriver
    resume_event: asyncio.Event
    step_cursor: str = "init"
    closing_intentionally: bool = False
    closed: bool = False
    externally_closed_by_user: bool = False
    cancelled: bool = False
    keep_open_on_failure: bool = False
    extra_state: dict[str, Any] = field(default_factory=dict)


class BrowserSessionManager:
    """Manages persistent Playwright browser sessions on a dedicated Proactor-compatible loop thread."""

    def __init__(
        self,
        *,
        profiles_root: Path = BROWSER_PROFILES_DIR,
        snapshots_root: Path = AUTOMATION_SNAPSHOTS_DIR,
        default_headless: bool = DESTUDY_HEADLESS,
        channel_preference: str = DESTUDY_BROWSER_CHANNEL,
    ) -> None:
        self.profiles_root = Path(profiles_root)
        self.snapshots_root = Path(snapshots_root)
        self.default_headless = default_headless
        self.channel_preference = (channel_preference or "auto").strip().lower()

        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._loop_ready = threading.Event()

        self._pw_cm: Any = None
        self._pw: Any = None
        self._working_channel: str | None = None

        # Active sessions keyed by `run_id`, plus `(workspace_id, portal_key) -> run_id` mutex map
        self._sessions: dict[str, LiveBrowserSession] = {}
        self._portal_slots: dict[tuple[str, str], str] = {}

    # ---------------------------------------------------------------- Dedicated Worker Loop
    def _ensure_worker_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and not self._loop.is_closed() and self._thread and self._thread.is_alive():
                return self._loop

            self._loop_ready.clear()

            def _thread_main() -> None:
                if sys.platform == "win32":
                    loop = asyncio.WindowsProactorEventLoopPolicy().new_event_loop()
                else:
                    loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                self._loop_ready.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for t in pending:
                        t.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.close()

            self._thread = threading.Thread(
                target=_thread_main,
                name="destudy-playwright-loop",
                daemon=True,
            )
            self._thread.start()

        self._loop_ready.wait(timeout=10.0)
        if self._loop is None:
            raise RuntimeError("Failed to start Playwright background event loop")
        return self._loop

    async def run_on_browser_loop(self, coro: Coroutine[Any, Any, T]) -> T:
        loop = self._ensure_worker_loop()
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            return await coro
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return await asyncio.wrap_future(fut)

    def spawn_on_browser_loop(self, coro: Coroutine[Any, Any, Any]) -> Any:
        loop = self._ensure_worker_loop()
        return asyncio.run_coroutine_threadsafe(coro, loop)

    # ---------------------------------------------------------------- Playwright Lifecycle
    async def _ensure_playwright_started_on_loop(self) -> Any:
        if self._pw is not None:
            return self._pw
        from playwright.async_api import async_playwright

        self._pw_cm = async_playwright()
        self._pw = await self._pw_cm.start()
        return self._pw

    def _candidate_channels(self) -> list[str]:
        if self.channel_preference not in ("", "auto"):
            return [self.channel_preference]
        if self._working_channel is not None:
            others = [c for c in ("", "chrome", "msedge") if c != self._working_channel]
            return [self._working_channel, *others]
        return ["", "chrome", "msedge"]

    async def _launch_persistent_with_fallback_on_loop(
        self,
        profile_dir: Path,
        *,
        headless: bool,
    ) -> tuple[Any, str]:
        pw = await self._ensure_playwright_started_on_loop()
        profile_dir.mkdir(parents=True, exist_ok=True)
        last_err: Exception | None = None

        for ch in self._candidate_channels():
            kwargs: dict[str, Any] = {
                "user_data_dir": str(profile_dir),
                "headless": headless,
                "viewport": {"width": 1280, "height": 860},
                "accept_downloads": False,
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            if ch:
                kwargs["channel"] = ch
            try:
                ctx = await pw.chromium.launch_persistent_context(**kwargs)
                self._working_channel = ch
                return ctx, (ch or "chromium")
            except Exception as exc:
                last_err = exc
                continue

        raise RuntimeError(
            f"无法启动本地 Chromium / Chrome / Edge 浏览器。请确认本机已安装 Chrome/Edge 或执行 "
            f"`playwright install chromium`。底层错误: {last_err}"
        )

    # ---------------------------------------------------------------- Session Acquire & Close Listeners
    def is_portal_busy(self, workspace_id: str, portal_key: str, *, exclude_run_id: str = "") -> str | None:
        ws_id = sanitize_id(workspace_id, "ws")
        slot_key = (ws_id, portal_key.strip())
        with self._lock:
            holder = self._portal_slots.get(slot_key)
            if holder and holder != exclude_run_id:
                sess = self._sessions.get(holder)
                if sess and not sess.closed:
                    return holder
                self._portal_slots.pop(slot_key, None)
        return None

    def get_live_session(self, run_id: str) -> LiveBrowserSession | None:
        with self._lock:
            sess = self._sessions.get(run_id)
            return sess if (sess and not sess.closed) else None

    async def acquire_session(
        self,
        *,
        run_id: str,
        workspace_id: str,
        portal_key: str,
        headless: bool | None = None,
        on_user_closed_window: Callable[[str], Awaitable[None]] | None = None,
    ) -> LiveBrowserSession:
        return await self.run_on_browser_loop(
            self._acquire_session_on_loop(
                run_id=run_id,
                workspace_id=workspace_id,
                portal_key=portal_key,
                headless=self.default_headless if headless is None else bool(headless),
                on_user_closed_window=on_user_closed_window,
            )
        )

    async def _acquire_session_on_loop(
        self,
        *,
        run_id: str,
        workspace_id: str,
        portal_key: str,
        headless: bool,
        on_user_closed_window: Callable[[str], Awaitable[None]] | None,
    ) -> LiveBrowserSession:
        ws_id = sanitize_id(workspace_id, "ws")
        pkey = portal_key.strip()
        slot_key = (ws_id, pkey)

        with self._lock:
            existing = self._sessions.get(run_id)
            if existing and not existing.closed:
                return existing
            busy_holder = self.is_portal_busy(ws_id, pkey, exclude_run_id=run_id)
            if busy_holder:
                raise PortalSessionBusyError(
                    f"门户「{pkey}」当前已有活跃窗口或挂起任务 ({busy_holder})，请先完成或取消该任务后再启动新网申。"
                )
            # Reserve slot immediately before async browser boot to prevent race conditions
            self._portal_slots[slot_key] = run_id

        profile_dir = resolve_browser_profile_dir(ws_id, pkey, profiles_root=self.profiles_root)
        try:
            ctx, ch_used = await self._launch_persistent_with_fallback_on_loop(profile_dir, headless=headless)
            pages = list(ctx.pages)
            page = pages[0] if pages else await ctx.new_page()
            sess = LiveBrowserSession(
                run_id=run_id,
                workspace_id=ws_id,
                portal_key=pkey,
                profile_dir=profile_dir,
                headless=headless,
                channel_used=ch_used,
                context=ctx,
                page=page,
                driver=SafePageDriver(page, browser_loop=self._loop),
                resume_event=asyncio.Event(),
            )
            with self._lock:
                self._sessions[run_id] = sess
        except Exception:
            with self._lock:
                if self._portal_slots.get(slot_key) == run_id:
                    self._portal_slots.pop(slot_key, None)
            raise

        def _handle_unexpected_close(source: str) -> None:
            with self._lock:
                if sess.closing_intentionally or sess.closed:
                    return
                sess.closed = True
                sess.externally_closed_by_user = True
                sess.cancelled = True
                if self._portal_slots.get(slot_key) == run_id:
                    self._portal_slots.pop(slot_key, None)
                self._sessions.pop(run_id, None)

            # Wake any suspended coroutine immediately
            sess.resume_event.set()

            async def _cleanup_and_notify() -> None:
                if source == "page":
                    try:
                        sess.closing_intentionally = True
                        await ctx.close()
                    except Exception:
                        pass
                if on_user_closed_window is not None:
                    try:
                        await on_user_closed_window(run_id)
                    except Exception:
                        pass

            loop = self._loop
            if loop and not loop.is_closed():
                loop.create_task(_cleanup_and_notify())

        ctx.on("close", lambda *_: _handle_unexpected_close("context"))
        page.on("close", lambda *_: _handle_unexpected_close("page"))
        return sess

    async def release_session(self, run_id: str) -> bool:
        if self._loop is None or self._loop.is_closed():
            return False
        return await self.run_on_browser_loop(self._release_session_on_loop(run_id))

    async def _release_session_on_loop(self, run_id: str) -> bool:
        with self._lock:
            sess = self._sessions.pop(run_id, None)
            if sess is not None:
                slot_key = (sess.workspace_id, sess.portal_key)
                if self._portal_slots.get(slot_key) == run_id:
                    self._portal_slots.pop(slot_key, None)
                sess.closing_intentionally = True
                sess.closed = True
                sess.resume_event.set()
        if sess is None:
            return False
        try:
            await sess.context.close()
        except Exception:
            pass
        return True

    async def aclose_all(self) -> None:
        with self._lock:
            loop = self._loop
            thread = self._thread
        if loop is None or loop.is_closed():
            return

        async def _shutdown_on_loop() -> None:
            with self._lock:
                run_ids = list(self._sessions.keys())
            for rid in run_ids:
                await self._release_session_on_loop(rid)
            if self._pw_cm is not None:
                try:
                    await self._pw_cm.__aexit__(None, None, None)
                except Exception:
                    pass
                self._pw_cm = None
                self._pw = None

        try:
            await self.run_on_browser_loop(_shutdown_on_loop())
        except Exception:
            pass

        loop.call_soon_threadsafe(loop.stop)
        if thread and thread.is_alive():
            await asyncio.to_thread(thread.join, 5.0)
        with self._lock:
            self._loop = None
            self._thread = None
            self._sessions.clear()
            self._portal_slots.clear()


_browser_manager_singleton: BrowserSessionManager | None = None


def get_browser_manager() -> BrowserSessionManager:
    global _browser_manager_singleton
    if _browser_manager_singleton is None:
        _browser_manager_singleton = BrowserSessionManager()
    return _browser_manager_singleton
