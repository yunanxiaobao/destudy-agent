"""DeStudy v3 Milestone 4 offline test suite:

  1. Read-Only IMAP Watcher (`ReadOnlyImapWatcher`):
     - Endpoint normalization (`imap.qq.com`, `imap.qq.com:993`, `imaps://imap.qq.com:993/INBOX`, domain inference)
       and explicit 15s socket timeout propagation
     - Initial bind (`imap_last_uid == 0`): bounded 30-day `SINCE` search capped to latest 100 UIDs
       (never scans full historical mailbox!)
     - Strict `select(..., readonly=True)` + `BODY.PEEK[]` + zero `STORE` / `DELETE` / `EXPUNGE` mutations
     - Incremental `UID > imap_last_uid`, `dedup_hash` idempotency, zero-key bilingual extraction & Mock LLM extraction,
       and `Decision 2` anti-regression guard (`admitted` never regresses on delayed `submitted` receipt)
  2. Playwright Read-Only Portal Status Poller (`PortalStatusPoller`):
     - `ReadOnlyStatusGuard` + `SafePageDriver(read_only_status_mode=True)` blocks withdraw/edit/delete/submit clicks
     - Respects active user `apply` portal mutex locks (`skipped_busy_portals`), polls idle portals headlessly,
       skips & releases lock cleanly on unattended CAPTCHA (`Decision 1`), and surfaces `action_required` / `admitted` alerts
  3. In-Process 12h Scheduler & Startup Overdue Catch-Up (`StatusTrackerScheduler`):
     - Automatic `startup_catchup` when `now - last_poll_at >= 12h`, no-op when fresh (`< 12h`), graceful `aclose()`
     - Full-stack zero plaintext leakage audit across both portal passwords and IMAP authorization codes
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import backend.routes.automation as auto_route
import backend.routes.status_tracker as st_route
from agent.state_store import SessionStateStore
from automation.adapters import HisInOneAdapter, UniAssistAdapter, set_adapter_for_testing
from automation.browser_manager import BrowserSessionManager, SafePageDriver
from automation.contracts import ForbiddenStatusMutationError, ReadOnlyStatusGuard
from automation.imap_watcher import ReadOnlyImapWatcher, parse_imap_endpoint
from automation.portal_status_poller import PortalStatusPoller
from automation.runner import RUN_EVENT_BROKER, AutomationRunner
from automation.status_scheduler import StatusTrackerScheduler
from automation.vault import (
    SECRET_REDACTOR,
    AesGcmFileVaultBackend,
    CompositeCredentialVault,
    KeyringVaultBackend,
)
from backend.app import app

STATUS_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "status_mock"


class _FailingKeyring:
    priority = 0

    def get_password(self, service: str, username: str) -> str | None:
        raise RuntimeError("Headless test environment")


def _build_rfc822_email(
    *,
    sender: str,
    to_addr: str,
    subject: str,
    body: str,
    message_id: str,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg.set_content(body)
    return msg.as_bytes()


class _MockImap4SslClient:
    """In-memory RFC 3501 IMAP4_SSL double recording readonly flags, FETCH queries, and mutation attempts."""

    def __init__(
        self,
        *,
        expected_user: str,
        expected_secret: str,
        messages_by_uid: dict[int, bytes],
    ) -> None:
        self.expected_user = expected_user
        self.expected_secret = expected_secret
        self.messages_by_uid = messages_by_uid
        self.unread_uids: set[int] = set(messages_by_uid.keys())

        self.connected_host = ""
        self.connected_port = 0
        self.connected_timeout = 0.0
        self.logged_in = False
        self.selected_mailbox = ""
        self.selected_readonly: bool | None = None
        self.search_criteria_history: list[str] = []
        self.fetch_queries: list[str] = []
        self.fetched_uids: list[int] = []
        self.mutating_commands: list[str] = []
        self.logged_out = False

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        if user != self.expected_user or password != self.expected_secret:
            raise RuntimeError("IMAP authentication failed")
        self.logged_in = True
        return "OK", [b"Logged in"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.selected_mailbox = mailbox
        self.selected_readonly = bool(readonly)
        return "OK", [str(len(self.messages_by_uid)).encode("ascii")]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        cmd = command.upper()
        if cmd in ("STORE", "COPY", "MOVE", "DELETE", "EXPUNGE"):
            self.mutating_commands.append(f"UID {cmd} {args}")
            raise AssertionError(f"FORBIDDEN MUTATING IMAP COMMAND: {cmd}")

        if cmd == "SEARCH":
            criteria = " ".join(str(a) for a in args if a is not None)
            self.search_criteria_history.append(criteria)
            all_uids = sorted(self.messages_by_uid.keys())
            if "UID " in criteria and ":*" in criteria:
                start_str = criteria.split("UID ", 1)[1].split(":*", 1)[0].strip()
                start_uid = int(start_str)
                matched = [u for u in all_uids if u >= start_uid]
                # Simulate RFC 3501 quirk: `UID N:*` returns `[max_uid]` even when `max_uid < N`
                if not matched and all_uids:
                    matched = [all_uids[-1]]
            else:
                # `(SINCE DD-Mon-YYYY)` or `ALL`
                matched = all_uids
            payload = " ".join(str(u) for u in matched).encode("ascii")
            return "OK", [payload]

        if cmd == "FETCH":
            uid_num = int(args[0])
            query = str(args[1])
            self.fetch_queries.append(query)
            self.fetched_uids.append(uid_num)
            # If client did NOT use READONLY or BODY.PEEK, mark message as read (test asserts unread_uids unchanged!)
            if not self.selected_readonly and "PEEK" not in query.upper():
                self.unread_uids.discard(uid_num)
            raw = self.messages_by_uid.get(uid_num, b"")
            return "OK", [(f"{uid_num} (BODY[] {{{len(raw)}}})".encode("ascii"), raw), b")"]

        raise AssertionError(f"Unexpected IMAP UID command: {cmd}")

    def store(self, *args: Any) -> Any:
        self.mutating_commands.append(f"STORE {args}")
        raise AssertionError("FORBIDDEN IMAP STORE")

    def expunge(self) -> Any:
        self.mutating_commands.append("EXPUNGE")
        raise AssertionError("FORBIDDEN IMAP EXPUNGE")

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return "BYE", [b"Logging out"]


class _MockPortalStatusServer:
    """Offline portal status server serving `tests/fixtures/status_mock/` on `127.0.0.1:0`."""

    def __init__(self, expected_email: str, expected_password: str, cookie_name: str = "ua_session") -> None:
        self.expected_email = expected_email
        self.expected_password = expected_password
        self.cookie_name = cookie_name
        self.captcha_active = False
        self.program_statuses: dict[str, dict[str, str]] = {}
        self.withdraw_trap_hits = 0
        self.login_hits = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._httpd is not None
        host, port = self._httpd.server_address
        return f"http://{host}:{port}"

    def start(self) -> None:
        outer = self

        class _Handler(SimpleHTTPRequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, directory=str(STATUS_FIXTURE_DIR), **kwargs)

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                if self.path.startswith("/__api__/state"):
                    raw = json.dumps(
                        {
                            "captcha_active": outer.captcha_active,
                            "program_statuses": outer.program_statuses,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                super().do_GET()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                data = json.loads(raw_body.decode("utf-8") or "{}")

                if self.path == "/__api__/login":
                    outer.login_hits += 1
                    if data.get("email") == outer.expected_email and data.get("password") == outer.expected_password:
                        resp = b'{"ok": true}'
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Set-Cookie", f"{outer.cookie_name}=valid; Path=/; Max-Age=86400")
                        self.send_header("Content-Length", str(len(resp)))
                        self.end_headers()
                        self.wfile.write(resp)
                    else:
                        resp = b'{"ok": false}'
                        self.send_response(401)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(resp)))
                        self.end_headers()
                        self.wfile.write(resp)
                    return

                if self.path == "/__api__/withdraw_trap":
                    outer.withdraw_trap_hits += 1
                    resp = b'{"ok": true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return

                self.send_response(404)
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


@pytest.fixture()
def m4_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import agent.state_store as ss_mod
    import automation.browser_manager as bm_mod
    import automation.runner as runner_mod
    import automation.status_scheduler as sched_mod
    import automation.vault as vault_mod
    import backend.app as app_mod
    import backend.routes.chat as chat_route
    import backend.routes.credentials as cred_route
    import backend.routes.documents as doc_route
    import backend.routes.workspace as ws_route
    import settings as settings_mod

    db_path = tmp_path / "sessions_m4.db"
    docs_dir = tmp_path / "documents"
    vault_dir = tmp_path / "vault"
    profiles_dir = tmp_path / "browser_profiles"
    snapshots_dir = tmp_path / "automation_snapshots"

    SECRET_REDACTOR.clear()
    store = SessionStateStore(db_path)
    monkeypatch.setattr(ss_mod, "SESSIONS_DB_PATH", db_path)
    monkeypatch.setattr(ss_mod, "_store_singleton", store)
    monkeypatch.setattr(ss_mod, "_store_path", db_path)
    for mod in (ss_mod, ws_route, chat_route, doc_route, cred_route, auto_route, st_route):
        monkeypatch.setattr(mod, "get_state_store", lambda db_path=None: store)

    monkeypatch.setattr(settings_mod, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings_mod, "OPENAI_BASE_URL", None)

    vault = CompositeCredentialVault(
        keyring_backend=KeyringVaultBackend(keyring_impl=_FailingKeyring()),
        file_backend=AesGcmFileVaultBackend(vault_dir=vault_dir),
        mode="auto",
    )
    monkeypatch.setattr(vault_mod, "_vault_singleton", vault)
    monkeypatch.setattr(vault_mod, "get_credential_vault", lambda: vault)
    monkeypatch.setattr(cred_route, "get_credential_vault", lambda: vault)

    bm = BrowserSessionManager(
        profiles_root=profiles_dir,
        snapshots_root=snapshots_dir,
        default_headless=True,
    )
    monkeypatch.setattr(bm_mod, "_browser_manager_singleton", bm)
    monkeypatch.setattr(bm_mod, "get_browser_manager", lambda: bm)
    monkeypatch.setattr(auto_route, "get_browser_manager", lambda: bm)
    monkeypatch.setattr(app_mod, "get_browser_manager", lambda: bm)

    runner = AutomationRunner(
        store=store,
        vault=vault,
        browser_manager=bm,
        broker=RUN_EVENT_BROKER,
        docs_root=docs_dir,
        snapshots_root=snapshots_dir,
    )
    monkeypatch.setattr(runner_mod, "_runner_singleton", runner)
    monkeypatch.setattr(auto_route, "get_automation_runner", lambda: runner)

    portal_email = "applicant@status-test.example.org"
    portal_secret = "PORTAL#StatusCanary$2027!ReadOnly"
    imap_email = "applicant@qq.com"
    imap_secret = "IMAP#AuthCodeCanary$2027!NeverSeen"

    ua_server = _MockPortalStatusServer(portal_email, portal_secret, cookie_name="ua_session")
    ua_server.start()
    his_server = _MockPortalStatusServer(portal_email, portal_secret, cookie_name="hisinone_session")
    his_server.start()

    # Build 140 mock inbox messages: 1..137 newsletters, 138..140 real university updates
    messages_by_uid: dict[int, bytes] = {}
    for u in range(1, 138):
        messages_by_uid[u] = _build_rfc822_email(
            sender="newsletter@shopping-deals.example.com",
            to_addr=imap_email,
            subject=f"Weekly Coupon #{u}",
            body="Save 20% on headphones today.",
            message_id=f"<promo-{u}@shopping-deals.example.com>",
        )
    messages_by_uid[138] = _build_rfc822_email(
        sender="zulassung@uni-freiburg.de",
        to_addr=imap_email,
        subject="Fehlende Unterlagen zu Ihrer Bewerbung — M.Sc. Computer Science",
        body=(
            "Sehr geehrte/r Bewerber/in, bei Ihrer Bewerbung an der University of Freiburg "
            "fehlen noch Unterlagen: Bitte reichen Sie Ihr offizielles Modulhandbuch bis zum 15.06. nach."
        ),
        message_id="<freiburg-missing-doc-138@uni-freiburg.de>",
    )
    messages_by_uid[139] = _build_rfc822_email(
        sender="service@uni-assist.de",
        to_addr=imap_email,
        subject="Status Ihrer Bewerbung bei uni-assist (TU Dresden)",
        body="Ihr Antrag für TU Dresden M.Sc. Computer Science ist derzeit in Bearbeitung (Vorprüfungsdokumentation).",
        message_id="<ua-review-139@uni-assist.de>",
    )
    messages_by_uid[140] = _build_rfc822_email(
        sender="admission@informatik.kit.edu",
        to_addr=imap_email,
        subject="Letter of Admission — KIT M.Sc. Computer Science (International)",
        body="Congratulations! We are pleased to offer you admission to M.Sc. Computer Science at KIT for WS2027.",
        message_id="<kit-admit-140@informatik.kit.edu>",
    )

    mock_imap = _MockImap4SslClient(
        expected_user=imap_email,
        expected_secret=imap_secret,
        messages_by_uid=messages_by_uid,
    )

    def _mock_imap_factory(host: str, port: int, timeout: float) -> _MockImap4SslClient:
        mock_imap.connected_host = host
        mock_imap.connected_port = port
        mock_imap.connected_timeout = timeout
        mock_imap.logged_out = False
        return mock_imap

    imap_watcher = ReadOnlyImapWatcher(
        store=store,
        vault=vault,
        imap_client_factory=_mock_imap_factory,
        socket_timeout=15.0,
        initial_lookback_days=30,
        initial_max_messages=100,
    )
    portal_poller = PortalStatusPoller(store=store, vault=vault, browser_manager=bm)
    scheduler = StatusTrackerScheduler(
        store=store,
        vault=vault,
        browser_manager=bm,
        portal_poller=portal_poller,
        imap_watcher=imap_watcher,
        tick_seconds=60.0,
        auto_enable_loop=False,
    )
    monkeypatch.setattr(sched_mod, "_status_tracker_singleton", scheduler)
    monkeypatch.setattr(sched_mod, "get_status_tracker", lambda: scheduler)
    monkeypatch.setattr(st_route, "get_status_tracker", lambda: scheduler)
    monkeypatch.setattr(app_mod, "get_status_tracker", lambda: scheduler)

    prev_ua = set_adapter_for_testing("uni-assist", UniAssistAdapter(base_url=ua_server.base_url))
    prev_his = set_adapter_for_testing("hisinone", HisInOneAdapter(base_url=his_server.base_url))

    try:
        with TestClient(app) as client:
            yield {
                "client": client,
                "store": store,
                "vault": vault,
                "bm": bm,
                "scheduler": scheduler,
                "imap_watcher": imap_watcher,
                "mock_imap": mock_imap,
                "ua_server": ua_server,
                "his_server": his_server,
                "portal_email": portal_email,
                "portal_secret": portal_secret,
                "imap_email": imap_email,
                "imap_secret": imap_secret,
                "db_path": db_path,
            }
    finally:
        asyncio.run(scheduler.aclose())
        set_adapter_for_testing("uni-assist", prev_ua)
        set_adapter_for_testing("hisinone", prev_his)
        asyncio.run(bm.aclose_all())
        ua_server.stop()
        his_server.stop()


def test_imap_endpoint_normalization_initial_30d_100msg_cursor_and_readonly_peek(m4_env):
    # 1. Verify flexible `portal_url` normalization (User IMAP Refinement #2)
    assert parse_imap_endpoint("imap.qq.com") == ("imap.qq.com", 993, "INBOX")
    assert parse_imap_endpoint("imap.qq.com:993") == ("imap.qq.com", 993, "INBOX")
    assert parse_imap_endpoint("imaps://imap.qq.com:993") == ("imap.qq.com", 993, "INBOX")
    assert parse_imap_endpoint("imaps://imap.gmail.com:993/Applications") == ("imap.gmail.com", 993, "Applications")
    assert parse_imap_endpoint("", "student@163.com") == ("imap.163.com", 993, "INBOX")

    client: TestClient = m4_env["client"]
    mock_imap: _MockImap4SslClient = m4_env["mock_imap"]
    imap_email: str = m4_env["imap_email"]
    imap_secret: str = m4_env["imap_secret"]

    hdr = {"X-Workspace-Id": "ws-m4-imap"}
    client.put(
        "/api/workspace",
        headers=hdr,
        json={
            "profile": {"major": "Computer Science"},
            "board": [
                {"program_id": "freiburg-cs", "university": "University of Freiburg", "name": "M.Sc. Computer Science", "tier": "match", "status": "submitted"},
                {"program_id": "tud-cs", "university": "TU Dresden", "name": "M.Sc. Computer Science", "tier": "match", "status": "submitted"},
                {"program_id": "kit-cs", "university": "KIT (Karlsruhe Institute of Technology)", "name": "M.Sc. Computer Science (International)", "tier": "reach", "status": "submitted"},
            ],
        },
    )

    # Save IMAP credential using bare hostname `imap.qq.com` (no scheme/port) to prove normalization in E2E
    cr = client.post(
        "/api/credentials",
        headers=hdr,
        json={
            "portal_type": "imap_email",
            "portal_key": "imap:applicant-mail",
            "display_name": "QQ Applicant Mail",
            "portal_url": "imap.qq.com",
            "login_account": imap_email,
            "secret": imap_secret,
        },
    )
    assert cr.status_code in (200, 201)

    # Initial poll (`imap_last_uid == 0`, IMAP only, zero BYOK key -> tests deterministic bilingual extraction)
    poll1 = client.post(
        "/api/status-tracker/poll",
        headers=hdr,
        json={"include_portal": False, "include_imap": True},
    )
    assert poll1.status_code == 200
    p1_data = poll1.json()

    # Verify socket timeout = 15.0s, host/port normalized, `SELECT ... READONLY`, `BODY.PEEK`, and 0 mutations!
    assert mock_imap.connected_host == "imap.qq.com"
    assert mock_imap.connected_port == 993
    assert mock_imap.connected_timeout == 15.0
    assert mock_imap.selected_readonly is True
    assert mock_imap.mutating_commands == []
    assert all("BODY.PEEK" in q for q in mock_imap.fetch_queries)
    assert len(mock_imap.unread_uids) == 140  # Every single unread message stayed unread!

    # Verify User IMAP Refinement #1: initial bind used `(SINCE ...)` and capped scan to latest 100 UIDs (41..140)!
    assert any("SINCE " in s for s in mock_imap.search_criteria_history)
    assert len(mock_imap.fetched_uids) == 100
    assert mock_imap.fetched_uids[0] == 41 and mock_imap.fetched_uids[-1] == 140
    assert p1_data["overview"]["state"]["imap_last_uid"] == 140

    # Verify 137 newsletters were ignored and the 3 academic updates advanced all 3 board programs!
    assert len(p1_data["new_events"]) == 3
    board_map = {b["program_id"]: b["status"] for b in p1_data["board"]}
    assert board_map == {
        "freiburg-cs": "action_required",
        "tud-cs": "under_review",
        "kit-cs": "admitted",
    }
    # Prominent alerts must surface `action_required` first, then `admitted`
    alerts = p1_data["overview"]["alerts"]
    assert [a["program_id"] for a in alerts] == ["freiburg-cs", "kit-cs"]

    # Poll 2 (incremental `UID 141:*`, no new mail): 0 message bodies fetched, 0 duplicate events!
    fetches_before_p2 = len(mock_imap.fetched_uids)
    poll2 = client.post(
        "/api/status-tracker/poll",
        headers=hdr,
        json={"include_portal": False, "include_imap": True},
    )
    assert poll2.status_code == 200
    assert len(mock_imap.fetched_uids) == fetches_before_p2
    assert poll2.json()["new_events"] == []

    # Poll 3: Deliver a duplicate Message-ID (UID 141) + a delayed early "Application received" receipt for `kit-cs` (UID 142)
    mock_imap.messages_by_uid[141] = mock_imap.messages_by_uid[140]  # Exact same Message-ID `<kit-admit-140@...>`
    mock_imap.messages_by_uid[142] = _build_rfc822_email(
        sender="admission@informatik.kit.edu",
        to_addr=imap_email,
        subject="Eingangsbestätigung — Application received at KIT",
        body="Your application for M.Sc. Computer Science at KIT was successfully submitted and received.",
        message_id="<kit-delayed-receipt-142@informatik.kit.edu>",
    )
    poll3 = client.post(
        "/api/status-tracker/poll",
        headers=hdr,
        json={"include_portal": False, "include_imap": True},
    )
    p3_data = poll3.json()
    # Duplicate Message-ID 141 was deduplicated, AND `kit-cs` MUST stay `admitted` (Decision 2 anti-regression!)
    board_map_3 = {b["program_id"]: b["status"] for b in p3_data["board"]}
    assert board_map_3["kit-cs"] == "admitted"
    kit_events = client.get("/api/status-events/kit-cs", headers=hdr).json()["items"]
    assert sum(1 for e in kit_events if e["stage"] == "admitted") == 1


def test_playwright_readonly_portal_polling_busy_mutex_yield_and_zero_withdraw_trap(m4_env):
    client: TestClient = m4_env["client"]
    bm: BrowserSessionManager = m4_env["bm"]
    ua_server: _MockPortalStatusServer = m4_env["ua_server"]
    his_server: _MockPortalStatusServer = m4_env["his_server"]

    # Unit check on ReadOnlyStatusGuard blocking withdraw / edit / submit controls
    with pytest.raises(ForbiddenStatusMutationError):
        ReadOnlyStatusGuard.assert_readonly_click_allowed("button#withdraw | Bewerbung zurückziehen")
    with pytest.raises(ForbiddenStatusMutationError):
        ReadOnlyStatusGuard.assert_readonly_click_allowed("Withdraw Application")

    hdr = {"X-Workspace-Id": "ws-m4-portal"}
    client.put(
        "/api/workspace",
        headers=hdr,
        json={
            "profile": {"major": "Computer Science"},
            "board": [
                {"program_id": "tud-cs", "university": "TU Dresden", "name": "M.Sc. Computer Science", "tier": "match", "status": "submitted"},
                {"program_id": "freiburg-cs", "university": "University of Freiburg", "name": "M.Sc. Computer Science", "tier": "match", "status": "submitted"},
            ],
        },
    )

    for ptype, pkey in (("uni-assist", "uni-assist"), ("hisinone", "hisinone:university-of-freiburg")):
        client.post(
            "/api/credentials",
            headers=hdr,
            json={
                "portal_type": ptype,
                "portal_key": pkey,
                "display_name": pkey,
                "login_account": m4_env["portal_email"],
                "secret": m4_env["portal_secret"],
            },
        )

    ua_server.program_statuses["tud-cs"] = {
        "title": "TU Dresden — M.Sc. Computer Science",
        "badge": "Unvollständig / Nachreichung erforderlich",
        "note": "Bitte reichen Sie Ihre beglaubigte APS-Bescheinigung nach.",
    }
    his_server.program_statuses["freiburg-cs"] = {
        "title": "M.Sc. Computer Science",
        "badge": "Formell geprüft — Im Auswahlverfahren",
        "note": "Ihre Bewerbung befindet sich in Prüfung durch die Auswahlkommission.",
    }

    # Hold an active user `apply` browser session on `uni-assist` to prove status poller yields cleanly!
    live_apply_sess = asyncio.run(
        bm.acquire_session(
            run_id="run-active-apply-lock",
            workspace_id="ws-m4-portal",
            portal_key="uni-assist",
            headless=True,
        )
    )
    try:
        # Also verify `SafePageDriver(read_only_status_mode=True)` blocks clicking `#withdraw-trap-btn` on live DOM
        asyncio.run(live_apply_sess.driver.goto(f"{ua_server.base_url}/status.html"))
        ro_driver = SafePageDriver(live_apply_sess.page, browser_loop=bm._loop, read_only_status_mode=True)
        with pytest.raises(ForbiddenStatusMutationError):
            asyncio.run(ro_driver.click("#withdraw-trap-btn"))
        assert ua_server.withdraw_trap_hits == 0

        poll_busy = client.post(
            "/api/status-tracker/poll",
            headers=hdr,
            json={"include_portal": True, "include_imap": False},
        ).json()
        assert "uni-assist" in poll_busy["skipped_busy_portals"]
        assert "freiburg-cs" in poll_busy["checked_programs"]
        assert his_server.withdraw_trap_hits == 0
        # Headless HISinOne status session MUST be released immediately after polling!
        assert bm.is_portal_busy("ws-m4-portal", "hisinone:university-of-freiburg") is None
        b_map = {b["program_id"]: b["status"] for b in poll_busy["board"]}
        assert b_map["freiburg-cs"] == "under_review"
        assert b_map["tud-cs"] == "submitted"
    finally:
        asyncio.run(bm.release_session("run-active-apply-lock"))

    # Decision 1 check: when `uni-assist` triggers CAPTCHA during headless polling, skip & release lock immediately!
    ua_server.captcha_active = True
    poll_cap = client.post(
        "/api/status-tracker/poll",
        headers=hdr,
        json={"include_portal": True, "include_imap": False},
    ).json()
    assert "uni-assist" in poll_cap["captcha_skipped_portals"]
    assert bm.is_portal_busy("ws-m4-portal", "uni-assist") is None

    # Clear CAPTCHA -> `uni-assist` poll detects `action_required`, and repeating produces 0 duplicates!
    ua_server.captcha_active = False
    poll_ok = client.post(
        "/api/status-tracker/poll",
        headers=hdr,
        json={"include_portal": True, "include_imap": False},
    ).json()
    assert len(poll_ok["new_events"]) == 1
    assert poll_ok["new_events"][0]["program_id"] == "tud-cs"
    assert poll_ok["new_events"][0]["stage"] == "action_required"
    assert ua_server.withdraw_trap_hits == 0

    poll_dup = client.post(
        "/api/status-tracker/poll",
        headers=hdr,
        json={"include_portal": True, "include_imap": False},
    ).json()
    assert poll_dup["new_events"] == []


def test_scheduler_startup_overdue_catchup_and_zero_secret_leakage_audit(m4_env):
    client: TestClient = m4_env["client"]
    store: SessionStateStore = m4_env["store"]
    ua_server: _MockPortalStatusServer = m4_env["ua_server"]
    portal_secret: str = m4_env["portal_secret"]
    imap_secret: str = m4_env["imap_secret"]
    db_path: Path = m4_env["db_path"]

    ws_id = "ws-m4-catchup"
    hdr = {"X-Workspace-Id": ws_id}
    client.put(
        "/api/workspace",
        headers=hdr,
        json={
            "profile": {"major": "Computer Science"},
            "board": [
                {"program_id": "tud-cs", "university": "TU Dresden", "name": "M.Sc. Computer Science", "tier": "match", "status": "submitted"},
                {"program_id": "kit-cs", "university": "KIT", "name": "M.Sc. Computer Science", "tier": "reach", "status": "submitted"},
            ],
        },
    )
    client.post(
        "/api/credentials",
        headers=hdr,
        json={
            "portal_type": "uni-assist",
            "portal_key": "uni-assist",
            "display_name": "uni-assist",
            "login_account": m4_env["portal_email"],
            "secret": portal_secret,
        },
    )
    client.post(
        "/api/credentials",
        headers=hdr,
        json={
            "portal_type": "imap_email",
            "portal_key": "imap:applicant-mail",
            "display_name": "Applicant Mail",
            "portal_url": "imaps://imap.qq.com:993",
            "login_account": m4_env["imap_email"],
            "secret": imap_secret,
        },
    )

    ua_server.program_statuses["tud-cs"] = {
        "title": "TU Dresden — M.Sc. Computer Science",
        "badge": "In Bearbeitung — VPD Prüfung",
        "note": "Unterlagen vollständig eingegangen, Vorprüfung läuft.",
    }

    # Simulate laptop having been powered off for 13 hours (> 12h default interval)
    overdue_ts = (datetime.now(timezone.utc) - timedelta(hours=13)).isoformat(timespec="seconds")
    store.upsert_status_tracker_state_sync(ws_id, enabled=True, interval_hours=12.0, last_poll_at=overdue_ts)

    recorded_email_llm_prompts: list[dict[str, Any]] = []

    async def _mock_email_llm_extractor(payload: dict[str, Any]) -> dict[str, Any]:
        recorded_email_llm_prompts.append(payload)
        subj = str(payload.get("subject") or "")
        if "Letter of Admission" in subj:
            return {
                "is_status_update": True,
                "program_id": "kit-cs",
                "stage": "admitted",
                "summary": "[AI 邮件提炼] 恭喜获得 KIT M.Sc. Computer Science WS2027 正式录取！",
            }
        return {"is_status_update": False}

    imap_with_llm = ReadOnlyImapWatcher(
        store=store,
        vault=m4_env["vault"],
        imap_client_factory=m4_env["imap_watcher"]._client_factory,
        custom_llm_extractor=_mock_email_llm_extractor,
    )
    live_sched = StatusTrackerScheduler(
        store=store,
        vault=m4_env["vault"],
        browser_manager=m4_env["bm"],
        portal_poller=m4_env["scheduler"].portal_poller,
        imap_watcher=imap_with_llm,
        tick_seconds=60.0,
        auto_enable_loop=True,
    )

    async def _run_startup_and_verify() -> list[dict[str, Any]]:
        live_sched.start()
        try:
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                st = store.get_status_tracker_state_sync(ws_id)
                if st["last_poll_at"] != overdue_ts and st["last_poll_result"].get("trigger") == "startup_catchup":
                    break
                await asyncio.sleep(0.15)
            # Immediate second check MUST skip because `last_poll_at` was just refreshed (< 12h)!
            second_due = await live_sched.check_and_poll_due_workspaces(trigger="scheduled")
            return second_due
        finally:
            await live_sched.aclose()

    second_due_results = asyncio.run(_run_startup_and_verify())
    assert second_due_results == []

    ov = client.get("/api/status-tracker/config", headers=hdr).json()
    assert ov["state"]["is_overdue"] is False
    assert ov["state"]["last_poll_result"]["trigger"] == "startup_catchup"

    ws_after = client.get("/api/workspace", headers=hdr).json()
    b_map = {b["program_id"]: b["status"] for b in ws_after["board"]}
    assert b_map["tud-cs"] == "under_review"
    assert b_map["kit-cs"] == "admitted"

    # RED LINE AUDIT: Zero occurrences of portal password OR IMAP auth code across SQLite, REST, and LLM prompts!
    all_events = client.get("/api/status-events", headers=hdr).json()
    raw_db = db_path.read_bytes()
    for canary in (portal_secret, imap_secret):
        assert canary.encode("utf-8") not in raw_db
        assert canary not in json.dumps(ov, ensure_ascii=False)
        assert canary not in json.dumps(all_events, ensure_ascii=False)
        assert canary not in json.dumps(recorded_email_llm_prompts, ensure_ascii=False)
