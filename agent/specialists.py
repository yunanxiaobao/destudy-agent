"""Domain Specialists, Post-Stream Grounding Auditor & Background Rolling Summarizer.

Implements the 4 bounded parallel specialists for DeStudy v2.5:
  1. `policy_crag`        — Official hybrid retrieval + CRAG confidence/rewrite + live URL reader
  2. `program_match`      — 1,611+ SQLite program filtering + Bavarian grade math + Shortlist/Profile
  3. `planning`           — Backwards timeline + Sperrkonto math + APS/VPD critical path
  4. `academic_materials` — ECTS prerequisite pillar check + Document checklist + Motivation review

Plus:
  - `audit_grounding()`   — <2ms deterministic citation index & numeric consistency verifier
  - `maybe_refresh_rolling_summary()` — Zero-blocking background thread summarization
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from rag.providers import create_json_completion_async
from rag.resilience import CLIENT_POOL
from settings import RuntimeConfig, load_prompt

SPECIALIST_LABELS: dict[str, str] = {
    "policy_crag": "🔍 政策与官网核验专家",
    "program_match": "🎯 选校与算分定档专家",
    "planning": "📅 时间线与签证财务专家",
    "academic_materials": "📑 先修课与材料文书专家",
}

SPECIALIST_TOOL_SCOPES: dict[str, list[str]] = {
    "policy_crag": ["search_knowledge", "inspect_official_url"],
    "program_match": [
        "search_programs",
        "get_program_stats",
        "convert_grade",
        "manage_shortlist",
        "update_user_profile",
    ],
    "planning": [
        "build_timeline",
        "calc_blocked_account",
        "update_user_profile",
    ],
    "academic_materials": [
        "evaluate_ects_alignment",
        "build_document_checklist",
        "search_knowledge",
        "inspect_official_url",
        "update_user_profile",
    ],
}

SPECIALIST_PROMPTS: dict[str, str] = {
    "policy_crag": (
        "你是 DeStudy 德国高校官方政策核验专家（PolicyCRAGSpecialist）。"
        "请优先调用 `search_knowledge`（使用精准英文/德文关键词）或对具体链接调用 `inspect_official_url` 获取一手证据，"
        "提炼简洁准确的事实要点（截止日期、语言要求、学费、APS/VPD 规则）并保留来源信息。绝不编造未查到的规定。"
    ),
    "program_match": (
        "你是 DeStudy 德国硕士选校与成绩评估专家（ProgramMatchSpecialist）。"
        "遇到成绩换算务必调用 `convert_grade`；遇到选校筛选/统计务必调用 `search_programs` 或 `get_program_stats`；"
        "用户透露个人背景时调用 `update_user_profile`；用户明确希望收藏/加入候选校时调用 `manage_shortlist`。"
        "用紧凑要点汇总筛选结果（项目名、学校、学费、语言、截止日、链接与冲刺/主申/保底建议）。"
    ),
    "planning": (
        "你是 DeStudy 申请时间轴与签证财务规划专家（PlanningSpecialist）。"
        "涉及时间线务必调用 `build_timeline`（如 WS2027 / SS2027）；涉及自保金务必调用 `calc_blocked_account`；"
        "结合用户本科属地（大陆统招 C-Verfahren / 中外合办 2+2·3+1·CDHAW / 海本免 APS）指出 APS 与 uni-assist VPD 的前置时间锁。"
    ),
    "academic_materials": (
        "你是 DeStudy 先修课模块（ECTS）与申请材料审阅专家（AcademicMaterialsSpecialist）。"
        "涉及课程匹配/学分折算请调用 `evaluate_ects_alignment`（必要时配合 `search_knowledge` 查具体学校选拔规程）；"
        "涉及申请材料/公证要求请调用 `build_document_checklist`；涉及动机信审阅请给出结构化诊断与具体修改示例。"
    ),
}

CITATION_REF_RE = re.compile(r"\[(\d{1,2})\]")
NUMBER_TOKEN_RE = re.compile(r"\b\d{1,3}(?:,\d{3})+|\b\d+(?:\.\d+)?\b")


@dataclass
class GroundingVerdict:
    status: str  # "verified" | "partial" | "abstained" | "direct"
    cited_indices: list[int] = field(default_factory=list)
    invalid_citations: list[int] = field(default_factory=list)
    citations_available: int = 0
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "cited_indices": self.cited_indices,
            "invalid_citations": self.invalid_citations,
            "citations_available": self.citations_available,
            "note": self.note,
        }


ABSTAIN_MARKERS = (
    "未查到相关信息",
    "未查到该信息",
    "知识库中未查到",
    "暂无官方记录",
    "无法从当前知识库确认",
    "not found in the official sources",
)


def audit_grounding(
    answer: str,
    *,
    route: str,
    citations: list[dict[str, Any]],
    tool_outputs: list[str],
    low_confidence: bool = False,
    degraded_specialists: list[str] | None = None,
) -> GroundingVerdict:
    """Deterministic <2ms post-stream grounding & citation consistency check."""
    if route == "direct":
        return GroundingVerdict(status="direct", note="快速寒暄/引导通道")

    ans = (answer or "").strip()
    n_cites = len(citations)
    raw_refs = sorted({int(m.group(1)) for m in CITATION_REF_RE.finditer(ans)})
    valid_refs = [r for r in raw_refs if 1 <= r <= n_cites]
    invalid_refs = [r for r in raw_refs if r < 1 or r > n_cites]

    # 1. Explicit abstain / low-confidence refusal -> safe abstained verdict
    if any(m in ans for m in ABSTAIN_MARKERS) or (low_confidence and not valid_refs and not tool_outputs):
        return GroundingVerdict(
            status="abstained",
            cited_indices=valid_refs,
            invalid_citations=invalid_refs,
            citations_available=n_cites,
            note="低置信度防幻觉拒答保护已生效",
        )

    # 2. Out-of-bounds citation indices or degraded upstream specialist -> partial warning
    if invalid_refs:
        return GroundingVerdict(
            status="partial",
            cited_indices=valid_refs,
            invalid_citations=invalid_refs,
            citations_available=n_cites,
            note=f"检测到越界引用角标 {invalid_refs}，请以右侧官方原文抽屉核对为准",
        )

    if degraded_specialists:
        return GroundingVerdict(
            status="partial",
            cited_indices=valid_refs,
            citations_available=n_cites,
            note=f"部分并发子任务超时降级（{', '.join(degraded_specialists)}），已完成证据部分可信",
        )

    # 3. Verify key numeric claims (e.g. blocked account / grade / tuition >= 100) appear in evidence corpus
    evidence_blob = (
        " ".join(str(c.get("text", "")) + " " + str(c.get("title", "")) for c in citations)
        + " "
        + " ".join(tool_outputs)
    ).replace(",", "")

    if evidence_blob.strip():
        ans_nums = [
            tok.replace(",", "")
            for tok in NUMBER_TOKEN_RE.findall(ans)
            if len(tok.replace(",", "")) >= 4 and not tok.startswith("202")
        ]
        unbacked_big_nums = [n for n in ans_nums if n not in evidence_blob]
        if len(unbacked_big_nums) >= 2 and not valid_refs and not tool_outputs:
            return GroundingVerdict(
                status="partial",
                cited_indices=valid_refs,
                citations_available=n_cites,
                note="部分数值未关联到结构化工具或原文角标，请以学校官网为准",
            )

    if n_cites > 0 or tool_outputs:
        return GroundingVerdict(
            status="verified",
            cited_indices=valid_refs,
            citations_available=n_cites,
            note=f"已关联 {len(valid_refs) or n_cites} 处官方来源 / 确定性工具核验",
        )

    return GroundingVerdict(
        status="partial",
        cited_indices=valid_refs,
        citations_available=0,
        note="基于通用留德申请规则回答（未命中特定院校原文段落）",
    )


async def maybe_refresh_rolling_summary(
    workspace_id: str,
    thread_id: str,
    rc: RuntimeConfig,
) -> bool:
    """Asynchronously compress older messages beyond the 8-turn verbatim window into `rolling_summary`.
    Runs strictly AFTER SSE `done` so user turn latency is 0ms impacted.
    """
    if not workspace_id or not thread_id or not rc.has_llm_key:
        return False

    from agent.state_store import get_state_store

    store = get_state_store()
    prev_summary, cutoff_seq, batch = store.get_unsummarized_messages_sync(
        workspace_id, thread_id, keep_recent_messages=16, min_batch=4
    )
    if not batch:
        return False

    dialogue = "\n".join(f"{m['role']}: {str(m['content'])[:500]}" for m in batch)
    sys_msg = (
        "Compress the older German Master's consultation turns into a dense factual bullet summary "
        "(<= 220 Chinese characters). Keep: user background facts, shortlisted universities/programs, "
        "verified deadlines/fees/grades, and open action items. Return JSON: {\"summary\": \"...\"}"
    )
    user_msg = (
        (f"Existing summary:\n{prev_summary}\n\n" if prev_summary else "")
        + f"New turns to merge:\n{dialogue}"
    )
    try:
        llm = CLIENT_POOL.get_async_openai(rc.llm_api_key, rc.llm_base_url)
        data, _ = await create_json_completion_async(
            llm,
            model=rc.effective_fast_model,
            messages=[{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
            temperature=0.0,
            timeout=15.0,
        )
        new_sum = str(data.get("summary") or "").strip()
        if new_sum:
            store.update_rolling_summary_sync(workspace_id, thread_id, new_sum, cutoff_seq)
            return True
    except Exception:
        pass
    return False
