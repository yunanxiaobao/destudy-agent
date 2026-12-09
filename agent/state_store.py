"""Zero-bloat SQLite WAL State Store & LangGraph Checkpoint Saver (`data/sessions.db`).

Responsibilities:
  1. Workspace-scoped Long-Term Memory (`ApplicantProfile` + `ApplicationBoard`)
  2. Multi-Session Threads (`threads`, `messages`, rolling background `rolling_summary`)
  3. Native LangGraph `SqliteCheckpointSaver` (subclasses `InMemorySaver` with atomic SQLite WAL
     hydration & persistence — zero extra pip dependencies, 100% compatible with parallel `Send`)
  4. Multi-tenant Trace storage (strictly isolated by `workspace_id`, with global redacted metrics)

Security invariant:
  - API keys (`llm_api_key`, `rag_api_key`) are NEVER accepted or persisted anywhere in SQLite.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import uuid
from collections import OrderedDict
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    RunnableConfig,
)
from langgraph.checkpoint.memory import InMemorySaver

from agent.memory import ApplicationBoard, Profile, ShortlistItem
from agent.tracer import TurnTrace
from settings import SESSIONS_DB_PATH

STATE_SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS workspaces (
    workspace_id TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL DEFAULT '{}',
    board_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS threads (
    thread_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '新对话',
    rolling_summary TEXT NOT NULL DEFAULT '',
    summarized_upto_seq INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_threads_ws ON threads(workspace_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    thinking TEXT NOT NULL DEFAULT '',
    steps_json TEXT NOT NULL DEFAULT '[]',
    citations_json TEXT NOT NULL DEFAULT '[]',
    grounding_status TEXT NOT NULL DEFAULT '',
    trace_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, seq ASC);

CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL DEFAULT '',
    timestamp TEXT NOT NULL,
    engine TEXT NOT NULL,
    model TEXT NOT NULL,
    route TEXT NOT NULL DEFAULT '',
    latency_ms REAL NOT NULL DEFAULT 0,
    ttft_ms REAL,
    num_llm_calls INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    grounding_status TEXT NOT NULL DEFAULT 'verified',
    question TEXT NOT NULL DEFAULT '',
    answer TEXT NOT NULL DEFAULT '',
    node_spans_json TEXT NOT NULL DEFAULT '[]',
    tool_spans_json TEXT NOT NULL DEFAULT '[]',
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_traces_ws ON traces(workspace_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_traces_ts ON traces(timestamp DESC);

CREATE TABLE IF NOT EXISTS lg_checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    ckpt_type TEXT NOT NULL,
    ckpt_bytes BLOB NOT NULL,
    meta_type TEXT NOT NULL,
    meta_bytes BLOB NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);

CREATE TABLE IF NOT EXISTS lg_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL,
    channel TEXT NOT NULL,
    version_str TEXT NOT NULL,
    version_kind TEXT NOT NULL,
    blob_type TEXT NOT NULL,
    blob_bytes BLOB NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version_str)
);

CREATE TABLE IF NOT EXISTS lg_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    write_idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    val_type TEXT NOT NULL,
    val_bytes BLOB NOT NULL,
    task_path TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx)
);

-- DeStudy v3 Core Entities (strictly workspace-scoped, zero plaintext secrets)
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    label TEXT NOT NULL,
    version_tag TEXT NOT NULL DEFAULT 'v1',
    target_program_id TEXT NOT NULL DEFAULT '',
    original_filename TEXT NOT NULL,
    stored_relpath TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/pdf',
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_ws ON documents(workspace_id, doc_type, updated_at DESC);

CREATE TABLE IF NOT EXISTS checklists (
    item_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    program_id TEXT NOT NULL,
    req_key TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'common',
    category TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    requirement_note TEXT NOT NULL DEFAULT '',
    required INTEGER NOT NULL DEFAULT 1,
    allowed_formats TEXT NOT NULL DEFAULT 'pdf',
    max_size_mb REAL NOT NULL DEFAULT 10.0,
    bound_doc_id TEXT,
    verify_status TEXT NOT NULL DEFAULT 'missing',
    verify_note TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(workspace_id, program_id, req_key)
);
CREATE INDEX IF NOT EXISTS idx_checklists_ws_prog ON checklists(workspace_id, program_id, sort_order ASC);

CREATE TABLE IF NOT EXISTS credentials_meta (
    credential_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    portal_type TEXT NOT NULL,
    portal_key TEXT NOT NULL,
    display_name TEXT NOT NULL,
    portal_url TEXT NOT NULL DEFAULT '',
    login_account TEXT NOT NULL,
    vault_backend TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(workspace_id, portal_key, login_account)
);
CREATE INDEX IF NOT EXISTS idx_credentials_ws ON credentials_meta(workspace_id, portal_type, updated_at DESC);

CREATE TABLE IF NOT EXISTS automation_runs (
    run_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    program_id TEXT NOT NULL,
    run_kind TEXT NOT NULL DEFAULT 'apply',
    adapter_id TEXT NOT NULL,
    status TEXT NOT NULL,
    suspend_reason TEXT NOT NULL DEFAULT '',
    current_step TEXT NOT NULL DEFAULT '',
    credential_id TEXT NOT NULL DEFAULT '',
    filled_fields_json TEXT NOT NULL DEFAULT '{}',
    uploaded_files_json TEXT NOT NULL DEFAULT '[]',
    screenshot_path TEXT NOT NULL DEFAULT '',
    review_report_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_autoruns_ws_prog ON automation_runs(workspace_id, program_id, created_at DESC);

CREATE TABLE IF NOT EXISTS status_events (
    event_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    program_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    source_channel TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    raw_excerpt TEXT NOT NULL DEFAULT '',
    dedup_hash TEXT NOT NULL DEFAULT '',
    detected_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_statusevents_ws_prog ON status_events(workspace_id, program_id, detected_at DESC);

CREATE TABLE IF NOT EXISTS status_tracker_state (
    workspace_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    interval_hours REAL NOT NULL DEFAULT 12.0,
    portal_polling_enabled INTEGER NOT NULL DEFAULT 1,
    imap_polling_enabled INTEGER NOT NULL DEFAULT 1,
    imap_last_uid INTEGER NOT NULL DEFAULT 0,
    last_poll_at TEXT NOT NULL DEFAULT '',
    last_poll_result_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sanitize_id(raw: str | None, fallback_prefix: str = "ws") -> str:
    if not raw:
        return f"{fallback_prefix}-{uuid.uuid4().hex[:16]}"
    cleaned = "".join(ch for ch in str(raw).strip() if ch.isalnum() or ch in ("-", "_"))[:64]
    return cleaned or f"{fallback_prefix}-{uuid.uuid4().hex[:16]}"


def _decode_version(version_str: str, version_kind: str) -> str | int | float:
    if version_kind == "int":
        return int(version_str)
    if version_kind == "float":
        return float(version_str)
    return version_str


def _encode_version(ver: str | int | float) -> tuple[str, str]:
    if isinstance(ver, int):
        return str(ver), "int"
    if isinstance(ver, float):
        return repr(ver), "float"
    return str(ver), "str"


class SqliteCheckpointSaver(InMemorySaver):
    """Persistent SQLite WAL LangGraph Checkpointer built atop `InMemorySaver`'s exact serde."""

    def __init__(self, db_path: Path = SESSIONS_DB_PATH, max_hydrated_threads: int = 64) -> None:
        super().__init__()
        self.db_path = Path(db_path)
        self.max_hydrated_threads = max(8, max_hydrated_threads)
        self._hydrated: OrderedDict[str, bool] = OrderedDict()
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(STATE_SCHEMA_SQL)

    def _evict_oldest_if_needed(self) -> None:
        while len(self._hydrated) > self.max_hydrated_threads:
            old_tid, _ = self._hydrated.popitem(last=False)
            super().delete_thread(old_tid)

    def _ensure_hydrated(self, thread_id: str) -> None:
        if not thread_id:
            return
        with self._lock:
            if thread_id in self._hydrated:
                self._hydrated.move_to_end(thread_id)
                return

            with self._connect() as conn:
                for ns, cid, pcid, ctype, cbytes, mtype, mbytes in conn.execute(
                    "SELECT checkpoint_ns, checkpoint_id, parent_checkpoint_id, ckpt_type, ckpt_bytes, meta_type, meta_bytes "
                    "FROM lg_checkpoints WHERE thread_id = ?",
                    (thread_id,),
                ):
                    self.storage[thread_id][ns][cid] = (
                        (ctype, bytes(cbytes)),
                        (mtype, bytes(mbytes)),
                        pcid,
                    )

                for ns, ch, vstr, vkind, btype, bbytes in conn.execute(
                    "SELECT checkpoint_ns, channel, version_str, version_kind, blob_type, blob_bytes "
                    "FROM lg_blobs WHERE thread_id = ?",
                    (thread_id,),
                ):
                    ver = _decode_version(vstr, vkind)
                    self.blobs[(thread_id, ns, ch, ver)] = (btype, bytes(bbytes))

                for ns, cid, tid, widx, ch, vtype, vbytes, tpath in conn.execute(
                    "SELECT checkpoint_ns, checkpoint_id, task_id, write_idx, channel, val_type, val_bytes, task_path "
                    "FROM lg_writes WHERE thread_id = ?",
                    (thread_id,),
                ):
                    outer = self.writes.setdefault((thread_id, ns, cid), {})
                    outer[(tid, int(widx))] = (tid, ch, (vtype, bytes(vbytes)), tpath)

            self._hydrated[thread_id] = True
            self._evict_oldest_if_needed()

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        tid = config["configurable"]["thread_id"]
        with self._lock:
            self._ensure_hydrated(tid)
            return super().get_tuple(config)

    def get_delta_channel_history(self, *, config: RunnableConfig, channels: Sequence[str]) -> Mapping[str, Any]:
        tid = config["configurable"]["thread_id"]
        with self._lock:
            self._ensure_hydrated(tid)
            return super().get_delta_channel_history(config=config, channels=channels)

    def list(self, config: RunnableConfig | None, *, filter: dict[str, Any] | None = None, before: RunnableConfig | None = None, limit: int | None = None):
        if config and "configurable" in config and "thread_id" in config["configurable"]:
            self._ensure_hydrated(config["configurable"]["thread_id"])
        return super().list(config, filter=filter, before=before, limit=limit)

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        tid = config["configurable"]["thread_id"]
        ns = config["configurable"].get("checkpoint_ns", "")
        with self._lock:
            self._ensure_hydrated(tid)
            next_cfg = super().put(config, checkpoint, metadata, new_versions)
            cid = next_cfg["configurable"]["checkpoint_id"]
            saved = self.storage[tid][ns].get(cid)
            if saved is not None:
                (ctype, cbytes), (mtype, mbytes), pcid = saved
                blob_rows = []
                for ch, ver in new_versions.items():
                    bval = self.blobs.get((tid, ns, ch, ver))
                    if bval is not None:
                        vstr, vkind = _encode_version(ver)
                        blob_rows.append((tid, ns, ch, vstr, vkind, bval[0], bval[1]))

                with self._connect() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO lg_checkpoints "
                        "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, ckpt_type, ckpt_bytes, meta_type, meta_bytes) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (tid, ns, cid, pcid, ctype, cbytes, mtype, mbytes),
                    )
                    if blob_rows:
                        conn.executemany(
                            "INSERT OR REPLACE INTO lg_blobs "
                            "(thread_id, checkpoint_ns, channel, version_str, version_kind, blob_type, blob_bytes) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            blob_rows,
                        )
            return next_cfg

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        tid = config["configurable"]["thread_id"]
        ns = config["configurable"].get("checkpoint_ns", "")
        cid = config["configurable"]["checkpoint_id"]
        with self._lock:
            self._ensure_hydrated(tid)
            super().put_writes(config, writes, task_id, task_path)
            outer = self.writes.get((tid, ns, cid), {})
            rows = []
            for (tk_id, w_idx), (_, ch, (vtype, vbytes), tpath) in outer.items():
                if tk_id == task_id:
                    rows.append((tid, ns, cid, tk_id, int(w_idx), ch, vtype, vbytes, tpath))
            if rows:
                with self._connect() as conn:
                    conn.executemany(
                        "INSERT OR REPLACE INTO lg_writes "
                        "(thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx, channel, val_type, val_bytes, task_path) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )

    def delete_thread(self, thread_id: str) -> None:
        with self._lock:
            self._hydrated.pop(thread_id, None)
            super().delete_thread(thread_id)
            with self._connect() as conn:
                conn.execute("DELETE FROM lg_checkpoints WHERE thread_id = ?", (thread_id,))
                conn.execute("DELETE FROM lg_blobs WHERE thread_id = ?", (thread_id,))
                conn.execute("DELETE FROM lg_writes WHERE thread_id = ?", (thread_id,))


class SessionStateStore:
    """Workspace, Thread, Rolling Summary & Multi-Tenant Trace SQLite manager."""

    def __init__(self, db_path: Path = SESSIONS_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self.checkpointer = SqliteCheckpointSaver(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    # -------------------------------------------------------------- Workspace (Profile + Shortlist)
    def load_workspace_sync(self, workspace_id: str) -> Profile:
        ws_id = sanitize_id(workspace_id, "ws")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT profile_json, board_json FROM workspaces WHERE workspace_id = ?",
                (ws_id,),
            ).fetchone()
        if not row:
            return Profile.from_session({}, [])
        try:
            prof_dict = json.loads(row["profile_json"] or "{}")
        except Exception:
            prof_dict = {}
        try:
            board_list = json.loads(row["board_json"] or "[]")
        except Exception:
            board_list = []
        return Profile.from_session(prof_dict, board_list)

    def save_workspace_sync(self, workspace_id: str, profile: Profile) -> dict[str, Any]:
        ws_id = sanitize_id(workspace_id, "ws")
        # Strictly scrub any secret keys before writing
        safe_prof = {
            k: v
            for k, v in profile.data.items()
            if str(k).lower()
            not in (
                "llm_api_key",
                "rag_api_key",
                "api_key",
                "openai_api_key",
                "password",
                "secret",
                "portal_password",
                "imap_password",
                "auth_code",
                "credential_secret",
            )
        }
        board_list = profile.board.to_list()
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO workspaces (workspace_id, profile_json, board_json, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(workspace_id) DO UPDATE SET "
                "profile_json = excluded.profile_json, board_json = excluded.board_json, updated_at = excluded.updated_at",
                (
                    ws_id,
                    json.dumps(safe_prof, ensure_ascii=False),
                    json.dumps(board_list, ensure_ascii=False),
                    now,
                ),
            )
        return {"workspace_id": ws_id, "profile": safe_prof, "board": board_list, "updated_at": now}

    # -------------------------------------------------------------- Threads & Messages
    def ensure_thread_sync(self, workspace_id: str, thread_id: str | None = None, title: str = "新咨询会话") -> dict[str, Any]:
        ws_id = sanitize_id(workspace_id, "ws")
        th_id = sanitize_id(thread_id, "th") if thread_id else f"th-{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM threads WHERE thread_id = ? AND workspace_id = ?",
                (th_id, ws_id),
            ).fetchone()
            if row:
                return dict(row)
            # Ensure thread_id belongs strictly to this workspace (if collision, mint a workspace-scoped one)
            other = conn.execute("SELECT workspace_id FROM threads WHERE thread_id = ?", (th_id,)).fetchone()
            if other and other["workspace_id"] != ws_id:
                th_id = f"th-{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO threads (thread_id, workspace_id, title, rolling_summary, summarized_upto_seq, created_at, updated_at) "
                "VALUES (?, ?, ?, '', 0, ?, ?)",
                (th_id, ws_id, (title or "新咨询会话")[:80], now, now),
            )
            return {
                "thread_id": th_id,
                "workspace_id": ws_id,
                "title": (title or "新咨询会话")[:80],
                "rolling_summary": "",
                "summarized_upto_seq": 0,
                "created_at": now,
                "updated_at": now,
            }

    def list_threads_sync(self, workspace_id: str, limit: int = 40) -> list[dict[str, Any]]:
        ws_id = sanitize_id(workspace_id, "ws")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT t.thread_id, t.title, t.rolling_summary, t.created_at, t.updated_at, "
                "(SELECT COUNT(*) FROM messages m WHERE m.thread_id = t.thread_id) AS message_count "
                "FROM threads t WHERE t.workspace_id = ? ORDER BY t.updated_at DESC LIMIT ?",
                (ws_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_thread_detail_sync(self, workspace_id: str, thread_id: str) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        th_id = sanitize_id(thread_id, "th")
        with self._connect() as conn:
            trow = conn.execute(
                "SELECT * FROM threads WHERE thread_id = ? AND workspace_id = ?",
                (th_id, ws_id),
            ).fetchone()
            if not trow:
                return None
            mrows = conn.execute(
                "SELECT seq, role, content, thinking, steps_json, citations_json, grounding_status, trace_id, created_at "
                "FROM messages WHERE thread_id = ? AND workspace_id = ? ORDER BY seq ASC",
                (th_id, ws_id),
            ).fetchall()
        msgs = []
        for m in mrows:
            msgs.append(
                {
                    "id": f"{th_id}-{m['seq']}",
                    "seq": m["seq"],
                    "role": m["role"],
                    "content": m["content"],
                    "thinking": m["thinking"],
                    "steps": json.loads(m["steps_json"] or "[]"),
                    "citations": json.loads(m["citations_json"] or "[]"),
                    "grounding_status": m["grounding_status"] or undefined_to_empty(m["grounding_status"]),
                    "trace_id": m["trace_id"],
                    "created_at": m["created_at"],
                }
            )
        out = dict(trow)
        out["messages"] = msgs
        return out

    def append_turn_messages_sync(
        self,
        workspace_id: str,
        thread_id: str,
        user_content: str,
        assistant_content: str,
        *,
        thinking: str = "",
        steps: list[dict[str, Any]] | None = None,
        citations: list[dict[str, Any]] | None = None,
        grounding_status: str = "verified",
        trace_id: str = "",
    ) -> dict[str, Any]:
        ws_id = sanitize_id(workspace_id, "ws")
        th = self.ensure_thread_sync(ws_id, thread_id, title=user_content.strip()[:36] or "新咨询会话")
        th_id = th["thread_id"]
        now = _now_iso()
        with self._lock, self._connect() as conn:
            max_seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM messages WHERE thread_id = ?",
                (th_id,),
            ).fetchone()
            seq0 = int(max_seq_row["max_seq"]) if max_seq_row else 0
            # Auto-title thread from first user prompt if still generic
            if seq0 == 0 and user_content.strip():
                auto_title = user_content.strip().replace("\n", " ")[:36]
                conn.execute("UPDATE threads SET title = ?, updated_at = ? WHERE thread_id = ?", (auto_title, now, th_id))
            else:
                conn.execute("UPDATE threads SET updated_at = ? WHERE thread_id = ?", (now, th_id))

            conn.execute(
                "INSERT INTO messages (thread_id, workspace_id, seq, role, content, created_at) VALUES (?, ?, ?, 'user', ?, ?)",
                (th_id, ws_id, seq0 + 1, user_content, now),
            )
            conn.execute(
                "INSERT INTO messages (thread_id, workspace_id, seq, role, content, thinking, steps_json, citations_json, grounding_status, trace_id, created_at) "
                "VALUES (?, ?, ?, 'assistant', ?, ?, ?, ?, ?, ?, ?)",
                (
                    th_id,
                    ws_id,
                    seq0 + 2,
                    assistant_content,
                    thinking,
                    json.dumps(steps or [], ensure_ascii=False, default=str),
                    json.dumps(citations or [], ensure_ascii=False, default=str),
                    grounding_status,
                    trace_id,
                    now,
                ),
            )
            total_seq = seq0 + 2
        return {"thread_id": th_id, "total_seq": total_seq}

    def get_context_window_sync(self, workspace_id: str, thread_id: str, keep_recent_messages: int = 16) -> tuple[str, list[dict[str, str]]]:
        """Return `(rolling_summary, recent_messages)` for zero-latency prompt assembly."""
        ws_id = sanitize_id(workspace_id, "ws")
        th_id = sanitize_id(thread_id, "th")
        with self._connect() as conn:
            trow = conn.execute(
                "SELECT rolling_summary FROM threads WHERE thread_id = ? AND workspace_id = ?",
                (th_id, ws_id),
            ).fetchone()
            if not trow:
                return "", []
            mrows = conn.execute(
                "SELECT role, content FROM messages WHERE thread_id = ? AND workspace_id = ? ORDER BY seq DESC LIMIT ?",
                (th_id, ws_id, keep_recent_messages),
            ).fetchall()
        recent = [{"role": r["role"], "content": r["content"]} for r in reversed(mrows)]
        return str(trow["rolling_summary"] or ""), recent

    def get_unsummarized_messages_sync(
        self,
        workspace_id: str,
        thread_id: str,
        keep_recent_messages: int = 16,
        min_batch: int = 4,
    ) -> tuple[str, int, list[dict[str, Any]]]:
        """Check if older messages beyond the verbatim window need background rolling summarization."""
        ws_id = sanitize_id(workspace_id, "ws")
        th_id = sanitize_id(thread_id, "th")
        with self._connect() as conn:
            trow = conn.execute(
                "SELECT rolling_summary, summarized_upto_seq FROM threads WHERE thread_id = ? AND workspace_id = ?",
                (th_id, ws_id),
            ).fetchone()
            if not trow:
                return "", 0, []
            max_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM messages WHERE thread_id = ?",
                (th_id,),
            ).fetchone()
            max_seq = int(max_row["max_seq"]) if max_row else 0
            cutoff_seq = max_seq - keep_recent_messages
            upto = int(trow["summarized_upto_seq"] or 0)
            if cutoff_seq - upto < min_batch:
                return str(trow["rolling_summary"] or ""), upto, []
            rows = conn.execute(
                "SELECT seq, role, content FROM messages WHERE thread_id = ? AND seq > ? AND seq <= ? ORDER BY seq ASC",
                (th_id, upto, cutoff_seq),
            ).fetchall()
        return str(trow["rolling_summary"] or ""), cutoff_seq, [dict(r) for r in rows]

    def update_rolling_summary_sync(self, workspace_id: str, thread_id: str, summary: str, upto_seq: int) -> None:
        ws_id = sanitize_id(workspace_id, "ws")
        th_id = sanitize_id(thread_id, "th")
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE threads SET rolling_summary = ?, summarized_upto_seq = ?, updated_at = ? "
                "WHERE thread_id = ? AND workspace_id = ?",
                (summary.strip()[:2500], int(upto_seq), _now_iso(), th_id, ws_id),
            )

    def delete_thread_sync(self, workspace_id: str, thread_id: str) -> bool:
        ws_id = sanitize_id(workspace_id, "ws")
        th_id = sanitize_id(thread_id, "th")
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM threads WHERE thread_id = ? AND workspace_id = ?", (th_id, ws_id))
            if cur.rowcount == 0:
                return False
            conn.execute("DELETE FROM messages WHERE thread_id = ? AND workspace_id = ?", (th_id, ws_id))
        self.checkpointer.delete_thread(th_id)
        return True

    # -------------------------------------------------------------- Multi-Tenant Traces
    def save_trace_sync(self, trace: TurnTrace) -> None:
        d = trace.to_dict()
        route = str((d.get("meta") or {}).get("route") or d.get("engine") or "")
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO traces ("
                "trace_id, workspace_id, thread_id, timestamp, engine, model, route, latency_ms, ttft_ms, "
                "num_llm_calls, prompt_tokens, completion_tokens, total_tokens, grounding_status, "
                "question, answer, node_spans_json, tool_spans_json, meta_json"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    d["trace_id"],
                    d.get("workspace_id") or "",
                    d.get("thread_id") or "",
                    d["timestamp"],
                    d["engine"],
                    d["model"],
                    route,
                    float(d["latency_ms"]),
                    float(d["ttft_ms"]) if d.get("ttft_ms") is not None else None,
                    int(d["num_llm_calls"]),
                    int(d["prompt_tokens"]),
                    int(d["completion_tokens"]),
                    int(d["total_tokens"]),
                    str(d.get("grounding_status") or "verified"),
                    str(d.get("question") or "")[:2000],
                    str(d.get("answer") or "")[:4000],
                    json.dumps(d.get("node_spans") or [], ensure_ascii=False, default=str),
                    json.dumps(d.get("tool_spans") or [], ensure_ascii=False, default=str),
                    json.dumps(d.get("meta") or {}, ensure_ascii=False, default=str),
                ),
            )

    def list_traces_sync(self, limit: int = 200, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """When `workspace_id` is None: return global traces with `question`/`answer`/args REDACTED for aggregate stats.
        When `workspace_id` is provided: return ONLY that workspace's full traces (including waterfall spans)!
        """
        with self._connect() as conn:
            if workspace_id is not None:
                ws_id = sanitize_id(workspace_id, "ws")
                rows = conn.execute(
                    "SELECT * FROM traces WHERE workspace_id = ? ORDER BY rowid DESC LIMIT ?",
                    (ws_id, limit),
                ).fetchall()
                redact = False
            else:
                rows = conn.execute(
                    "SELECT * FROM traces ORDER BY rowid DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                redact = True

        out: list[dict[str, Any]] = []
        for r in reversed(rows):
            tool_spans = json.loads(r["tool_spans_json"] or "[]")
            node_spans = json.loads(r["node_spans_json"] or "[]")
            if redact:
                for ts in tool_spans:
                    ts["args"] = {}
                    ts["result_preview"] = ""
                for ns in node_spans:
                    ns["detail"] = ""
            out.append(
                {
                    "trace_id": r["trace_id"],
                    "workspace_id": "" if redact else r["workspace_id"],
                    "thread_id": "" if redact else r["thread_id"],
                    "timestamp": r["timestamp"],
                    "engine": r["engine"],
                    "model": r["model"],
                    "latency_ms": r["latency_ms"],
                    "ttft_ms": r["ttft_ms"],
                    "num_llm_calls": r["num_llm_calls"],
                    "prompt_tokens": r["prompt_tokens"],
                    "completion_tokens": r["completion_tokens"],
                    "total_tokens": r["total_tokens"],
                    "grounding_status": r["grounding_status"],
                    "question": "" if redact else r["question"],
                    "answer": "" if redact else r["answer"],
                    "node_spans": node_spans,
                    "tool_spans": tool_spans,
                    "tool_names": [s.get("name", "") for s in tool_spans],
                    "meta": json.loads(r["meta_json"] or "{}"),
                }
            )
        return out

    # Async convenience wrappers
    async def load_workspace(self, workspace_id: str) -> Profile:
        return await asyncio.to_thread(self.load_workspace_sync, workspace_id)

    async def save_workspace(self, workspace_id: str, profile: Profile) -> dict[str, Any]:
        return await asyncio.to_thread(self.save_workspace_sync, workspace_id, profile)

    # -------------------------------------------------------------- v3 Local Documents Library
    def insert_document_sync(
        self,
        workspace_id: str,
        *,
        doc_id: str,
        doc_type: str,
        label: str,
        version_tag: str = "v1",
        target_program_id: str = "",
        original_filename: str,
        stored_relpath: str,
        mime_type: str = "application/pdf",
        size_bytes: int,
        sha256: str,
    ) -> dict[str, Any]:
        ws_id = sanitize_id(workspace_id, "ws")
        did = sanitize_id(doc_id, "doc")
        now = _now_iso()
        row = {
            "doc_id": did,
            "workspace_id": ws_id,
            "doc_type": str(doc_type).strip()[:48],
            "label": (str(label).strip() or original_filename)[:120],
            "version_tag": (str(version_tag).strip() or "v1")[:40],
            "target_program_id": str(target_program_id or "").strip()[:120],
            "original_filename": str(original_filename).strip()[:200],
            "stored_relpath": str(stored_relpath).strip(),
            "mime_type": str(mime_type or "application/pdf").strip()[:80],
            "size_bytes": int(size_bytes),
            "sha256": str(sha256).strip().lower(),
            "created_at": now,
            "updated_at": now,
        }
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO documents ("
                "doc_id, workspace_id, doc_type, label, version_tag, target_program_id, "
                "original_filename, stored_relpath, mime_type, size_bytes, sha256, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["doc_id"],
                    row["workspace_id"],
                    row["doc_type"],
                    row["label"],
                    row["version_tag"],
                    row["target_program_id"],
                    row["original_filename"],
                    row["stored_relpath"],
                    row["mime_type"],
                    row["size_bytes"],
                    row["sha256"],
                    row["created_at"],
                    row["updated_at"],
                ),
            )
        return row

    def list_documents_sync(
        self,
        workspace_id: str,
        *,
        doc_type: str | None = None,
        target_program_id: str | None = None,
    ) -> list[dict[str, Any]]:
        ws_id = sanitize_id(workspace_id, "ws")
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws_id]
        if doc_type:
            clauses.append("doc_type = ?")
            params.append(doc_type.strip())
        if target_program_id is not None and target_program_id != "":
            clauses.append("(target_program_id = ? OR target_program_id = '')")
            params.append(target_program_id.strip())
        sql = f"SELECT * FROM documents WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC, rowid DESC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_document_sync(self, workspace_id: str, doc_id: str) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        did = sanitize_id(doc_id, "doc")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE doc_id = ? AND workspace_id = ?",
                (did, ws_id),
            ).fetchone()
        return dict(row) if row else None

    def update_document_sync(
        self,
        workspace_id: str,
        doc_id: str,
        *,
        label: str | None = None,
        doc_type: str | None = None,
        version_tag: str | None = None,
        target_program_id: str | None = None,
    ) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        did = sanitize_id(doc_id, "doc")
        existing = self.get_document_sync(ws_id, did)
        if not existing:
            return None
        next_label = (label.strip()[:120] if label is not None and label.strip() else existing["label"])
        next_type = (doc_type.strip()[:48] if doc_type is not None and doc_type.strip() else existing["doc_type"])
        next_ver = (version_tag.strip()[:40] if version_tag is not None and version_tag.strip() else existing["version_tag"])
        next_prog = (
            target_program_id.strip()[:120]
            if target_program_id is not None
            else existing["target_program_id"]
        )
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE documents SET label = ?, doc_type = ?, version_tag = ?, target_program_id = ?, updated_at = ? "
                "WHERE doc_id = ? AND workspace_id = ?",
                (next_label, next_type, next_ver, next_prog, now, did, ws_id),
            )
        return self.get_document_sync(ws_id, did)

    def delete_document_sync(self, workspace_id: str, doc_id: str) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        did = sanitize_id(doc_id, "doc")
        existing = self.get_document_sync(ws_id, did)
        if not existing:
            return None
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM documents WHERE doc_id = ? AND workspace_id = ?", (did, ws_id))
            conn.execute(
                "UPDATE checklists SET bound_doc_id = NULL, verify_status = 'missing', "
                "verify_note = '原绑定材料已被移除，请重新绑定', updated_at = ? "
                "WHERE workspace_id = ? AND bound_doc_id = ?",
                (now, ws_id, did),
            )
        return existing

    # -------------------------------------------------------------- v3 Dynamic Program Checklists
    def list_checklist_items_sync(self, workspace_id: str, program_id: str) -> list[dict[str, Any]]:
        ws_id = sanitize_id(workspace_id, "ws")
        pid = str(program_id).strip()[:120]
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM checklists WHERE workspace_id = ? AND program_id = ? ORDER BY sort_order ASC, rowid ASC",
                (ws_id, pid),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["required"] = bool(d["required"])
            out.append(d)
        return out

    def get_checklist_item_sync(self, workspace_id: str, program_id: str, item_id: str) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        pid = str(program_id).strip()[:120]
        iid = sanitize_id(item_id, "chk")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM checklists WHERE item_id = ? AND workspace_id = ? AND program_id = ?",
                (iid, ws_id, pid),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["required"] = bool(d["required"])
        return d

    def upsert_checklist_items_sync(
        self,
        workspace_id: str,
        program_id: str,
        items: list[dict[str, Any]],
        *,
        force_reset: bool = False,
    ) -> list[dict[str, Any]]:
        ws_id = sanitize_id(workspace_id, "ws")
        pid = str(program_id).strip()[:120]
        now = _now_iso()
        with self._lock, self._connect() as conn:
            if force_reset:
                conn.execute("DELETE FROM checklists WHERE workspace_id = ? AND program_id = ?", (ws_id, pid))

            for idx, it in enumerate(items):
                req_key = str(it["req_key"]).strip()[:64]
                existing = conn.execute(
                    "SELECT item_id, bound_doc_id, verify_status, verify_note FROM checklists "
                    "WHERE workspace_id = ? AND program_id = ? AND req_key = ?",
                    (ws_id, pid, req_key),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE checklists SET doc_type = ?, scope = ?, category = ?, title = ?, "
                        "requirement_note = ?, required = ?, allowed_formats = ?, max_size_mb = ?, "
                        "sort_order = ?, updated_at = ? "
                        "WHERE item_id = ?",
                        (
                            str(it.get("doc_type") or "other")[:48],
                            str(it.get("scope") or "common")[:32],
                            str(it.get("category") or "")[:80],
                            str(it.get("title") or req_key)[:200],
                            str(it.get("requirement_note") or "")[:600],
                            1 if it.get("required", True) else 0,
                            str(it.get("allowed_formats") or "pdf")[:32],
                            float(it.get("max_size_mb") or 10.0),
                            int(it.get("sort_order", idx)),
                            now,
                            existing["item_id"],
                        ),
                    )
                else:
                    iid = sanitize_id(it.get("item_id"), "chk") if it.get("item_id") else f"chk-{uuid.uuid4().hex[:12]}"
                    conn.execute(
                        "INSERT INTO checklists ("
                        "item_id, workspace_id, program_id, req_key, doc_type, scope, category, title, "
                        "requirement_note, required, allowed_formats, max_size_mb, bound_doc_id, "
                        "verify_status, verify_note, sort_order, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            iid,
                            ws_id,
                            pid,
                            req_key,
                            str(it.get("doc_type") or "other")[:48],
                            str(it.get("scope") or "common")[:32],
                            str(it.get("category") or "")[:80],
                            str(it.get("title") or req_key)[:200],
                            str(it.get("requirement_note") or "")[:600],
                            1 if it.get("required", True) else 0,
                            str(it.get("allowed_formats") or "pdf")[:32],
                            float(it.get("max_size_mb") or 10.0),
                            it.get("bound_doc_id"),
                            str(it.get("verify_status") or "missing")[:32],
                            str(it.get("verify_note") or "")[:300],
                            int(it.get("sort_order", idx)),
                            now,
                        ),
                    )
        return self.list_checklist_items_sync(ws_id, pid)

    def update_checklist_binding_sync(
        self,
        workspace_id: str,
        program_id: str,
        item_id: str,
        *,
        bound_doc_id: str | None,
        verify_status: str,
        verify_note: str = "",
    ) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        pid = str(program_id).strip()[:120]
        iid = sanitize_id(item_id, "chk")
        now = _now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE checklists SET bound_doc_id = ?, verify_status = ?, verify_note = ?, updated_at = ? "
                "WHERE item_id = ? AND workspace_id = ? AND program_id = ?",
                (bound_doc_id, str(verify_status)[:32], str(verify_note)[:300], now, iid, ws_id, pid),
            )
            if cur.rowcount == 0:
                return None
        return self.get_checklist_item_sync(ws_id, pid, iid)

    # -------------------------------------------------------------- v3 Credentials Metadata (ZERO secrets)
    def find_credential_meta_by_account_sync(
        self,
        workspace_id: str,
        portal_key: str,
        login_account: str,
    ) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        pkey = str(portal_key).strip()[:120]
        acct = str(login_account).strip()[:160]
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM credentials_meta WHERE workspace_id = ? AND portal_key = ? AND login_account = ?",
                (ws_id, pkey, acct),
            ).fetchone()
        return dict(row) if row else None

    def upsert_credential_meta_sync(
        self,
        workspace_id: str,
        *,
        portal_type: str,
        portal_key: str,
        display_name: str,
        portal_url: str = "",
        login_account: str,
        vault_backend: str,
        credential_id: str | None = None,
    ) -> dict[str, Any]:
        """Idempotent Upsert on `(workspace_id, portal_key, login_account)` — never stores passwords."""
        ws_id = sanitize_id(workspace_id, "ws")
        pkey = str(portal_key).strip()[:120]
        acct = str(login_account).strip()[:160]
        ptype = str(portal_type).strip()[:48]
        dname = (str(display_name).strip() or pkey)[:160]
        purl = str(portal_url or "").strip()[:300]
        vbackend = str(vault_backend).strip()[:32]
        now = _now_iso()

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT credential_id, created_at FROM credentials_meta "
                "WHERE workspace_id = ? AND portal_key = ? AND login_account = ?",
                (ws_id, pkey, acct),
            ).fetchone()
            if existing:
                cid = existing["credential_id"]
                created_at = existing["created_at"]
                conn.execute(
                    "UPDATE credentials_meta SET portal_type = ?, display_name = ?, portal_url = ?, "
                    "vault_backend = ?, updated_at = ? WHERE credential_id = ? AND workspace_id = ?",
                    (ptype, dname, purl, vbackend, now, cid, ws_id),
                )
            else:
                cid = sanitize_id(credential_id, "cred") if credential_id else f"cred-{uuid.uuid4().hex[:12]}"
                created_at = now
                conn.execute(
                    "INSERT INTO credentials_meta ("
                    "credential_id, workspace_id, portal_type, portal_key, display_name, "
                    "portal_url, login_account, vault_backend, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (cid, ws_id, ptype, pkey, dname, purl, acct, vbackend, created_at, now),
                )
        return {
            "credential_id": cid,
            "workspace_id": ws_id,
            "portal_type": ptype,
            "portal_key": pkey,
            "display_name": dname,
            "portal_url": purl,
            "login_account": acct,
            "vault_backend": vbackend,
            "created_at": created_at,
            "updated_at": now,
        }

    def list_credentials_meta_sync(
        self,
        workspace_id: str,
        *,
        portal_type: str | None = None,
        portal_key: str | None = None,
    ) -> list[dict[str, Any]]:
        ws_id = sanitize_id(workspace_id, "ws")
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws_id]
        if portal_type:
            clauses.append("portal_type = ?")
            params.append(portal_type.strip())
        if portal_key:
            clauses.append("portal_key = ?")
            params.append(portal_key.strip())
        sql = f"SELECT * FROM credentials_meta WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC, rowid DESC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_credential_meta_sync(self, workspace_id: str, credential_id: str) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        cid = sanitize_id(credential_id, "cred")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM credentials_meta WHERE credential_id = ? AND workspace_id = ?",
                (cid, ws_id),
            ).fetchone()
        return dict(row) if row else None

    def delete_credential_meta_sync(self, workspace_id: str, credential_id: str) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        cid = sanitize_id(credential_id, "cred")
        existing = self.get_credential_meta_sync(ws_id, cid)
        if not existing:
            return None
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM credentials_meta WHERE credential_id = ? AND workspace_id = ?", (cid, ws_id))
        return existing

    # -------------------------------------------------------------- v3 Automation Runs & Safety Gate
    def _deserialize_run_row(self, row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["filled_fields"] = json.loads(d.pop("filled_fields_json", "{}") or "{}")
        d["uploaded_files"] = json.loads(d.pop("uploaded_files_json", "[]") or "[]")
        d["review_report"] = json.loads(d.pop("review_report_json", "{}") or "{}")
        return d

    def create_automation_run_sync(
        self,
        workspace_id: str,
        *,
        program_id: str,
        adapter_id: str,
        run_kind: str = "apply",
        status: str = "queued",
        suspend_reason: str = "",
        current_step: str = "",
        credential_id: str = "",
    ) -> dict[str, Any]:
        from automation.contracts import VALID_RUN_STATUSES, ForbiddenAutoSubmitError

        if status not in VALID_RUN_STATUSES or status == "user_submitted":
            raise ForbiddenAutoSubmitError(f"Illegal initial automation run status: {status!r}")
        ws_id = sanitize_id(workspace_id, "ws")
        rid = f"run-{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO automation_runs ("
                "run_id, workspace_id, program_id, run_kind, adapter_id, status, suspend_reason, "
                "current_step, credential_id, filled_fields_json, uploaded_files_json, "
                "screenshot_path, review_report_json, error_message, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '[]', '', '{}', '', ?, ?)",
                (
                    rid,
                    ws_id,
                    str(program_id).strip()[:120],
                    str(run_kind).strip()[:32],
                    str(adapter_id).strip()[:32],
                    status,
                    str(suspend_reason).strip()[:48],
                    str(current_step).strip()[:200],
                    str(credential_id).strip()[:64],
                    now,
                    now,
                ),
            )
        return self.get_automation_run_sync(ws_id, rid)  # type: ignore[return-value]

    def get_automation_run_sync(self, workspace_id: str, run_id: str) -> dict[str, Any] | None:
        ws_id = sanitize_id(workspace_id, "ws")
        rid = sanitize_id(run_id, "run")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM automation_runs WHERE run_id = ? AND workspace_id = ?",
                (rid, ws_id),
            ).fetchone()
        return self._deserialize_run_row(row) if row else None

    def list_automation_runs_sync(
        self,
        workspace_id: str,
        *,
        program_id: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        ws_id = sanitize_id(workspace_id, "ws")
        with self._connect() as conn:
            if program_id:
                rows = conn.execute(
                    "SELECT * FROM automation_runs WHERE workspace_id = ? AND program_id = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (ws_id, program_id.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM automation_runs WHERE workspace_id = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (ws_id, limit),
                ).fetchall()
        return [self._deserialize_run_row(r) for r in rows]

    def update_automation_run_sync(
        self,
        workspace_id: str,
        run_id: str,
        *,
        status: str | None = None,
        suspend_reason: str | None = None,
        current_step: str | None = None,
        credential_id: str | None = None,
        filled_fields: dict[str, Any] | None = None,
        uploaded_files: list[dict[str, Any]] | None = None,
        screenshot_path: str | None = None,
        review_report: dict[str, Any] | None = None,
        error_message: str | None = None,
        actor: str = "system",
    ) -> dict[str, Any] | None:
        from automation.contracts import SubmissionSafetyGate
        from automation.vault import SECRET_REDACTOR

        ws_id = sanitize_id(workspace_id, "ws")
        rid = sanitize_id(run_id, "run")
        existing = self.get_automation_run_sync(ws_id, rid)
        if not existing:
            return None

        next_status = status if status is not None else existing["status"]
        SubmissionSafetyGate.validate_run_transition(
            existing["status"],
            next_status,
            actor=actor,
            run_kind=existing["run_kind"],
        )

        next_suspend = suspend_reason if suspend_reason is not None else existing["suspend_reason"]
        next_step = current_step if current_step is not None else existing["current_step"]
        next_cred = credential_id if credential_id is not None else existing["credential_id"]
        next_fields = SECRET_REDACTOR.scrub_obj(filled_fields if filled_fields is not None else existing["filled_fields"])
        next_files = uploaded_files if uploaded_files is not None else existing["uploaded_files"]
        next_shot = screenshot_path if screenshot_path is not None else existing["screenshot_path"]
        next_report = SECRET_REDACTOR.scrub_obj(review_report if review_report is not None else existing["review_report"])
        next_err = SECRET_REDACTOR.scrub_text(error_message if error_message is not None else existing["error_message"])
        now = _now_iso()

        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE automation_runs SET status = ?, suspend_reason = ?, current_step = ?, credential_id = ?, "
                "filled_fields_json = ?, uploaded_files_json = ?, screenshot_path = ?, review_report_json = ?, "
                "error_message = ?, updated_at = ? WHERE run_id = ? AND workspace_id = ?",
                (
                    next_status,
                    str(next_suspend)[:48],
                    str(next_step)[:200],
                    str(next_cred)[:64],
                    json.dumps(next_fields, ensure_ascii=False, default=str),
                    json.dumps(next_files, ensure_ascii=False, default=str),
                    str(next_shot)[:300],
                    json.dumps(next_report, ensure_ascii=False, default=str),
                    str(next_err)[:500],
                    now,
                    rid,
                    ws_id,
                ),
            )
        return self.get_automation_run_sync(ws_id, rid)

    # -------------------------------------------------------------- v3 Status Events Timeline
    def append_status_event_sync(
        self,
        workspace_id: str,
        *,
        program_id: str,
        stage: str,
        source_channel: str = "manual",
        summary: str = "",
        raw_excerpt: str = "",
        dedup_hash: str = "",
    ) -> dict[str, Any]:
        from automation.vault import SECRET_REDACTOR

        ws_id = sanitize_id(workspace_id, "ws")
        pid = str(program_id).strip()[:120]
        dhash = str(dedup_hash or "").strip()[:128]
        now = _now_iso()

        with self._lock, self._connect() as conn:
            if dhash:
                dup = conn.execute(
                    "SELECT * FROM status_events WHERE workspace_id = ? AND program_id = ? AND dedup_hash = ?",
                    (ws_id, pid, dhash),
                ).fetchone()
                if dup:
                    out = dict(dup)
                    out["deduplicated"] = True
                    return out

            eid = f"evt-{uuid.uuid4().hex[:12]}"
            clean_summary = SECRET_REDACTOR.scrub_text(str(summary or "").strip()[:500])
            clean_excerpt = SECRET_REDACTOR.scrub_text(str(raw_excerpt or "").strip()[:1500])
            conn.execute(
                "INSERT INTO status_events ("
                "event_id, workspace_id, program_id, stage, source_channel, summary, raw_excerpt, dedup_hash, detected_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    eid,
                    ws_id,
                    pid,
                    str(stage).strip()[:32],
                    str(source_channel).strip()[:32],
                    clean_summary,
                    clean_excerpt,
                    dhash,
                    now,
                ),
            )
        return {
            "event_id": eid,
            "workspace_id": ws_id,
            "program_id": pid,
            "stage": str(stage).strip()[:32],
            "source_channel": str(source_channel).strip()[:32],
            "summary": clean_summary,
            "raw_excerpt": clean_excerpt,
            "dedup_hash": dhash,
            "detected_at": now,
            "deduplicated": False,
        }

    def list_status_events_sync(
        self,
        workspace_id: str,
        program_id: str | None = None,
        *,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        ws_id = sanitize_id(workspace_id, "ws")
        with self._connect() as conn:
            if program_id:
                rows = conn.execute(
                    "SELECT * FROM status_events WHERE workspace_id = ? AND program_id = ? "
                    "ORDER BY detected_at DESC, rowid DESC LIMIT ?",
                    (ws_id, program_id.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM status_events WHERE workspace_id = ? "
                    "ORDER BY detected_at DESC, rowid DESC LIMIT ?",
                    (ws_id, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- v3 Milestone 4 Status Tracker State
    def get_status_tracker_state_sync(self, workspace_id: str) -> dict[str, Any]:
        from settings import STATUS_POLL_INTERVAL_HOURS

        ws_id = sanitize_id(workspace_id, "ws")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM status_tracker_state WHERE workspace_id = ?",
                (ws_id,),
            ).fetchone()
        if not row:
            return {
                "workspace_id": ws_id,
                "enabled": True,
                "interval_hours": float(STATUS_POLL_INTERVAL_HOURS),
                "portal_polling_enabled": True,
                "imap_polling_enabled": True,
                "imap_last_uid": 0,
                "last_poll_at": "",
                "last_poll_result": {},
                "updated_at": "",
            }
        try:
            res_obj = json.loads(row["last_poll_result_json"] or "{}")
            if not isinstance(res_obj, dict):
                res_obj = {}
        except Exception:
            res_obj = {}
        return {
            "workspace_id": row["workspace_id"],
            "enabled": bool(row["enabled"]),
            "interval_hours": float(row["interval_hours"]),
            "portal_polling_enabled": bool(row["portal_polling_enabled"]),
            "imap_polling_enabled": bool(row["imap_polling_enabled"]),
            "imap_last_uid": int(row["imap_last_uid"] or 0),
            "last_poll_at": str(row["last_poll_at"] or ""),
            "last_poll_result": res_obj,
            "updated_at": str(row["updated_at"] or ""),
        }

    def upsert_status_tracker_state_sync(
        self,
        workspace_id: str,
        *,
        enabled: bool | None = None,
        interval_hours: float | None = None,
        portal_polling_enabled: bool | None = None,
        imap_polling_enabled: bool | None = None,
        imap_last_uid: int | None = None,
        last_poll_at: str | None = None,
        last_poll_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from automation.vault import SECRET_REDACTOR

        ws_id = sanitize_id(workspace_id, "ws")
        cur = self.get_status_tracker_state_sync(ws_id)
        next_enabled = int(bool(cur["enabled"] if enabled is None else enabled))
        next_interval = max(0.5, min(168.0, float(cur["interval_hours"] if interval_hours is None else interval_hours)))
        next_portal = int(bool(cur["portal_polling_enabled"] if portal_polling_enabled is None else portal_polling_enabled))
        next_imap = int(bool(cur["imap_polling_enabled"] if imap_polling_enabled is None else imap_polling_enabled))
        next_uid = max(0, int(cur["imap_last_uid"] if imap_last_uid is None else imap_last_uid))
        next_last_poll = str(cur["last_poll_at"] if last_poll_at is None else last_poll_at)
        raw_res = cur["last_poll_result"] if last_poll_result is None else last_poll_result
        clean_res = SECRET_REDACTOR.scrub_obj(raw_res if isinstance(raw_res, dict) else {})
        now = _now_iso()

        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO status_tracker_state ("
                "workspace_id, enabled, interval_hours, portal_polling_enabled, imap_polling_enabled, "
                "imap_last_uid, last_poll_at, last_poll_result_json, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(workspace_id) DO UPDATE SET "
                "enabled = excluded.enabled, "
                "interval_hours = excluded.interval_hours, "
                "portal_polling_enabled = excluded.portal_polling_enabled, "
                "imap_polling_enabled = excluded.imap_polling_enabled, "
                "imap_last_uid = excluded.imap_last_uid, "
                "last_poll_at = excluded.last_poll_at, "
                "last_poll_result_json = excluded.last_poll_result_json, "
                "updated_at = excluded.updated_at",
                (
                    ws_id,
                    next_enabled,
                    next_interval,
                    next_portal,
                    next_imap,
                    next_uid,
                    next_last_poll,
                    json.dumps(clean_res, ensure_ascii=False, default=str),
                    now,
                ),
            )
        return self.get_status_tracker_state_sync(ws_id)

    def list_workspace_ids_sync(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT workspace_id FROM workspaces ORDER BY updated_at DESC").fetchall()
        return [str(r["workspace_id"]) for r in rows if r["workspace_id"]]


def undefined_to_empty(val: Any) -> str:
    return str(val) if val else ""


_store_singleton: SessionStateStore | None = None
_store_path: Path | None = None


def get_state_store(db_path: Path | None = None) -> SessionStateStore:
    global _store_singleton, _store_path
    target = Path(db_path) if db_path is not None else SESSIONS_DB_PATH
    if _store_singleton is None or _store_path != target:
        _store_singleton = SessionStateStore(target)
        _store_path = target
    return _store_singleton
