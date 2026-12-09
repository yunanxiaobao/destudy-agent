"""Hierarchical observability & waterfall tracing for DeStudy v2.5 Multi-Agent Engine.

Supports:
  - Hierarchical `NodeSpan` (Supervisor -> Parallel Specialists -> Verifier -> Synthesizer)
  - Time-to-First-Token (`ttft_ms`) & Grounding Verdict (`verified` | `partial` | `abstained` | `direct`)
  - Multi-tenant privacy isolation via `workspace_id` in SQLite (`state_store.py`), plus JSONL
    compatibility for CLI and offline evaluation scripts.
"""
from __future__ import annotations

import json
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from settings import TRACES_PATH


@dataclass
class ToolSpan:
    name: str
    args: dict[str, Any]
    duration_ms: float
    is_error: bool = False
    result_preview: str = ""
    specialist: str = ""


@dataclass
class NodeSpan:
    name: str
    kind: str  # "router" | "supervisor" | "specialist" | "gate" | "synthesizer" | "verifier"
    start_ms: float
    duration_ms: float
    status: str = "ok"  # "ok" | "degraded" | "error" | "skipped"
    tokens: int = 0
    detail: str = ""


@dataclass
class TurnTrace:
    question: str
    answer: str
    model: str
    latency_ms: float
    num_llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    tool_spans: list[ToolSpan] = field(default_factory=list)
    node_spans: list[NodeSpan] = field(default_factory=list)
    ttft_ms: float | None = None
    grounding_status: str = "verified"  # "verified" | "partial" | "abstained" | "direct"
    workspace_id: str = ""
    thread_id: str = ""
    engine: str = "react"
    meta: dict[str, Any] = field(default_factory=dict)
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    @property
    def tool_names(self) -> list[str]:
        return [s.name for s in self.tool_spans]

    def to_dict(self, redact_text: bool = False) -> dict[str, Any]:
        from automation.vault import SECRET_REDACTOR

        d = asdict(self)
        d["tool_names"] = self.tool_names
        if redact_text:
            d["question"] = ""
            d["answer"] = ""
            for ts in d.get("tool_spans", []):
                ts["args"] = {}
                ts["result_preview"] = ""
        return SECRET_REDACTOR.scrub_obj(d)


def append_trace(trace: TurnTrace, path: Path = TRACES_PATH) -> None:
    """Persist trace:
    - When using default `TRACES_PATH`, write into multi-tenant SQLite `sessions.db` (and only
      write redacted metrics to `traces.jsonl` if no workspace_id, or keep SQLite authoritative).
    - When a custom `path` is passed (e.g. unit tests / offline scripts), write JSONL directly.
    """
    if path != TRACES_PATH:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(trace.to_dict(), ensure_ascii=False) + "\n")
        return

    try:
        from agent.state_store import get_state_store

        get_state_store().save_trace_sync(trace)
    except Exception:
        # Fallback to redacted JSONL if SQLite store is unavailable
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(trace.to_dict(redact_text=bool(trace.workspace_id)), ensure_ascii=False) + "\n")


def load_traces(limit: int = 200, path: Path = TRACES_PATH, workspace_id: str | None = None) -> list[dict]:
    if path != TRACES_PATH:
        if not path.exists():
            return []
        lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
        return [json.loads(l) for l in lines[-limit:]]

    from agent.state_store import get_state_store

    rows = get_state_store().list_traces_sync(limit=limit, workspace_id=workspace_id)
    if rows or workspace_id is not None:
        return rows
    # Legacy fallback: read existing historical traces.jsonl if SQLite is brand new (global stats only)
    if path.exists():
        lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
        return [json.loads(l) for l in lines[-limit:]]
    return []


def _percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return s[idx]


def summarize_traces(traces: list[dict]) -> dict[str, Any]:
    if not traces:
        return {
            "turns": 0,
            "p50_latency_ms": 0.0,
            "p95_latency_ms": 0.0,
            "p50_ttft_ms": 0.0,
            "p95_ttft_ms": 0.0,
            "avg_tokens": 0.0,
            "total_tokens": 0,
            "avg_tools": 0.0,
            "tool_counts": {},
            "specialist_counts": {},
            "route_counts": {},
            "grounding_counts": {},
            "grounding_pass_rate": 1.0,
            "tool_error_rate": 0.0,
        }
    latencies = [float(t.get("latency_ms", 0)) for t in traces]
    ttfts = [float(t["ttft_ms"]) for t in traces if t.get("ttft_ms") is not None and float(t["ttft_ms"]) > 0]
    tokens = [int(t.get("total_tokens", 0)) for t in traces]
    spans = [s for t in traces for s in t.get("tool_spans", [])]
    node_spans = [n for t in traces for n in t.get("node_spans", [])]
    errors = sum(1 for s in spans if s.get("is_error"))
    counts = Counter(s.get("name", "unknown") for s in spans)
    spec_counts = Counter(n.get("name", "unknown") for n in node_spans if n.get("kind") == "specialist")
    route_counts = Counter(str((t.get("meta") or {}).get("route") or t.get("engine") or "unknown") for t in traces)
    grounding_counts = Counter(str(t.get("grounding_status") or "verified") for t in traces)
    grounded_ok = sum(1 for t in traces if str(t.get("grounding_status") or "verified") in ("verified", "direct", "abstained"))

    return {
        "turns": len(traces),
        "p50_latency_ms": round(_percentile(latencies, 0.50), 1),
        "p95_latency_ms": round(_percentile(latencies, 0.95), 1),
        "p50_ttft_ms": round(_percentile(ttfts, 0.50), 1) if ttfts else 0.0,
        "p95_ttft_ms": round(_percentile(ttfts, 0.95), 1) if ttfts else 0.0,
        "avg_tokens": round(sum(tokens) / len(tokens), 1),
        "total_tokens": sum(tokens),
        "avg_tools": round(len(spans) / len(traces), 2),
        "tool_counts": dict(counts.most_common()),
        "specialist_counts": dict(spec_counts.most_common()),
        "route_counts": dict(route_counts.most_common()),
        "grounding_counts": dict(grounding_counts.most_common()),
        "grounding_pass_rate": round(grounded_ok / len(traces), 4),
        "tool_error_rate": round(errors / len(spans), 4) if spans else 0.0,
    }
