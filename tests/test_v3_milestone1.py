"""DeStudy v3 Milestone 1 offline test suite:
  1. Tightened localhost/127.0.0.1 CORS policy (`allow_origins=["*"]` eliminated)
  2. Credential Vault: native `keyring` priority + automatic `AES-256-GCM` fallback + AAD tamper detection
     + Windows/POSIX `.master.key` compatibility + executor-only caller guard
  3. Zero-Leak Invariant & Idempotent Upsert: canary password scan across SQLite raw bytes, API JSON,
     Workspace state, Observability traces, `Profile.render()` LLM context, and `SecretRedactor`
  4. Local PDF Document Library: `%PDF-` magic header validation, `X-Content-Type-Options: nosniff`,
     cross-workspace isolation, and strict path-traversal blocking
  5. Dynamic Checklists: common vs program-specific items, multi-version auto-binding, oversize PDF
     blocking (`422 DOCUMENTS_INCOMPLETE`), and `need_credential` SSE pause -> resume closed loop
  6. Hardcoded Submission Safety Gate: `PortalAdapter` lacks `submit`, `SubmissionSafetyGate` blocks
     EN/DE/CN final submit clicks & non-human `user_submitted` transitions
"""
from __future__ import annotations

import base64
import json
import os

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from agent.memory import Profile
from agent.state_store import SessionStateStore
from agent.tracer import TurnTrace
from automation.contracts import (
    ForbiddenAutoSubmitError,
    PortalAdapter,
    SubmissionSafetyGate,
    detect_portal_adapter,
)
from automation.documents import PathTraversalBlockedError, resolve_workspace_doc_path
from automation.vault import (
    SECRET_REDACTOR,
    AesGcmFileVaultBackend,
    CompositeCredentialVault,
    KeyringVaultBackend,
)
from backend.app import app


def _make_pdf_bytes(payload_text: str = "DeStudy Official Transcript", pad_bytes: int = 0) -> bytes:
    header = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
    body = f"% {payload_text}\n".encode("utf-8")
    padding = (b"0" * pad_bytes) if pad_bytes > 0 else b""
    trailer = b"\n%%EOF\n"
    return header + body + padding + trailer


class _InMemoryKeyring:
    """Isolated in-memory keyring mock so unit tests never touch host OS Credential Manager."""

    priority = 10

    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.data.pop((service, username), None)


class _FailingHeadlessKeyring:
    """Simulates a headless container / locked keyring environment with no OS keychain."""

    priority = 0

    def get_password(self, service: str, username: str) -> str | None:
        raise RuntimeError("No native OS keyring daemon available")


@pytest.fixture()
def isolated_v3_env(tmp_path, monkeypatch):
    """Redirect SQLite store, local PDF storage, and AES-256-GCM vault to `tmp_path`."""
    import agent.state_store as ss_mod
    import automation.vault as vault_mod
    import backend.routes.automation as auto_route
    import backend.routes.chat as chat_route
    import backend.routes.credentials as cred_route
    import backend.routes.documents as doc_route
    import backend.routes.workspace as ws_route

    db_path = tmp_path / "sessions.db"
    docs_dir = tmp_path / "documents"
    vault_dir = tmp_path / "vault"

    store = SessionStateStore(db_path)
    vault = CompositeCredentialVault(
        keyring_backend=KeyringVaultBackend(keyring_impl=_FailingHeadlessKeyring()),
        file_backend=AesGcmFileVaultBackend(vault_dir=vault_dir),
        mode="auto",
    )
    SECRET_REDACTOR.clear()

    monkeypatch.setattr(ss_mod, "_store_singleton", store)
    monkeypatch.setattr(ss_mod, "_store_path", ss_mod.SESSIONS_DB_PATH)
    monkeypatch.setattr(ss_mod, "get_state_store", lambda db_path=None: store)
    monkeypatch.setattr(ws_route, "get_state_store", lambda db_path=None: store)
    monkeypatch.setattr(chat_route, "get_state_store", lambda db_path=None: store)
    monkeypatch.setattr(doc_route, "get_state_store", lambda db_path=None: store)
    monkeypatch.setattr(cred_route, "get_state_store", lambda db_path=None: store)
    monkeypatch.setattr(auto_route, "get_state_store", lambda db_path=None: store)

    monkeypatch.setattr(doc_route, "DOCUMENTS_DIR", docs_dir)
    monkeypatch.setattr(auto_route, "DOCUMENTS_DIR", docs_dir)

    monkeypatch.setattr(vault_mod, "get_credential_vault", lambda: vault)
    monkeypatch.setattr(cred_route, "get_credential_vault", lambda: vault)

    return {
        "tmp_path": tmp_path,
        "db_path": db_path,
        "docs_dir": docs_dir,
        "vault_dir": vault_dir,
        "store": store,
        "vault": vault,
        "client": TestClient(app),
    }


def test_cors_tightened_to_local_origins_only():
    client = TestClient(app)

    ok_dev = client.options(
        "/api/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert ok_dev.headers.get("access-control-allow-origin") == "http://localhost:5173"

    ok_prod = client.options(
        "/api/health",
        headers={
            "Origin": "http://127.0.0.1:8000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert ok_prod.headers.get("access-control-allow-origin") == "http://127.0.0.1:8000"

    blocked_ext = client.options(
        "/api/health",
        headers={
            "Origin": "https://evil-attacker.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in blocked_ext.headers


def test_credential_vault_keyring_priority_and_aes256gcm_fallback_tamper_resistance(tmp_path):
    # 1. Native keyring priority when available
    mem_kr = _InMemoryKeyring()
    vault_kr = CompositeCredentialVault(
        keyring_backend=KeyringVaultBackend(keyring_impl=mem_kr),
        file_backend=AesGcmFileVaultBackend(vault_dir=tmp_path / "vault_kr"),
        mode="auto",
    )
    assert vault_kr.active_backend_name() == "keyring"
    used = vault_kr.store_secret("cred-kr1", "KeyringSecret!2027")
    assert used == "keyring"
    assert not (tmp_path / "vault_kr" / "credentials.vault.json").exists()
    assert (
        vault_kr.retrieve_secret_for_executor("cred-kr1", caller="playwright_adapter")
        == "KeyringSecret!2027"
    )

    # Unauthorized callers (API serializers / LLM tools) are strictly blocked
    with pytest.raises(PermissionError):
        vault_kr.retrieve_secret_for_executor("cred-kr1", caller="llm_prompt_builder")
    with pytest.raises(PermissionError):
        vault_kr.retrieve_secret_for_executor("cred-kr1", caller="rest_api_response")

    # 2. Automatic AES-256-GCM fallback in headless / no-keyring environment
    vault_dir = tmp_path / "vault_aes"
    vault_aes = CompositeCredentialVault(
        keyring_backend=KeyringVaultBackend(keyring_impl=_FailingHeadlessKeyring()),
        file_backend=AesGcmFileVaultBackend(vault_dir=vault_dir),
        mode="auto",
    )
    assert vault_aes.active_backend_name() == "aes256gcm_file"
    canary = "AesGcm#SuperSecret!8848"
    used_aes = vault_aes.store_secret("cred-a1", canary)
    vault_aes.store_secret("cred-a2", "SecondPortal#Secret99")
    assert used_aes == "aes256gcm_file"

    key_file = vault_dir / ".master.key"
    vault_file = vault_dir / "credentials.vault.json"
    assert key_file.is_file() and vault_file.is_file()
    assert len(base64.b64decode(key_file.read_text(encoding="ascii").strip())) == 32

    # POSIX permission check (skipped cleanly on Windows per cross-platform requirement)
    if os.name == "posix":
        assert (key_file.stat().st_mode & 0o777) == 0o600

    # Raw disk bytes must NEVER contain plaintext secret
    assert canary.encode("utf-8") not in vault_file.read_bytes()
    assert (
        vault_aes.retrieve_secret_for_executor("cred-a1", caller="playwright_runner")
        == canary
    )

    # 3. AEAD AAD binding prevents ciphertext-swapping between two credential_ids
    raw_doc = json.loads(vault_file.read_text(encoding="utf-8"))
    swapped_doc = json.loads(vault_file.read_text(encoding="utf-8"))
    swapped_doc["entries"]["cred-a1"] = raw_doc["entries"]["cred-a2"]
    vault_file.write_text(json.dumps(swapped_doc), encoding="utf-8")
    with pytest.raises(InvalidTag):
        vault_aes.retrieve_secret_for_executor("cred-a1", caller="playwright_runner")

    # 4. Scrypt passphrase-derived mode works without writing .master.key
    scrypt_dir = tmp_path / "vault_scrypt"
    scrypt_backend = AesGcmFileVaultBackend(vault_dir=scrypt_dir, passphrase="LocalMasterPassphrase!42")
    scrypt_backend.set_secret("cred-s1", "ScryptProtectedSecret!1")
    assert not (scrypt_dir / ".master.key").exists()
    assert scrypt_backend.get_secret("cred-s1") == "ScryptProtectedSecret!1"


def test_credential_idempotent_upsert_and_zero_leakage_across_sqlite_api_prompts_traces(isolated_v3_env):
    client: TestClient = isolated_v3_env["client"]
    db_path = isolated_v3_env["db_path"]
    store: SessionStateStore = isolated_v3_env["store"]
    vault: CompositeCredentialVault = isolated_v3_env["vault"]
    headers = {"X-Workspace-Id": "ws-sec-alice"}

    canary_v1 = "UniAssist!CanarySecret_V1_9001"
    canary_v2 = "UniAssist!CanarySecret_V2_9002"

    # First insert
    r1 = client.post(
        "/api/credentials",
        headers=headers,
        json={
            "portal_type": "uni-assist",
            "portal_key": "uni-assist",
            "display_name": "uni-assist My assist",
            "portal_url": "https://my.uni-assist.de",
            "login_account": "alice@stud.de",
            "secret": canary_v1,
        },
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["operation"] == "created"
    cred_id = b1["credential"]["credential_id"]
    assert canary_v1 not in r1.text

    # Second call with same (workspace_id, portal_key, login_account) -> Idempotent Upsert!
    r2 = client.post(
        "/api/credentials",
        headers=headers,
        json={
            "portal_type": "uni-assist",
            "portal_key": "uni-assist",
            "display_name": "uni-assist My assist (Updated)",
            "portal_url": "https://my.uni-assist.de",
            "login_account": "alice@stud.de",
            "secret": canary_v2,
        },
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["operation"] == "updated"
    assert b2["credential"]["credential_id"] == cred_id
    assert canary_v2 not in r2.text

    # Listing credentials shows exactly 1 deduplicated item and ZERO secrets
    listed = client.get("/api/credentials", headers=headers)
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1
    assert canary_v1 not in listed.text and canary_v2 not in listed.text

    # Authorized executor reads rotated v2 secret by credential_id
    assert (
        vault.retrieve_secret_for_executor(cred_id, caller="playwright_adapter")
        == canary_v2
    )

    # Even if user accidentally sneaks secret into Profile or Trace, it is scrubbed from SQLite, LLM prompt & observability!
    prof = Profile.from_session(
        {
            "major": "Computer Science",
            "password": canary_v2,
            "portal_password": canary_v2,
            "preferences": f"不小心粘贴了密码 {canary_v2}",
        }
    )
    rendered_llm_context = prof.render()
    assert canary_v2 not in rendered_llm_context
    assert "[REDACTED_CREDENTIAL]" in rendered_llm_context

    trace = TurnTrace(
        question=f"帮我看看账号 alice@stud.de 密码 {canary_v2}",
        answer="好的（系统不会读取你的密码）",
        model="test",
        latency_ms=120.0,
        num_llm_calls=1,
        prompt_tokens=20,
        completion_tokens=10,
        total_tokens=30,
        workspace_id="ws-sec-alice",
    )
    store.save_trace_sync(trace)

    obs = client.get("/api/observability", headers=headers)
    assert canary_v2 not in obs.text

    # Raw byte scan of SQLite DB + WAL file: ZERO plaintext secret bytes anywhere on SQLite disk!
    for candidate_file in db_path.parent.glob("sessions.db*"):
        raw = candidate_file.read_bytes()
        assert canary_v1.encode("utf-8") not in raw
        assert canary_v2.encode("utf-8") not in raw

    # Delete purges both metadata and encrypted secret
    del_resp = client.delete(f"/api/credentials/{cred_id}", headers=headers)
    assert del_resp.status_code == 200
    assert vault.retrieve_secret_for_executor(cred_id, caller="playwright_adapter") is None
    assert client.get("/api/credentials", headers=headers).json()["items"] == []


def test_local_pdf_library_magic_header_nosniff_and_path_traversal_defense(isolated_v3_env):
    client: TestClient = isolated_v3_env["client"]
    docs_dir = isolated_v3_env["docs_dir"]
    alice_hdr = {"X-Workspace-Id": "ws-doc-alice"}
    bob_hdr = {"X-Workspace-Id": "ws-doc-bob"}

    # 1. Reject non-PDF disguised as .pdf
    bad_resp = client.post(
        "/api/documents",
        headers=alice_hdr,
        files={"file": ("fake_virus.pdf", b"MZ\x90\x00This is an EXE not a PDF", "application/pdf")},
        data={"doc_type": "passport"},
    )
    assert bad_resp.status_code == 400
    assert bad_resp.json()["detail"]["code"] == "INVALID_PDF_FORMAT"

    # 2. Accept genuine PDF and stream back with X-Content-Type-Options: nosniff
    pdf_bytes = _make_pdf_bytes("Alice Official Passport Scan")
    ok_resp = client.post(
        "/api/documents",
        headers=alice_hdr,
        files={"file": ("passport_alice.pdf", pdf_bytes, "application/pdf")},
        data={"doc_type": "passport", "label": "Alice 护照", "version_tag": "v1"},
    )
    assert ok_resp.status_code == 201
    doc_id = ok_resp.json()["document"]["doc_id"]

    dl = client.get(f"/api/documents/{doc_id}/file", headers=alice_hdr)
    assert dl.status_code == 200
    assert dl.headers.get("x-content-type-options") == "nosniff"
    assert dl.headers.get("content-type", "").startswith("application/pdf")
    assert dl.content == pdf_bytes

    # 3. Cross-workspace isolation & path traversal defense (both slash & backslash vectors)
    assert client.get(f"/api/documents/{doc_id}/file", headers=bob_hdr).status_code == 404
    assert client.get("/api/documents/..%2F..%2Fsettings.py/file", headers=alice_hdr).status_code in (400, 404)
    assert client.get("/api/documents/..%5C..%5Csettings.py/file", headers=alice_hdr).status_code == 400
    assert client.get("/api/documents/..settings/file", headers=alice_hdr).status_code == 400

    with pytest.raises(PathTraversalBlockedError):
        resolve_workspace_doc_path("ws-doc-alice", "../ws-doc-bob/doc-123.pdf", docs_root=docs_dir)
    with pytest.raises(PathTraversalBlockedError):
        resolve_workspace_doc_path("ws-doc-alice", "ws-doc-bob/doc-123.pdf", docs_root=docs_dir)
    with pytest.raises(PathTraversalBlockedError):
        resolve_workspace_doc_path("ws-doc-alice", "../../.env", docs_root=docs_dir)


def test_dynamic_checklist_multiversion_oversize_gate_and_need_credential_resume(isolated_v3_env):
    client: TestClient = isolated_v3_env["client"]
    hdr = {"X-Workspace-Id": "ws-pipeline-1"}

    # Add TU Dresden CS (uni-assist) and Freiburg CS (HISinOne) to board
    client.post(
        "/api/workspace/shortlist",
        headers=hdr,
        json={"action": "add", "program_id": "tud-cs", "tier": "match"},
    )
    client.post(
        "/api/workspace/shortlist",
        headers=hdr,
        json={"action": "add", "program_id": "freiburg-cs", "tier": "reach"},
    )

    chk_tud = client.get("/api/checklists/tud-cs", headers=hdr).json()
    chk_fr = client.get("/api/checklists/freiburg-cs", headers=hdr).json()
    assert chk_tud["detected_portal"]["adapter_id"] == "uni-assist"
    assert chk_fr["detected_portal"]["adapter_id"] == "hisinone"

    scopes = {it["scope"] for it in chk_tud["items"]}
    req_keys = {it["req_key"] for it in chk_tud["items"]}
    assert scopes == {"common", "program_specific"}
    assert {"passport", "aps_cert", "transcript", "motivation_letter", "module_handbook", "vpd"}.issubset(req_keys)
    assert chk_tud["readiness"]["ready"] is False

    # Gate 1: Starting automation while required documents are missing MUST return 422 DOCUMENTS_INCOMPLETE
    blocked_missing = client.post("/api/automation/runs", headers=hdr, json={"program_id": "tud-cs"})
    assert blocked_missing.status_code == 422
    assert blocked_missing.json()["detail"]["code"] == "DOCUMENTS_INCOMPLETE"

    # Upload universal common documents + shared module handbook + VPD
    for dtype in ("aps_cert", "transcript", "degree_certificate", "cv", "language_cert", "module_handbook", "vpd"):
        r = client.post(
            "/api/documents",
            headers=hdr,
            files={"file": (f"{dtype}.pdf", _make_pdf_bytes(dtype), "application/pdf")},
            data={"doc_type": dtype, "version_tag": "v1"},
        )
        assert r.status_code == 201

    # Upload two school-specific versions of Motivation Letter
    ml_tud = client.post(
        "/api/documents",
        headers=hdr,
        files={"file": ("ml_dresden.pdf", _make_pdf_bytes("Motivation TU Dresden"), "application/pdf")},
        data={"doc_type": "motivation_letter", "label": "TUD 动机信", "version_tag": "v1-TUD", "target_program_id": "tud-cs"},
    ).json()["document"]
    ml_fr = client.post(
        "/api/documents",
        headers=hdr,
        files={"file": ("ml_freiburg.pdf", _make_pdf_bytes("Motivation Freiburg"), "application/pdf")},
        data={"doc_type": "motivation_letter", "label": "Freiburg 动机信", "version_tag": "v2-FR", "target_program_id": "freiburg-cs"},
    ).json()["document"]

    # Upload an OVERSIZED passport PDF (5.3 MB > passport max_size_mb 5.0 MB)
    oversize_bytes = _make_pdf_bytes("Oversized Passport", pad_bytes=int(5.3 * 1024 * 1024))
    client.post(
        "/api/documents",
        headers=hdr,
        files={"file": ("big_passport.pdf", oversize_bytes, "application/pdf")},
        data={"doc_type": "passport", "version_tag": "v-big"},
    )

    chk_oversize = client.get("/api/checklists/tud-cs", headers=hdr).json()
    ml_item_tud = next(x for x in chk_oversize["items"] if x["req_key"] == "motivation_letter")
    passport_item = next(x for x in chk_oversize["items"] if x["req_key"] == "passport")
    assert ml_item_tud["bound_doc_id"] == ml_tud["doc_id"]
    assert passport_item["verify_status"] == "oversize"
    assert chk_oversize["readiness"]["ready"] is False

    chk_fr_after = client.get("/api/checklists/freiburg-cs", headers=hdr).json()
    ml_item_fr = next(x for x in chk_fr_after["items"] if x["req_key"] == "motivation_letter")
    assert ml_item_fr["bound_doc_id"] == ml_fr["doc_id"]

    # Oversize PDF STILL blocks starting automation!
    blocked_oversize = client.post("/api/automation/runs", headers=hdr, json={"program_id": "tud-cs"})
    assert blocked_oversize.status_code == 422
    assert blocked_oversize.json()["detail"]["code"] == "DOCUMENTS_INCOMPLETE"

    # Upload compact valid passport PDF and bind it -> readiness turns True & board promotes to docs_ready!
    compact_pass = client.post(
        "/api/documents",
        headers=hdr,
        files={"file": ("passport_ok.pdf", _make_pdf_bytes("Compact Passport"), "application/pdf")},
        data={"doc_type": "passport", "version_tag": "v-compact"},
    ).json()["document"]

    rebound = client.put(
        f"/api/checklists/tud-cs/items/{passport_item['item_id']}/bind",
        headers=hdr,
        json={"doc_id": compact_pass["doc_id"]},
    ).json()
    assert rebound["readiness"]["ready"] is True

    ws_state = client.get("/api/workspace", headers=hdr).json()
    tud_board_entry = next(b for b in ws_state["board"] if b["program_id"] == "tud-cs")
    assert tud_board_entry["status"] == "docs_ready"

    # Gate 2: Launching run without saved uni-assist credentials pauses with `need_credential`
    run_resp = client.post("/api/automation/runs", headers=hdr, json={"program_id": "tud-cs"})
    assert run_resp.status_code == 201
    run_obj = run_resp.json()["run"]
    assert run_obj["status"] == "paused"
    assert run_obj["suspend_reason"] == "need_credential"

    # SSE stream emits both `run_status` and `need_credential`
    with client.stream("GET", f"/api/automation/runs/{run_obj['run_id']}/events", headers=hdr) as sse:
        assert sse.status_code == 200
        events = [
            json.loads(line[6:])
            for line in sse.iter_lines()
            if line.startswith("data: ")
        ]
    event_kinds = [e["kind"] for e in events]
    assert "run_status" in event_kinds
    assert "need_credential" in event_kinds

    # Saving credential with `resume_run_id` unlocks the paused run automatically
    resumed = client.post(
        "/api/credentials",
        headers=hdr,
        json={
            "portal_type": "uni-assist",
            "portal_key": "uni-assist",
            "display_name": "uni-assist",
            "login_account": "applicant@tud.de",
            "secret": "SafeResumeSecret!2027",
            "resume_run_id": run_obj["run_id"],
        },
    ).json()
    assert resumed["resumed_run"]["status"] == "queued"
    assert resumed["resumed_run"]["suspend_reason"] == ""
    assert resumed["resumed_run"]["credential_id"].startswith("cred-")


def test_submission_safety_gate_and_human_only_confirm_submitted(isolated_v3_env):
    client: TestClient = isolated_v3_env["client"]
    store: SessionStateStore = isolated_v3_env["store"]
    hdr = {"X-Workspace-Id": "ws-safety-gate"}

    # 1. Architectural check: PortalAdapter protocol has NO submit method
    assert not hasattr(PortalAdapter, "submit")
    assert not hasattr(PortalAdapter, "submit_application")

    # 2. Portal detector routes uni-assist, HISinOne, and generic fallback accurately
    assert detect_portal_adapter({"portal": "uni-assist VPD"}).adapter_id == "uni-assist"
    assert detect_portal_adapter({"university": "University of Freiburg", "portal": "HISinOne"}).adapter_id == "hisinone"
    assert detect_portal_adapter({"university": "KIT", "portal": "KIT ISO online portal"}).adapter_id == "generic_llm"

    # 3. Action guard blocks EN / DE / CN final submission clicks while allowing benign intermediate steps
    for forbidden_target in (
        "button: Submit Application",
        "Antrag verbindlich absenden",
        "Jetzt kostenpflichtig einreichen",
        "Bewerbung jetzt absenden",
        "button[data-testid='final-submit']",
        "确认最终提交",
    ):
        with pytest.raises(ForbiddenAutoSubmitError):
            SubmissionSafetyGate.assert_action_allowed("click", forbidden_target)

    with pytest.raises(ForbiddenAutoSubmitError):
        SubmissionSafetyGate.assert_action_allowed("auto_submit", "form")

    # Benign draft / navigation clicks are allowed
    SubmissionSafetyGate.assert_action_allowed("click", "Save and continue")
    SubmissionSafetyGate.assert_action_allowed("click", "Entwurf speichern")
    SubmissionSafetyGate.assert_action_allowed("click", "Weiter zum nächsten Schritt")

    # 4. State machine forbids skipping ready_for_user_submit or non-human user_submitted transition
    client.post(
        "/api/workspace/shortlist",
        headers=hdr,
        json={"action": "add", "program_id": "tud-cs", "tier": "match"},
    )
    run = store.create_automation_run_sync(
        "ws-safety-gate",
        program_id="tud-cs",
        adapter_id="uni-assist",
        status="running",
        current_step="Filling form",
    )

    # Cannot jump running -> completed on an application run
    with pytest.raises(ForbiddenAutoSubmitError):
        store.update_automation_run_sync("ws-safety-gate", run["run_id"], status="completed", actor="system")

    # Cannot mark user_submitted before reaching ready_for_user_submit
    premature = client.post(
        f"/api/automation/runs/{run['run_id']}/confirm-submitted",
        headers=hdr,
        json={"confirmed_by_human": True},
    )
    assert premature.status_code == 409

    # Runner pauses at mandatory safety gate: ready_for_user_submit
    store.update_automation_run_sync(
        "ws-safety-gate",
        run["run_id"],
        status="ready_for_user_submit",
        suspend_reason="ready_for_user_submit",
        current_step="已停在提交前核对页",
        filled_fields={"degree": "M.Sc. Computer Science", "intake": "WS2027"},
        uploaded_files=[{"req_key": "passport", "doc_id": "doc-1", "filename": "passport.pdf"}],
    )

    # Automated adapter / LLM agent attempting to transition to user_submitted MUST be blocked!
    with pytest.raises(ForbiddenAutoSubmitError):
        store.update_automation_run_sync(
            "ws-safety-gate",
            run["run_id"],
            status="user_submitted",
            actor="adapter",
        )

    # Explicit human confirmation endpoint succeeds, updates board stage to submitted, and logs StatusEvent
    confirmed = client.post(
        f"/api/automation/runs/{run['run_id']}/confirm-submitted",
        headers=hdr,
        json={"confirmed_by_human": True, "note": "已逐项核对无误并在浏览器点击提交"},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["run"]["status"] == "user_submitted"
    assert any(b["program_id"] == "tud-cs" and b["status"] == "submitted" for b in confirmed.json()["board"])

    timeline = client.get("/api/status-events/tud-cs", headers=hdr).json()["items"]
    assert len(timeline) == 1
    assert timeline[0]["stage"] == "submitted"
