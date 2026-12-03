"""Hand-written ReAct baseline agent (supports both in-process tools & MCP stdio, plus token streaming)."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Callable

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from openai import AsyncOpenAI

from agent.memory import Profile
from agent.tool_runner import INPROCESS_OPENAI_TOOLS, PROFILE_TOOL, execute_tool_inprocess
from agent.tracer import ToolSpan, TurnTrace, append_trace
from settings import OPENAI_MODEL, ROOT, RuntimeConfig, load_prompt

MAX_STEPS = 8
MAX_TOOL_CHARS = 12000


@dataclass
class Step:
    kind: str  # "tool_call" | "tool_result" | "answer"
    name: str = ""
    content: Any = None
    duration_ms: float | None = None


@dataclass
class DeStudyAgent:
    model: str = OPENAI_MODEL
    profile: Profile = field(default_factory=Profile.load)
    history: list[dict] = field(default_factory=list)
    on_step: Callable[[Step], None] | None = None
    record_trace: bool = True
    use_inprocess_tools: bool = False
    runtime_config: RuntimeConfig | None = None
    last_trace: TurnTrace | None = field(default=None, init=False)

    async def __aenter__(self):
        rc = self.runtime_config or RuntimeConfig.from_overrides({"llm_model": self.model})
        self.runtime_config = rc
        self.model = rc.llm_model
        self._stack = AsyncExitStack()
        self.session: Any = None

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
            ] + [PROFILE_TOOL]

        self.llm = AsyncOpenAI(api_key=rc.llm_api_key or "sk-placeholder", base_url=rc.llm_base_url)
        return self

    async def __aexit__(self, *exc):
        if hasattr(self, "_stack"):
            await self._stack.aclose()

    def _emit(self, step: Step):
        if self.on_step:
            self.on_step(step)

    def _system(self) -> str:
        return load_prompt("agent_system").replace("{profile}", self.profile.render())

    async def _call_tool(self, name: str, args: dict) -> tuple[str, bool, Any]:
        if self.session is None and self.use_inprocess_tools:
            text, is_err, raw_obj = await execute_tool_inprocess(name, args, self.profile, self.runtime_config)
            return text[:MAX_TOOL_CHARS], is_err, raw_obj
        if name == "update_user_profile":
            self.profile.update(args.get("updates", {}))
            obj = {"ok": True, "profile": self.profile.data}
            return json.dumps(obj, ensure_ascii=False), False, obj
        try:
            res = await self.session.call_tool(name, args)
        except Exception as e:
            return json.dumps({"error": str(e)}), True, None
        if res.structured_content is not None:
            text = json.dumps(res.structured_content, ensure_ascii=False, default=str)
        else:
            text = "\n".join(getattr(c, "text", "") for c in res.content)
        if res.is_error:
            return json.dumps({"error": text}), True, None
        return text[:MAX_TOOL_CHARS], False, None

    async def chat(self, user_msg: str) -> str:
        t0 = time.perf_counter()
        self.history.append({"role": "user", "content": user_msg})
        messages = [{"role": "system", "content": self._system()}] + self.history[-20:]

        prompt_tok = comp_tok = total_tok = llm_calls = 0
        spans: list[ToolSpan] = []
        answer = "抱歉，这个问题需要的步骤太多，我没能在限定步数内完成。可以把问题拆小一点再问我。"

        for _ in range(MAX_STEPS):
            resp = await self.llm.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=self.tools,
                temperature=0.2,
            )
            llm_calls += 1
            if resp.usage:
                prompt_tok += getattr(resp.usage, "prompt_tokens", 0) or 0
                comp_tok += getattr(resp.usage, "completion_tokens", 0) or 0
                total_tok += getattr(resp.usage, "total_tokens", 0) or 0

            msg = resp.choices[0].message
            if not msg.tool_calls:
                answer = msg.content or ""
                self._emit(Step("answer", content=answer))
                break

            messages.append(msg.model_dump(exclude_none=True))
            for tc in msg.tool_calls:
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                self._emit(Step("tool_call", tc.function.name, args))
                ts = time.perf_counter()
                result, is_err, _ = await self._call_tool(tc.function.name, args)
                dur = round((time.perf_counter() - ts) * 1000, 1)
                spans.append(ToolSpan(tc.function.name, args, dur, is_err, result[:300]))
                self._emit(Step("tool_result", tc.function.name, result, duration_ms=dur))
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})

        self.history.append({"role": "assistant", "content": answer})
        self.last_trace = TurnTrace(
            question=user_msg,
            answer=answer,
            model=self.model,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            num_llm_calls=llm_calls,
            prompt_tokens=prompt_tok,
            completion_tokens=comp_tok,
            total_tokens=total_tok or (prompt_tok + comp_tok),
            tool_spans=spans,
            engine="react",
        )
        if self.record_trace:
            append_trace(self.last_trace)
        return answer

    async def chat_stream(self, user_msg: str) -> AsyncIterator[Any]:
        """Streaming ReAct loop yielding StreamEvent objects for the Web SSE endpoint."""
        from agent.langgraph_agent import StreamEvent

        t0 = time.perf_counter()
        self.history.append({"role": "user", "content": user_msg})
        messages: list[dict[str, Any]] = [{"role": "system", "content": self._system()}] + self.history[-20:]

        prompt_tok = comp_tok = total_tok = llm_calls = 0
        spans: list[ToolSpan] = []
        citations: list[dict] = []
        answer = "抱歉，这个问题需要的步骤太多，我没能在限定步数内完成。可以把问题拆小一点再问我。"

        for step_idx in range(MAX_STEPS):
            yield StreamEvent("status", name="react_step", content=f"🧠 ReAct 第 {step_idx + 1} 步推理…")
            try:
                stream = await self.llm.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    tools=self.tools,
                    temperature=0.2,
                    stream=True,
                    stream_options={"include_usage": True},
                )
            except Exception:
                stream = await self.llm.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    tools=self.tools,
                    temperature=0.2,
                    stream=True,
                )

            content_parts: list[str] = []
            tc_acc: dict[int, dict[str, Any]] = {}
            usage = None
            async for chunk in stream:
                if getattr(chunk, "usage", None):
                    usage = chunk.usage
                if not getattr(chunk, "choices", None):
                    continue
                delta = chunk.choices[0].delta
                if getattr(delta, "content", None):
                    content_parts.append(delta.content)
                    yield StreamEvent("token", content=delta.content)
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

            llm_calls += 1
            if usage:
                prompt_tok += getattr(usage, "prompt_tokens", 0) or 0
                comp_tok += getattr(usage, "completion_tokens", 0) or 0
                total_tok += getattr(usage, "total_tokens", 0) or (prompt_tok + comp_tok)

            tcs = [tc_acc[i] for i in sorted(tc_acc)]
            text_out = "".join(content_parts)
            if not tcs:
                answer = text_out
                break

            asst_msg: dict[str, Any] = {"role": "assistant", "tool_calls": tcs}
            if text_out:
                asst_msg["content"] = text_out
            messages.append(asst_msg)

            for tc in tcs:
                tname = tc["function"]["name"]
                try:
                    targs = json.loads(tc["function"]["arguments"] or "{}")
                except json.JSONDecodeError:
                    targs = {}
                yield StreamEvent("tool_call", name=tname, content=targs)
                ts = time.perf_counter()
                result, is_err, raw_obj = await self._call_tool(tname, targs)
                dur = round((time.perf_counter() - ts) * 1000, 1)
                spans.append(ToolSpan(tname, targs, dur, is_err, result[:300]))
                if tname == "update_user_profile" and not is_err:
                    yield StreamEvent("profile_update", content=dict(self.profile.data))
                elif tname == "search_knowledge" and isinstance(raw_obj, list):
                    for item in raw_obj:
                        if isinstance(item, dict) and item.get("url"):
                            citations.append(item)
                yield StreamEvent("tool_result", name=tname, content=result, duration_ms=dur)
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})

        if citations:
            yield StreamEvent("citations", content=citations[:8])
        self.history.append({"role": "assistant", "content": answer})
        self.last_trace = TurnTrace(
            question=user_msg,
            answer=answer,
            model=self.model,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            num_llm_calls=llm_calls,
            prompt_tokens=prompt_tok,
            completion_tokens=comp_tok,
            total_tokens=total_tok or (prompt_tok + comp_tok),
            tool_spans=spans,
            engine="react",
            meta={"route": "react"},
        )
        if self.record_trace:
            append_trace(self.last_trace)
        yield StreamEvent("trace", content=self.last_trace.to_dict())
        yield StreamEvent("done", content=answer)
