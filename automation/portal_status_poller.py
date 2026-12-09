"""Read-Only Playwright Portal Status Poller (DeStudy v3 Milestone 4).

Invariants:
  1. Never disturbs active/paused user application runs: if `browser_manager.is_portal_busy(ws_id, portal_key)`
     is truthy, skips that portal cleanly (`skipped_busy_portals`).
  2. Acquires persistent browser session in headless mode (`headless=True`) with
     `driver.read_only_status_mode = True` (blocking all withdraw/edit/delete/submit clicks via
     `ReadOnlyStatusGuard`), and ALWAYS closes & releases the session inside `finally:`.
  3. If a portal triggers CAPTCHA/2FA during unattended headless polling, catches
     `AutomationPauseInterrupt` immediately, releases the session, and reports a non-fatal skip notice.
"""
from __future__ import annotations

import uuid
from typing import Any, Mapping

from agent.state_store import SessionStateStore, get_state_store, sanitize_id
from automation.adapters import AutomationPauseInterrupt, get_registered_adapter
from automation.browser_manager import (
    BrowserSessionManager,
    PortalSessionBusyError,
    get_browser_manager,
    resolve_browser_profile_dir,
)
from automation.contracts import detect_portal_adapter
from automation.status_classifier import compute_portal_dedup_hash
from automation.vault import SECRET_REDACTOR, CompositeCredentialVault, get_credential_vault
from settings import RuntimeConfig

ACTIVE_SUBMITTED_STAGES = frozenset({"submitted", "under_review", "action_required"})


class PortalStatusPoller:
    """Polls post-submission portal statuses in read-only headless mode while respecting portal mutexes."""

    def __init__(
        self,
        *,
        store: SessionStateStore | None = None,
        vault: CompositeCredentialVault | None = None,
        browser_manager: BrowserSessionManager | None = None,
    ) -> None:
        self._explicit_store = store
        self._explicit_vault = vault
        self._explicit_bm = browser_manager

    @property
    def store(self) -> SessionStateStore:
        return self._explicit_store or get_state_store()

    @property
    def vault(self) -> CompositeCredentialVault:
        return self._explicit_vault or get_credential_vault()

    @property
    def browser_manager(self) -> BrowserSessionManager:
        return self._explicit_bm or get_browser_manager()

    async def poll_programs(
        self,
        workspace_id: str,
        programs_to_poll: list[dict[str, Any]],
        *,
        runtime_config: RuntimeConfig | None = None,
    ) -> dict[str, Any]:
        ws_id = sanitize_id(workspace_id, "ws")
        checked: list[str] = []
        skipped_busy_portals: list[str] = []
        skipped_no_credentials: list[str] = []
        captcha_skipped_portals: list[str] = []
        detections: list[dict[str, Any]] = []
        errors: list[str] = []

        if not programs_to_poll:
            return {
                "checked_programs": checked,
                "detections": detections,
                "skipped_busy_portals": skipped_busy_portals,
                "skipped_no_credentials": skipped_no_credentials,
                "captcha_skipped_portals": captcha_skipped_portals,
                "errors": errors,
            }

        # Group programs by `portal_key` so multiple uni-assist programs share 1 short headless session
        by_portal: dict[str, list[tuple[Any, dict[str, Any]]]] = {}
        for prog in programs_to_poll:
            pinfo = detect_portal_adapter(prog)
            by_portal.setdefault(pinfo.portal_key, []).append((pinfo, prog))

        for portal_key, group in by_portal.items():
            pinfo_first = group[0][0]
            busy_holder = self.browser_manager.is_portal_busy(ws_id, portal_key)
            if busy_holder:
                skipped_busy_portals.append(portal_key)
                continue

            creds = self.store.list_credentials_meta_sync(ws_id, portal_key=portal_key)
            cred_meta = creds[0] if creds else None
            cred_id = str(cred_meta["credential_id"]) if cred_meta else ""
            login_account = str(cred_meta["login_account"]) if cred_meta else ""
            portal_url = str((cred_meta or {}).get("portal_url") or pinfo_first.portal_url or "")

            profile_dir = resolve_browser_profile_dir(
                ws_id,
                portal_key,
                profiles_root=self.browser_manager.profiles_root,
            )
            has_cached_profile = profile_dir.is_dir() and any(profile_dir.iterdir())
            if not cred_id and not has_cached_profile:
                skipped_no_credentials.append(portal_key)
                continue

            try:
                adapter = get_registered_adapter(pinfo_first.adapter_id)
            except Exception as exc:
                errors.append(f"{portal_key}: {SECRET_REDACTOR.scrub_text(str(exc))[:160]}")
                continue

            poll_run_id = f"status-{uuid.uuid4().hex[:10]}"
            try:
                session = await self.browser_manager.acquire_session(
                    run_id=poll_run_id,
                    workspace_id=ws_id,
                    portal_key=portal_key,
                    headless=True,
                )
            except PortalSessionBusyError:
                skipped_busy_portals.append(portal_key)
                continue
            except Exception as exc:
                errors.append(f"{portal_key} 浏览器启动失败: {SECRET_REDACTOR.scrub_text(str(exc))[:160]}")
                continue

            try:
                # Enforce strict hardware-level read-only status guard on every click/keypress!
                session.driver.read_only_status_mode = True

                for _, prog in group:
                    pid = str(prog.get("program_id") or prog.get("id") or "")
                    try:
                        res = await adapter.poll_application_status(
                            session.driver,
                            credential_id=cred_id,
                            login_account=login_account,
                            program=prog,
                            portal_url=portal_url,
                            vault=self.vault,
                            runtime_config=runtime_config,
                        )
                        checked.append(pid)
                        if isinstance(res, Mapping) and res.get("stage"):
                            stg = str(res["stage"]).strip()
                            raw_excerpt = SECRET_REDACTOR.scrub_text(str(res.get("raw_excerpt") or "")[:1200])
                            summary = SECRET_REDACTOR.scrub_text(str(res.get("summary") or "")[:450])
                            dhash = compute_portal_dedup_hash(
                                pid,
                                stg,
                                str(res.get("raw_status_key") or raw_excerpt or summary),
                            )
                            detections.append(
                                {
                                    "program_id": pid,
                                    "stage": stg,
                                    "source_channel": "portal_poll",
                                    "summary": summary,
                                    "raw_excerpt": raw_excerpt,
                                    "dedup_hash": dhash,
                                }
                            )
                    except AutomationPauseInterrupt as pause_exc:
                        if pause_exc.reason == "need_captcha":
                            captcha_skipped_portals.append(portal_key)
                            break
                        skipped_no_credentials.append(portal_key)
                        break
                    except Exception as exc:
                        errors.append(f"{pid}: {SECRET_REDACTOR.scrub_text(str(exc))[:180]}")
            finally:
                await self.browser_manager.release_session(poll_run_id)

        return {
            "checked_programs": checked,
            "detections": detections,
            "skipped_busy_portals": skipped_busy_portals,
            "skipped_no_credentials": skipped_no_credentials,
            "captcha_skipped_portals": captcha_skipped_portals,
            "errors": errors,
        }
