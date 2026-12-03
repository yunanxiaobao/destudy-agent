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
            if str(k).lower() not in ("llm_api_key", "rag_api_key", "api_key", "openai_api_key")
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
