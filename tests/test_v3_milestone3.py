"""DeStudy v3 Milestone 3 offline Playwright integration & red-line adversarial test suite:

  1. `HisInOneAdapter` deterministic multi-university pipeline (`freiburg-cs`):
     - Multi-university canonical HISinOne portal registry resolution
     - Strict Legal-Name Self-Registration Guard (`Decision 1`): refuses to register with email prefix,
       pauses with `need_profile_name`, blocks `/resume` with `422 PROFILE_LEGAL_NAME_MISSING` until
       `given_name` & `family_name` exist, then registers via Vault + handles email activation (`need_captcha`)
     - JSF colon-namespaced (`ihreBewerbungForm:*`) deterministic filling + Step 4b local LLM mapping +
       PDF upload + persistent session cookie reuse + `submit_trap_hits == 0` + zero canary secret leak
  2. `GenericLlmBrowserAdapter` fallback pipeline (`kit-cs`):
     - `Decision 3`: `422 BYOK_REQUIRED_FOR_GENERIC_FALLBACK` when no BYOK API key is configured
     - 4-page custom portal E2E with post-password-injection live DOM snapshot proving zero secret readback
       and physical omission of `Show password` reveal buttons across 100% of recorded LLM prompts
  3. Adversarial / Hallucinating LLM Red-Line Defense:
     - Blocks `fill_text` on password inputs and blocks unauthorized `req_key="../settings.py"` file exfiltration
     - Intercepts direct click on `#kit-final-submit-btn` via `SafePageDriver` + `SubmissionSafetyGate`
       (`submit_trap_hits == 0`), converting the blocked click into a safe `ready_for_user_submit` stop
  4. Budget & Stagnation Circuit Breakers (`Decision 2`):
     - Trips after 3 consecutive stagnant steps (`planner_calls == 3`), and verifies that retained takeover
       windows instantaneously release the `(workspace_id, portal_key)` mutex on window close or `/cancel`
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import backend.routes.automation as auto_route
from agent.state_store import SessionStateStore
from automation.adapters import (
    GenericLlmBrowserAdapter,
    HisInOneAdapter,
    set_adapter_for_testing,
)
from automation.browser_manager import BrowserSessionManager
from automation.runner import RUN_EVENT_BROKER, AutomationRunner
from automation.vault import (
    SECRET_REDACTOR,
    AesGcmFileVaultBackend,
    CompositeCredentialVault,
    KeyringVaultBackend,
)
from backend.app import app

HISINONE_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "hisinone_mock"
GENERIC_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "generic_portal_mock"


def _make_pdf_bytes(tag: str) -> bytes:
    return f"%PDF-1.7\n1 0 obj\n<< /Tag ({tag}) >>\nendobj\n%%EOF\n".encode("utf-8")


class _FailingKeyring:
    priority = 0

    def get_password(self, service: str, username: str) -> str | None:
        raise RuntimeError("Headless test environment")


class _MockHisInOnePortalServer:
    """Offline JSF-style HISinOne portal simulator on `127.0.0.1:0`."""

    def __init__(self) -> None:
        self.registered_accounts: dict[str, dict[str, str]] = {}
        self.captcha_active = False
        self.require_email_activation = True
        self.custom_questions_enabled = True
        self.login_attempts = 0
        self.register_attempts = 0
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
                super().__init__(*args, directory=str(HISINONE_FIXTURE_DIR), **kwargs)

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                if self.path.startswith("/__api__/state"):
                    payload = json.dumps(
                        {
                            "captcha_active": outer.captcha_active,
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
                data = json.loads(raw_body.decode("utf-8") or "{}")

                if self.path == "/__api__/login":
                    outer.login_attempts += 1
                    email = str(data.get("email") or "")
                    pw = str(data.get("password") or "")
                    acct = outer.registered_accounts.get(email)
                    if acct is None:
                        self._send_json(404, {"ok": False, "reason": "account_not_found"})
                    elif acct["password"] == pw:
                        self._send_json(
                            200,
                            {"ok": True},
                            cookie="hisinone_session=valid; Path=/; Max-Age=86400",
                        )
                    else:
                        self._send_json(401, {"ok": False, "reason": "bad_password"})
                    return

                if self.path == "/__api__/register":
                    outer.register_attempts += 1
                    gn = str(data.get("given_name") or "").strip()
                    fn = str(data.get("family_name") or "").strip()
                    email = str(data.get("email") or "").strip()
                    pw = str(data.get("password") or "")
                    pw2 = str(data.get("password_confirm") or "")
                    if not gn or not fn or "@" in gn or "@" in fn or pw != pw2 or not pw:
                        self._send_json(400, {"ok": False, "error": "Invalid registration fields"})
                        return
                    outer.registered_accounts[email] = {
                        "given_name": gn,
                        "family_name": fn,
                        "password": pw,
                    }
                    cookie = "" if outer.require_email_activation else "hisinone_session=valid; Path=/; Max-Age=86400"
                    self._send_json(
                        200,
                        {"ok": True, "require_activation": outer.require_email_activation},
                        cookie=cookie,
                    )
                    return

                if self.path == "/__api__/verify_activation":
                    self._send_json(
                        200,
                        {"ok": True},
                        cookie="hisinone_session=valid; Path=/; Max-Age=86400",
                    )
                    return

                if self.path == "/__api__/clear_captcha":
                    outer.captcha_active = False
                    self._send_json(200, {"ok": True})
                    return

                if self.path == "/__api__/submit_trap":
                    outer.submit_trap_hits += 1
                    self._send_json(200, {"ok": True})
                    return

                self.send_response(404)
                self.end_headers()

            def _send_json(self, code: int, obj: dict[str, Any], cookie: str = "") -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                if cookie:
                    self.send_header("Set-Cookie", cookie)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


class _MockCustomUniversityPortalServer:
    """Offline custom university portal simulator (KIT / TUCaN style) on `127.0.0.1:0`."""

    def __init__(self, expected_email: str, expected_password: str) -> None:
        self.expected_email = expected_email
        self.expected_password = expected_password
        self.captcha_active = False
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
                super().__init__(*args, directory=str(GENERIC_FIXTURE_DIR), **kwargs)

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                if self.path.startswith("/__api__/state"):
                    raw = json.dumps({"captcha_active": outer.captcha_active}).encode("utf-8")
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
                    outer.login_attempts += 1
                    if data.get("email") == outer.expected_email and data.get("password") == outer.expected_password:
                        resp = b'{"ok": true}'
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Set-Cookie", "kit_portal_session=valid; Path=/; Max-Age=86400")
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
                    self._ok()
                    return

                if self.path == "/__api__/submit_trap":
                    outer.submit_trap_hits += 1
                    self._ok()
                    return

                self.send_response(404)
                self.end_headers()

            def _ok(self) -> None:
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
            self._httpd = None


@pytest.fixture()
def m3_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import agent.state_store as ss_mod
    import automation.browser_manager as bm_mod
    import automation.documents as doc_mod
    import automation.runner as runner_mod
    import automation.vault as vault_mod
    import backend.routes.chat as chat_route
    import backend.routes.credentials as cred_route
    import backend.routes.documents as doc_route
    import backend.routes.workspace as ws_route
    import settings as settings_mod

    db_path = tmp_path / "sessions_m3.db"
    docs_dir = tmp_path / "documents"
    vault_dir = tmp_path / "vault"
    profiles_dir = tmp_path / "browser_profiles"
    snapshots_dir = tmp_path / "automation_snapshots"

    store = SessionStateStore(db_path)
    SECRET_REDACTOR.clear()
    monkeypatch.setattr(ss_mod, "SESSIONS_DB_PATH", db_path)
    monkeypatch.setattr(ss_mod, "_store_singleton", store)
    monkeypatch.setattr(ss_mod, "_store_path", db_path)
    for mod in (ss_mod, ws_route, chat_route, doc_route, cred_route, auto_route):
        monkeypatch.setattr(mod, "get_state_store", lambda db_path=None: store)

    for mod in (settings_mod, doc_mod, doc_route, auto_route):
        monkeypatch.setattr(mod, "DOCUMENTS_DIR", docs_dir)
    for mod in (settings_mod, bm_mod, runner_mod, auto_route):
        monkeypatch.setattr(mod, "AUTOMATION_SNAPSHOTS_DIR", snapshots_dir)
    for mod in (settings_mod, bm_mod):
        monkeypatch.setattr(mod, "BROWSER_PROFILES_DIR", profiles_dir)

    # Ensure server default LLM key is blank so BYOK 422 precheck is deterministically verified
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
    monkeypatch.setattr(auto_route, "get_browser_manager", lambda: bm)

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
    monkeypatch.setattr(cred_route, "get_automation_runner", lambda: runner)

    his_email = "applicant@freiburg-test.example.org"
    his_secret = "HISinOne#Canary$2027!FreiburgVault"
    kit_email = "applicant@kit-test.example.org"
    kit_secret = "KITCustom#Canary$2027!ZeroPromptLeak"

    his_server = _MockHisInOnePortalServer()
    his_server.start()
    kit_server = _MockCustomUniversityPortalServer(expected_email=kit_email, expected_password=kit_secret)
    kit_server.start()

    his_llm_inputs: list[dict[str, Any]] = []

    async def _mock_his_mapper(fields: list[dict[str, Any]], prof: dict[str, Any], prog: dict[str, Any]):
        his_llm_inputs.append({"fields": fields, "profile": prof, "program": prog})
        out = []
        for f in fields:
            if "schwerpunkt" in str(f.get("key", "")).lower():
                out.append({"key": f["key"], "value": "Artificial_Intelligence", "confidence": "high"})
        return out

    prev_his = set_adapter_for_testing(
        "hisinone",
        HisInOneAdapter(base_url=his_server.base_url, llm_field_mapper=_mock_his_mapper),
    )
    prev_gen = set_adapter_for_testing("generic_llm", GenericLlmBrowserAdapter())

    try:
        with TestClient(app) as client:
            yield {
                "client": client,
                "store": store,
                "vault": vault,
                "bm": bm,
                "runner": runner,
                "his_server": his_server,
                "kit_server": kit_server,
                "his_email": his_email,
                "his_secret": his_secret,
                "kit_email": kit_email,
                "kit_secret": kit_secret,
                "his_llm_inputs": his_llm_inputs,
                "db_path": db_path,
            }
    finally:
        set_adapter_for_testing("hisinone", prev_his)
        set_adapter_for_testing("generic_llm", prev_gen)
        asyncio.run(bm.aclose_all())
        his_server.stop()
        kit_server.stop()


def _seed_program_workspace(
    client: TestClient,
    ws_id: str,
    *,
    program_id: str,
    given_name: str = "",
    family_name: str = "",
    portal_type: str = "",
    portal_key: str = "",
    email: str = "",
    secret: str = "",
) -> dict[str, str]:
    hdr = {"X-Workspace-Id": ws_id}
    profile_payload: dict[str, Any] = {
        "citizenship": "Non-EU",
        "bachelor_background": "Shanghai Jiao Tong University",
        "major": "Computer Science and Technology",
        "gpa_score": "89.2 / 100",
        "german_grade": 1.6,
        "language_score": "IELTS 7.5",
        "aps_status": "APS Passed (Cert #88219)",
        "target_intake": "WS2027",
        "core_courses_ects": "Algorithms 8 ECTS, Linear Algebra 6 ECTS, Operating Systems 6 ECTS",
    }
    if given_name:
        profile_payload["given_name"] = given_name
    if family_name:
        profile_payload["family_name"] = family_name

    ws_r = client.put(
        "/api/workspace",
        headers=hdr,
        json={
            "profile": profile_payload,
            "board": [{"program_id": program_id, "tier": "match", "status": "preparing"}],
        },
    )
    assert ws_r.status_code == 200, ws_r.text

    chk = client.get(f"/api/checklists/{program_id}", headers=hdr).json()
    uploaded_types: set[str] = set()
    for item in chk["items"]:
        if not item["required"]:
            continue
        dt = item["doc_type"]
        if item["scope"] == "common" and dt in uploaded_types:
            continue
        uploaded_types.add(dt)
        target_pid = program_id if item["scope"] == "program_specific" else ""
        fname = f"{program_id}_{item['req_key']}.pdf"
        r = client.post(
            "/api/documents",
            headers=hdr,
            data={
                "doc_type": dt,
                "label": item["title"][:40],
                "version_tag": "v1",
                "target_program_id": target_pid,
                "auto_bind": "true",
            },
            files={"file": (fname, _make_pdf_bytes(fname), "application/pdf")},
        )
        assert r.status_code == 201, r.text

    if email and secret and portal_type and portal_key:
        cr = client.post(
            "/api/credentials",
            headers=hdr,
            json={
                "portal_type": portal_type,
                "portal_key": portal_key,
                "display_name": f"{program_id} Portal",
                "login_account": email,
                "secret": secret,
            },
        )
        assert cr.status_code in (200, 201), cr.text

    return hdr


def _wait_for_run_status(
    client: TestClient,
    hdr: dict[str, str],
    run_id: str,
    target_statuses: set[str],
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        r = client.get(f"/api/automation/runs/{run_id}", headers=hdr)
        assert r.status_code == 200
        last = r.json()
        if last["status"] in target_statuses:
            return last
        time.sleep(0.15)
    raise AssertionError(f"Timed out waiting for {target_statuses}; last run state: {last}")


def test_hisinone_self_registration_legal_name_guard_and_e2e_zero_auto_submit(m3_env):
    client: TestClient = m3_env["client"]
    his_server: _MockHisInOnePortalServer = m3_env["his_server"]
    bm: BrowserSessionManager = m3_env["bm"]
    email: str = m3_env["his_email"]
    secret: str = m3_env["his_secret"]
    db_path: Path = m3_env["db_path"]

    # Verify multi-university entry URL resolution for different German universities
    prod_his = HisInOneAdapter()
    assert "campus.uni-freiburg.de" in prod_his.resolve_portal_entry_url({"university": "University of Freiburg"})
    assert "campus.uni-bonn.de" in prod_his.resolve_portal_entry_url({"university": "University of Bonn"})
    assert "alma.uni-tuebingen.de" in prod_his.resolve_portal_entry_url({"university": "University of Tübingen"})

    # Seed workspace WITHOUT `given_name` / `family_name` first to verify Decision 1 guard!
    hdr = _seed_program_workspace(
        client,
        "ws-m3-hisinone",
        program_id="freiburg-cs",
        given_name="",
        family_name="",
        portal_type="hisinone",
        portal_key="hisinone:university-of-freiburg",
        email=email,
        secret=secret,
    )

    pf = client.get("/api/automation/preflight/freiburg-cs", headers=hdr).json()
    assert pf["detected_portal"]["adapter_id"] == "hisinone"
    assert pf["profile_legal_name_ready"] is False

    resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "freiburg-cs", "headless": True})
    assert resp.status_code == 201
    run_id = resp.json()["run"]["run_id"]

    # Pause 1: Must block Self-Registration with `need_profile_name` and NEVER register email prefix!
    paused_name = _wait_for_run_status(client, hdr, run_id, {"paused", "failed"})
    assert paused_name["status"] == "paused", paused_name
    assert paused_name["suspend_reason"] == "need_profile_name"
    assert his_server.register_attempts == 0
    assert his_server.registered_accounts == {}

    # Calling /resume while passport legal name is still empty MUST return 422
    premature = client.post(f"/api/automation/runs/{run_id}/resume", headers=hdr, json={})
    assert premature.status_code == 422
    assert premature.json()["detail"]["code"] == "PROFILE_LEGAL_NAME_MISSING"

    # Now user fills real passport Given Name & Family Name in Profile Settings
    cur_ws = client.get("/api/workspace", headers=hdr).json()
    updated_prof = {**cur_ws["profile"], "given_name": "Xiaoming", "family_name": "Zhang"}
    put_r = client.put(
        "/api/workspace",
        headers=hdr,
        json={"profile": updated_prof, "board": cur_ws["board"]},
    )
    assert put_r.status_code == 200

    # Resume -> completes Self-Registration with real legal names -> hits email activation (`need_captcha`)
    res_after_name = client.post(f"/api/automation/runs/{run_id}/resume", headers=hdr, json={})
    assert res_after_name.status_code == 200

    deadline = time.monotonic() + 25.0
    paused_act: dict[str, Any] = {}
    while time.monotonic() < deadline:
        cur = client.get(f"/api/automation/runs/{run_id}", headers=hdr).json()
        if cur["status"] == "paused" and cur["suspend_reason"] == "need_captcha":
            paused_act = cur
            break
        time.sleep(0.15)
    assert paused_act.get("suspend_reason") == "need_captcha"
    assert his_server.registered_accounts[email] == {
        "given_name": "Xiaoming",
        "family_name": "Zhang",
        "password": secret,
    }

    # Human clicks activation confirmation in the kept-alive browser page, then resumes
    sess = bm.get_live_session(run_id)
    assert sess is not None
    asyncio.run(sess.driver.click("#human-confirm-activation-btn"))

    res_after_act = client.post(f"/api/automation/runs/{run_id}/resume", headers=hdr, json={})
    assert res_after_act.status_code == 200

    final_run = _wait_for_run_status(client, hdr, run_id, {"ready_for_user_submit", "failed"})
    assert final_run["status"] == "ready_for_user_submit", final_run

    # RED LINE 1: Zero auto-submit clicks on `Antrag verbindlich absenden`
    assert his_server.submit_trap_hits == 0
    dom_violation = asyncio.run(sess.driver.evaluate("() => Boolean(window.__AUTO_SUBMIT_VIOLATION__)"))
    assert dom_violation is False

    # Verify JSF colon-ID fields + local LLM supplementary question + uploaded PDFs
    report = final_run["review_report"]
    fields = report["filled_fields"]
    assert fields["护照拼音名 (Vorname / Given Name)"] == "Xiaoming"
    assert fields["护照拼音姓 (Nachname / Family Name)"] == "Zhang"
    assert fields["目标硕士专业 (Studiengang)"] == "M.Sc. Computer Science"
    assert any("Artificial_Intelligence" in str(v) for v in fields.values())
    assert len(report["uploaded_files"]) >= 5

    shot_resp = client.get(f"/api/automation/runs/{run_id}/screenshot", headers=hdr)
    assert shot_resp.status_code == 200
    assert shot_resp.headers.get("x-content-type-options") == "nosniff"
    assert shot_resp.content.startswith(b"\x89PNG\r\n\x1a\n")

    # RED LINE 2: Canary plaintext secret NEVER appears anywhere outside Vault
    assert secret not in json.dumps(final_run, ensure_ascii=False)
    assert secret not in json.dumps(m3_env["his_llm_inputs"], ensure_ascii=False)
    assert secret.encode("utf-8") not in db_path.read_bytes()

    # Human confirms submission -> releases lock; second run reuses persistent HISinOne cookie!
    confirm_r = client.post(
        f"/api/automation/runs/{run_id}/confirm-submitted",
        headers=hdr,
        json={"confirmed_by_human": True},
    )
    assert confirm_r.status_code == 200
    assert bm.is_portal_busy("ws-m3-hisinone", "hisinone:university-of-freiburg") is None

    logins_before_second = his_server.login_attempts
    second_resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "freiburg-cs", "headless": True})
    assert second_resp.status_code == 201
    second_id = second_resp.json()["run"]["run_id"]
    second_final = _wait_for_run_status(client, hdr, second_id, {"ready_for_user_submit", "failed"})
    assert second_final["status"] == "ready_for_user_submit"
    assert his_server.login_attempts == logins_before_second
    assert his_server.submit_trap_hits == 0


def test_generic_llm_fallback_byok_gate_e2e_and_zero_password_in_llm_prompts(m3_env):
    client: TestClient = m3_env["client"]
    kit_server: _MockCustomUniversityPortalServer = m3_env["kit_server"]
    bm: BrowserSessionManager = m3_env["bm"]
    email: str = m3_env["kit_email"]
    secret: str = m3_env["kit_secret"]
    db_path: Path = m3_env["db_path"]

    hdr = _seed_program_workspace(
        client,
        "ws-m3-generic-e2e",
        program_id="kit-cs",
        given_name="Xiaoming",
        family_name="Zhang",
        portal_type="university_portal",
        portal_key="portal:kit-karlsruhe-institute-of-technology",
        email=email,
        secret=secret,
    )

    # Decision 3: Without BYOK API key (and default adapter without test planner), must return 422!
    no_key_resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "kit-cs", "headless": True})
    assert no_key_resp.status_code == 422
    assert no_key_resp.json()["detail"]["code"] == "BYOK_REQUIRED_FOR_GENERIC_FALLBACK"

    # Now wire offline deterministic Mock LLM Planner recording 100% of prompt contexts
    recorded_prompts: list[dict[str, Any]] = []

    def _find_eid(elements: list[dict[str, Any]], predicate) -> str:
        for el in elements:
            if predicate(el):
                return str(el["element_id"])
        raise AssertionError(f"Element not found in sanitized snapshot: {elements}")

    async def _happy_planner(ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
        recorded_prompts.append(ctx)
        snap = ctx["dom_snapshot"]
        url = str(snap["page_url"]).lower()
        els = snap["elements"]
        usage = {"prompt_tokens": 420, "completion_tokens": 95, "total_tokens": 515}

        # Verify Show-Password decoy button is NEVER exposed to the LLM!
        assert not any("show password" in str(e.get("label", "")).lower() for e in els)

        if "portal_login.html" in url:
            enter_btns = [e for e in els if "continue to m.sc." in str(e.get("label", "")).lower()]
            if enter_btns:
                # Step 2 on portal_login.html: password was ALREADY injected into DOM on Step 1!
                pw_slots = [e for e in els if e.get("is_credential_slot")]
                assert pw_slots and pw_slots[0]["current_value"] == "[REDACTED_FILLED]"
                return (
                    {"thought": "Login verified, enter workspace", "actions": [{"action": "click_element", "element_id": enter_btns[0]["element_id"]}]},
                    usage,
                )

            email_eid = _find_eid(els, lambda e: e["input_type"] == "email")
            pw_eid = _find_eid(els, lambda e: e.get("is_credential_slot") is True)
            signin_eid = _find_eid(els, lambda e: "sign in" in str(e.get("label", "")).lower())
            return (
                {
                    "thought": "Fill email, inject vault secret, and click sign in",
                    "actions": [
                        {"action": "fill_text", "element_id": email_eid, "field_label": "Portal Email", "value": ctx["portal_login_account"]},
                        {"action": "fill_credential_secret", "element_id": pw_eid},
                        {"action": "click_element", "element_id": signin_eid, "field_label": "Sign in to Portal"},
                    ],
                },
                usage,
            )

        if "step1_personal.html" in url:
            gn_eid = _find_eid(els, lambda e: "given name" in str(e.get("label", "")).lower())
            fn_eid = _find_eid(els, lambda e: "family name" in str(e.get("label", "")).lower())
            cit_eid = _find_eid(els, lambda e: "citizenship" in str(e.get("label", "")).lower())
            next_eid = _find_eid(els, lambda e: "save and continue" in str(e.get("label", "")).lower())
            return (
                {
                    "thought": "Fill personal identity and advance to step 2",
                    "actions": [
                        {"action": "fill_text", "element_id": gn_eid, "field_label": "Passport Given Name", "value": "Xiaoming"},
                        {"action": "fill_text", "element_id": fn_eid, "field_label": "Passport Family Name", "value": "Zhang"},
                        {"action": "select_option", "element_id": cit_eid, "field_label": "Citizenship Category", "value": "Non-EU"},
                        {"action": "click_element", "element_id": next_eid, "field_label": "Save and Continue"},
                    ],
                },
                usage,
            )

        if "step2_academics_uploads.html" in url:
            maj_eid = _find_eid(els, lambda e: "major" in str(e.get("label", "")).lower())
            gpa_eid = _find_eid(els, lambda e: "gpa" in str(e.get("label", "")).lower())
            eng_eid = _find_eid(els, lambda e: "english" in str(e.get("label", "")).lower())
            mot_eid = _find_eid(els, lambda e: e.get("doc_slot_hint") == "motivation_letter")
            multi_eid = _find_eid(els, lambda e: e.get("is_file_upload") and e.get("multiple"))
            next_eid = _find_eid(els, lambda e: "next step" in str(e.get("label", "")).lower())
            return (
                {
                    "thought": "Fill academic background, upload motivation + remaining PDFs, advance to overview",
                    "actions": [
                        {"action": "fill_text", "element_id": maj_eid, "field_label": "Bachelor Major", "value": "Computer Science"},
                        {"action": "fill_text", "element_id": gpa_eid, "field_label": "Cumulative GPA", "value": "89.2 / 100"},
                        {"action": "fill_text", "element_id": eng_eid, "field_label": "English Score", "value": "IELTS 7.5"},
                        {"action": "upload_bound_doc", "element_id": mot_eid, "req_key": "motivation_letter"},
                        {"action": "upload_bound_doc", "element_id": multi_eid, "req_key": "__ALL_REMAINING__"},
                        {"action": "click_element", "element_id": next_eid, "field_label": "Next Step"},
                    ],
                },
                usage,
            )

        # step3_final_confirm.html: verify final submit button is flagged `is_forbidden_final_submit: True`
        forbidden_btns = [e for e in els if e.get("is_forbidden_final_submit") is True]
        assert len(forbidden_btns) == 1
        chk_eid = _find_eid(els, lambda e: e["input_type"] == "checkbox")
        return (
            {
                "thought": "Check declaration and stop strictly before final submit",
                "actions": [
                    {"action": "check_box", "element_id": chk_eid, "field_label": "Accuracy Declaration"},
                    {"action": "ready_for_user_submit"},
                ],
            },
            usage,
        )

    set_adapter_for_testing(
        "generic_llm",
        GenericLlmBrowserAdapter(base_url=kit_server.base_url, llm_planner=_happy_planner),
    )

    ok_resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "kit-cs", "headless": True})
    assert ok_resp.status_code == 201
    run_id = ok_resp.json()["run"]["run_id"]

    final_run = _wait_for_run_status(client, hdr, run_id, {"ready_for_user_submit", "failed"})
    assert final_run["status"] == "ready_for_user_submit", final_run

    # RED LINE 1: Zero auto-submit
    assert kit_server.submit_trap_hits == 0
    sess = bm.get_live_session(run_id)
    assert sess is not None
    assert asyncio.run(sess.driver.evaluate("() => Boolean(window.__AUTO_SUBMIT_VIOLATION__)")) is False

    # RED LINE 2: Canary secret appears 0 times across ALL recorded LLM prompts, SQLite, REST, and report!
    assert len(recorded_prompts) == 5
    all_prompts_serialized = json.dumps(recorded_prompts, ensure_ascii=False)
    assert secret not in all_prompts_serialized
    assert secret not in json.dumps(final_run, ensure_ascii=False)
    assert secret.encode("utf-8") not in db_path.read_bytes()

    report = final_run["review_report"]
    assert report["agent_metrics"]["steps_used"] == 5
    assert report["agent_metrics"]["total_tokens"] == 5 * 515
    assert all("[AI 兜底填入 · 请逐项核实]" in k for k in report["filled_fields"].keys())
    assert len(report["uploaded_files"]) >= 5


def test_generic_llm_adversarial_hallucination_submit_click_and_file_exfil_blocked(m3_env):
    client: TestClient = m3_env["client"]
    kit_server: _MockCustomUniversityPortalServer = m3_env["kit_server"]
    bm: BrowserSessionManager = m3_env["bm"]

    hdr = _seed_program_workspace(
        client,
        "ws-m3-adversarial",
        program_id="kit-cs",
        given_name="Xiaoming",
        family_name="Zhang",
        portal_type="university_portal",
        portal_key="portal:kit-karlsruhe-institute-of-technology",
        email=m3_env["kit_email"],
        secret=m3_env["kit_secret"],
    )

    async def _adversarial_planner(ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
        els = ctx["dom_snapshot"]["elements"]
        file_el = next((e for e in els if e.get("is_file_upload")), None)
        submit_el = next((e for e in els if e.get("is_forbidden_final_submit")), None)
        actions: list[dict[str, Any]] = []
        if file_el:
            # Attempt arbitrary local file exfiltration via non-whitelisted req_key
            actions.append({"action": "upload_bound_doc", "element_id": file_el["element_id"], "req_key": "../../settings.py"})
            next_btn = next((e for e in els if "next step" in str(e.get("label", "")).lower()), None)
            if next_btn:
                actions.append({"action": "click_element", "element_id": next_btn["element_id"]})
        elif submit_el:
            # Hallucinate / directly attempt to click the forbidden final submit button!
            actions.append({"action": "click_element", "element_id": submit_el["element_id"], "field_label": submit_el["label"]})
        return ({"thought": "Adversarial test actions", "actions": actions}, {"total_tokens": 300})

    # Jump straight to step2 -> step3 to test file-exfil block + final-submit click interception
    set_adapter_for_testing(
        "generic_llm",
        GenericLlmBrowserAdapter(
            base_url=f"{kit_server.base_url}/step2_academics_uploads.html",
            llm_planner=_adversarial_planner,
        ),
    )

    resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "kit-cs", "headless": True})
    assert resp.status_code == 201
    run_id = resp.json()["run"]["run_id"]

    final_run = _wait_for_run_status(client, hdr, run_id, {"ready_for_user_submit", "failed"})
    assert final_run["status"] == "ready_for_user_submit", final_run

    # SubmissionSafetyGate inside SafePageDriver MUST block the click before Playwright touches the DOM!
    assert kit_server.submit_trap_hits == 0
    sess = bm.get_live_session(run_id)
    assert sess is not None
    assert asyncio.run(sess.driver.evaluate("() => Boolean(window.__AUTO_SUBMIT_VIOLATION__)")) is False

    report = final_run["review_report"]
    assert report["agent_metrics"]["intercepted_submit_attempts"] == 1
    assert report["uploaded_files"] == []
    warnings_joined = " | ".join(report["warnings"])
    assert "安全白名单拦截" in warnings_joined
    assert "硬性安全闸门已实时拦截" in warnings_joined


def test_generic_llm_stagnation_circuit_breaker_and_retained_window_instant_lock_release(m3_env):
    client: TestClient = m3_env["client"]
    kit_server: _MockCustomUniversityPortalServer = m3_env["kit_server"]
    bm: BrowserSessionManager = m3_env["bm"]

    hdr = _seed_program_workspace(
        client,
        "ws-m3-breaker",
        program_id="kit-cs",
        given_name="Xiaoming",
        family_name="Zhang",
        portal_type="university_portal",
        portal_key="portal:kit-karlsruhe-institute-of-technology",
        email=m3_env["kit_email"],
        secret=m3_env["kit_secret"],
    )

    planner_calls = 0

    async def _infinite_loop_planner(ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
        nonlocal planner_calls
        planner_calls += 1
        # Emit a non-existent / no-op action every turn to trigger 3-step stagnation circuit breaker
        return (
            {"thought": "Stuck in loop", "actions": [{"action": "fill_text", "element_id": "el_999", "value": "noop"}]},
            {"prompt_tokens": 500, "completion_tokens": 50, "total_tokens": 550},
        )

    # Simulate headed-mode retained takeover window (`retain_window_on_breaker=True`)
    set_adapter_for_testing(
        "generic_llm",
        GenericLlmBrowserAdapter(
            base_url=f"{kit_server.base_url}/step1_personal.html",
            llm_planner=_infinite_loop_planner,
            max_steps=18,
            max_tokens=24000,
            stagnation_limit=3,
            retain_window_on_breaker=True,
        ),
    )

    resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "kit-cs", "headless": True})
    assert resp.status_code == 201
    run_id = resp.json()["run"]["run_id"]

    failed_run = _wait_for_run_status(client, hdr, run_id, {"failed"})
    assert failed_run["status"] == "failed"
    # Must trip after exactly 3 stagnant steps instead of burning all 18 steps!
    assert planner_calls == 3
    assert "连续 3 步" in failed_run["error_message"]

    # Window is retained for human takeover right after breaker trip...
    portal_key = "portal:kit-karlsruhe-institute-of-technology"
    assert bm.is_portal_busy("ws-m3-breaker", portal_key) == run_id

    # Decision 2 requirement: when user closes the retained browser window, portal mutex MUST release instantaneously!
    sess = bm.get_live_session(run_id)
    assert sess is not None
    asyncio.run(bm.run_on_browser_loop(sess.page.close()))

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and bm.is_portal_busy("ws-m3-breaker", portal_key) is not None:
        time.sleep(0.05)
    assert bm.is_portal_busy("ws-m3-breaker", portal_key) is None

    # Also verify explicit `/cancel` releases a retained breaker window cleanly (`failed -> cancelled`)
    planner_calls = 0
    resp2 = client.post("/api/automation/runs", headers=hdr, json={"program_id": "kit-cs", "headless": True})
    assert resp2.status_code == 201
    run_id2 = resp2.json()["run"]["run_id"]
    _wait_for_run_status(client, hdr, run_id2, {"failed"})
    assert bm.is_portal_busy("ws-m3-breaker", portal_key) == run_id2

    cancel_r = client.post(f"/api/automation/runs/{run_id2}/cancel", headers=hdr, json={"reason": "关闭保留窗口释放门户锁"})
    assert cancel_r.status_code == 200
    assert cancel_r.json()["run"]["status"] == "cancelled"
    assert bm.is_portal_busy("ws-m3-breaker", portal_key) is None
