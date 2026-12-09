"""In-Process Scheduled Status Tracker with Startup Overdue Catch-Up & Deduplicated Board Sync.

Responsibilities (DeStudy v3 Milestone 4):
  1. Periodic background polling (default every 12 hours per workspace) across:
     - Primary channel: `PortalStatusPoller` (Playwright read-only portal check, respecting active run locks)
     - Optional channel: `ReadOnlyImapWatcher` (`SELECT ... READONLY` + `BODY.PEEK` + incremental UID cursor)
  2. Startup Overdue Catch-Up:
     - When FastAPI starts, checks every workspace containing submitted applications; if `last_poll_at` is
       empty or `now - last_poll_at >= interval_hours`, schedules a non-blocking catch-up poll immediately.
  3. Idempotent Deduplication & Anti-Regression Stage Promotion:
     - Deduplicates by `dedup_hash` in SQLite `status_events` and skips redundant stage events when
       neither the portal status text nor board stage changed.
     - Advances `ApplicationBoard` stages via `should_advance_board_stage` (never regresses `admitted`/`rejected`).
  4. Graceful `lifespan` Shutdown:
     - `await scheduler.aclose()` signals `_stop_event`, cancels background tasks, and waits cleanly.
"""
from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from agent.state_store import SessionStateStore, get_state_store, sanitize_id
from automation.browser_manager import BrowserSessionManager, get_browser_manager
from automation.contracts import should_advance_board_stage
from automation.imap_watcher import ReadOnlyImapWatcher
from automation.portal_status_poller import ACTIVE_SUBMITTED_STAGES, PortalStatusPoller
from automation.vault import SECRET_REDACTOR, CompositeCredentialVault, get_credential_vault
from mcp_server import tools
from settings import (
    ENABLE_STATUS_SCHEDULER,
    STATUS_SCHEDULER_TICK_SECONDS,
    RuntimeConfig,
)

POST_SUBMISSION_STAGES = frozenset({"submitted", "under_review", "action_required", "admitted", "rejected"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_utc(ts: str) -> datetime | None:
    raw = (ts or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


class StatusTrackerScheduler:
    """Coordinates scheduled 12h status polling, startup overdue catch-up, and manual 1-click polls."""

    def __init__(
        self,
        *,
        store: SessionStateStore | None = None,
        vault: CompositeCredentialVault | None = None,
        browser_manager: BrowserSessionManager | None = None,
        portal_poller: PortalStatusPoller | None = None,
        imap_watcher: ReadOnlyImapWatcher | None = None,
        tick_seconds: float = STATUS_SCHEDULER_TICK_SECONDS,
        auto_enable_loop: bool = ENABLE_STATUS_SCHEDULER,
    ) -> None:
        self._explicit_store = store
        self._explicit_vault = vault
        self._explicit_bm = browser_manager
        self._explicit_portal_poller = portal_poller
        self._explicit_imap_watcher = imap_watcher
        self.tick_seconds = max(1.0, float(tick_seconds))
        self.auto_enable_loop = bool(auto_enable_loop)

        self._meta_lock = threading.RLock()
        self._ws_locks: dict[str, asyncio.Lock] = {}
        self._stop_event: asyncio.Event | None = None
        self._bg_task: asyncio.Task[None] | None = None

    @property
    def store(self) -> SessionStateStore:
        return self._explicit_store or get_state_store()

    @property
    def vault(self) -> CompositeCredentialVault:
        return self._explicit_vault or get_credential_vault()

    @property
    def browser_manager(self) -> BrowserSessionManager:
        return self._explicit_bm or get_browser_manager()

    @property
    def portal_poller(self) -> PortalStatusPoller:
        if self._explicit_portal_poller is not None:
            return self._explicit_portal_poller
        return PortalStatusPoller(
            store=self.store,
            vault=self.vault,
            browser_manager=self.browser_manager,
        )

    @property
    def imap_watcher(self) -> ReadOnlyImapWatcher:
        if self._explicit_imap_watcher is not None:
            return self._explicit_imap_watcher
        return ReadOnlyImapWatcher(store=self.store, vault=self.vault)

    def _get_workspace_lock(self, ws_id: str) -> asyncio.Lock:
        with self._meta_lock:
            lck = self._ws_locks.get(ws_id)
            if lck is None:
                lck = asyncio.Lock()
                self._ws_locks[ws_id] = lck
            return lck

    @staticmethod
    def is_workspace_overdue(state: dict[str, Any], *, now: datetime | None = None) -> bool:
        if not state.get("enabled", True):
            return False
        interval_h = max(0.5, float(state.get("interval_hours") or 12.0))
        last_dt = _parse_iso_utc(str(state.get("last_poll_at") or ""))
        if last_dt is None:
            return True
        ref_now = now or _utc_now()
        return (ref_now - last_dt) >= timedelta(hours=interval_h)

    @staticmethod
    def compute_next_due_iso(state: dict[str, Any]) -> str:
        last_dt = _parse_iso_utc(str(state.get("last_poll_at") or ""))
        if last_dt is None:
            return ""
        interval_h = max(0.5, float(state.get("interval_hours") or 12.0))
        return (last_dt + timedelta(hours=interval_h)).isoformat(timespec="seconds")

    def _collect_tracked_programs_sync(
        self,
        ws_id: str,
        *,
        only_program_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return `(active_portal_programs, all_post_submission_imap_programs)` enriched with catalog metadata."""
        prof = self.store.load_workspace_sync(ws_id)
        portal_targets: list[dict[str, Any]] = []
        imap_targets: list[dict[str, Any]] = []

        for item in prof.board.items:
            if only_program_id and item.program_id != only_program_id:
                continue
            if item.status not in POST_SUBMISSION_STAGES:
                continue

            cat = tools.get_program(item.program_id) or {}
            merged = {
                **cat,
                "id": item.program_id,
                "program_id": item.program_id,
                "university": item.university or cat.get("university") or "",
                "name": item.name or cat.get("name") or item.program_id,
                "url": item.url or cat.get("url") or "",
                "portal": cat.get("portal") or "",
                "status": item.status,
            }
            imap_targets.append(merged)
            if item.status in ACTIVE_SUBMITTED_STAGES:
                portal_targets.append(merged)

        return portal_targets, imap_targets

    def _apply_detections_sync(
        self,
        ws_id: str,
        detections: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Persist genuinely new `status_events` (deduplicated by `dedup_hash`) & sync board stages."""
        if not detections:
            prof = self.store.load_workspace_sync(ws_id)
            return [], prof.board.to_list()

        prof = self.store.load_workspace_sync(ws_id)
        board_by_id = {it.program_id: it for it in prof.board.items}
        board_dirty = False
        new_events: list[dict[str, Any]] = []

        for det in detections:
            pid = str(det["program_id"])
            stg = str(det["stage"])
            b_item = board_by_id.get(pid)
            if b_item is None:
                continue

            # For portal polling: if `dedup_hash` hasn't been seen yet ONLY because it's the first poll,
            # skip noisy duplicate `submitted` confirmation when board is already `submitted`.
            if det["source_channel"] == "portal_poll" and b_item.status == stg == "submitted":
                existing = self.store.list_status_events_sync(ws_id, pid, limit=5)
                if any(e.get("stage") == "submitted" for e in existing):
                    continue

            evt = self.store.append_status_event_sync(
                ws_id,
                program_id=pid,
                stage=stg,
                source_channel=str(det["source_channel"]),
                summary=str(det.get("summary") or ""),
                raw_excerpt=str(det.get("raw_excerpt") or ""),
                dedup_hash=str(det.get("dedup_hash") or ""),
            )
            if evt.get("deduplicated"):
                continue

            new_events.append(evt)
            if should_advance_board_stage(b_item.status, stg):
                b_item.status = stg  # type: ignore[assignment]
                board_dirty = True

        if board_dirty:
            self.store.save_workspace_sync(ws_id, prof)

        return new_events, prof.board.to_list()

    async def poll_workspace(
        self,
        workspace_id: str,
        *,
        trigger: str = "manual",
        program_id: str | None = None,
        include_portal: bool | None = None,
        include_imap: bool | None = None,
        runtime_config: RuntimeConfig | None = None,
    ) -> dict[str, Any]:
        ws_id = sanitize_id(workspace_id, "ws")
        ws_lock = self._get_workspace_lock(ws_id)

        async with ws_lock:
            tracker_state = await asyncio.to_thread(self.store.get_status_tracker_state_sync, ws_id)
            portal_targets, imap_targets = await asyncio.to_thread(
                self._collect_tracked_programs_sync,
                ws_id,
                only_program_id=program_id,
            )

            do_portal = tracker_state["portal_polling_enabled"] if include_portal is None else bool(include_portal)
            do_imap = tracker_state["imap_polling_enabled"] if include_imap is None else bool(include_imap)

            all_detections: list[dict[str, Any]] = []
            errors: list[str] = []
            checked_programs: list[str] = []
            skipped_busy_portals: list[str] = []
            captcha_skipped_portals: list[str] = []
            imap_summary: dict[str, Any] = {"configured": False, "scanned_messages": 0}
            next_imap_uid = int(tracker_state.get("imap_last_uid") or 0)

            if do_portal and portal_targets:
                p_res = await self.portal_poller.poll_programs(
                    ws_id,
                    portal_targets,
                    runtime_config=runtime_config,
                )
                checked_programs.extend(p_res.get("checked_programs") or [])
                skipped_busy_portals.extend(p_res.get("skipped_busy_portals") or [])
                captcha_skipped_portals.extend(p_res.get("captcha_skipped_portals") or [])
                all_detections.extend(p_res.get("detections") or [])
                errors.extend(p_res.get("errors") or [])

            if do_imap and imap_targets:
                i_res = await self.imap_watcher.poll_inbox(
                    ws_id,
                    imap_targets,
                    last_uid=next_imap_uid,
                    runtime_config=runtime_config,
                )
                imap_summary = {
                    "configured": bool(i_res.get("configured")),
                    "account": i_res.get("account") or "",
                    "scanned_messages": int(i_res.get("scanned_messages") or 0),
                }
                # Only advance global workspace `imap_last_uid` watermark on full-board polls (not single-program filter)
                if program_id is None and int(i_res.get("next_last_uid") or 0) > next_imap_uid:
                    next_imap_uid = int(i_res["next_last_uid"])
                all_detections.extend(i_res.get("detections") or [])
                errors.extend(i_res.get("errors") or [])

            new_events, latest_board = await asyncio.to_thread(
                self._apply_detections_sync,
                ws_id,
                all_detections,
            )

            polled_at = _utc_now().isoformat(timespec="seconds")
            result_summary = SECRET_REDACTOR.scrub_obj(
                {
                    "polled_at": polled_at,
                    "trigger": trigger,
                    "checked_programs": checked_programs,
                    "new_events_count": len(new_events),
                    "skipped_busy_portals": skipped_busy_portals,
                    "captcha_skipped_portals": captcha_skipped_portals,
                    "imap": imap_summary,
                    "errors": errors[:10],
                }
            )

            # Update `last_poll_at` on full workspace polls (or when single-program poll completes)
            updated_state = await asyncio.to_thread(
                self.store.upsert_status_tracker_state_sync,
                ws_id,
                imap_last_uid=next_imap_uid,
                last_poll_at=polled_at if program_id is None else (tracker_state["last_poll_at"] or polled_at),
                last_poll_result=result_summary,
            )

            return {
                "ok": True,
                "workspace_id": ws_id,
                "polled_at": polled_at,
                "trigger": trigger,
                "checked_programs": checked_programs,
                "new_events": new_events,
                "skipped_busy_portals": skipped_busy_portals,
                "captcha_skipped_portals": captcha_skipped_portals,
                "imap": imap_summary,
                "errors": errors,
                "tracker_state": updated_state,
                "board": latest_board,
            }

    async def check_and_poll_due_workspaces(self, *, trigger: str = "scheduled") -> list[dict[str, Any]]:
        """Inspect all workspaces with active post-submission items and poll any whose interval has elapsed."""
        ws_ids = await asyncio.to_thread(self.store.list_workspace_ids_sync)
        results: list[dict[str, Any]] = []
        now = _utc_now()

        for ws_id in ws_ids:
            if self._stop_event is not None and self._stop_event.is_set():
                break
            state = await asyncio.to_thread(self.store.get_status_tracker_state_sync, ws_id)
            if not self.is_workspace_overdue(state, now=now):
                continue
            portal_targets, imap_targets = await asyncio.to_thread(self._collect_tracked_programs_sync, ws_id)
            if not portal_targets and not imap_targets:
                continue
            try:
                res = await self.poll_workspace(ws_id, trigger=trigger)
                results.append(res)
            except Exception:
                continue
        return results

    async def _background_loop(self, stop_event: asyncio.Event) -> None:
        # 1. Startup overdue catch-up pass (`startup_catchup`) immediately after server boot
        try:
            await self.check_and_poll_due_workspaces(trigger="startup_catchup")
        except asyncio.CancelledError:
            return
        except Exception:
            pass

        # 2. Periodic interval check loop
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.tick_seconds)
                break
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break

            if stop_event.is_set():
                break
            try:
                await self.check_and_poll_due_workspaces(trigger="scheduled")
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    def start(self) -> None:
        """Start background scheduler task inside FastAPI `lifespan` (non-blocking)."""
        if not self.auto_enable_loop:
            return
        if self._bg_task is not None and not self._bg_task.done():
            return
        self._stop_event = asyncio.Event()
        self._bg_task = asyncio.create_task(
            self._background_loop(self._stop_event),
            name="destudy-status-tracker-scheduler",
        )

    async def aclose(self) -> None:
        """Gracefully stop background scheduler on FastAPI `lifespan` shutdown."""
        if self._stop_event is not None:
            self._stop_event.set()
        task = self._bg_task
        self._bg_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


_status_tracker_singleton: StatusTrackerScheduler | None = None


def get_status_tracker() -> StatusTrackerScheduler:
    global _status_tracker_singleton
    if _status_tracker_singleton is None:
        _status_tracker_singleton = StatusTrackerScheduler()
    return _status_tracker_singleton
