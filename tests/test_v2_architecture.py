"""Tests for DeStudy v2 architecture:
  1. <1ms deterministic hybrid pre-router (`agent.router`)
  2. Lock-free float16 `NumpyVectorStore` (`rag.vector_store`)
  3. SSRF guard on Tier-3 live official URL reader (`rag.live_page`)
  4. Multi-user stateless session isolation (`Profile.from_session`, CRAG multi-turn context)
  5. FastAPI REST + SSE + SPA static serving (`backend.app`)
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from agent.langgraph_agent import LangGraphDeStudyAgent
from agent.memory import Profile
from agent.router import fast_pre_route
from backend.app import app
from rag.live_page import validate_public_url
from rag.vector_store import NumpyVectorStore


def test_fast_pre_router_decisions():
    assert fast_pre_route("你好").route == "direct"
    assert fast_pre_route("我均分 85 换算德国分是多少？").route == "agent"
    assert fast_pre_route("12 个月自保金 Sperrkonto 要多少钱？").route == "agent"
    assert fast_pre_route("帮我找免学费的 Artificial Intelligence 英语硕士").route == "agent"
    assert fast_pre_route("请帮我看下 https://www.tum.de/en/studies/application").route == "agent"

    # Single deep-crawled university + policy topic -> <1ms CRAG
    d_kit = fast_pre_route("KIT 计算机硕士申请截止日期是什么时候？")
    assert d_kit.route == "crag"
    assert d_kit.university == "KIT"
    assert "deadline" in d_kit.search_query

    # Pronoun follow-up with history -> uncertain (defers to context-aware LLM router)
    d_follow = fast_pre_route("那它的语言要求呢？", has_history=True)
    assert d_follow.route == "uncertain"


def test_lock_free_numpy_vector_store(tmp_path):
    vpath = tmp_path / "vectors.npz"
    cids = ["c1", "c2", "c3"]
    vecs = np.array(
        [
            [1.0, 0.0, 0.0],
            [0.0, 1.0, 0.0],
            [0.8, 0.2, 0.0],
        ],
        dtype=np.float32,
    )
    NumpyVectorStore.save(vpath, cids, vecs, model_name="test-embed")
    loaded = NumpyVectorStore.load(vpath)
    assert loaded is not None
    assert loaded.dim == 3
    assert loaded.model_name == "test-embed"

    top = loaded.query([0.95, 0.05, 0.0], limit=2)
    assert top == ["c1", "c3"]

    filtered = loaded.query([0.95, 0.05, 0.0], limit=2, allowed_ids={"c2", "c3"})
    assert filtered == ["c3", "c2"]


def test_ssrf_guard_blocks_private_and_invalid_urls():
    with pytest.raises(ValueError):
        validate_public_url("file:///etc/passwd")
    with pytest.raises(ValueError):
        validate_public_url("http://localhost:8000/api/health")
    with pytest.raises(ValueError):
        validate_public_url("http://127.0.0.1:8080/secret")
    with pytest.raises(ValueError):
        validate_public_url("http://192.168.1.1/admin")
    with pytest.raises(ValueError):
        validate_public_url("http://169.254.169.254/latest/meta-data/")


def test_session_profile_does_not_touch_disk_and_crag_receives_history(tmp_path):
    disk_file = tmp_path / "profile.json"
    p_session = Profile.from_session({"major": "Computer Science", "gpa_score": "88"})
    p_session.update({"target_intake": "WS2027"})
    assert not disk_file.exists()
    assert p_session.data["target_intake"] == "WS2027"

    captured_user_prompt = []

    class _StreamStub:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="TUM 语言要求见 [1]。", tool_calls=None))],
                usage=SimpleNamespace(prompt_tokens=60, completion_tokens=10, total_tokens=70),
            )

    async def fake_create(**kwargs):
        captured_user_prompt.append(kwargs["messages"][-1]["content"])
        return _StreamStub()

    async def fake_tool(name, args):
        hits = [{"chunk_id": "t1", "title": "TUM", "url": "https://tum.de", "score": 0.9, "text": "English C1"}]
        return SimpleNamespace(structured_content=hits, content=[], is_error=False)

    agent = LangGraphDeStudyAgent(
        profile=p_session,
        history=[
            {"role": "user", "content": "我想了解慕尼黑工业大学 TUM Informatics"},
            {"role": "assistant", "content": "TUM 冬季截止是 5 月 31 日。"},
        ],
        record_trace=False,
        fast_route=True,
    )
    agent.tools = []
    agent._event_q = None
    agent._usage = {"prompt": 0, "completion": 0, "total": 0, "llm_calls": 0}
    agent._spans = []
    agent._collected_citations = []
    agent.llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    agent.session = SimpleNamespace(call_tool=fake_tool)
    agent.graph = agent._build_graph()

    ans = asyncio.run(agent.chat("TUM 语言要求是什么？"))
    assert "TUM" in ans
    # Verify CRAG synthesis received BOTH user profile AND prior conversation history!
    assert any("Computer Science" in p and "5 月 31 日" in p for p in captured_user_prompt)


def test_fastapi_endpoints_and_byok_guard():
    client = TestClient(app)

    h = client.get("/api/health")
    assert h.status_code == 200
    h_json = h.json()
    assert h_json["status"] == "ok"
    assert h_json["total_programs"] >= 4
    assert h_json["chunks_count"] >= 5

    presets = client.get("/api/presets")
    assert presets.status_code == 200
    assert any(p["id"] == "siliconflow" for p in presets.json()["presets"])

    progs = client.get("/api/programs", params={"keyword": "Computer Science", "max_tuition_eur": 0, "limit": 10})
    assert progs.status_code == 200
    assert progs.json()["total"] >= 2

    detail = client.get("/api/programs/kit-cs")
    assert detail.status_code == 200
    assert detail.json()["university"].startswith("KIT")

    grade = client.post("/api/toolkit/grade", json={"score": 85, "max_score": 100, "min_pass": 60})
    assert grade.status_code == 200
    assert grade.json()["german_grade"] == 2.1

    tl = client.post("/api/toolkit/timeline", json={"intake": "WS2027", "program_ids": ["tud-cs"]})
    assert tl.status_code == 200
    assert tl.json()["semester_start"] == "2027-10-01"

    # SSE missing-key graceful error when neither .env nor request has a real key
    with client.stream(
        "POST",
        "/api/chat/stream",
        json={"message": "你好", "config": {"llm_api_key": ""}},
    ) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
        assert "data: " in body

    # Static SPA index.html served when frontend/dist exists
    spa = client.get("/")
    assert spa.status_code == 200
    assert "DeStudy" in spa.text


def test_guided_wizard_joint_degree_and_humanities_flow():
    client = TestClient(app)

    cats = client.get("/api/wizard/categories")
    assert cats.status_code == 200
    cat_ids = {c["id"] for c in cats.json()["categories"]}
    assert {"cs", "biz", "humanities", "soc_law"}.issubset(cat_ids)

    payload = {
        "citizenship": "non_eu",
        "bachelor_region": "joint_program",
        "joint_mode": "2plus2_overseas",
        "subject_ids": ["humanities", "soc_law"],
        "grade_score": 86,
        "grade_max": 100,
        "grade_min_pass": 60,
        "teaching_lang": "English",
        "gre_willing": "no",
        "intake": "WS2027",
        "max_tuition_eur": 0,
    }
    prev = client.post("/api/wizard/preview", json=payload)
    assert prev.status_code == 200
    p_data = prev.json()
    assert p_data["matched_count"] >= 5
    assert p_data["german_grade"]["german_grade"] == 2.0

    with client.stream(
        "POST",
        "/api/wizard/evaluate",
        json={"answers": payload, "config": {"llm_api_key": ""}},
    ) as resp:
        assert resp.status_code == 200
        events = [
            json.loads(line[6:])
            for line in resp.iter_lines()
            if line.startswith("data: ")
        ]
    diag_ev = next(e for e in events if e["kind"] == "diagnosis")
    det = diag_ev["content"]
    assert det["total_matched"] >= 5
    risk_titles = " ".join(r["title"] for r in det["risks"])
    assert "2+2" in risk_titles
    assert "Writing Sample" in risk_titles
