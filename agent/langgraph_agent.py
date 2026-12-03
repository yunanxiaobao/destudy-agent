"""DeStudy v2.5 Multi-Specialist LangGraph Engine:
  1. Profile-aware <1ms Hybrid Pre-Router + Fast-Model Coordinator (`Supervisor`)
  2. Parallel Domain Specialists via LangGraph `Send` (`policy_crag`, `program_match`,
     `planning`, `academic_materials`), each bounded to <=2 tool rounds with isolated timeouts
     and graceful partial degradation
  3. Pre-Synthesis Deterministic Evidence Gate + 60fps Token Streaming (strictly separated
     from `thinking` / `reasoning_content`) + <2ms Post-Stream Grounding & Citation Auditor
  4. Pooled AsyncOpenAI clients (`CLIENT_POOL`), optional `SqliteCheckpointSaver`, and
     hierarchical Waterfall `NodeSpan` + `ttft_ms` observability
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent.memory import Profile
from agent.react_agent import MAX_STEPS, MAX_TOOL_CHARS, PROFILE_TOOL, Step
from agent.router import URL_RE, fast_pre_route
from agent.specialists import (
    SPECIALIST_LABELS,
    SPECIALIST_PROMPTS,
    SPECIALIST_TOOL_SCOPES,
    audit_grounding,
)
from agent.tool_runner import (
    INPROCESS_OPENAI_TOOLS,
    SHORTLIST_TOOL,
    execute_tool_inprocess,
    get_tools_subset,
)
from agent.tracer import NodeSpan, ToolSpan, TurnTrace, append_trace
from rag.providers import create_json_completion_async
from rag.resilience import CLIENT_POOL
from settings import OPENAI_MODEL, ROOT, RuntimeConfig, load_prompt

CRAG_SCORE_THRESHOLD = 0.30
MAX_CRAG_REWRITES = 1
MAX_SPECIALIST_ROUNDS = 2


@dataclass
class StreamEvent:
    """Unified SSE & CLI streaming event."""

    kind: str
    # "status" | "thinking" | "specialist_status" | "tool_call" | "tool_result"
    # | "citations" | "profile_update" | "board_update" | "token"
    # | "grounding_status" | "trace" | "done"
    name: str = ""
    content: Any = None
    duration_ms: float | None = None


def _reduce_specialist_outputs(left: list[dict] | None, right: list[dict] | str | None) -> list[dict]:
    """Checkpoint-safe reducer: resets on `'RESET'` at turn start, merges parallel `Send` outputs."""
    if right == "RESET":
        return []
    base = list(left or [])
    if isinstance(right, list):
        base.extend(right)
    return base


class GraphState(TypedDict, total=False):
    question: str
    route: str  # "direct" | "crag" | "multi_specialist" | "agent"
    university: str | None
    pending_queries: list[str]
    passages: list[dict]
    top_score: float
    rewrites: int
    low_confidence: bool
    specialist_tasks: list[dict[str, Any]]
    specialist_outputs: Annotated[list[dict[str, Any]], _reduce_specialist_outputs]
    degraded_specialists: list[str]
    evidence_prompt: str
    messages: list[dict]
    pending_tool_calls: list[dict]
    steps: int
    answer: str
    grounding: dict[str, Any]


def grade_crag_decision(
    top_score: float,
    rewrites: int,
    threshold: float = CRAG_SCORE_THRESHOLD,
    max_rewrites: int = MAX_CRAG_REWRITES,
) -> str:
    """Pure routing logic for CRAG confidence grading."""
    if top_score >= threshold:
        return "synthesize"
    if rewrites < max_rewrites:
        return "rewrite"
    return "abstain"


@dataclass
class LangGraphDeStudyAgent:
    model: str = OPENAI_MODEL
    fast_model: str = ""
    profile: Profile = field(default_factory=Profile.load)
    history: list[dict] = field(default_factory=list)
    rolling_summary: str = ""
    workspace_id: str = ""
    thread_id: str = ""
    checkpointer: Any = None
    on_step: Callable[[Step], None] | None = None
    record_trace: bool = True
    crag_threshold: float = CRAG_SCORE_THRESHOLD
    use_inprocess_tools: bool = False
    fast_route: bool = False
    multi_agent: bool = True
    specialist_timeout_s: float = 22.0
    runtime_config: RuntimeConfig | None = None
    last_trace: TurnTrace | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        # Ensure all internal telemetry containers exist even when unit tests skip `__aenter__`
        self.session: Any = getattr(self, "session", None)
        self.tools: list[dict[str, Any]] = getattr(self, "tools", [])
        self._event_q: asyncio.Queue[StreamEvent | Exception | None] | None = None
        self._turn_t0: float = time.perf_counter()
        self._first_token_ms: float | None = None
        self._usage: dict[str, int] = {"prompt": 0, "completion": 0, "total": 0, "llm_calls": 0}
        self._spans: list[ToolSpan] = []
        self._node_spans: list[NodeSpan] = []
        self._tool_outputs: list[str] = []
        self._collected_citations: list[dict] = []
        self._thinking_parts: list[str] = []

    async def __aenter__(self):
        rc = self.runtime_config or RuntimeConfig.from_overrides({"llm_model": self.model})
        self.runtime_config = rc
        self.model = rc.llm_model
        self.fast_model = self.fast_model or rc.effective_fast_model
        self._stack = AsyncExitStack()
        self.session = None

        if self.use_inprocess_tools:
            self.tools = list(INPROCESS_OPENAI_TOOLS)
        else:
            params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server.server"], cwd=str(ROOT))
            read, write = await self._stack.enter_async_context(stdio_client(params))
            self.session = await self._stack.enter_async_context(ClientSession(read, write))
            await self.session.initialize()
            mcp_tools = (await self.session.list_tools()).tools
            self.tools = [
                {"type": "function", "function": {"name": t.name, "description": t.description or "", "parameters": t.input_schema}}
                for t in mcp_tools
            ] + [PROFILE_TOOL, SHORTLIST_TOOL]

        # Reuse pooled AsyncOpenAI client (zero per-turn TCP/TLS handshake waste!)
        self.llm = CLIENT_POOL.get_async_openai(
            api_key=rc.llm_api_key or "sk-placeholder",
            base_url=rc.llm_base_url,
        )
        self.graph = self._build_graph()
        return self

    async def __aexit__(self, *exc):
        if hasattr(self, "_stack"):
            await self._stack.aclose()

    @property
    def _effective_fast_model(self) -> str:
        if self.fast_model:
            return self.fast_model
        if self.runtime_config:
            return self.runtime_config.effective_fast_model
        return self.model

    def _rel_ms(self) -> float:
        return round((time.perf_counter() - self._turn_t0) * 1000, 1)

    def _record_node_span(
        self,
        name: str,
        kind: str,
        start_ms: float,
        status: str = "ok",
        tokens: int = 0,
        detail: str = "",
    ) -> None:
        dur = max(0.1, round(self._rel_ms() - start_ms, 1))
        self._node_spans.append(
            NodeSpan(
                name=name,
                kind=kind,
                start_ms=round(start_ms, 1),
                duration_ms=dur,
                status=status,
                tokens=tokens,
                detail=detail[:240],
            )
        )

    def mermaid(self) -> str:
        return self.graph.get_graph().draw_mermaid()

    def _emit_event(self, ev: StreamEvent) -> None:
        if ev.kind == "token" and self._first_token_ms is None and ev.content:
            self._first_token_ms = self._rel_ms()
        elif ev.kind == "thinking" and ev.content:
            self._thinking_parts.append(str(ev.content))

        if self._event_q is not None:
            self._event_q.put_nowait(ev)
        if self.on_step and ev.kind in ("tool_call", "tool_result", "done"):
            kind = "answer" if ev.kind == "done" else ev.kind
            self.on_step(Step(kind=kind, name=ev.name, content=ev.content, duration_ms=ev.duration_ms))

    def _add_usage(self, usage: Any) -> int:
        self._usage["llm_calls"] += 1
        if usage:
            p = getattr(usage, "prompt_tokens", 0) or 0
            c = getattr(usage, "completion_tokens", 0) or 0
            t = getattr(usage, "total_tokens", 0) or (p + c)
            self._usage["prompt"] += p
            self._usage["completion"] += c
            self._usage["total"] += t
            return int(t)
        return 0

    def _system(self) -> str:
        base = load_prompt("agent_system").replace("{profile}", self.profile.render())
        if self.rolling_summary:
            base += f"\n\n## Earlier Conversation Summary\n{self.rolling_summary}"
        return base

    def _recent_context_block(self) -> str:
        """Render condensed user profile, shortlist, rolling summary & recent turns."""
        parts: list[str] = []
        if self.profile and (self.profile.data or self.profile.board.items):
            parts.append("User Profile & Shortlist:\n" + self.profile.render())
        if self.rolling_summary:
            parts.append("Earlier Thread Summary:\n" + self.rolling_summary)
        prev_turns = self.history[:-1][-6:]
        if prev_turns:
            hist_txt = "\n".join(f"{m['role']}: {str(m.get('content', ''))[:280]}" for m in prev_turns)
            parts.append("Recent Conversation:\n" + hist_txt)
        return "\n\n".join(parts)

    def _collect_citations_from_obj(self, name: str, raw_obj: Any) -> None:
        if name == "search_knowledge" and isinstance(raw_obj, list):
            seen = {c.get("chunk_id") or c.get("url") for c in self._collected_citations}
            for item in raw_obj:
                if isinstance(item, dict) and item.get("url"):
                    key = item.get("chunk_id") or item.get("url")
                    if key not in seen:
                        seen.add(key)
                        self._collected_citations.append(item)
        elif name == "inspect_official_url" and isinstance(raw_obj, dict) and raw_obj.get("ok"):
            url = raw_obj.get("url", "")
            if url and not any(c.get("url") == url for c in self._collected_citations):
                self._collected_citations.append(
                    {
                        "chunk_id": f"live-{len(self._collected_citations)+1}",
                        "title": raw_obj.get("title") or url,
                        "section": "Live Official Webpage",
                        "url": url,
                        "university": "",
                        "score": 1.0,
                        "text": str(raw_obj.get("content", ""))[:900],
                    }
                )

    def _tools_for_specialist(self, spec_name: str) -> list[dict[str, Any]]:
        allowed = set(SPECIALIST_TOOL_SCOPES.get(spec_name, []))
        if self.tools:
            subset = [t for t in self.tools if t.get("function", {}).get("name") in allowed]
            if subset:
                return subset
        return get_tools_subset(list(allowed))

    async def _call_tool(self, name: str, args: dict, specialist: str = "") -> tuple[str, bool, float, Any]:
        self._emit_event(StreamEvent("tool_call", name=name, content=args))
        t0 = time.perf_counter()
        raw_obj: Any = None

        if self.session is None and self.use_inprocess_tools:
            text, is_err, raw_obj = await execute_tool_inprocess(name, args, self.profile, self.runtime_config)
            if name == "update_user_profile" and not is_err:
                self._emit_event(StreamEvent("profile_update", content=dict(self.profile.data)))
            elif name == "manage_shortlist" and not is_err:
                self._emit_event(StreamEvent("board_update", content=self.profile.board.to_list()))
            elif not is_err:
                self._collect_citations_from_obj(name, raw_obj)
        elif name == "update_user_profile":
            self.profile.update(args.get("updates", {}))
            raw_obj = {"ok": True, "profile": self.profile.data}
            text, is_err = json.dumps(raw_obj, ensure_ascii=False), False
            self._emit_event(StreamEvent("profile_update", content=dict(self.profile.data)))
        elif name == "manage_shortlist":
            from agent.tool_runner import apply_shortlist_mutation

            try:
                raw_obj = apply_shortlist_mutation(self.profile, args)
                text, is_err = json.dumps(raw_obj, ensure_ascii=False), False
                self._emit_event(StreamEvent("board_update", content=self.profile.board.to_list()))
            except Exception as exc:
                text, is_err = json.dumps({"error": str(exc)}, ensure_ascii=False), True
        else:
            try:
                res = await self.session.call_tool(name, args)
                if res.structured_content is not None:
                    text = json.dumps(res.structured_content, ensure_ascii=False, default=str)
                else:
                    text = "\n".join(getattr(c, "text", "") for c in res.content)
                is_err = bool(res.is_error)
                if is_err:
                    text = json.dumps({"error": text}, ensure_ascii=False)
                else:
                    try:
                        parsed = json.loads(text)
                        raw_obj = parsed.get("result", parsed) if isinstance(parsed, dict) else parsed
                        self._collect_citations_from_obj(name, raw_obj)
                    except Exception:
                        pass
            except Exception as e:
                text, is_err = json.dumps({"error": str(e)}, ensure_ascii=False), True

        dur = round((time.perf_counter() - t0) * 1000, 1)
        text = text[:MAX_TOOL_CHARS]
        if not is_err:
            self._tool_outputs.append(text[:1500])
        self._spans.append(ToolSpan(name, args, dur, is_err, text[:300], specialist=specialist))
        self._emit_event(StreamEvent("tool_result", name=name, content=text, duration_ms=dur))
        return text, is_err, dur, raw_obj

    async def _stream_completion(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.2,
        *,
        emit_final_tokens: bool = True,
        node_name: str = "synthesizer",
        model_override: str | None = None,
    ) -> tuple[str, list[dict], int]:
        """Stream OpenAI-compatible completion with strict `thinking` vs `token` separation:
        - `reasoning_content` (DeepSeek-R1 / Qwen thinking) ALWAYS goes to `thinking`.
        - When `tools` are supplied or `emit_final_tokens=False`, intermediate `content` goes to `thinking`
          whenever tool_calls are triggered, preventing planning chatter from polluting the answer stream!
        """
        chosen_model = model_override or self.model
        base_kwargs: dict[str, Any] = {
            "model": chosen_model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        if tools:
            base_kwargs["tools"] = tools

        try:
            stream = await self.llm.chat.completions.create(
                **base_kwargs,
                stream_options={"include_usage": True},
            )
        except Exception:
            stream = await self.llm.chat.completions.create(**base_kwargs)

        content_parts: list[str] = []
        tc_acc: dict[int, dict[str, Any]] = {}
        usage = None
        # Stream directly chunk-by-chunk ONLY when we know this is a pure synthesis node (`tools is None` and `emit_final_tokens=True`)
        direct_token_stream = emit_final_tokens and not tools

        async for chunk in stream:
            if getattr(chunk, "usage", None):
                usage = chunk.usage
            if not getattr(chunk, "choices", None):
                continue
            delta = chunk.choices[0].delta
            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                self._emit_event(StreamEvent("thinking", name=node_name, content=reasoning))
            if getattr(delta, "content", None):
                content_parts.append(delta.content)
                if direct_token_stream:
                    self._emit_event(StreamEvent("token", content=delta.content))
                elif not emit_final_tokens:
                    self._emit_event(StreamEvent("thinking", name=node_name, content=delta.content))
            if getattr(delta, "tool_calls", None):
                for tc in delta.tool_calls:
                    tc_idx = getattr(tc, "index", None)
                    tc_id = getattr(tc, "id", None) or ""
                    if tc_idx is not None:
                        slot_key = int(tc_idx)
                    elif tc_id:
                        matched_k = next((k for k, v in tc_acc.items() if v.get("id") == tc_id), None)
                        slot_key = matched_k if matched_k is not None else len(tc_acc)
                    else:
                        slot_key = max(tc_acc.keys(), default=0)

                    slot = tc_acc.setdefault(
                        slot_key,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if tc_id:
                        slot["id"] = tc_id
                    if tc.function:
                        if tc.function.name:
                            slot["function"]["name"] += tc.function.name
                        if tc.function.arguments:
                            slot["function"]["arguments"] += tc.function.arguments
                    extra_c = getattr(tc, "extra_content", None) or (getattr(tc, "model_extra", None) or {}).get("extra_content")
                    if extra_c:
                        slot["extra_content"] = extra_c

        tok_used = self._add_usage(usage)
        ordered_tcs = [tc_acc[i] for i in sorted(tc_acc)]
        full_text = "".join(content_parts)

        # If `tools` were bound (e.g. legacy `agent_step`), route buffered text based on whether tool_calls fired
        if emit_final_tokens and tools and full_text:
            if ordered_tcs:
                self._emit_event(StreamEvent("thinking", name=node_name, content=full_text))
            else:
                self._emit_event(StreamEvent("token", content=full_text))

        return full_text, ordered_tcs, tok_used

    # ------------------------------------------------------------------ Graph Nodes
    async def _node_route(self, state: GraphState) -> GraphState:
        start_ms = self._rel_ms()
        prev_turns = self.history[:-1][-2:]
        major_hint = self.profile.major_hint()

        if self.fast_route:
            pre = fast_pre_route(state["question"], has_history=bool(prev_turns), major_hint=major_hint)
            if pre.route == "direct":
                self._emit_event(StreamEvent("status", name="route_intent", content="⚡ 快速对话通道"))
                self._record_node_span("pre_router", "router", start_ms, detail="direct")
                messages = [{"role": "system", "content": self._system()}] + self.history[-12:]
                return {"route": "direct", "messages": messages, "specialist_outputs": "RESET"}  # type: ignore[typeddict-item]

            if pre.route == "crag":
                self._emit_event(
                    StreamEvent(
                        "status",
                        name="route_intent",
                        content=f"⚡ 规则直达：`crag`" + (f"（院校：{pre.university}）" if pre.university else ""),
                    )
                )
                self._record_node_span("pre_router", "router", start_ms, detail=f"crag:{pre.university or 'general'}")
                return {
                    "route": "crag",
                    "university": pre.university,
                    "pending_queries": [pre.search_query or state["question"]],
                    "passages": [],
                    "top_score": 0.0,
                    "rewrites": 0,
                    "low_confidence": False,
                    "specialist_outputs": "RESET",  # type: ignore[typeddict-item]
                }

            if pre.route == "agent" and self.multi_agent and pre.specialists:
                tasks = [{"name": s, "task": state["question"]} for s in pre.specialists[:4]]
                labels = " + ".join(SPECIALIST_LABELS.get(t["name"], t["name"]) for t in tasks)
                self._emit_event(
                    StreamEvent("status", name="supervisor", content=f"⚡ 并发调度专长子图：{labels}")
                )
                self._record_node_span("pre_router", "router", start_ms, detail=f"parallel:{','.join(pre.specialists)}")
                return {
                    "route": "multi_specialist",
                    "specialist_tasks": tasks,
                    "specialist_outputs": "RESET",  # type: ignore[typeddict-item]
                    "degraded_specialists": [],
                    "low_confidence": False,
                }

            if pre.route == "agent":
                self._emit_event(StreamEvent("status", name="route_intent", content="⚡ 规则直达：`agent` 多工具编排"))
                self._record_node_span("pre_router", "router", start_ms, detail="agent")
                messages = [{"role": "system", "content": self._system()}] + self.history[-16:]
                return {
                    "route": "agent",
                    "messages": messages,
                    "pending_tool_calls": [],
                    "steps": 0,
                    "specialist_outputs": "RESET",  # type: ignore[typeddict-item]
                }

        # Coordinator / Supervisor LLM routing (uses lightweight `fast_model` when configured!)
        self._emit_event(StreamEvent("status", name="supervisor", content="🧭 Coordinator 识别意图与并发专家分工…"))
        ctx_parts = []
        if major_hint:
            ctx_parts.append(f"User profile major: {major_hint}")
        if prev_turns:
            ctx_parts.append(
                "Previous conversation:\n"
                + "\n".join(f"{m['role']}: {str(m.get('content', ''))[:220]}" for m in prev_turns)
            )
        user_payload = (
            ("\n\n".join(ctx_parts) + f"\n\nCurrent question:\n{state['question']}")
            if ctx_parts
            else state["question"]
        )

        data, usage = await create_json_completion_async(
            self.llm,
            model=self._effective_fast_model,
            temperature=0,
            messages=[
                {"role": "system", "content": load_prompt("router")},
                {"role": "user", "content": user_payload},
            ],
        )
        tok_used = self._add_usage(usage)
        route = data.get("route") if data.get("route") in ("crag", "agent", "multi_specialist") else "agent"
        uni = data.get("university") or None
        sq = (data.get("search_query") or state["question"]).strip()

        raw_specs = data.get("specialists")
        valid_spec_tasks: list[dict[str, Any]] = []
        if isinstance(raw_specs, list) and self.multi_agent:
            seen_names: set[str] = set()
            for item in raw_specs:
                if isinstance(item, dict):
                    sname = str(item.get("name") or "").strip()
                    stask = str(item.get("task") or state["question"]).strip()
                elif isinstance(item, str):
                    sname, stask = item.strip(), state["question"]
                else:
                    continue
                if sname in SPECIALIST_TOOL_SCOPES and sname not in seen_names:
                    seen_names.add(sname)
                    valid_spec_tasks.append({"name": sname, "task": stask})

        if route == "crag":
            self._emit_event(
                StreamEvent(
                    "status",
                    name="route_intent",
                    content=f"🧭 路由结果：`crag`" + (f"（院校过滤：{uni}）" if uni else ""),
                )
            )
            self._record_node_span("coordinator", "supervisor", start_ms, tokens=tok_used, detail=f"crag:{uni or 'general'}")
            return {
                "route": "crag",
                "university": uni,
                "pending_queries": [sq],
                "passages": [],
                "top_score": 0.0,
                "rewrites": 0,
                "low_confidence": False,
                "specialist_outputs": "RESET",  # type: ignore[typeddict-item]
            }

        if valid_spec_tasks:
            labels = " + ".join(SPECIALIST_LABELS.get(t["name"], t["name"]) for t in valid_spec_tasks[:4])
            self._emit_event(
                StreamEvent("status", name="supervisor", content=f"🧭 Supervisor 派发并发专家：{labels}")
            )
            self._record_node_span(
                "coordinator",
                "supervisor",
                start_ms,
                tokens=tok_used,
                detail=",".join(t["name"] for t in valid_spec_tasks[:4]),
            )
            return {
                "route": "multi_specialist",
                "specialist_tasks": valid_spec_tasks[:4],
                "specialist_outputs": "RESET",  # type: ignore[typeddict-item]
                "degraded_specialists": [],
                "low_confidence": False,
            }

        # Fallback generalist agent branch (preserves 100% compatibility with legacy mocks returning `{"route": "agent"}`)
        self._emit_event(StreamEvent("status", name="route_intent", content="🧭 路由结果：`agent`"))
        self._record_node_span("coordinator", "supervisor", start_ms, tokens=tok_used, detail="agent")
        messages = [{"role": "system", "content": self._system()}] + self.history[-16:]
        return {
            "route": "agent",
            "messages": messages,
            "pending_tool_calls": [],
            "steps": 0,
            "specialist_outputs": "RESET",  # type: ignore[typeddict-item]
        }

    def _route_after_intent(self, state: GraphState) -> str | list[Send]:
        route = state.get("route", "agent")
        if route == "direct":
            return "direct_reply"
        if route == "crag":
            return "crag_retrieve"
        if route == "multi_specialist" and state.get("specialist_tasks"):
            return [
                Send(
                    "run_specialist",
                    {
                        "name": t["name"],
                        "task": t.get("task") or state["question"],
                        "question": state["question"],
                    },
                )
                for t in state["specialist_tasks"]
            ]
        return "agent_step"

    async def _node_direct_reply(self, state: GraphState) -> GraphState:
        start_ms = self._rel_ms()
        answer, _, tok_used = await self._stream_completion(
            state["messages"], tools=None, temperature=0.3, emit_final_tokens=True, node_name="direct_reply"
        )
        self._record_node_span("direct_reply", "synthesizer", start_ms, tokens=tok_used)
        return {"answer": answer}

    # ------------------------------------------------------------------ Parallel Domain Specialists
    async def _execute_policy_crag_specialist(self, task_text: str, question: str) -> dict[str, Any]:
        """Dedicated CRAG + Live Official URL specialist with automatic low-confidence EN/DE rewrite."""
        notes: list[str] = []
        passages: list[dict] = []
        rewrites = 0
        tok_total = 0

        # 1. Inspect any explicit official URL in the prompt immediately
        urls = list(dict.fromkeys(URL_RE.findall(f"{question} {task_text}")))
        for u in urls[:2]:
            raw_u, is_err_u, _, obj_u = await self._call_tool(
                "inspect_official_url", {"url": u, "focus": task_text[:120]}, specialist="policy_crag"
            )
            if not is_err_u and isinstance(obj_u, dict) and obj_u.get("ok"):
                notes.append(f"[Live URL Verified: {obj_u.get('title')}] ({u})\n{str(obj_u.get('content', ''))[:2400]}")
            else:
                notes.append(f"[Live URL Warning] ({u}): {raw_u[:300]}")

        # 2. Hybrid official knowledge retrieval + CRAG self-correction
        raw_k, is_err_k, _, _ = await self._call_tool(
            "search_knowledge", {"query": task_text, "top_k": 5}, specialist="policy_crag"
        )
        by_cid: dict[str, dict] = {}
        if not is_err_k:
            try:
                parsed = json.loads(raw_k)
                items = parsed.get("result", parsed) if isinstance(parsed, dict) else parsed
                if isinstance(items, list):
                    for h in items:
                        cid = h.get("chunk_id")
                        if cid:
                            by_cid[cid] = h
            except Exception:
                pass

        merged = sorted(by_cid.values(), key=lambda x: float(x.get("score", 0.0)), reverse=True)[:5]
        top_score = float(merged[0]["score"]) if merged else 0.0

        if top_score < self.crag_threshold and not urls:
            rewrites = 1
            data, usage = await create_json_completion_async(
                self.llm,
                model=self._effective_fast_model,
                temperature=0,
                messages=[
                    {"role": "system", "content": load_prompt("query_rewrite").replace("{n}", "2")},
                    {"role": "user", "content": f"{self._recent_context_block()}\n\nQuestion:\n{task_text}"},
                ],
            )
            tok_total += self._add_usage(usage)
            rq = [q for q in data.get("queries", []) if isinstance(q, str) and q.strip()][:2]
            if rq:
                raw_k2, is_err_k2, _, _ = await self._call_tool(
                    "search_knowledge",
                    {"query": rq[0], "extra_queries": rq[1:] or None, "top_k": 5},
                    specialist="policy_crag",
                )
                if not is_err_k2:
                    try:
                        parsed2 = json.loads(raw_k2)
                        items2 = parsed2.get("result", parsed2) if isinstance(parsed2, dict) else parsed2
                        if isinstance(items2, list):
                            for h in items2:
                                cid = h.get("chunk_id")
                                if cid and (cid not in by_cid or h.get("score", 0) > by_cid[cid].get("score", 0)):
                                    by_cid[cid] = h
                    except Exception:
                        pass
                merged = sorted(by_cid.values(), key=lambda x: float(x.get("score", 0.0)), reverse=True)[:6]
                top_score = float(merged[0]["score"]) if merged else 0.0

        passages = merged
        for p in passages[:5]:
            notes.append(
                f"[{p.get('university') or 'Official'} | {p.get('title')}] ({p.get('url')}, score={p.get('score')}):\n{str(p.get('text', ''))[:650]}"
            )

        return {
            "specialist": "policy_crag",
            "status": "ok",
            "summary": "\n\n".join(notes) if notes else "(no official policy passages matched)",
            "top_score": top_score,
            "rewrites": rewrites,
            "low_confidence": bool(top_score < self.crag_threshold and not urls),
            "tokens": tok_total,
        }

    async def _execute_tool_specialist(self, spec_name: str, task_text: str, question: str) -> dict[str, Any]:
        """Controlled max-2-round domain specialist (`program_match` / `planning` / `academic_materials`)."""
        scoped_tools = self._tools_for_specialist(spec_name)
        sys_prompt = (
            f"{SPECIALIST_PROMPTS[spec_name]}\n\n"
            f"## Applicant Context\n{self._recent_context_block() or '(empty)'}"
        )
        msgs: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {
                "role": "user",
                "content": f"User original request:\n{question}\n\nYour assigned specialist task:\n{task_text}",
            },
        ]
        tok_total = 0
        collected_blocks: list[str] = []

        for _ in range(MAX_SPECIALIST_ROUNDS):
            text_out, tcs, tok_used = await self._stream_completion(
                msgs,
                tools=scoped_tools,
                temperature=0.1,
                emit_final_tokens=False,
                node_name=spec_name,
            )
            tok_total += tok_used
            if not tcs:
                if text_out:
                    collected_blocks.append(text_out)
                break

            asst_msg: dict[str, Any] = {"role": "assistant", "tool_calls": tcs}
            if text_out:
                asst_msg["content"] = text_out
            msgs.append(asst_msg)

            async def _exec_tc(tc: dict) -> dict[str, Any]:
                tname = tc["function"]["name"]
                try:
                    targs = json.loads(tc["function"]["arguments"] or "{}")
                except json.JSONDecodeError:
                    targs = {}
                res_txt, _, _, _ = await self._call_tool(tname, targs, specialist=spec_name)
                collected_blocks.append(f"[{tname}({json.dumps(targs, ensure_ascii=False)})] -> {res_txt[:1800]}")
                return {"role": "tool", "tool_call_id": tc["id"], "content": res_txt}

            tool_msgs = await asyncio.gather(*(_exec_tc(tc) for tc in tcs))
            msgs.extend(tool_msgs)

        return {
            "specialist": spec_name,
            "status": "ok",
            "summary": "\n\n".join(collected_blocks) if collected_blocks else "(no findings)",
            "tokens": tok_total,
        }

    async def _node_run_specialist(self, payload: dict[str, Any]) -> GraphState:
        """Isolated parallel specialist worker with per-specialist timeout & partial degradation."""
        spec_name = str(payload.get("name") or "program_match")
        task_text = str(payload.get("task") or payload.get("question") or "")
        question = str(payload.get("question") or task_text)
        label = SPECIALIST_LABELS.get(spec_name, spec_name)
        start_ms = self._rel_ms()

        self._emit_event(
            StreamEvent("specialist_status", name=spec_name, content={"label": label, "status": "running"})
        )
        try:
            if spec_name == "policy_crag":
                coro = self._execute_policy_crag_specialist(task_text, question)
            else:
                coro = self._execute_tool_specialist(spec_name, task_text, question)

            result = await asyncio.wait_for(coro, timeout=self.specialist_timeout_s)
            dur = max(0.1, round(self._rel_ms() - start_ms, 1))
            self._record_node_span(
                spec_name,
                "specialist",
                start_ms,
                status="ok",
                tokens=int(result.get("tokens", 0)),
                detail=task_text[:120],
            )
            self._emit_event(
                StreamEvent(
                    "specialist_status",
                    name=spec_name,
                    content={"label": label, "status": "done"},
                    duration_ms=dur,
                )
            )
            return {"specialist_outputs": [result]}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            dur = max(0.1, round(self._rel_ms() - start_ms, 1))
            reason = "执行超时" if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) else f"调用异常 ({str(exc)[:80]})"
            self._record_node_span(spec_name, "specialist", start_ms, status="degraded", detail=reason)
            self._emit_event(
                StreamEvent(
                    "specialist_status",
                    name=spec_name,
                    content={"label": label, "status": "degraded", "reason": reason},
                    duration_ms=dur,
                )
            )
            return {
                "specialist_outputs": [
                    {
                        "specialist": spec_name,
                        "status": "degraded",
                        "reason": reason,
                        "summary": f"[{label} 局部降级]: {reason}",
                        "tokens": 0,
                    }
                ]
            }

    async def _node_evidence_gate(self, state: GraphState) -> GraphState:
        """Pre-Synthesis Deterministic Evidence Gate: inspects parallel specialist findings,
        numbers official citations `[1..N]`, and injects partial/abstain constraints BEFORE streaming."""
        start_ms = self._rel_ms()
        outputs = state.get("specialist_outputs") or []
        degraded = [o["specialist"] for o in outputs if o.get("status") == "degraded"]

        crag_out = next((o for o in outputs if o.get("specialist") == "policy_crag"), None)
        low_conf = bool(
            crag_out and crag_out.get("low_confidence") and len(outputs) == 1 and not self._collected_citations
        )
        top_score = float(crag_out.get("top_score", 0.0)) if crag_out else 0.0
        rewrites = int(crag_out.get("rewrites", 0)) if crag_out else 0

        if self._collected_citations:
            self._emit_event(StreamEvent("citations", content=list(self._collected_citations[:8])))

        cite_blocks = []
        for idx, c in enumerate(self._collected_citations[:8], 1):
            cite_blocks.append(
                f"[{idx}] {c.get('university') or 'Official'} | {c.get('title', '')} | {c.get('section', '')}\n"
                f"URL: {c.get('url', '')}\n{str(c.get('text', ''))[:700]}"
            )

        spec_blocks = []
        for o in outputs:
            sname = o.get("specialist", "specialist")
            spec_blocks.append(f"### {SPECIALIST_LABELS.get(sname, sname)} ({o.get('status')})\n{o.get('summary', '')}")

        guard_notes: list[str] = []
        if low_conf:
            guard_notes.append(
                "[LOW CONFIDENCE ALERT]: Official policy retrieval scored below confidence threshold even after "
                "cross-lingual query rewriting. Explicitly state '当前知识库中未查到相关信息' for unverified policy details."
            )
        if degraded:
            guard_notes.append(
                f"[PARTIAL DEGRADATION NOTICE]: Specialist(s) {', '.join(degraded)} timed out or degraded. "
                "Synthesize a helpful answer from the succeeded specialists and transparently note which part could not be fetched live."
            )

        evidence_prompt = (
            f"# User Context\n{self._recent_context_block() or '(empty)'}\n\n"
            f"# Numbered Official Citations\n{chr(10).join(cite_blocks) if cite_blocks else '(none)'}\n\n"
            f"# Parallel Specialist Findings\n{chr(10).join(spec_blocks) if spec_blocks else '(none)'}"
        )
        if guard_notes:
            evidence_prompt += "\n\n# Mandatory Guardrails\n" + "\n".join(guard_notes)

        self._record_node_span(
            "evidence_gate",
            "gate",
            start_ms,
            status="degraded" if degraded else "ok",
            detail=f"cites={len(self._collected_citations[:8])},low_conf={low_conf}",
        )
        return {
            "evidence_prompt": evidence_prompt,
            "degraded_specialists": degraded,
            "low_confidence": low_conf,
            "top_score": top_score,
            "rewrites": rewrites,
        }

    async def _node_multi_synthesize(self, state: GraphState) -> GraphState:
        """60fps Streaming Synthesizer across all parallel specialist outputs."""
        start_ms = self._rel_ms()
        self._emit_event(StreamEvent("status", name="synthesizer", content="✍️ 汇总多专家核验结论并流式生成回答…"))
        messages = [
            {"role": "system", "content": self._system()},
            {
                "role": "user",
                "content": f"{state.get('evidence_prompt', '')}\n\n# User Question\n{state['question']}",
            },
        ]
        answer, _, tok_used = await self._stream_completion(
            messages,
            tools=None,
            temperature=0.15,
            emit_final_tokens=True,
            node_name="synthesizer",
        )
        self._record_node_span("synthesizer", "synthesizer", start_ms, tokens=tok_used)
        return {"answer": answer}

    # ------------------------------------------------------------------ Fast-Path Single CRAG Nodes
    async def _node_crag_retrieve(self, state: GraphState) -> GraphState:
        start_ms = self._rel_ms()
        queries = state.get("pending_queries") or [state["question"]]
        uni = state.get("university")
        self._emit_event(
            StreamEvent("status", name="crag_retrieve", content=f"🔍 CRAG 检索官方知识库（{len(queries)} 条查询合并重排）…")
        )
        primary_q = queries[0]
        extra_q = queries[1:] if len(queries) > 1 else None
        call_args: dict[str, Any] = {"query": primary_q, "university": uni, "top_k": 5}
        if extra_q:
            call_args["extra_queries"] = extra_q

        raw, is_err, _, _ = await self._call_tool("search_knowledge", call_args, specialist="policy_crag")

        by_cid: dict[str, dict] = {p["chunk_id"]: p for p in state.get("passages", [])}
        if not is_err:
            try:
                parsed = json.loads(raw)
                items = parsed.get("result", parsed) if isinstance(parsed, dict) else parsed
                if isinstance(items, list):
                    for h in items:
                        cid = h.get("chunk_id")
                        if cid and (cid not in by_cid or h.get("score", 0) > by_cid[cid].get("score", 0)):
                            by_cid[cid] = h
            except json.JSONDecodeError:
                pass

        merged = sorted(by_cid.values(), key=lambda x: float(x.get("score", 0.0)), reverse=True)[:6]
        top_score = float(merged[0]["score"]) if merged else 0.0
        self._emit_event(
            StreamEvent(
                "status",
                name="crag_grade",
                content=f"⚖️ 证据置信度评估：top_score = {top_score:.3f}（阈值 {self.crag_threshold:.2f}）",
            )
        )
        self._record_node_span("crag_retrieve", "specialist", start_ms, detail=f"top_score={top_score:.3f}")
        return {"passages": merged, "top_score": top_score}

    async def _node_crag_rewrite(self, state: GraphState) -> GraphState:
        start_ms = self._rel_ms()
        self._emit_event(
            StreamEvent("status", name="crag_rewrite", content="🔄 检索置信度偏低，自动触发中→德/英官方术语改写重试…")
        )
        ctx_block = self._recent_context_block()
        user_q = f"{ctx_block}\n\nQuestion to rewrite:\n{state['question']}" if ctx_block else state["question"]
        data, usage = await create_json_completion_async(
            self.llm,
            model=self._effective_fast_model,
            temperature=0,
            messages=[
                {"role": "system", "content": load_prompt("query_rewrite").replace("{n}", "2")},
                {"role": "user", "content": user_q},
            ],
        )
        tok_used = self._add_usage(usage)
        queries = [q for q in data.get("queries", []) if isinstance(q, str) and q.strip()][:2]
        self._record_node_span("crag_rewrite", "specialist", start_ms, tokens=tok_used, detail="; ".join(queries))
        return {
            "pending_queries": queries or [state["question"]],
            "university": None,
            "rewrites": state.get("rewrites", 0) + 1,
        }

    async def _node_crag_abstain_flag(self, state: GraphState) -> GraphState:
        start_ms = self._rel_ms()
        self._emit_event(
            StreamEvent("status", name="crag_abstain", content="🛡️ 改写重试后置信度仍低，启用严格防幻觉拒答保护")
        )
        self._record_node_span("crag_abstain", "gate", start_ms, status="degraded", detail="abstain_guard")
        return {"low_confidence": True}

    async def _node_crag_synthesize(self, state: GraphState) -> GraphState:
        start_ms = self._rel_ms()
        self._emit_event(StreamEvent("status", name="crag_synthesize", content="✍️ 基于官方证据流式生成回答…"))
        passages = state.get("passages", [])
        if passages:
            self._emit_event(StreamEvent("citations", content=passages))
            # Sync into _collected_citations for unified post-stream GroundingAuditor
            seen = {c.get("chunk_id") or c.get("url") for c in self._collected_citations}
            for p in passages:
                key = p.get("chunk_id") or p.get("url")
                if key and key not in seen:
                    seen.add(key)
                    self._collected_citations.append(p)

        blocks = []
        for i, p in enumerate(passages, 1):
            blocks.append(
                f"[{i}] {p.get('university') or 'General'} | {p.get('title', '')} | {p.get('section', '')}\n"
                f"URL: {p.get('url', '')} (crawled {str(p.get('crawled_at', ''))[:10]})\n{p.get('text', '')}"
            )
        context = "\n\n---\n\n".join(blocks) if blocks else "(no relevant passages retrieved)"
        extra_guard = ""
        if state.get("low_confidence"):
            extra_guard = (
                "\n\n[LOW CONFIDENCE ALERT]: Retrieval confidence remained below threshold even after "
                "query rewriting. The official sources very likely do NOT contain the answer to this "
                "question. Explicitly state '当前知识库中未查到相关信息' unless a passage explicitly "
                "and unambiguously answers the exact question. Never extrapolate or guess."
            )
        ctx_block = self._recent_context_block()
        ctx_section = f"# Conversation & User Context\n{ctx_block}\n\n" if ctx_block else ""
        messages = [
            {"role": "system", "content": load_prompt("rag_answer") + extra_guard},
            {"role": "user", "content": f"{ctx_section}# Sources\n\n{context}\n\n# Question\n{state['question']}"},
        ]
        answer, _, tok_used = await self._stream_completion(
            messages, tools=None, temperature=0.1, emit_final_tokens=True, node_name="crag_synthesize"
        )
        self._record_node_span("crag_synthesize", "synthesizer", start_ms, tokens=tok_used)
        return {"answer": answer}

    # ------------------------------------------------------------------ Generalist Parallel Tool Loop
    async def _node_agent_step(self, state: GraphState) -> GraphState:
        start_ms = self._rel_ms()
        step_num = state.get("steps", 0)
        if step_num >= MAX_STEPS:
            fallback = "抱歉，这个问题需要的步骤太多，我没能在限定步数内完成。可以把问题拆小一点再问我。"
            self._emit_event(StreamEvent("token", content=fallback))
            self._record_node_span(f"agent_step_{step_num+1}", "specialist", start_ms, status="degraded")
            return {"answer": fallback, "pending_tool_calls": []}

        self._emit_event(StreamEvent("status", name="agent_step", content=f"🧠 Agent 规划第 {step_num + 1} 步…"))
        content, tool_calls, tok_used = await self._stream_completion(
            state["messages"],
            tools=self.tools,
            temperature=0.2,
            emit_final_tokens=True,
            node_name=f"agent_step_{step_num+1}",
        )
        self._record_node_span(
            f"agent_step_{step_num+1}",
            "synthesizer" if not tool_calls else "specialist",
            start_ms,
            tokens=tok_used,
            detail=f"tool_calls={len(tool_calls)}",
        )
        if not tool_calls:
            if self._collected_citations:
                self._emit_event(StreamEvent("citations", content=list(self._collected_citations[:8])))
            return {"answer": content, "pending_tool_calls": [], "steps": step_num + 1}

        assistant_msg: dict[str, Any] = {"role": "assistant", "tool_calls": tool_calls}
        if content:
            assistant_msg["content"] = content
        return {
            "messages": state["messages"] + [assistant_msg],
            "pending_tool_calls": tool_calls,
            "steps": step_num + 1,
        }

    async def _node_parallel_tools(self, state: GraphState) -> GraphState:
        start_ms = self._rel_ms()
        tcs = state.get("pending_tool_calls", [])
        if len(tcs) > 1:
            self._emit_event(
                StreamEvent("status", name="parallel_tools", content=f"⚡ 并行执行 {len(tcs)} 个工具…")
            )

        async def _run_one(tc: dict) -> dict:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            result, _, _, _ = await self._call_tool(name, args, specialist="agent")
            return {"role": "tool", "tool_call_id": tc["id"], "content": result}

        tool_msgs = await asyncio.gather(*(_run_one(tc) for tc in tcs))
        self._record_node_span("parallel_tools", "specialist", start_ms, detail=f"n={len(tcs)}")
        return {"messages": state["messages"] + list(tool_msgs), "pending_tool_calls": []}

    # ------------------------------------------------------------------ Post-Stream Grounding Verifier
    async def _node_grounding_audit(self, state: GraphState) -> GraphState:
        start_ms = self._rel_ms()
        verdict = audit_grounding(
            state.get("answer", ""),
            route=state.get("route", "agent"),
            citations=self._collected_citations[:8],
            tool_outputs=self._tool_outputs,
            low_confidence=bool(state.get("low_confidence", False)),
            degraded_specialists=state.get("degraded_specialists") or [],
        )
        vdict = verdict.to_dict()
        self._record_node_span("grounding_audit", "verifier", start_ms, status="ok", detail=verdict.status)
        self._emit_event(StreamEvent("grounding_status", content=vdict))
        return {"grounding": vdict}

    def _build_graph(self, checkpointer: Any = None):
        g = StateGraph(GraphState)
        g.add_node("route_intent", self._node_route)
        g.add_node("direct_reply", self._node_direct_reply)
        g.add_node("crag_retrieve", self._node_crag_retrieve)
        g.add_node("crag_rewrite", self._node_crag_rewrite)
        g.add_node("crag_abstain_flag", self._node_crag_abstain_flag)
        g.add_node("crag_synthesize", self._node_crag_synthesize)
        g.add_node("run_specialist", self._node_run_specialist)
        g.add_node("evidence_gate", self._node_evidence_gate)
        g.add_node("multi_synthesize", self._node_multi_synthesize)
        g.add_node("agent_step", self._node_agent_step)
        g.add_node("parallel_tools", self._node_parallel_tools)
        g.add_node("grounding_audit", self._node_grounding_audit)

        g.add_edge(START, "route_intent")
        g.add_conditional_edges(
            "route_intent",
            self._route_after_intent,
            ["direct_reply", "crag_retrieve", "run_specialist", "agent_step"],
        )
        g.add_edge("direct_reply", "grounding_audit")

        g.add_conditional_edges(
            "crag_retrieve",
            lambda s: grade_crag_decision(s.get("top_score", 0.0), s.get("rewrites", 0), self.crag_threshold),
            {
                "synthesize": "crag_synthesize",
                "rewrite": "crag_rewrite",
                "abstain": "crag_abstain_flag",
            },
        )
        g.add_edge("crag_rewrite", "crag_retrieve")
        g.add_edge("crag_abstain_flag", "crag_synthesize")
        g.add_edge("crag_synthesize", "grounding_audit")

        # Parallel fan-out & fan-in for the 4 domain specialists
        g.add_edge("run_specialist", "evidence_gate")
        g.add_edge("evidence_gate", "multi_synthesize")
        g.add_edge("multi_synthesize", "grounding_audit")

        g.add_conditional_edges(
            "agent_step",
            lambda s: "tools" if s.get("pending_tool_calls") else "audit",
            {"tools": "parallel_tools", "audit": "grounding_audit"},
        )
        g.add_edge("parallel_tools", "agent_step")
        g.add_edge("grounding_audit", END)

        ckpt = checkpointer if checkpointer is not None else self.checkpointer
        return g.compile(checkpointer=ckpt)

    # ------------------------------------------------------------------ Public API
    async def chat(self, user_msg: str) -> str:
        self._turn_t0 = time.perf_counter()
        self._first_token_ms = None
        self.history.append({"role": "user", "content": user_msg})
        self._usage = {"prompt": 0, "completion": 0, "total": 0, "llm_calls": 0}
        self._spans = []
        self._node_spans = []
        self._tool_outputs = []
        self._collected_citations = []
        self._thinking_parts = []

        invoke_cfg: dict[str, Any] | None = None
        if self.checkpointer is not None and self.thread_id:
            invoke_cfg = {"configurable": {"thread_id": self.thread_id}}

        if invoke_cfg is not None:
            final_state = await self.graph.ainvoke({"question": user_msg}, config=invoke_cfg)
        else:
            final_state = await self.graph.ainvoke({"question": user_msg})

        answer = final_state.get("answer") or ""
        self.history.append({"role": "assistant", "content": answer})

        total_ms = round((time.perf_counter() - self._turn_t0) * 1000, 1)
        grounding_info = final_state.get("grounding") or {}
        grounding_status = str(grounding_info.get("status") or "verified")
        spec_names = [o.get("specialist") for o in (final_state.get("specialist_outputs") or []) if o.get("specialist")]

        self.last_trace = TurnTrace(
            question=user_msg,
            answer=answer,
            model=self.model,
            latency_ms=total_ms,
            ttft_ms=self._first_token_ms if self._first_token_ms is not None else total_ms,
            num_llm_calls=self._usage["llm_calls"],
            prompt_tokens=self._usage["prompt"],
            completion_tokens=self._usage["completion"],
            total_tokens=self._usage["total"],
            tool_spans=list(self._spans),
            node_spans=list(self._node_spans),
            grounding_status=grounding_status,
            workspace_id=self.workspace_id,
            thread_id=self.thread_id,
            engine="langgraph",
            meta={
                "route": final_state.get("route", "agent"),
                "specialists": spec_names,
                "degraded_specialists": final_state.get("degraded_specialists") or [],
                "crag_rewrites": final_state.get("rewrites", 0),
                "crag_top_score": round(float(final_state.get("top_score", 0.0)), 4),
                "low_confidence": bool(final_state.get("low_confidence", False)),
                "grounding_note": grounding_info.get("note", ""),
            },
        )
        if self.record_trace:
            append_trace(self.last_trace)
        self._emit_event(StreamEvent("trace", content=self.last_trace.to_dict()))
        self._emit_event(StreamEvent("done", content=answer))
        return answer

    async def chat_stream(self, user_msg: str) -> AsyncIterator[StreamEvent]:
        """Async generator yielding live status, thinking, specialist_status, tools, citations, tokens, grounding_status, trace, and done.
        Propagates client cancellation cleanly to the underlying LangGraph task!
        """
        q: asyncio.Queue[StreamEvent | Exception | None] = asyncio.Queue()
        self._event_q = q

        async def _runner():
            try:
                await self.chat(user_msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await q.put(exc)
            finally:
                await q.put(None)

        task = asyncio.create_task(_runner())
        try:
            while True:
                ev = await q.get()
                if ev is None:
                    break
                if isinstance(ev, Exception):
                    raise ev
                yield ev
        finally:
            self._event_q = None
            if not task.done():
                task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
