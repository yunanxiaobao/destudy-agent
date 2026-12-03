"""Comprehensive test suite for DeStudy v2.5 Multi-Agent & Engineering Upgrades:
  1. Profile-aware <1ms router (no CS hardcoding bias + multi-specialist detection)
  2. Parallel multi-specialist `Send` fan-out, Waterfall `node_spans`, and `ttft_ms`
  3. Per-specialist timeout isolation & graceful partial degradation
  4. Strict separation of `thinking` (`reasoning_content` + specialist chatter) vs `token`
  5. Zero-dependency SQLite WAL `SessionStateStore` & `SqliteCheckpointSaver` + zero secret persistence
  6. Multi-tenant `X-Workspace-Id` isolation across `/api/workspace`, `/api/threads`, and `/api/observability`
  7. ECTS alignment, document checklist & shortlist board tools
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from agent.langgraph_agent import LangGraphDeStudyAgent
from agent.memory import Profile
from agent.router import fast_pre_route
from agent.state_store import SessionStateStore, SqliteCheckpointSaver
from agent.tracer import NodeSpan, ToolSpan, TurnTrace
from backend.app import app
from mcp_server import tools
from rag.resilience import TTLCache


def test_profile_aware_router_eliminates_cs_bias_and_detects_specialists():
    # Mechanical engineering user asking KIT deadline -> query uses Mechanical Engineering, NOT Computer Science!
    d_mech = fast_pre_route("KIT 硕士申请截止日期是什么时候？", major_hint="机械工程 Mechanical Engineering")
    assert d_mech.route == "crag"
    assert d_mech.university == "KIT"
    assert "Mechanical Engineering" in d_mech.search_query
    assert "Computer Science" not in d_mech.search_query

    # Composite multi-domain prompt pre-identifies multiple parallel specialists in <1ms
    d_multi = fast_pre_route(
        "我均分 85 帮我筛免学费项目、算下 12 个月自保金排个 WS2027 时间表，再核查先修课学分匹配和公证材料清单"
    )
    assert d_multi.route == "agent"
    assert {"program_match", "planning", "academic_materials"}.issubset(set(d_multi.specialists))


def test_ects_alignment_and_document_checklist_tools():
    ects = tools.evaluate_ects_alignment(
        target_field="Computer Science",
        completed_courses="高等数学 10, 线性代数 4, 概率统计 3, 数据结构 4, 算法 3, 操作系统 4",
        program_id="tud-cs",
    )
    assert "TU Dresden" in ects["target_program"]
    covered_names = " ".join(p["pillar"] for p in ects["covered_pillars"])
    missing_names = " ".join(p["pillar"] for p in ects["missing_or_unverified_pillars"])
    assert "Higher Mathematics" in covered_names
    assert "Theoretical Computer Science" in missing_names

    chk_joint = tools.build_document_checklist(
        program_id="tud-cs",
        bachelor_region="joint_program",
        joint_mode="2plus2_overseas",
    )
    doc_titles = " ".join(item["document"] for item in chk_joint["checklist"])
    assert "Befreiungsbescheinigung" in doc_titles
    assert "VPD" in doc_titles


class _MockDeltaStream:
    def __init__(
        self,
        *,
        tokens: list[str] | None = None,
        reasoning: list[str] | None = None,
        tool_calls: list[dict] | None = None,
    ):
        self._tokens = tokens or []
        self._reasoning = reasoning or []
        self._tcs = tool_calls or []

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for r in self._reasoning:
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(reasoning_content=r, content=None, tool_calls=None))],
                usage=None,
            )
        for tok in self._tokens:
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(reasoning_content=None, content=tok, tool_calls=None))],
                usage=None,
            )
        for idx, tc in enumerate(self._tcs):
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            reasoning_content=None,
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=idx,
                                    id=tc["id"],
                                    function=SimpleNamespace(name=tc["name"], arguments=json.dumps(tc["args"])),
                                )
                            ],
                        )
                    )
                ],
                usage=None,
            )
        yield SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(prompt_tokens=80, completion_tokens=20, total_tokens=100),
        )


def test_parallel_specialists_fanout_thinking_isolation_and_waterfall():
    """Verify 3 specialists run in parallel via LangGraph `Send`, specialist thoughts stay out of
    `token` stream, and Waterfall `node_spans` + `ttft_ms` + `grounding_status` are recorded."""
    seen_rounds: dict[str, int] = {}

    async def fake_create(**kwargs):
        msgs = kwargs["messages"]
        sys_txt = msgs[0]["content"]
        has_tools = bool(kwargs.get("tools"))

        if has_tools:
            if "ProgramMatchSpecialist" in sys_txt:
                seen_rounds["pm"] = seen_rounds.get("pm", 0) + 1
                if seen_rounds["pm"] == 1:
                    return _MockDeltaStream(
                        tokens=["正在调用算分工具…"],
                        tool_calls=[{"id": "t_pm", "name": "convert_grade", "args": {"score": 85}}],
                    )
                return _MockDeltaStream(tokens=["算分完成：2.1"])
            if "PlanningSpecialist" in sys_txt:
                seen_rounds["pl"] = seen_rounds.get("pl", 0) + 1
                if seen_rounds["pl"] == 1:
                    return _MockDeltaStream(
                        tokens=["正在计算自保金…"],
                        tool_calls=[{"id": "t_pl", "name": "calc_blocked_account", "args": {"months": 12}}],
                    )
                return _MockDeltaStream(tokens=["自保金：11904 EUR"])
            if "AcademicMaterialsSpecialist" in sys_txt:
                seen_rounds["am"] = seen_rounds.get("am", 0) + 1
                if seen_rounds["am"] == 1:
                    return _MockDeltaStream(
                        tool_calls=[
                            {
                                "id": "t_am",
                                "name": "build_document_checklist",
                                "args": {"program_id": "tud-cs"},
                            }
                        ]
                    )
                return _MockDeltaStream(tokens=["材料清单已生成"])

        # Final Synthesizer with reasoning_content + formal answer tokens
        return _MockDeltaStream(
            reasoning=["先对齐三个专家结论…"],
            tokens=["你的德国分为 **2.1**，12 个月自保金为 **11,904 欧元**，需准备 APS 与 VPD。"],
        )

    async def slow_inprocess_tool(name, args):
        await asyncio.sleep(0.14)
        if name == "search_knowledge":
            hits = [{"chunk_id": "tud1", "title": "TU Dresden CS", "url": "https://tu-dresden.de", "score": 0.92, "text": "APS and uni-assist VPD required"}]
            return SimpleNamespace(structured_content=hits, content=[], is_error=False)
        return SimpleNamespace(structured_content={"tool": name, "val": "11904 / 2.1"}, content=[], is_error=False)

    agent = LangGraphDeStudyAgent(
        profile=Profile.from_session({"major": "Computer Science"}),
        record_trace=False,
        fast_route=True,
        multi_agent=True,
    )
    agent.llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    agent.session = SimpleNamespace(call_tool=slow_inprocess_tool)
    agent.graph = agent._build_graph()

    async def _run():
        t0 = time.perf_counter()
        evs = [
            ev
            async for ev in agent.chat_stream(
                "我均分 85 换算德国分、算 12 个月自保金，并生成 TU Dresden 材料清单"
            )
        ]
        return evs, time.perf_counter() - t0

    events, elapsed = asyncio.run(_run())
    # 3 specialists x 0.14s sequential would be >= 0.42s; parallel `Send` finishes ~0.16s!
    assert elapsed < 0.34

    final_tokens = "".join(ev.content for ev in events if ev.kind == "token")
    thinking_tokens = "".join(ev.content for ev in events if ev.kind == "thinking")

    assert "2.1" in final_tokens
    assert "正在调用算分工具" not in final_tokens
    assert "正在调用算分工具" in thinking_tokens
    assert "先对齐三个专家结论" in thinking_tokens

    tr = agent.last_trace
    assert tr is not None
    assert tr.ttft_ms is not None and tr.ttft_ms > 0
    assert tr.grounding_status == "verified"
    spec_spans = [ns.name for ns in tr.node_spans if ns.kind == "specialist"]
    assert {"program_match", "planning", "academic_materials"}.issubset(set(spec_spans))


def test_specialist_timeout_graceful_partial_degradation():
    """If one parallel specialist times out, sibling specialist still succeeds and turn degrades gracefully."""

    async def fake_create(**kwargs):
        sys_txt = kwargs["messages"][0]["content"]
        if kwargs.get("tools"):
            if "PlanningSpecialist" in sys_txt:
                await asyncio.sleep(0.5)  # Exceeds 0.12s specialist_timeout_s!
            return _MockDeltaStream(tokens=["均分 85 对应德国分 2.1"])
        return _MockDeltaStream(tokens=["已完成均分换算（2.1）；时间线模块响应超时，请稍后重试。"])

    agent = LangGraphDeStudyAgent(
        profile=Profile(),
        record_trace=False,
        fast_route=True,
        multi_agent=True,
        specialist_timeout_s=0.12,
    )
    agent.llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    agent.graph = agent._build_graph()

    ans = asyncio.run(agent.chat("帮我算均分 85 的德国分，并排个 WS2027 倒推时间表"))
    assert "2.1" in ans
    assert agent.last_trace.grounding_status == "partial"
    assert "planning" in agent.last_trace.meta["degraded_specialists"]


def test_sqlite_state_store_checkpointer_and_zero_secret_persistence(tmp_path):
    db_file = tmp_path / "sessions.db"
    store = SessionStateStore(db_file)

    # Attempt to sneak API keys into profile -> must be scrubbed before touching disk!
    prof = Profile.from_session(
        {"major": "Economics", "gpa_score": "88", "llm_api_key": "sk-SUPER-SECRET-999"}
    )
    prof.board.upsert("kit-cs", university="KIT", name="Computer Science", tier="reach")
    store.save_workspace_sync("ws-alice", prof)

    raw_bytes = db_file.read_bytes()
    assert b"sk-SUPER-SECRET-999" not in raw_bytes

    # Reopen fresh store instance from disk and verify hydration
    store2 = SessionStateStore(db_file)
    loaded = store2.load_workspace_sync("ws-alice")
    assert loaded.data["major"] == "Economics"
    assert "llm_api_key" not in loaded.data
    assert len(loaded.board.items) == 1
    assert loaded.board.items[0].tier == "reach"

    # Verify SqliteCheckpointSaver persists & reloads LangGraph checkpoints across instances
    ckpt_saver_1 = SqliteCheckpointSaver(db_file)

    async def fake_direct(**kwargs):
        return _MockDeltaStream(tokens=["你好！"])

    a1 = LangGraphDeStudyAgent(
        profile=loaded,
        record_trace=False,
        fast_route=True,
        thread_id="th-persist-1",
        checkpointer=ckpt_saver_1,
    )
    a1.llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_direct)))
    a1.graph = a1._build_graph()
    asyncio.run(a1.chat("你好"))

    ckpt_saver_2 = SqliteCheckpointSaver(db_file)
    restored_tuple = ckpt_saver_2.get_tuple({"configurable": {"thread_id": "th-persist-1"}})
    assert restored_tuple is not None
    assert restored_tuple.checkpoint["channel_values"].get("answer") == "你好！"


def test_multi_tenant_workspace_and_observability_isolation(tmp_path, monkeypatch):
    import agent.state_store as ss_mod

    isolated_store = SessionStateStore(tmp_path / "multi_tenant.db")
    monkeypatch.setattr(ss_mod, "get_state_store", lambda db_path=None: isolated_store)

    # Save a private trace under Workspace Alice
    isolated_store.save_trace_sync(
        TurnTrace(
            question="Alice 的私密均分 76 申曼海姆机密问题",
            answer="Alice 专属回答",
            model="test-model",
            latency_ms=820.0,
            ttft_ms=210.0,
            num_llm_calls=2,
            prompt_tokens=300,
            completion_tokens=90,
            total_tokens=390,
            workspace_id="ws-alice-123",
            thread_id="th-a1",
            engine="langgraph",
            node_spans=[NodeSpan("synthesizer", "synthesizer", 100.0, 700.0, tokens=390)],
            tool_spans=[ToolSpan("convert_grade", {"score": 76}, 5.0)],
        )
    )

    client = TestClient(app)

    # Alice sees her own trace and Waterfall spans
    obs_alice = client.get("/api/observability", headers={"X-Workspace-Id": "ws-alice-123"}).json()
    assert obs_alice["summary"]["turns"] == 1
    assert obs_alice["summary"]["p50_ttft_ms"] == 210.0
    assert len(obs_alice["recent_traces"]) == 1
    assert "Alice 的私密均分" in obs_alice["recent_traces"][0]["question"]
    assert len(obs_alice["recent_traces"][0]["node_spans"]) == 1

    # Stranger Bob sees aggregate turn count = 1, but ZERO of Alice's traces or text!
    obs_bob = client.get("/api/observability", headers={"X-Workspace-Id": "ws-bob-999"}).json()
    assert obs_bob["summary"]["turns"] == 1
    assert obs_bob["recent_traces"] == []
    assert "Alice" not in json.dumps(obs_bob, ensure_ascii=False)

    # Workspace & Thread CRUD isolation check
    th_alice = client.post(
        "/api/threads",
        headers={"X-Workspace-Id": "ws-alice-123"},
        json={"title": "Alice 选校专案"},
    ).json()
    bob_steal = client.get(
        f"/api/threads/{th_alice['thread_id']}",
        headers={"X-Workspace-Id": "ws-bob-999"},
    )
    assert bob_steal.status_code == 404


def test_ttl_cache_hit_and_expiration():
    cache = TTLCache(maxsize=2, ttl_seconds=0.08)
    cache.set("k1", [1, 2, 3])
    hit, val = cache.get("k1")
    assert hit and val == [1, 2, 3]
    time.sleep(0.10)
    hit2, _ = cache.get("k1")
    assert not hit2
    assert cache.stats()["hits"] == 1
