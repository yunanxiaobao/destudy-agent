"""Asynchronous Automation Runner, Checkpointed Pause/Resume State Machine & Cross-Loop SSE Broker."""
from __future__ import annotations

import asyncio
import threading
from typing import Any

from agent.state_store import SessionStateStore, get_state_store, sanitize_id
from automation.adapters import (
    AdapterNotAvailableInMilestoneError,
    AutomationPauseInterrupt,
    get_registered_adapter,
)
from automation.adapters._shared import GenericAgentCircuitBreakerError
from automation.browser_manager import (
    BrowserSessionManager,
    PortalSessionBusyError,
    get_browser_manager,
)
from automation.contracts import detect_portal_adapter
from automation.documents import resolve_workspace_doc_path, sync_and_evaluate_checklist_sync
from automation.vault import SECRET_REDACTOR, CompositeCredentialVault, get_credential_vault
from mcp_server import tools
from settings import AUTOMATION_SNAPSHOTS_DIR, DOCUMENTS_DIR, RuntimeConfig


class RunEventBroker:
    """Thread-safe cross-event-loop pub/sub broker for real-time SSE run monitoring."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]]] = {}

    def subscribe(self, run_id: str) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        with self._lock:
            self._subscribers.setdefault(run_id, []).append((loop, q))
        return loop, q

    def unsubscribe(self, run_id: str, entry: tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]) -> None:
        with self._lock:
            subs = self._subscribers.get(run_id)
            if subs and entry in subs:
                subs.remove(entry)
                if not subs:
                    self._subscribers.pop(run_id, None)

    def publish(self, run_id: str, payload: dict[str, Any]) -> None:
        clean_payload = SECRET_REDACTOR.scrub_obj(payload)
        with self._lock:
            subs = list(self._subscribers.get(run_id, ()))
        for loop, q in subs:
            if loop.is_closed():
                continue

            def _deliver(target_q: asyncio.Queue[dict[str, Any]] = q) -> None:
                if target_q.full():
                    try:
                        target_q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                target_q.put_nowait(clean_payload)

            try:
                loop.call_soon_threadsafe(_deliver)
            except RuntimeError:
                pass


RUN_EVENT_BROKER = RunEventBroker()


class AutomationRunner:
    """Coordinates checklist preflight, persistent browser sessions, adapter checkpoints, and safety gates."""

    def __init__(
        self,
        *,
        store: SessionStateStore | None = None,
        vault: CompositeCredentialVault | None = None,
        browser_manager: BrowserSessionManager | None = None,
        broker: RunEventBroker = RUN_EVENT_BROKER,
        docs_root: Any = None,
        snapshots_root: Any = None,
    ) -> None:
        self._explicit_store = store
        self._explicit_vault = vault
        self._explicit_bm = browser_manager
        self.broker = broker
        self._explicit_docs_root = docs_root
        self._explicit_snapshots_root = snapshots_root
        # Ephemeral per-run runtime config (in-memory only for local LLM fallback, cleared on finish)
        self._run_configs: dict[str, tuple[RuntimeConfig | None, bool | None]] = {}
        self._lock = threading.RLock()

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
    def docs_root(self):
        return self._explicit_docs_root or DOCUMENTS_DIR

    @property
    def snapshots_root(self):
        return self._explicit_snapshots_root or AUTOMATION_SNAPSHOTS_DIR

    def _resolve_program_record(self, workspace_id: str, program_id: str) -> dict[str, Any]:
        prog = tools.get_program(program_id)
        if prog:
            return prog
        prof = self.store.load_workspace_sync(workspace_id)
        for it in prof.board.items:
            if it.program_id == program_id:
                return {
                    "id": program_id,
                    "university": it.university,
                    "name": it.name,
                    "url": it.url,
                    "portal": "",
                    "notes": it.notes,
                }
        return {"id": program_id, "university": "", "name": program_id, "url": "", "portal": ""}

    def _collect_bound_documents(self, workspace_id: str, checklist_state: dict[str, Any]) -> list[dict[str, Any]]:
        all_docs = {d["doc_id"]: d for d in self.store.list_documents_sync(workspace_id)}
        bound: list[dict[str, Any]] = []
        for item in checklist_state.get("items", []):
            if item.get("verify_status") != "bound_valid" or not item.get("bound_doc_id"):
                continue
            doc = all_docs.get(item["bound_doc_id"])
            if not doc:
                continue
            fpath = resolve_workspace_doc_path(workspace_id, doc["stored_relpath"], docs_root=self.docs_root)
            bound.append(
                {
                    "req_key": item["req_key"],
                    "doc_type": item["doc_type"],
                    "doc_id": doc["doc_id"],
                    "original_filename": doc["original_filename"],
                    "sha256": doc["sha256"],
                    "size_bytes": doc["size_bytes"],
                    "file_path": str(fpath),
                }
            )
        return bound

    def launch_run(
        self,
        workspace_id: str,
        run_id: str,
        *,
        portal_key: str,
        headless: bool | None = None,
        runtime_config: RuntimeConfig | None = None,
    ) -> None:
        ws_id = sanitize_id(workspace_id, "ws")
        run = self.store.get_automation_run_sync(ws_id, run_id)
        if not run:
            raise ValueError(f"Run {run_id} not found")

        # Validate Milestone 2 adapter availability upfront before spawning background execution
        get_registered_adapter(run["adapter_id"])

        busy_holder = self.browser_manager.is_portal_busy(ws_id, portal_key, exclude_run_id=run_id)
        if busy_holder:
            raise PortalSessionBusyError(
                f"门户「{portal_key}」当前已有活跃窗口或待确认任务 ({busy_holder})，请先完成或取消该窗口。"
            )

        with self._lock:
            if runtime_config is not None or headless is not None or run_id not in self._run_configs:
                prev_rc, prev_hl = self._run_configs.get(run_id, (None, None))
                self._run_configs[run_id] = (
                    runtime_config if runtime_config is not None else prev_rc,
                    headless if headless is not None else prev_hl,
                )
            rc, hl = self._run_configs[run_id]

        self.browser_manager.spawn_on_browser_loop(
            self._execute_pipeline_on_browser_loop(
                ws_id=ws_id,
                run_id=run_id,
                portal_key=portal_key,
                headless=hl,
                runtime_config=rc,
            )
        )

    async def cancel_run(self, workspace_id: str, run_id: str, *, reason: str = "用户主动终止了本次自动化运行") -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        sess = self.browser_manager.get_live_session(run_id)
        if sess is not None:
            sess.cancelled = True
        await self.browser_manager.release_session(run_id)
        with self._lock:
            self._run_configs.pop(run_id, None)

        cur = self.store.get_automation_run_sync(ws_id, run_id)
        if not cur:
            return None
        if cur["status"] in ("user_submitted", "completed", "cancelled"):
            return cur

        updated = self.store.update_automation_run_sync(
            ws_id,
            run_id,
            status="cancelled",
            suspend_reason="",
            current_step=reason,
            actor="system",
        )
        if updated:
            self.broker.publish(run_id, {"kind": "run_status", "run_id": run_id, "content": updated})
        return updated

    async def _handle_manual_window_close(self, workspace_id: str, run_id: str) -> None:
        """Invoked automatically if the user clicks 'X' on the headed browser window during a pause or retained failure."""
        with self._lock:
            self._run_configs.pop(run_id, None)
        cur = self.store.get_automation_run_sync(workspace_id, run_id)
        if not cur or cur["status"] in ("user_submitted", "completed", "cancelled"):
            return
        if cur["status"] == "failed":
            updated = self.store.update_automation_run_sync(
                workspace_id,
                run_id,
                current_step=f"{cur['current_step']}（已检测到保留浏览器窗口被关闭，门户会话互斥锁已瞬时释放）",
                actor="system",
            )
            if updated:
                self.broker.publish(run_id, {"kind": "run_status", "run_id": run_id, "content": updated})
            return
        updated = self.store.update_automation_run_sync(
            workspace_id,
            run_id,
            status="cancelled",
            suspend_reason="",
            current_step="检测到浏览器窗口已被手动关闭，本次运行已自动取消并立即释放门户会话锁",
            actor="system",
        )
        if updated:
            self.broker.publish(run_id, {"kind": "run_status", "run_id": run_id, "content": updated})

    async def _execute_pipeline_on_browser_loop(
        self,
        *,
        ws_id: str,
        run_id: str,
        portal_key: str,
        headless: bool | None,
        runtime_config: RuntimeConfig | None,
    ) -> None:
        run = self.store.get_automation_run_sync(ws_id, run_id)
        if not run or run["status"] in ("cancelled", "user_submitted", "completed"):
            return

        adapter = get_registered_adapter(run["adapter_id"])
        program_id = run["program_id"]
        program = self._resolve_program_record(ws_id, program_id)
        prof = self.store.load_workspace_sync(ws_id)
        chk = sync_and_evaluate_checklist_sync(ws_id, program_id, store=self.store, docs_root=self.docs_root)
        bound_docs = self._collect_bound_documents(ws_id, chk)

        cred_id = str(run.get("credential_id") or "")
        cred_meta = self.store.get_credential_meta_sync(ws_id, cred_id) if cred_id else None
        if not cred_meta:
            creds = self.store.list_credentials_meta_sync(ws_id, portal_key=portal_key)
            if creds:
                cred_meta = creds[0]
                cred_id = cred_meta["credential_id"]

        login_account = str((cred_meta or {}).get("login_account") or "")
        portal_info = detect_portal_adapter(program)
        resolved_portal_url = str((cred_meta or {}).get("portal_url") or portal_info.portal_url or program.get("url") or "")

        running_row = self.store.update_automation_run_sync(
            ws_id,
            run_id,
            status="running",
            suspend_reason="",
            credential_id=cred_id,
            current_step="正在启动本地持久化浏览器会话…",
            error_message="",
        )
        if running_row:
            self.broker.publish(run_id, {"kind": "run_status", "run_id": run_id, "content": running_row})

        session = None
        try:
            session = await self.browser_manager._acquire_session_on_loop(
                run_id=run_id,
                workspace_id=ws_id,
                portal_key=portal_key,
                headless=self.browser_manager.default_headless if headless is None else bool(headless),
                on_user_closed_window=lambda rid: self._handle_manual_window_close(ws_id, rid),
            )

            async def _on_step(step_id: str, msg: str) -> None:
                if session.cancelled or session.externally_closed_by_user:
                    return
                row = self.store.update_automation_run_sync(
                    ws_id,
                    run_id,
                    current_step=msg,
                )
                self.broker.publish(
                    run_id,
                    {
                        "kind": "step_progress",
                        "run_id": run_id,
                        "content": {"step": step_id, "message": msg},
                    },
                )
                if row:
                    self.broker.publish(run_id, {"kind": "run_status", "run_id": run_id, "content": row})

            report = await adapter.run_checkpointed_pipeline(
                session,
                credential_id=cred_id,
                login_account=login_account,
                profile=prof.data,
                program=program,
                bound_documents=bound_docs,
                vault=self.vault,
                runtime_config=runtime_config,
                snapshots_root=self.snapshots_root,
                on_step=_on_step,
                portal_url=resolved_portal_url,
            )

            if session.cancelled or session.externally_closed_by_user:
                return

            # Mandatory Hard Safety Gate Stop: `ready_for_user_submit` (keep browser window open!)
            ready_row = self.store.update_automation_run_sync(
                ws_id,
                run_id,
                status="ready_for_user_submit",
                suspend_reason="ready_for_user_submit",
                current_step="已完成自动填表与材料上传，并在最终提交前强制中断（ready_for_user_submit）。请核实报告并在浏览器窗口亲自点击提交。",
                filled_fields=report.filled_fields,
                uploaded_files=[u.model_dump() for u in report.uploaded_files],
                screenshot_path=report.screenshot_path,
                review_report=report.model_dump(),
            )

            # Sync ApplicationBoard stage -> `ready_for_submit`
            latest_prof = self.store.load_workspace_sync(ws_id)
            for b_it in latest_prof.board.items:
                if b_it.program_id == program_id and b_it.status in ("interested", "preparing", "docs_ready"):
                    b_it.status = "ready_for_submit"
                    self.store.save_workspace_sync(ws_id, latest_prof)
                    break

            if ready_row:
                self.broker.publish(run_id, {"kind": "run_status", "run_id": run_id, "content": ready_row})
                self.broker.publish(
                    run_id,
                    {
                        "kind": "ready_for_user_submit",
                        "run_id": run_id,
                        "content": {
                            "program_id": program_id,
                            "adapter_id": run["adapter_id"],
                            "current_step": ready_row["current_step"],
                            "review_report": ready_row["review_report"],
                        },
                    },
                )

        except AutomationPauseInterrupt as pause_exc:
            if session is not None and (session.cancelled or session.externally_closed_by_user):
                return
            if session is not None and pause_exc.step_cursor:
                session.step_cursor = pause_exc.step_cursor

            partial_fields = dict(session.extra_state.get("filled_fields", {})) if session else {}
            partial_files = [
                u.model_dump() for u in session.extra_state.get("uploaded_receipts", [])
            ] if session else []
            partial_metrics = dict(session.extra_state.get("agent_metrics", {})) if session else {}

            paused_row = self.store.update_automation_run_sync(
                ws_id,
                run_id,
                status="paused",
                suspend_reason=pause_exc.reason,
                current_step=pause_exc.message,
                filled_fields=partial_fields,
                uploaded_files=partial_files,
                review_report={"agent_metrics": partial_metrics} if partial_metrics else None,
            )
            if paused_row:
                self.broker.publish(run_id, {"kind": "run_status", "run_id": run_id, "content": paused_row})
                self.broker.publish(
                    run_id,
                    {
                        "kind": pause_exc.reason,
                        "run_id": run_id,
                        "content": {
                            "program_id": program_id,
                            "adapter_id": run["adapter_id"],
                            "current_step": pause_exc.message,
                            "step_cursor": session.step_cursor if session else "",
                            "detected_portal": portal_info.model_dump(),
                        },
                    },
                )

        except GenericAgentCircuitBreakerError as cb_exc:
            if session is not None and (session.cancelled or session.externally_closed_by_user):
                return
            safe_err = SECRET_REDACTOR.scrub_text(str(cb_exc))[:450]
            keep_window = bool(
                session is not None
                and (cb_exc.keep_window_open or session.keep_open_on_failure)
                and not session.closed
            )
            if not keep_window:
                await self.browser_manager._release_session_on_loop(run_id)
            with self._lock:
                self._run_configs.pop(run_id, None)

            partial_fields = dict(session.extra_state.get("filled_fields", {})) if session else {}
            partial_files = [
                u.model_dump() for u in session.extra_state.get("uploaded_receipts", [])
            ] if session else []
            partial_report = {
                "agent_metrics": dict(session.extra_state.get("agent_metrics", {})) if session else {},
                "warnings": list(session.extra_state.get("warnings", [])) if session else [],
            }

            cur = self.store.get_automation_run_sync(ws_id, run_id)
            if cur and cur["status"] not in ("cancelled", "user_submitted", "completed"):
                failed_row = self.store.update_automation_run_sync(
                    ws_id,
                    run_id,
                    status="failed",
                    suspend_reason="",
                    current_step=f"安全预算熔断：{safe_err}",
                    filled_fields=partial_fields,
                    uploaded_files=partial_files,
                    review_report=partial_report,
                    error_message=safe_err,
                )
                if failed_row:
                    self.broker.publish(run_id, {"kind": "run_status", "run_id": run_id, "content": failed_row})
                    self.broker.publish(run_id, {"kind": "error", "run_id": run_id, "content": safe_err})

        except Exception as exc:
            if session is not None and (session.cancelled or session.externally_closed_by_user):
                return
            safe_err = SECRET_REDACTOR.scrub_text(str(exc))[:450]
            await self.browser_manager._release_session_on_loop(run_id)
            with self._lock:
                self._run_configs.pop(run_id, None)

            cur = self.store.get_automation_run_sync(ws_id, run_id)
            if cur and cur["status"] not in ("cancelled", "user_submitted", "completed"):
                failed_row = self.store.update_automation_run_sync(
                    ws_id,
                    run_id,
                    status="failed",
                    suspend_reason="",
                    current_step=f"自动化运行中断：{safe_err}",
                    error_message=safe_err,
                )
                if failed_row:
                    self.broker.publish(run_id, {"kind": "run_status", "run_id": run_id, "content": failed_row})
                    self.broker.publish(
                        run_id,
                        {"kind": "error", "run_id": run_id, "content": safe_err},
                    )


_runner_singleton: AutomationRunner | None = None


def get_automation_runner() -> AutomationRunner:
    global _runner_singleton
    if _runner_singleton is None:
        _runner_singleton = AutomationRunner()
    return _runner_singleton


__all__ = [
    "AdapterNotAvailableInMilestoneError",
    "AutomationRunner",
    "RUN_EVENT_BROKER",
    "RunEventBroker",
    "get_automation_runner",
]
