r"""Optional Read-Only IMAP Email Watcher for German University & uni-assist Notifications.

Safety & Protocol Invariants (DeStudy v3 Milestone 4):
  1. 100% Read-Only Mailbox Access:
     - Always opens mailbox via `client.select(mailbox, readonly=True)` (IMAP `EXAMINE` semantics).
     - Fetches raw MIME payloads exclusively via `BODY.PEEK[]` so unread `\Seen` flags are NEVER modified.
     - Physically contains zero `store`, `delete`, `move`, or `expunge` operations.
  2. Credential Zero-Contact Isolation:
     - IMAP authorization code is retrieved solely via
       `vault.retrieve_secret_for_executor(credential_id, caller="imap_poller")` and passed straight
       to `client.login(login_account, secret)`.
  3. Bounded Initial Lookback & Incremental UID Watermark:
     - First poll (`imap_last_uid <= 0`) looks back only the last `30` days (`SINCE <DD-Mon-YYYY>`)
       capped to at most the latest `100` UIDs to establish the initial UID cursor without scanning
       years of historical mail.
     - Subsequent polls strictly fetch `UID > imap_last_uid`.
  4. Flexible `portal_url` Normalization & 15s Socket Timeout:
     - Accepts `imap.qq.com`, `imap.qq.com:993`, `imaps://imap.qq.com:993`, `imaps://host:993/INBOX`,
       or infers standard IMAP SSL hosts from common email domains, enforcing explicit socket timeouts.
"""
from __future__ import annotations

import asyncio
import email
import html
import imaplib
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from typing import Any
from urllib.parse import unquote, urlparse

from agent.state_store import SessionStateStore, get_state_store, sanitize_id
from automation.status_classifier import (
    EmailLlmExtractorCallable,
    compute_imap_dedup_hash,
    extract_email_status_structured,
)
from automation.vault import SECRET_REDACTOR, CompositeCredentialVault, get_credential_vault
from settings import (
    IMAP_INITIAL_LOOKBACK_DAYS,
    IMAP_INITIAL_MAX_MESSAGES,
    IMAP_SOCKET_TIMEOUT_SECONDS,
    RuntimeConfig,
)

ImapClientFactory = Callable[[str, int, float], Any]

_EN_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_KNOWN_DOMAIN_IMAP_HOSTS: dict[str, str] = {
    "qq.com": "imap.qq.com",
    "foxmail.com": "imap.qq.com",
    "163.com": "imap.163.com",
    "126.com": "imap.126.com",
    "yeah.net": "imap.yeah.net",
    "gmail.com": "imap.gmail.com",
    "googlemail.com": "imap.gmail.com",
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
    "icloud.com": "imap.mail.me.com",
}

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_STYLE_SCRIPT_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.I | re.S)


def format_imap_since_date(dt: datetime) -> str:
    """Locale-independent RFC 3501 date formatter (`DD-Mon-YYYY`, always English month abbreviation)."""
    utc_dt = dt.astimezone(timezone.utc)
    mon = _EN_MONTHS[utc_dt.month - 1]
    return f"{utc_dt.day:02d}-{mon}-{utc_dt.year:04d}"


def parse_imap_endpoint(portal_url: str, login_account: str = "") -> tuple[str, int, str]:
    """Normalize `imap.qq.com`, `imap.qq.com:993`, or `imaps://imap.qq.com:993/INBOX` -> `(host, port, mailbox)`."""
    raw = (portal_url or "").strip()
    mailbox = "INBOX"
    port = 993
    host = ""

    if raw:
        if "://" not in raw:
            raw_for_parse = f"imaps://{raw}"
        else:
            raw_for_parse = raw
        parsed = urlparse(raw_for_parse)
        host = (parsed.hostname or "").strip().lower()
        if parsed.port:
            port = int(parsed.port)
        path_folder = unquote((parsed.path or "").strip("/"))
        if path_folder:
            mailbox = path_folder

    if not host and "@" in (login_account or ""):
        dom = login_account.rsplit("@", 1)[-1].strip().lower()
        host = _KNOWN_DOMAIN_IMAP_HOSTS.get(dom, f"imap.{dom}" if dom else "")

    if not host or any(ch.isspace() for ch in host):
        raise ValueError(
            "未能解析有效的 IMAP 服务器地址，请在邮箱凭证的服务器地址栏填写如 imap.qq.com:993 或 imap.gmail.com:993"
        )
    if port <= 0 or port > 65535:
        port = 993
    return host, port, mailbox or "INBOX"


def _decode_mime_header(raw_val: str | None) -> str:
    if not raw_val:
        return ""
    parts: list[str] = []
    for chunk, enc in decode_header(raw_val):
        if isinstance(chunk, bytes):
            charset = enc or "utf-8"
            try:
                parts.append(chunk.decode(charset, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_plain_body(msg: Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            cdisp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in cdisp:
                continue
            ctype = (part.get_content_type() or "").lower()
            if ctype not in ("text/plain", "text/html"):
                continue
            payload = part.get_payload(decode=True)
            if not isinstance(payload, bytes):
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            else:
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = msg.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    if plain_parts:
        return "\n".join(plain_parts).strip()[:4000]
    if html_parts:
        raw_html = "\n".join(html_parts)
        no_scripts = _STYLE_SCRIPT_RE.sub(" ", raw_html)
        stripped = html.unescape(_HTML_TAG_RE.sub(" ", no_scripts))
        return re.sub(r"\s+", " ", stripped).strip()[:4000]
    return ""


def _parse_uid_list(search_data: list[Any] | None) -> list[int]:
    if not search_data or not search_data[0]:
        return []
    raw = search_data[0]
    txt = raw.decode("ascii", errors="ignore") if isinstance(raw, bytes) else str(raw)
    out: list[int] = []
    for tok in txt.split():
        if tok.isdigit():
            val = int(tok)
            if val > 0:
                out.append(val)
    return sorted(set(out))


def _extract_fetched_rfc822_bytes(fetch_data: list[Any] | None) -> bytes:
    if not fetch_data:
        return b""
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return b""


def _default_imap_ssl_factory(host: str, port: int, timeout: float) -> Any:
    return imaplib.IMAP4_SSL(host=host, port=port, timeout=timeout)


class ReadOnlyImapWatcher:
    """Polls an applicant's dedicated IMAP inbox strictly in read-only (`EXAMINE` + `BODY.PEEK`) mode."""

    def __init__(
        self,
        *,
        store: SessionStateStore | None = None,
        vault: CompositeCredentialVault | None = None,
        imap_client_factory: ImapClientFactory | None = None,
        socket_timeout: float = IMAP_SOCKET_TIMEOUT_SECONDS,
        initial_lookback_days: int = IMAP_INITIAL_LOOKBACK_DAYS,
        initial_max_messages: int = IMAP_INITIAL_MAX_MESSAGES,
        custom_llm_extractor: EmailLlmExtractorCallable | None = None,
    ) -> None:
        self._explicit_store = store
        self._explicit_vault = vault
        self._client_factory = imap_client_factory or _default_imap_ssl_factory
        self.socket_timeout = max(2.0, float(socket_timeout))
        self.initial_lookback_days = max(1, int(initial_lookback_days))
        self.initial_max_messages = max(1, int(initial_max_messages))
        self._custom_llm_extractor = custom_llm_extractor

    @property
    def store(self) -> SessionStateStore:
        return self._explicit_store or get_state_store()

    @property
    def vault(self) -> CompositeCredentialVault:
        return self._explicit_vault or get_credential_vault()

    def find_imap_credential_sync(self, workspace_id: str) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        all_creds = self.store.list_credentials_meta_sync(ws_id)
        for c in all_creds:
            if c.get("portal_type") == "imap_email":
                return c
        return None

    def _fetch_raw_messages_sync(
        self,
        *,
        host: str,
        port: int,
        mailbox: str,
        login_account: str,
        credential_id: str,
        backend_hint: str | None,
        last_uid: int,
    ) -> tuple[list[dict[str, Any]], int]:
        secret = self.vault.retrieve_secret_for_executor(
            credential_id,
            caller="imap_poller",
            backend_hint=backend_hint,
        )
        if not secret:
            raise ValueError(f"本地凭证保险箱中未找到 IMAP 授权码 (credential_id={credential_id})")

        client = self._client_factory(host, port, self.socket_timeout)
        try:
            client.login(login_account, secret)
            # CRITICAL PROTOCOL INVARIANT: `readonly=True` prevents ANY `\Seen` or flag mutation!
            typ, _ = client.select(mailbox, readonly=True)
            if typ != "OK":
                raise RuntimeError(f"无法以只读模式打开邮箱目录 {mailbox!r}")

            if last_uid <= 0:
                since_dt = datetime.now(timezone.utc) - timedelta(days=self.initial_lookback_days)
                since_str = format_imap_since_date(since_dt)
                st_typ, search_data = client.uid("SEARCH", None, f"(SINCE {since_str})")
                uids = _parse_uid_list(search_data) if st_typ == "OK" else []
                if len(uids) > self.initial_max_messages:
                    uids = uids[-self.initial_max_messages :]
                # If no messages in last 30 days, establish high-water mark from current mailbox tip without fetching bodies
                if not uids:
                    all_typ, all_data = client.uid("SEARCH", None, "ALL")
                    all_uids = _parse_uid_list(all_data) if all_typ == "OK" else []
                    tip_uid = all_uids[-1] if all_uids else 0
                    return [], tip_uid
            else:
                st_typ, search_data = client.uid("SEARCH", None, f"UID {last_uid + 1}:*")
                raw_uids = _parse_uid_list(search_data) if st_typ == "OK" else []
                # Filter `u > last_uid` because IMAP `UID N:*` returns `MAX_UID` even when `MAX_UID < N`!
                uids = [u for u in raw_uids if u > last_uid][: self.initial_max_messages]

            new_max_uid = max([last_uid, *uids]) if uids else last_uid
            fetched_envelopes: list[dict[str, Any]] = []

            for uid in uids:
                # CRITICAL PROTOCOL INVARIANT: `BODY.PEEK[]` double-guarantees unread messages stay unread!
                f_typ, f_data = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if f_typ != "OK":
                    continue
                raw_bytes = _extract_fetched_rfc822_bytes(f_data)
                if not raw_bytes:
                    continue
                msg = email.message_from_bytes(raw_bytes)
                sender = _decode_mime_header(msg.get("From"))
                subject = _decode_mime_header(msg.get("Subject"))
                msg_id = _decode_mime_header(msg.get("Message-ID")) or f"uid-{uid}"
                body_text = _extract_plain_body(msg)
                fetched_envelopes.append(
                    {
                        "uid": uid,
                        "message_id": msg_id,
                        "sender": sender,
                        "subject": subject,
                        "body_text": body_text,
                    }
                )

            return fetched_envelopes, new_max_uid
        finally:
            try:
                client.logout()
            except Exception:
                pass

    async def poll_inbox(
        self,
        workspace_id: str,
        candidate_programs: list[dict[str, Any]],
        *,
        last_uid: int = 0,
        runtime_config: RuntimeConfig | None = None,
    ) -> dict[str, Any]:
        ws_id = sanitize_id(workspace_id, "ws")
        cred = self.find_imap_credential_sync(ws_id)
        if cred is None:
            return {
                "configured": False,
                "scanned_messages": 0,
                "next_last_uid": last_uid,
                "detections": [],
                "errors": [],
            }

        if not candidate_programs:
            return {
                "configured": True,
                "account": cred["login_account"],
                "scanned_messages": 0,
                "next_last_uid": last_uid,
                "detections": [],
                "errors": [],
            }

        try:
            host, port, mailbox = parse_imap_endpoint(
                str(cred.get("portal_url") or ""),
                str(cred.get("login_account") or ""),
            )
        except ValueError as exc:
            return {
                "configured": True,
                "account": cred["login_account"],
                "scanned_messages": 0,
                "next_last_uid": last_uid,
                "detections": [],
                "errors": [str(exc)],
            }

        try:
            envelopes, next_uid = await asyncio.wait_for(
                asyncio.to_thread(
                    self._fetch_raw_messages_sync,
                    host=host,
                    port=port,
                    mailbox=mailbox,
                    login_account=str(cred["login_account"]),
                    credential_id=str(cred["credential_id"]),
                    backend_hint=str(cred.get("vault_backend") or ""),
                    last_uid=last_uid,
                ),
                timeout=self.socket_timeout + 10.0,
            )
        except Exception as exc:
            safe_err = SECRET_REDACTOR.scrub_text(str(exc))[:220]
            return {
                "configured": True,
                "account": cred["login_account"],
                "scanned_messages": 0,
                "next_last_uid": last_uid,
                "detections": [],
                "errors": [f"IMAP 只读拉取异常: {safe_err}"],
            }

        detections: list[dict[str, Any]] = []
        for env in envelopes:
            extracted = await extract_email_status_structured(
                sender=env["sender"],
                subject=env["subject"],
                body_text=env["body_text"],
                candidate_programs=candidate_programs,
                runtime_config=runtime_config,
                custom_llm_extractor=self._custom_llm_extractor,
            )
            if extracted is None:
                continue
            pid = str(extracted["program_id"])
            stg = str(extracted["stage"])
            dhash = compute_imap_dedup_hash(pid, str(env["message_id"] or f"uid-{env['uid']}"), stg)
            detections.append(
                {
                    "program_id": pid,
                    "stage": stg,
                    "source_channel": "imap_email",
                    "summary": extracted["summary"],
                    "raw_excerpt": extracted["raw_excerpt"],
                    "dedup_hash": dhash,
                    "uid": env["uid"],
                }
            )

        return {
            "configured": True,
            "account": cred["login_account"],
            "host": host,
            "port": port,
            "mailbox": mailbox,
            "scanned_messages": len(envelopes),
            "next_last_uid": next_uid,
            "detections": detections,
            "errors": [],
        }
