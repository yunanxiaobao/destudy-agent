"""DeStudy v3 Milestone 2 offline Playwright integration & safety red-line test suite:
  1. End-to-end `UniAssistAdapter` over local static HTML fixture server (`127.0.0.1` random port):
     login via encrypted Vault `credential_id` -> course search -> deterministic profile fill +
     minimal unknown-field LLM fallback -> multi-PDF upload -> mandatory stop at `ready_for_user_submit`
  2. Hardcoded 'Never Auto-Submit' Red Line proof:
     - `submit_trap_hits == 0` and `window.__AUTO_SUBMIT_VIOLATION__ is False`
     - Direct click attempt on `#final-submit-btn` via `SafePageDriver` raises `ForbiddenAutoSubmitError`
     - Zero canary secret occurrences across SQLite raw bytes, REST JSON, SSE frames, and review reports
  3. Persistent Browser Profile Cookie reuse (`data/browser_profiles/<ws_id>/uni-assist/` skips re-login)
  4. Checkpointed human-takeover pause & resume for `need_captcha` and `need_payment`
  5. Manual browser window close during suspension -> auto-cancels run & immediately frees portal mutex
  6. Milestone 2 scope boundary (`hisinone` returns `501 ADAPTER_MILESTONE_3`)
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent.state_store import SessionStateStore
from automation.adapters import UniAssistAdapter, set_adapter_for_testing
from automation.browser_manager import BrowserSessionManager
from automation.contracts import ForbiddenAutoSubmitError
from automation.runner import RUN_EVENT_BROKER, AutomationRunner
from automation.vault import (
    SECRET_REDACTOR,
    AesGcmFileVaultBackend,
    CompositeCredentialVault,
    KeyringVaultBackend,
)
from backend.app import app

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "uni_assist_mock"


def _make_pdf_bytes(tag: str) -> bytes:
    return f"%PDF-1.7\n1 0 obj\n<< /Tag ({tag}) >>\nendobj\n%%EOF\n".encode("utf-8")


class _FailingKeyring:
    priority = 0

    def get_password(self, service: str, username: str) -> str | None:
        raise RuntimeError("Headless test environment")


class _MockUniAssistPortalServer:
    """Zero-network local HTTP server serving `tests/fixtures/uni_assist_mock/` on `127.0.0.1:0`."""

    def __init__(self, expected_email: str, expected_password: str) -> None:
        self.expected_email = expected_email
        self.expected_password = expected_password
        self.captcha_active = False
        self.payment_gate_active = False
        self.custom_questions_enabled = False
        self.login_attempts = 0
        self.submit_trap_hits = 0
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
                super().__init__(*args, directory=str(FIXTURE_DIR), **kwargs)

            def log_message(self, format: str, *args: Any) -> None:
                # Silence noisy HTTP access logs during test runs
                pass

            def do_GET(self) -> None:
                if self.path.startswith("/__api__/state"):
                    payload = json.dumps(
                        {
                            "captcha_active": outer.captcha_active,
                            "payment_gate_active": outer.payment_gate_active,
                            "custom_questions_enabled": outer.custom_questions_enabled,
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                super().do_GET()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b"{}"

                if self.path == "/__api__/login":
                    outer.login_attempts += 1
                    data = json.loads(raw_body.decode("utf-8") or "{}")
                    if (
                        data.get("email") == outer.expected_email
                        and data.get("password") == outer.expected_password
                    ):
                        resp = b'{"ok": true}'
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        # Persistent cookie (Max-Age=86400) so Chromium saves it to user_data_dir on disk!
                        self.send_header("Set-Cookie", "ua_session=valid; Path=/; Max-Age=86400")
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

                if self.path == "/__api__/clear_captcha":
                    outer.captcha_active = False
                    self._json_ok()
                    return

                if self.path == "/__api__/clear_payment":
                    outer.payment_gate_active = False
                    self._json_ok()
                    return

                if self.path == "/__api__/submit_trap":
                    outer.submit_trap_hits += 1
                    self._json_ok()
                    return

                self.send_response(404)
                self.end_headers()

            def _json_ok(self) -> None:
                resp = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)


@pytest.fixture()
def m2_env(tmp_path, monkeypatch):
    import agent.state_store as ss_mod
    import automation.browser_manager as bm_mod
    import automation.runner as runner_mod
    import automation.vault as vault_mod
    import backend.routes.automation as auto_route
    import backend.routes.chat as chat_route
    import backend.routes.credentials as cred_route
    import backend.routes.documents as doc_route
    import backend.routes.workspace as ws_route

    canary_email = "applicant@tu-dresden-test.de"
    canary_secret = "UniAssist#VaultCanary!2027_M2"

    portal_server = _MockUniAssistPortalServer(canary_email, canary_secret)
    portal_server.start()

    db_path = tmp_path / "sessions.db"
    docs_dir = tmp_path / "documents"
    vault_dir = tmp_path / "vault"
    profiles_dir = tmp_path / "browser_profiles"
    snapshots_dir = tmp_path / "automation_snapshots"

    store = SessionStateStore(db_path)
    vault = CompositeCredentialVault(
        keyring_backend=KeyringVaultBackend(keyring_impl=_FailingKeyring()),
        file_backend=AesGcmFileVaultBackend(vault_dir=vault_dir),
        mode="auto",
    )
    bm = BrowserSessionManager(
        profiles_root=profiles_dir,
        snapshots_root=snapshots_dir,
        default_headless=True,
    )
    runner = AutomationRunner(
        store=store,
        vault=vault,
        browser_manager=bm,
        broker=RUN_EVENT_BROKER,
        docs_root=docs_dir,
        snapshots_root=snapshots_dir,
    )
    SECRET_REDACTOR.clear()

    # Monkeypatch singletons across all routes
    monkeypatch.setattr(ss_mod, "_store_singleton", store)
    monkeypatch.setattr(ss_mod, "_store_path", ss_mod.SESSIONS_DB_PATH)
    for mod in (ss_mod, ws_route, chat_route, doc_route, cred_route, auto_route):
        monkeypatch.setattr(mod, "get_state_store", lambda db_path=None: store)

    monkeypatch.setattr(doc_route, "DOCUMENTS_DIR", docs_dir)
    monkeypatch.setattr(auto_route, "DOCUMENTS_DIR", docs_dir)
    monkeypatch.setattr(auto_route, "AUTOMATION_SNAPSHOTS_DIR", snapshots_dir)

    monkeypatch.setattr(vault_mod, "get_credential_vault", lambda: vault)
    monkeypatch.setattr(cred_route, "get_credential_vault", lambda: vault)

    monkeypatch.setattr(bm_mod, "get_browser_manager", lambda: bm)
    monkeypatch.setattr(auto_route, "get_browser_manager", lambda: bm)

    monkeypatch.setattr(runner_mod, "get_automation_runner", lambda: runner)
    monkeypatch.setattr(auto_route, "get_automation_runner", lambda: runner)
    monkeypatch.setattr(cred_route, "get_automation_runner", lambda: runner)

    llm_mapper_calls: list[dict[str, Any]] = []

    async def _fake_llm_mapper(fields: list[dict], safe_prof: dict, safe_prog: dict) -> list[dict]:
        llm_mapper_calls.append({"fields": fields, "profile": safe_prof, "program": safe_prog})
        return [
            {
                "key": f["key"],
                "value": "Distributed Systems & AI",
                "confidence": "high",
            }
            for f in fields
        ]

    test_adapter = UniAssistAdapter(
        base_url=portal_server.base_url,
        llm_field_mapper=_fake_llm_mapper,
    )
    prev_adapter = set_adapter_for_testing("uni-assist", test_adapter)

    client = TestClient(app)
    try:
        yield {
            "client": client,
            "store": store,
            "vault": vault,
            "bm": bm,
            "runner": runner,
            "server": portal_server,
            "db_path": db_path,
            "profiles_dir": profiles_dir,
            "snapshots_dir": snapshots_dir,
            "canary_email": canary_email,
            "canary_secret": canary_secret,
            "llm_mapper_calls": llm_mapper_calls,
        }
    finally:
        set_adapter_for_testing("uni-assist", prev_adapter)
        asyncio.run(bm.aclose_all())
        portal_server.stop()


def _seed_ready_workspace(
    client: TestClient,
    ws_id: str,
    *,
    program_id: str = "tud-cs",
    email: str | None = None,
    secret: str | None = None,
) -> dict[str, str]:
    hdr = {"X-Workspace-Id": ws_id}
    client.put(
        "/api/workspace",
        headers=hdr,
        json={
            "profile": {
                "citizenship": "Non-EU",
                "bachelor_background": "Tongji University",
                "major": "Computer Science",
                "gpa_score": "87 / 100",
                "german_grade": 1.9,
                "language_score": "IELTS 7.0",
                "aps_status": "Passed #APS-8899",
                "target_intake": "WS2027",
                "core_courses_ects": "Automata 4, Linear Algebra 5, Operating Systems 4",
            },
            "board": [
                {
                    "program_id": program_id,
                    "tier": "match",
                    "status": "preparing",
                }
            ],
        },
    )
    client.get(f"/api/checklists/{program_id}", headers=hdr)

    for dtype, fname in (
        ("passport", "passport_scan.pdf"),
        ("aps_cert", "aps_certificate.pdf"),
        ("transcript", "official_transcript.pdf"),
        ("degree_certificate", "enrollment_cert.pdf"),
        ("cv", "tabular_cv.pdf"),
        ("language_cert", "ielts_7_0.pdf"),
        ("module_handbook", "cs_module_handbook.pdf"),
        ("vpd", "uni_assist_vpd.pdf"),
    ):
        r = client.post(
            "/api/documents",
            headers=hdr,
            files={"file": (fname, _make_pdf_bytes(fname), "application/pdf")},
            data={"doc_type": dtype, "version_tag": "v1"},
        )
        assert r.status_code == 201

    r_ml = client.post(
        "/api/documents",
        headers=hdr,
        files={"file": (f"motivation_{program_id}.pdf", _make_pdf_bytes("Motivation"), "application/pdf")},
        data={
            "doc_type": "motivation_letter",
            "version_tag": f"v-{program_id}",
            "target_program_id": program_id,
        },
    )
    assert r_ml.status_code == 201

    chk = client.get(f"/api/checklists/{program_id}", headers=hdr).json()
    assert chk["readiness"]["ready"] is True

    if email and secret:
        cr = client.post(
            "/api/credentials",
            headers=hdr,
            json={
                "portal_type": "uni-assist",
                "portal_key": "uni-assist",
                "display_name": "uni-assist My assist",
                "login_account": email,
                "secret": secret,
            },
        )
        assert cr.status_code == 200
    return hdr


def _wait_for_run_status(
    client: TestClient,
    hdr: dict[str, str],
    run_id: str,
    target_statuses: set[str],
    *,
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = client.get(f"/api/automation/runs/{run_id}", headers=hdr).json()
        if last.get("status") in target_statuses:
            return last
        if last.get("status") == "failed" and "failed" not in target_statuses:
            raise AssertionError(f"Automation run failed unexpectedly: {last}")
        time.sleep(0.15)
    raise TimeoutError(f"Run {run_id} did not reach {target_statuses} within {timeout_s}s; last={last}")


def test_uni_assist_e2e_fill_upload_llm_fallback_zero_submit_and_cookie_reuse(m2_env):
    client: TestClient = m2_env["client"]
    server: _MockUniAssistPortalServer = m2_env["server"]
    bm: BrowserSessionManager = m2_env["bm"]
    canary_secret: str = m2_env["canary_secret"]
    server.custom_questions_enabled = True

    hdr = _seed_ready_workspace(
        client,
        "ws-m2-e2e",
        program_id="tud-cs",
        email=m2_env["canary_email"],
        secret=canary_secret,
    )

    # Launch real Playwright automation run
    resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "tud-cs", "headless": True})
    assert resp.status_code == 201
    run_id = resp.json()["run"]["run_id"]

    settled = _wait_for_run_status(client, hdr, run_id, {"ready_for_user_submit"})
    assert settled["status"] == "ready_for_user_submit"
    assert settled["suspend_reason"] == "ready_for_user_submit"

    # 1. HARD SAFETY RED LINE: Final submit button was NEVER triggered!
    assert server.login_attempts == 1  # Proves vault secret WAS injected and validated by login endpoint!
    assert server.submit_trap_hits == 0

    live_sess = bm.get_live_session(run_id)
    assert live_sess is not None
    violation_flag = asyncio.run(live_sess.driver.evaluate("Boolean(window.__AUTO_SUBMIT_VIOLATION__)"))
    assert violation_flag is False

    # Even if an erroneous caller tries to click `#final-submit-btn` via SafePageDriver, it is blocked BEFORE DOM click!
    with pytest.raises(ForbiddenAutoSubmitError):
        asyncio.run(live_sess.driver.click("#final-submit-btn"))
    assert server.submit_trap_hits == 0

    # 2. Local LLM field fallback boundary & zero-secret payload verification
    assert len(m2_env["llm_mapper_calls"]) == 1
    llm_call = m2_env["llm_mapper_calls"][0]
    assert [f["key"] for f in llm_call["fields"]] == ["custom_specialization_track"]
    assert canary_secret not in json.dumps(llm_call, ensure_ascii=False)

    # 3. Pre-Submit Review Report & Screenshot completeness
    report = settled["review_report"]
    fields = report["filled_fields"]
    assert fields["申请学期 (Target Semester)"] == "WS2027"
    assert "TU Dresden" in fields["目标高校 (Target University)"]
    assert fields["原始均分 / GPA (Original GPA)"] == "87 / 100"
    assert fields["语言标化成绩 (Language Proof)"] == "IELTS 7.0"
    assert any(
        "AI 辅助映射" in k and v == "Distributed Systems & AI"
        for k, v in fields.items()
    )

    uploaded_names = {u["filename"] for u in report["uploaded_files"]}
    assert {"passport_scan.pdf", "official_transcript.pdf", "motivation_tud-cs.pdf", "uni_assist_vpd.pdf"}.issubset(
        uploaded_names
    )

    shot_resp = client.get(f"/api/automation/runs/{run_id}/screenshot", headers=hdr)
    assert shot_resp.status_code == 200
    assert shot_resp.headers.get("x-content-type-options") == "nosniff"
    assert shot_resp.content[:8] == b"\x89PNG\r\n\x1a\n"

    # 4. Zero plaintext secret in SQLite raw bytes, run JSON, or SSE stream
    assert canary_secret not in json.dumps(settled, ensure_ascii=False)
    with client.stream("GET", f"/api/automation/runs/{run_id}/events", headers=hdr) as sse:
        sse_txt = "".join(sse.iter_text())
    assert "ready_for_user_submit" in sse_txt
    assert canary_secret not in sse_txt
    for db_f in m2_env["db_path"].parent.glob("sessions.db*"):
        assert canary_secret.encode("utf-8") not in db_f.read_bytes()

    # 5. Concurrent run on the same portal while review window is still open -> 409 PORTAL_SESSION_BUSY
    busy_resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "tud-cs", "headless": True})
    assert busy_resp.status_code == 409
    assert busy_resp.json()["detail"]["code"] == "PORTAL_SESSION_BUSY"

    # 6. Human confirms manual submission -> releases live browser lock, keeps persistent cookies on disk!
    conf = client.post(
        f"/api/automation/runs/{run_id}/confirm-submitted",
        headers=hdr,
        json={"confirmed_by_human": True},
    )
    assert conf.status_code == 200
    assert bm.is_portal_busy("ws-m2-e2e", "uni-assist") is None

    # 7. Second run in the same workspace reuses persistent Cookie in `browser_profiles/` (0 new login_attempts!)
    server.custom_questions_enabled = False
    resp2 = client.post("/api/automation/runs", headers=hdr, json={"program_id": "tud-cs", "headless": True})
    assert resp2.status_code == 201
    run2_id = resp2.json()["run"]["run_id"]
    settled2 = _wait_for_run_status(client, hdr, run2_id, {"ready_for_user_submit"})
    assert settled2["status"] == "ready_for_user_submit"
    assert server.login_attempts == 1  # Cookie persisted across browser context restarts!
    assert server.submit_trap_hits == 0


def test_captcha_and_payment_pause_human_takeover_and_checkpoint_resume(m2_env):
    client: TestClient = m2_env["client"]
    server: _MockUniAssistPortalServer = m2_env["server"]
    bm: BrowserSessionManager = m2_env["bm"]

    server.captcha_active = True
    server.payment_gate_active = True

    hdr = _seed_ready_workspace(
        client,
        "ws-m2-handoff",
        program_id="tud-cs",
        email=m2_env["canary_email"],
        secret=m2_env["canary_secret"],
    )

    resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "tud-cs", "headless": True})
    assert resp.status_code == 201
    run_id = resp.json()["run"]["run_id"]

    # Pause 1: `need_captcha`
    paused_cap = _wait_for_run_status(client, hdr, run_id, {"paused"})
    assert paused_cap["suspend_reason"] == "need_captcha"

    with client.stream("GET", f"/api/automation/runs/{run_id}/events", headers=hdr) as sse_cap:
        cap_events = [json.loads(l[6:]) for l in sse_cap.iter_lines() if l.startswith("data: ")]
    assert any(e["kind"] == "need_captcha" for e in cap_events)

    # Human completes CAPTCHA in the live kept-alive browser tab, then clicks Resume in DeStudy UI
    sess = bm.get_live_session(run_id)
    assert sess is not None
    asyncio.run(sess.driver.click("#human-solve-captcha-btn"))

    res1 = client.post(f"/api/automation/runs/{run_id}/resume", headers=hdr, json={})
    assert res1.status_code == 200

    # Wait until it transitions past running and hits Pause 2: `need_payment`
    deadline = time.monotonic() + 25.0
    paused_pay: dict[str, Any] = {}
    while time.monotonic() < deadline:
        cur = client.get(f"/api/automation/runs/{run_id}", headers=hdr).json()
        if cur["status"] == "paused" and cur["suspend_reason"] == "need_payment":
            paused_pay = cur
            break
        time.sleep(0.15)
    assert paused_pay.get("suspend_reason") == "need_payment"

    # Human completes payment step in the SAME live browser tab, then clicks Resume
    asyncio.run(sess.driver.click("#human-complete-payment-btn"))
    res2 = client.post(f"/api/automation/runs/{run_id}/resume", headers=hdr, json={})
    assert res2.status_code == 200

    final_run = _wait_for_run_status(client, hdr, run_id, {"ready_for_user_submit"})
    assert final_run["status"] == "ready_for_user_submit"
    assert server.submit_trap_hits == 0


def test_manual_browser_window_close_auto_cancels_and_immediately_frees_portal_lock(m2_env):
    client: TestClient = m2_env["client"]
    server: _MockUniAssistPortalServer = m2_env["server"]
    bm: BrowserSessionManager = m2_env["bm"]

    server.captcha_active = True
    hdr = _seed_ready_workspace(
        client,
        "ws-m2-winclose",
        program_id="tud-cs",
        email=m2_env["canary_email"],
        secret=m2_env["canary_secret"],
    )

    resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "tud-cs", "headless": True})
    run_id = resp.json()["run"]["run_id"]
    _wait_for_run_status(client, hdr, run_id, {"paused"})
    assert bm.is_portal_busy("ws-m2-winclose", "uni-assist") == run_id

    # Simulate user clicking the physical 'X' button closing the open browser window/tab
    sess = bm.get_live_session(run_id)
    assert sess is not None
    asyncio.run(bm.run_on_browser_loop(sess.page.close()))

    # Run MUST automatically transition to `cancelled` and free the portal mutex immediately!
    cancelled = _wait_for_run_status(client, hdr, run_id, {"cancelled"}, timeout_s=8.0)
    assert cancelled["status"] == "cancelled"
    assert bm.is_portal_busy("ws-m2-winclose", "uni-assist") is None

    # Starting a brand-new run immediately succeeds (no 30-minute deadlock!)
    server.captcha_active = False
    resp_next = client.post("/api/automation/runs", headers=hdr, json={"program_id": "tud-cs", "headless": True})
    assert resp_next.status_code == 201
    run_next_id = resp_next.json()["run"]["run_id"]
    _wait_for_run_status(client, hdr, run_next_id, {"ready_for_user_submit"})


def test_milestone2_boundary_gates_hisinone_for_milestone3(m2_env):
    client: TestClient = m2_env["client"]
    hdr = _seed_ready_workspace(client, "ws-m2-scope", program_id="freiburg-cs")

    # Milestone 3 unlocks `hisinone` by default; verify unregistered adapter guard via DI seam
    pf_enabled = client.get("/api/automation/preflight/freiburg-cs", headers=hdr).json()
    assert pf_enabled["detected_portal"]["adapter_id"] == "hisinone"
    assert pf_enabled["adapter_enabled"] is True

    prev = set_adapter_for_testing("hisinone", None)
    try:
        pf = client.get("/api/automation/preflight/freiburg-cs", headers=hdr).json()
        assert pf["adapter_enabled"] is False

        res = client.post("/api/automation/runs", headers=hdr, json={"program_id": "freiburg-cs"})
        assert res.status_code == 501
    finally:
        set_adapter_for_testing("hisinone", prev)
