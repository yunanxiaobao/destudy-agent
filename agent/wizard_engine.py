"""Guided Intake Wizard Engine v2.6 — Adaptive multi-country grading scales, ECTS/cross-major fit,
Lisbon Convention exemptions, dynamic intake feasibility guard, and Reach/Match/Safe portfolio balancing.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, AsyncIterator

from agent.langgraph_agent import StreamEvent
from agent.tracer import NodeSpan, ToolSpan, TurnTrace, append_trace
from data_pipeline.programs_db import search_programs_page
from mcp_server import tools
from rag.models import get_async_llm
from settings import RuntimeConfig

URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)

SUBJECT_CATEGORIES: list[dict[str, Any]] = [
    {
        "id": "cs",
        "key": "1",
        "label": "计算机 / 软件 / 信息工程",
        "query": "Computer Science OR Informatics OR Software Engineering",
        "core_pillars": [
            {"id": "theo_cs", "label": "理论计算机 / 自动机与形式语言", "critical": True},
            {"id": "higher_math", "label": "高等数学 + 线代 + 概率统计 (≥20 ECTS)", "critical": True},
            {"id": "algo_swe", "label": "数据结构算法与软件工程", "critical": False},
            {"id": "sys_arch", "label": "组成原理 / 操作系统 / 计算机网络", "critical": False},
        ],
    },
    {
        "id": "ai_ds",
        "key": "2",
        "label": "人工智能 / 数据科学 / 机器学习",
        "query": "Artificial Intelligence OR Machine Learning OR Data Science",
        "core_pillars": [
            {"id": "higher_math", "label": "线代 + 微积分 + 概率数理统计 (≥24 ECTS)", "critical": True},
            {"id": "algo_swe", "label": "Python/C++ 编程与数据结构算法", "critical": True},
            {"id": "theo_cs", "label": "离散数学 / 理论计算机基础", "critical": False},
        ],
    },
    {
        "id": "mech",
        "key": "3",
        "label": "机械 / 车辆 / 自动化 / 机器人",
        "query": "Mechanical Engineering OR Automotive OR Automation OR Robotics OR Manufacturing",
        "core_pillars": [
            {"id": "eng_math", "label": "高等工程数学 / 常偏微分方程 (≥20 ECTS)", "critical": True},
            {"id": "mech_core", "label": "理论力学 / 材料力学 / 热力学与流体", "critical": True},
            {"id": "ctrl_cad", "label": "自动控制原理 / 机械设计制图", "critical": False},
        ],
    },
    {
        "id": "ee",
        "key": "4",
        "label": "电气 / 电子 / 通信 / 可再生能源",
        "query": "Electrical Engineering OR Electronics OR Communications OR Power OR Renewable",
        "core_pillars": [
            {"id": "eng_math", "label": "高等工程数学 / 复变与积分变换 (≥20 ECTS)", "critical": True},
            {"id": "ee_core", "label": "电路原理 / 信号与系统 / 电磁场", "critical": True},
            {"id": "ctrl_emb", "label": "自动控制 / 数字电子与嵌入式实验", "critical": False},
        ],
    },
    {
        "id": "biz",
        "key": "5",
        "label": "商科 / 经济学 / 金融 / 管理 (BWL/VWL)",
        "query": "Business Administration OR Economics OR Finance OR Management",
        "core_pillars": [
            {"id": "quant_econ", "label": "数理统计与计量经济学 (≥15 ECTS)", "critical": True},
            {"id": "bwl_vwl", "label": "宏微观经济学 / 财务会计管理 (≥30 ECTS)", "critical": True},
            {"id": "emp_thesis", "label": "实证经管研究方法或论文", "critical": False},
        ],
    },
    {
        "id": "humanities",
        "key": "6",
        "label": "文科 / 语言文学 / 英语研究 / 传媒文化 / 哲学历史",
        "query": "English Studies OR Linguistics OR Literature OR Media OR Communication OR Cultural OR Philosophy OR History OR Area Studies",
        "core_pillars": [
            {"id": "hum_methods", "label": "文本分析 / 传播或人文研究方法论", "critical": True},
            {"id": "writing_sample", "label": "可提供英文学术写作样本 (Writing Sample)", "critical": True},
        ],
    },
    {
        "id": "soc_law",
        "key": "7",
        "label": "社科 / 政治与国际关系 / 社会学 / 心理学 / 法学教育",
        "query": "Political Science OR International Relations OR Sociology OR Social Science OR Psychology OR Law OR Governance OR Education",
        "core_pillars": [
            {"id": "soc_methods", "label": "定性/定量社会科学研究方法与统计", "critical": True},
            {"id": "writing_sample", "label": "可提供英文学术写作样本或研究计划 (Exposé)", "critical": True},
        ],
    },
    {
        "id": "science_bio",
        "key": "8",
        "label": "理学 / 数学 / 物理 / 化学 / 生物医药与神经科学",
        "query": "Mathematics OR Physics OR Chemistry OR Biology OR Biochemistry OR Biomedicine OR Neuroscience",
        "core_pillars": [
            {"id": "sci_theory", "label": "对应基础学科核心理论学分充足", "critical": True},
            {"id": "wet_lab", "label": "实验课程学分 / 实验室实操证明", "critical": True},
        ],
    },
    {
        "id": "arch_art",
        "key": "9",
        "label": "建筑 / 城市规划 / 土木环境 / 艺术与设计",
        "query": "Architecture OR Urban OR Civil Engineering OR Environmental OR Design OR Fine Arts OR Music",
        "core_pillars": [
            {"id": "portfolio", "label": "个人设计作品集 (Portfolio) 准备就绪", "critical": True},
            {"id": "studio_ects", "label": "设计工坊 (Studio) 或结构工程核心学分", "critical": False},
        ],
    },
]

CATEGORY_MAP = {c["id"]: c for c in SUBJECT_CATEGORIES}

ELITE_REACH_UNIS = (
    "technical university of munich",
    "tum",
    "rwth",
    "karlsruhe",
    "kit",
    "heidelberg",
    "lmu",
    "ludwig-maximilians",
    "mannheim",
    "humboldt",
    "freie universität berlin",
    "saarland",
    "tübingen",
)

SELECTIVE_UNIS = ELITE_REACH_UNIS + (
    "freiburg",
    "tu berlin",
    "tu dresden",
    "tu darmstadt",
    "stuttgart",
    "bonn",
    "göttingen",
    "erlangen",
    "fau",
    "university of hamburg",
    "münster",
    "goethe",
    "konstanz",
    "ulm",
)

INTERDISCIPLINARY_HINTS = (
    "data science",
    "digital",
    "computational",
    "management",
    "technology",
    "information systems",
    "business informatics",
    "applied",
    "interdisciplinary",
    "media",
    "governance",
)


@dataclass
class WizardState:
    citizenship: str = "non_eu"  # "non_eu" | "eu_de"
    bachelor_region: str = "cn_mainland"  # "cn_mainland" | "joint_program" | "hk_mo_tw" | "overseas" | "germany" | "skipped"
    joint_mode: str = ""  # "cdhaw_group" | "2plus2_overseas" | "3plus1_cn" | "skipped"
    aps_status: str = ""  # "passed" | "in_progress" | "not_started" | "skipped"
    subject_ids: list[str] = field(default_factory=list)
    custom_subject: str = ""
    degree_fit: str = "same"  # "same" | "related" | "cross"
    completed_pillars: list[str] = field(default_factory=list)
    grade_scale_mode: str = "percentage"  # "percentage" | "uk_honours" | "gpa4" | "gpa43" | "gpa5" | "german_native" | "custom"
    grade_score: float | None = None
    grade_max: float = 100.0
    grade_min_pass: float = 60.0
    teaching_lang: str = "English"  # "English" | "German" | "any" | "skipped"
    lang_test_type: str = "ielts"  # "ielts" | "toefl" | "waived_native_degree" | "preparing" | "german_c1"
    ielts_score: float | None = None
    toefl_score: int | None = None
    strict_lang_filter: bool = False
    lang_status: str = ""  # "ready" | "preparing" | "waived" | "skipped"
    gre_willing: str = "skipped"  # "yes" | "no" | "skipped"
    intake: str = "WS2027"
    max_tuition_eur: int | None = None  # 0 | 1500 | None (unlimited)
    target_extra: str = ""


def compute_upcoming_intakes(today: date | None = None) -> list[dict[str, Any]]:
    """Compute the next 4 upcoming German university intakes dynamically from `today`."""
    d = today or date.today()
    candidates: list[tuple[str, date, date]] = []
    for yr in (d.year, d.year + 1, d.year + 2):
        # SS starts April 1 (typical non-EU deadline Jan 15 of same year)
        ss_start = date(yr, 4, 1)
        ss_dl = date(yr, 1, 15)
        if ss_start > d:
            candidates.append((f"SS{yr}", ss_start, ss_dl))
        # WS starts Oct 1 (typical non-EU deadline May 31 of same year)
        ws_start = date(yr, 10, 1)
        ws_dl = date(yr, 5, 31)
        if ws_start > d:
            candidates.append((f"WS{yr}", ws_start, ws_dl))

    candidates.sort(key=lambda x: x[1])
    out: list[dict[str, Any]] = []
    recommended_marked = False
    for code, start_dt, typical_dl in candidates[:4]:
        weeks_to_dl = int((typical_dl - d).days // 7)
        is_ws = code.startswith("WS")
        is_rec = False
        if is_ws and weeks_to_dl >= 14 and not recommended_marked:
            is_rec = True
            recommended_marked = True
        season_cn = "冬季学期" if is_ws else "夏季学期"
        tag = "主力季·项目最多" if is_rec else ("近期冲刺·注意截止线" if weeks_to_dl < 12 else ("早鸟规划" if weeks_to_dl > 45 else "常规申请"))
        out.append(
            {
                "id": code,
                "label": f"{code[:2]} {code[2:]} {season_cn} ({tag})",
                "semester_start": start_dt.isoformat(),
                "typical_deadline": typical_dl.isoformat(),
                "weeks_to_deadline": weeks_to_dl,
                "recommended": is_rec,
            }
        )
    return out


def check_intake_feasibility(state: WizardState, today: date | None = None) -> dict[str, Any]:
    """Check whether required APS + VPD + language prep fits before typical intake deadline."""
    d = today or date.today()
    code = (state.intake or "WS2027").strip().upper()
    try:
        yr = int(code[-4:])
    except ValueError:
        yr = d.year + 1
    is_ws = code.startswith("WS")
    # Domestic German bachelor degrees usually have later direct deadlines (July 15 / March 1)
    if state.bachelor_region == "germany":
        typical_dl = date(yr, 7, 15) if is_ws else date(yr, 3, 1)
    else:
        typical_dl = date(yr, 5, 31) if is_ws else date(yr, 1, 15)

    weeks_left = int((typical_dl - d).days // 7)
    needed_weeks = 2  # base document prep
    reasons: list[str] = []

    needs_cn_aps = state.bachelor_region == "cn_mainland" or (
        state.bachelor_region == "joint_program" and state.joint_mode in ("3plus1_cn", "")
    )
    if needs_cn_aps:
        if state.aps_status in ("not_started", "skipped", ""):
            needed_weeks += 10
            reasons.append("APS 个审排队与面谈 (~8–12 周)")
        elif state.aps_status == "in_progress":
            needed_weeks += 4
            reasons.append("APS 审核出证收尾 (~4 周)")

    if state.bachelor_region != "germany":
        needed_weeks += 4
        reasons.append("uni-assist VPD 预审缓冲 (~4–6 周)")

    has_lang_ready = (
        state.ielts_score is not None
        or state.toefl_score is not None
        or state.lang_test_type in ("waived_native_degree", "german_c1")
        or state.lang_status in ("ready", "waived")
    )
    if not has_lang_ready:
        needed_weeks += 4
        reasons.append("语言考试报名与出分 (~4–6 周)")

    # Recommend next safe WS intake if inverted
    suggested_intake = f"WS{yr}" if not is_ws else f"WS{yr + 1}"
    is_inverted = weeks_left < needed_weeks
    return {
        "intake": code,
        "typical_deadline": typical_dl.isoformat(),
        "weeks_left": weeks_left,
        "needed_weeks": needed_weeks,
        "is_inverted": is_inverted,
        "reasons": reasons,
        "suggested_intake": suggested_intake,
    }


def is_lisbon_or_german_bachelor(state: WizardState) -> bool:
    return state.bachelor_region in ("overseas", "germany") or (
        state.bachelor_region == "joint_program" and state.joint_mode == "2plus2_overseas"
    )


def compute_german_grade_info(state: WizardState) -> dict[str, Any] | None:
    """Compute or validate German grade across native 1.0–4.0, UK Honours (40% pass), or Bavarian scales."""
    if state.grade_score is None:
        return None

    is_native_de = state.grade_scale_mode == "german_native" or (
        state.bachelor_region == "germany" and 1.0 <= state.grade_score <= 5.0 and state.grade_max <= 5.0
    )
    if is_native_de:
        g = round(min(max(float(state.grade_score), 1.0), 5.0), 1)
        if g <= 1.5:
            lbl = "sehr gut (德国本土分制直填)"
        elif g <= 2.5:
            lbl = "gut (德国本土分制直填)"
        elif g <= 3.5:
            lbl = "befriedigend (德国本土分制直填)"
        elif g <= 4.0:
            lbl = "ausreichend (及格)"
        else:
            lbl = "nicht bestanden"
        return {
            "german_grade": g,
            "label": lbl,
            "formula": f"德国本土绩点直填：{g:.1f}（无需巴伐利亚换算）",
            "note": "德国大学原始成绩单已是 1.0–4.0 标准分制。",
        }

    max_s = state.grade_max
    min_p = state.grade_min_pass
    if state.grade_scale_mode == "uk_honours":
        # Standard UK Honours practical conversion: First Class >=70 (~1.0-1.5), 2:1 60-69 (~1.7-2.5), Pass 40 (4.0)
        max_s = 80.0 if state.grade_max == 100.0 and state.grade_min_pass == 60.0 else state.grade_max
        min_p = 40.0 if state.grade_min_pass == 60.0 else state.grade_min_pass

    if max_s <= min_p:
        return None
    try:
        info = tools.convert_grade(state.grade_score, max_s, min_p)
        if state.grade_scale_mode == "uk_honours":
            info["note"] = "按英联邦 Honours 评分体系（40 分及格，70+ 一等学位）折算，具体以目标院校 Anabin/uni-assist 细则为准。"
        return info
    except ValueError:
        return None


def build_combined_keyword(state: WizardState) -> str | None:
    parts: list[str] = []
    for sid in state.subject_ids:
        if sid in CATEGORY_MAP:
            parts.append(CATEGORY_MAP[sid]["query"])
    if state.custom_subject and state.custom_subject.strip():
        parts.append(state.custom_subject.strip())
    return " OR ".join(parts) if parts else None


def _build_db_filter_kwargs(state: WizardState) -> dict[str, Any]:
    kw = build_combined_keyword(state)
    intake_code = state.intake[:2].upper() if state.intake and len(state.intake) >= 2 else None
    lang = None if state.teaching_lang in ("any", "skipped", "") else state.teaching_lang
    max_tuition = state.max_tuition_eur if state.citizenship == "non_eu" else None

    # Lisbon Convention / German Bachelor degrees are exempt from non-EU mandatory GRE in STEM!
    only_biz = state.subject_ids == ["biz"]
    gre_pol = None
    if state.gre_willing == "no":
        if not is_lisbon_or_german_bachelor(state) or only_biz:
            gre_pol = "no_gre"

    max_ielts = None
    if state.strict_lang_filter and state.lang_test_type == "ielts" and state.ielts_score is not None:
        max_ielts = state.ielts_score

    return {
        "keyword": kw,
        "language": lang,
        "intake": intake_code,
        "max_tuition_eur": max_tuition,
        "max_ielts": max_ielts,
        "gre_policy": gre_pol,
    }


def preview_wizard_pool(state: WizardState) -> dict[str, Any]:
    """<5ms live preview of matching program pool + adaptive grade + intake feasibility."""
    f = _build_db_filter_kwargs(state)
    page = search_programs_page(**f, limit=5, offset=0)
    total = page["total"]

    relaxed_total = total
    if total == 0 and f["keyword"]:
        relaxed_total = search_programs_page(keyword=f["keyword"], limit=1)["total"]

    grade_info = compute_german_grade_info(state)
    feasibility = check_intake_feasibility(state)

    return {
        "matched_count": total,
        "relaxed_subject_count": relaxed_total,
        "german_grade": grade_info,
        "intake_feasibility": feasibility,
        "sample_universities": list({r["university"] for r in page["items"]})[:4],
    }


def _classify_tier_and_score(
    prog: dict[str, Any],
    state: WizardState,
    german_grade: float | None,
    warnings_count: int,
) -> tuple[str, str, float]:
    """Return `(tier_key: 'reach'|'match'|'safe', tier_label, fit_score)` accounting for GPA + Cross-Major fit!"""
    uni_low = (prog.get("university") or "").lower()
    name_low = f"{prog.get('name', '')} {prog.get('field', '')}".lower()
    is_elite = any(u in uni_low for u in ELITE_REACH_UNIS)
    is_top = any(u in uni_low for u in SELECTIVE_UNIS)
    is_interdisc = any(h in name_low for h in INTERDISCIPLINARY_HINTS)

    score = 70.0
    if prog.get("source_type") == "curated_official":
        score += 12.0
    elif prog.get("source_type") == "llm_extracted":
        score += 6.0

    score -= warnings_count * 8.0

    # Cross-major adjustment (Germany strictly enforces consecutive ECTS!)
    if state.degree_fit == "cross":
        if is_interdisc:
            score += 10.0
            return "match", "跨申友好 · 主申 Match", round(score, 1)
        if is_top:
            score -= 18.0
            return "reach", "跨申高危 · 冲刺 Reach", round(score, 1)
        score -= 6.0
        return "reach", "需核先修课 · 冲刺 Reach", round(score, 1)

    eff_grade = german_grade
    if eff_grade is not None and state.degree_fit == "related":
        eff_grade = eff_grade + (0.15 if not is_interdisc else -0.05)

    if eff_grade is None:
        if is_elite:
            return "reach", "顶尖强选拔 · 冲刺 Reach", round(score + 4.0, 1)
        if is_top:
            return "match", "核心主申 Match（待核均分）", round(score + 6.0, 1)
        return "safe", "稳妥保底 Safe（待核均分）", round(score + 4.0, 1)

    # Optimal 3-tier distribution even for high-GPA (<= 1.8) students!
    if eff_grade <= 1.8:
        if is_elite:
            return "reach", "顶尖强选拔 · 冲刺 Reach", round(score + 16.0, 1)
        if is_top:
            return "match", "核心主申 Match", round(score + 15.0, 1)
        return "safe", "稳妥保底 Safe", round(score + 11.0, 1)
    if eff_grade <= 2.3:
        if is_top:
            return "reach", "冲刺 Reach", round(score + 12.0, 1)
        return "match", "主申 Match", round(score + 15.0, 1)
    if eff_grade <= 2.6:
        if is_top:
            return "reach", "高冲刺 Reach+", round(score + 4.0, 1)
        return "safe", "稳妥保底 Safe", round(score + 14.0, 1)

    # eff_grade > 2.6
    if is_top:
        return "reach", "高风险冲刺（建议查无NC）", round(score - 5.0, 1)
    return "match", "主申 / 保底（优先无NC校）", round(score + 12.0, 1)


def _select_balanced_portfolio(candidates: list[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
    """Select a balanced Reach / Match / Safe portfolio sorted by `fit_score`."""
    if len(candidates) <= limit:
        order = {"match": 0, "reach": 1, "safe": 2}
        return sorted(candidates, key=lambda x: (order.get(x["tier_key"], 1), -x["fit_score"]))

    by_tier: dict[str, list[dict[str, Any]]] = {"reach": [], "match": [], "safe": []}
    for c in candidates:
        by_tier.setdefault(c["tier_key"], []).append(c)
    for tk in by_tier:
        by_tier[tk].sort(key=lambda x: -x["fit_score"])

    picked: list[dict[str, Any]] = []
    quotas = [("match", 5), ("reach", 4), ("safe", 3)]
    seen_ids: set[str] = set()
    for tk, q in quotas:
        for item in by_tier.get(tk, [])[:q]:
            picked.append(item)
            seen_ids.add(item["id"])

    if len(picked) < limit:
        rest = sorted(
            (c for c in candidates if c["id"] not in seen_ids),
            key=lambda x: -x["fit_score"],
        )
        picked.extend(rest[: limit - len(picked)])

    order = {"reach": 0, "match": 1, "safe": 2}
    return sorted(picked[:limit], key=lambda x: (order.get(x["tier_key"], 1), -x["fit_score"]))


def build_deterministic_diagnosis(state: WizardState) -> dict[str, Any]:
    """Build complete <25ms deterministic evaluation: balanced programs, risks, grade, budget, timeline."""
    grade_info = compute_german_grade_info(state)
    g_val = float(grade_info["german_grade"]) if grade_info else None
    lisbon_exempt = is_lisbon_or_german_bachelor(state)

    f = _build_db_filter_kwargs(state)
    res = search_programs_page(**f, limit=60, offset=0)
    raw_items = res["items"]
    total_matched = res["total"]
    relaxed_used = False

    # Post-filter strict TOEFL if enabled
    if state.strict_lang_filter and state.lang_test_type == "toefl" and state.toefl_score is not None:
        raw_items = [
            p for p in raw_items if not p.get("toefl_min") or p["toefl_min"] <= state.toefl_score
        ]

    if not raw_items and f["keyword"]:
        res_rel = search_programs_page(keyword=f["keyword"], language=f["language"], limit=36, offset=0)
        raw_items = res_rel["items"]
        total_matched = res_rel["total"]
        relaxed_used = True

    scored_candidates: list[dict[str, Any]] = []
    for p in raw_items:
        warnings: list[str] = []
        # Language warning check
        if state.lang_test_type != "waived_native_degree":
            if state.lang_test_type == "toefl" and state.toefl_score is not None:
                req_toefl = p.get("toefl_min") or (95 if (p.get("ielts_min") or 0) >= 7.0 else (88 if (p.get("ielts_min") or 0) >= 6.5 else None))
                if req_toefl and state.toefl_score < req_toefl:
                    warnings.append(f"要求托福 ≥ {req_toefl}（当前 {state.toefl_score}，建议刷分）")
            elif state.ielts_score is not None and p.get("ielts_min") and state.ielts_score < p["ielts_min"]:
                warnings.append(f"要求雅思 ≥ {p['ielts_min']}（当前 {state.ielts_score}，建议刷分）")

        # Lisbon-aware GRE warning check
        if p.get("gre_policy") == "mandatory":
            is_biz_prog = any(k in f"{p.get('field', '')} {p.get('name', '')}".lower() for k in ("business", "econom", "finance", "manag"))
            if not lisbon_exempt:
                warnings.append("非里斯本公约国强制要求 GRE")
            elif is_biz_prog:
                warnings.append("顶尖商科要求提交 GRE / GMAT")

        # Tuition tag only when non-EU tuition > 0 AND user didn't already expect unlimited/1500 without info
        if state.citizenship == "non_eu" and (p.get("tuition_non_eu_eur") or 0) > 0:
            if state.max_tuition_eur == 0 or (state.max_tuition_eur is not None and p["tuition_non_eu_eur"] > state.max_tuition_eur):
                warnings.append(f"非欧盟学费 {p['tuition_non_eu_eur']} €/学期（超出预期上限）")

        tier_key, tier_label, fit_score = _classify_tier_and_score(p, state, g_val, len(warnings))
        scored_candidates.append(
            {
                **p,
                "tier_key": tier_key,
                "tier_label": tier_label,
                "fit_score": fit_score,
                "match_warnings": warnings,
            }
        )

    enriched_programs = _select_balanced_portfolio(scored_candidates, limit=12)

    # ------------------------------------------------------------------ Risk & Gap Matrix
    risks: list[dict[str, str]] = []
    feasibility = check_intake_feasibility(state)

    # 0. Intake Time-Inversion Red Alert!
    if feasibility["is_inverted"]:
        risks.append(
            {
                "level": "high",
                "title": f"⏰ {state.intake} 入学季时间倒挂红灯预警（距常规截止仅剩约 {max(0, feasibility['weeks_left'])} 周）",
                "detail": (
                    f"根据你当前进度，完成{' + '.join(feasibility['reasons'])}预计至少需要 {feasibility['needed_weeks']} 周，"
                    f"极可能错过 {feasibility['typical_deadline']} 前后的非欧盟网申截止线！强烈建议同步将主力目标顺延至 "
                    f"{feasibility['suggested_intake']}，或仅投递无需 VPD 且截止较晚的直申项目。"
                ),
                "url": "https://www.uni-assist.de/en/how-to-apply/plan-your-application/deadlines-and-processing-time/",
            }
        )

    # 1. Bachelor region & APS / German domestic rules
    if state.bachelor_region == "germany":
        if state.citizenship == "non_eu":
            risks.append(
                {
                    "level": "info",
                    "title": "德国本土本科毕业（留德华德本申硕）专属绿色通道",
                    "detail": "持有德国公立/国家认可高校本科学位免除 APS 审核与 uni-assist VPD，直接走各校德本通道（网申截止通常更晚，如冬季 7月15日）；注意在巴登-符腾堡州若非德国高中毕业（Bildungsausländer）仍需核实是否豁免国际生学费，并提前办理居留卡衔接。",
                    "url": "https://www.daad.de/en/studying-in-germany/requirements/",
                }
            )
        else:
            risks.append(
                {
                    "level": "info",
                    "title": "德本 / 欧盟本土通道（免 APS · 免 VPD · 免国际生学费）",
                    "detail": "你适用德国本土及欧盟学生校内直申通道与原始 1.0–4.0 绩点评估，核心竞争点集中在本科先修模块（ECTS）与受限专业（NC）选拔打分。",
                    "url": "",
                }
            )
    elif state.bachelor_region == "cn_mainland":
        if state.aps_status in ("not_started", "skipped", ""):
            risks.append(
                {
                    "level": "high",
                    "title": "APS 留德人员审核（C-Verfahren）尚未启动",
                    "detail": "中国大陆普通统招本科申请德国硕士强制要求 APS 证书（费用 2,500 元，排队+面谈周期通常 8–12 周）。如弗莱堡大学及所有走 uni-assist VPD 的高校明确要求截止日前必须具备 APS 证书。",
                    "url": "https://www.aps.org.cn/zh/verfahren-und-services-deutschland",
                }
            )
        elif state.aps_status == "in_progress":
            risks.append(
                {
                    "level": "medium",
                    "title": "APS 审核排队中 — 盯紧与 uni-assist VPD 的时间串联",
                    "detail": "若目标院校（如 TUM、TU Dresden、TU Berlin）要求通过 uni-assist 办理 VPD，通常必须在递交 VPD 时就上传 APS 证书，请预留 4–6 周 VPD 审理窗口。",
                    "url": "https://www.uni-assist.de/en/how-to-apply/",
                }
            )
    elif state.bachelor_region == "joint_program":
        if state.joint_mode == "cdhaw_group":
            risks.append(
                {
                    "level": "info",
                    "title": "中德合作办学项目（团体审核 P/S 程序）核查要点",
                    "detail": "中德合办项目学生通常由中方合作院校国际处统一对接 APS 团体审核（免个人面谈），请确认本校送审批次截止日，并备妥中德双方完整成绩单。",
                    "url": "https://www.aps.org.cn/zh/verfahren-und-services-deutschland",
                }
            )
        elif state.joint_mode == "2plus2_overseas":
            risks.append(
                {
                    "level": "medium",
                    "title": "2+2 / 1+3 中外合办：APS 豁免核实、里斯本公约与双校成绩单",
                    "detail": "赴英/美/澳等境外修读 ≥2 年并获外方学位的学生，请尽早向 APS 审核部核实免面谈/豁免证明（Befreiungsbescheinigung）；若外方学位属里斯本公约国可豁免 KIT 等校理工科 GRE，但网申时必须同时提交国内前两年与国外后两年官方成绩单及各自及格分说明。",
                    "url": "https://www.aps.org.cn/zh/verfahren-und-services-deutschland",
                }
            )
        else:
            risks.append(
                {
                    "level": "high",
                    "title": "3+1 / 4+0 中外合办：绝大多数仍需常规 APS 个审",
                    "detail": "以国内授课为主（如 3+1、4+0）或持中方毕业证+学位的合办生，通常仍须参加 APS 常规面谈个审（C-Verfahren），切勿默认按纯海本免 APS 处理。",
                    "url": "https://www.aps.org.cn/zh/verfahren-und-services-deutschland",
                }
            )
    elif state.bachelor_region == "overseas":
        risks.append(
            {
                "level": "info",
                "title": "纯海外本科学历：免 APS 审核 &《里斯本承认公约》GRE 豁免",
                "detail": "全程境外本科免除中国 APS 审核；若本科学位国签署了《里斯本承认公约》（英/美/澳/加/欧等），申请 KIT、RWTH 等理工项目自动豁免非公约国强制 GRE（仍需准备详细课程描述 Module Handbook）。",
                "url": "https://www.daad.de/en/studying-in-germany/requirements/",
            }
        )

    # 2. Cross-Major & Core ECTS Pillar Gap Check!
    if state.degree_fit == "cross":
        risks.append(
            {
                "level": "high",
                "title": "⚠️ 跨大类转专业高危预警（德国硕士严守同源连续性 Konsekutiver Master）",
                "detail": "德国公立高校绝大多数传统硕士要求本科具备 60–120 ECTS 同专业核心学分，科研、实习或网课证书无法抵扣缺失学分！系统已自动将传统严卡项目降级为高危冲刺，建议优先关注标注「跨申友好」的交叉学科（如 Applied Data Science / Digital Humanities / Management & Technology）。",
                "url": "https://www.daad.de/en/studying-in-germany/requirements/",
            }
        )
    else:
        # Check critical pillars for selected subjects if user interacted or left critical ones unchecked
        missing_crit_labels: list[str] = []
        for sid in state.subject_ids:
            cat = CATEGORY_MAP.get(sid)
            if not cat:
                continue
            for pil in cat.get("core_pillars", []):
                if pil.get("critical") and state.completed_pillars and pil["id"] not in state.completed_pillars:
                    missing_crit_labels.append(pil["label"])

        is_humanities_or_soc = any(sid in ("humanities", "soc_law", "arch_art") for sid in state.subject_ids)
        if missing_crit_labels:
            risks.append(
                {
                    "level": "high",
                    "title": f"核心先修模块缺口预警：{missing_crit_labels[0]}",
                    "detail": f"你未勾选关键先修模块（{'；'.join(missing_crit_labels[:3])}）。德国名校（如 TUM / KIT / TU Dresden / Mannheim）做形式审查与匹配度打分时，缺失上述模块极易触发直接拒信，建议在毕业前选修补齐或避开严卡该模块的学校。",
                    "url": "https://www.daad.de/en/studying-in-germany/requirements/",
                }
            )
        elif is_humanities_or_soc:
            risks.append(
                {
                    "level": "medium",
                    "title": "文社科 / 传媒 / 法政 / 艺术类特别材料要求（Writing Sample & C1 语言）",
                    "detail": "德国综合大学英语文社科普遍看重英语学术写作（常要求 IELTS 7.0 / C1），不少项目要求提交 2,000–5,000 词英文学术写作样本（Writing Sample / Exposé）；艺术建筑类需备妥作品集（Portfolio）。",
                    "url": "https://www.daad.de/en/studying-in-germany/requirements/",
                }
            )
        else:
            risks.append(
                {
                    "level": "medium",
                    "title": "先修课模块描述（Modulhandbuch）准备提示",
                    "detail": "德国高校高度看重理论基础、数理与核心课 ECTS 对齐，请提前准备包含学时、学分与详细教学大纲的英文课程描述（Module Handbook）。",
                    "url": "https://www.daad.de/en/studying-in-germany/requirements/",
                }
            )

    # 3. Grade / Language reminders
    if g_val is not None and g_val > 2.5:
        risks.append(
            {
                "level": "medium",
                "title": f"当前德国分 {g_val:.1f}（高于 2.5 常规受限线）选校策略建议",
                "detail": "热门受限录取（NC）项目常以 2.5 为初筛线；下方已自动为你配比非受限录取（zulassungsfrei / non-NC）及综合打分制稳妥保底项目。",
                "url": "",
            }
        )
    elif state.grade_score is None:
        risks.append(
            {
                "level": "info",
                "title": "均分项已跳过 — 建议核实是否优于德国分 2.5",
                "detail": "德国多数英语硕士常规资格线为 ≤ 2.5（国内 100/60 制下对应均分 ≥ 80 分；英制 40 及格下约 ≥ 60 分）。",
                "url": "",
            }
        )

    if state.lang_test_type == "preparing" or (
        state.lang_status in ("preparing", "skipped", "")
        and state.ielts_score is None
        and state.toefl_score is None
        and state.lang_test_type not in ("waived_native_degree", "german_c1")
    ):
        risks.append(
            {
                "level": "medium",
                "title": "语言标化成绩待出分",
                "detail": "大部分德国英语硕士要求 IELTS 6.5 / TOEFL 88–90（部分顶尖校与文社科要求 IELTS 7.0 / TOEFL 95+），且多数学校不接受网申截止后补交语言成绩。",
                "url": "",
            }
        )

    if relaxed_used:
        risks.append(
            {
                "level": "info",
                "title": "严格筛选条件下暂无完全重合项目，已自动放宽入学季/学费展示相近候选",
                "detail": "例如不少德国硕士仅在冬季学期（WS）招生；下方为你展示了同专业方向最接近的官方项目供参考。",
                "url": "",
            }
        )

    # Budget & Timeline
    ba = tools.calc_blocked_account(12)
    has_aps_done = state.bachelor_region not in ("cn_mainland", "joint_program") or state.aps_status == "passed" or state.joint_mode in ("cdhaw_group", "2plus2_overseas")
    has_lang_done = (
        state.ielts_score is not None
        or state.toefl_score is not None
        or state.lang_test_type in ("waived_native_degree", "german_c1")
        or state.lang_status in ("ready", "waived")
    )
    top_ids = [p["id"] for p in enriched_programs[:4]]
    timeline = tools.build_timeline(
        intake=state.intake or "WS2027",
        program_ids=top_ids,
        has_aps=has_aps_done,
        has_language_score=has_lang_done,
    )

    # Sync back to structured ApplicantProfile dict
    subj_labels = [CATEGORY_MAP[s]["label"] for s in state.subject_ids if s in CATEGORY_MAP]
    if state.custom_subject:
        subj_labels.append(state.custom_subject)
    fit_map = {"same": "本专业直申", "related": "相近交叉专业", "cross": "跨大类转专业"}
    lang_desc = (
        f"IELTS {state.ielts_score}"
        if state.lang_test_type == "ielts" and state.ielts_score
        else f"TOEFL {state.toefl_score}"
        if state.lang_test_type == "toefl" and state.toefl_score
        else "英语母语国学位免语言 (MOI)"
        if state.lang_test_type == "waived_native_degree"
        else "德语 C1 (TestDaF/DSH)"
        if state.lang_test_type == "german_c1"
        else (state.lang_status or "待考")
    )
    pillar_labels = []
    for sid in state.subject_ids:
        for pil in CATEGORY_MAP.get(sid, {}).get("core_pillars", []):
            if pil["id"] in state.completed_pillars:
                pillar_labels.append(pil["label"])

    synced_profile = {
        "citizenship": "非欧盟国际学生" if state.citizenship == "non_eu" else "欧盟/德国本土身份",
        "bachelor_background": state.bachelor_region + (f" ({state.joint_mode})" if state.joint_mode else ""),
        "major": (" / ".join(subj_labels) or "未指定") + f"（{fit_map.get(state.degree_fit, '本专业')}）",
        "gpa_score": (
            f"德国绩点 {g_val}"
            if state.grade_scale_mode == "german_native" and g_val is not None
            else f"{state.grade_score}/{state.grade_max} (德国分 {g_val})"
            if g_val is not None
            else "暂未填"
        ),
        "german_grade": g_val,
        "language_score": lang_desc,
        "aps_status": "免 APS" if state.bachelor_region in ("germany", "overseas", "hk_mo_tw") else (state.aps_status or "待办"),
        "target_intake": state.intake,
        "core_courses_ects": "；".join(pillar_labels) if pillar_labels else "",
        "budget_note": (
            "免非欧盟学费身份"
            if state.citizenship != "non_eu"
            else "仅免学费 (0€)"
            if state.max_tuition_eur == 0
            else f"≤ {state.max_tuition_eur} €/学期"
            if state.max_tuition_eur is not None
            else "预算不限"
        ),
    }

    return {
        "total_matched": total_matched,
        "relaxed_used": relaxed_used,
        "german_grade": grade_info,
        "intake_feasibility": feasibility,
        "blocked_account": ba,
        "matched_programs": enriched_programs,
        "risks": risks,
        "timeline": timeline,
        "synced_profile": synced_profile,
    }


async def stream_wizard_evaluation(
    state: WizardState,
    rc: RuntimeConfig,
    workspace_id: str = "",
) -> AsyncIterator[StreamEvent]:
    """Yield instant `<25ms` deterministic `diagnosis` first, then stream AI CRAG deep commentary if API key is ready."""
    t0 = time.perf_counter()
    node_spans: list[NodeSpan] = []
    det = await asyncio.to_thread(build_deterministic_diagnosis, state)
    det_ms = round((time.perf_counter() - t0) * 1000, 1)
    node_spans.append(NodeSpan("deterministic_diagnosis", "router", 0.0, det_ms, detail=f"matched={det['total_matched']}"))
    yield StreamEvent("profile_update", content=det["synced_profile"])
    yield StreamEvent("diagnosis", content=det)

    if not rc.has_llm_key:
        yield StreamEvent(
            "status",
            name="ai_skipped",
            content="💡 已生成毫秒级确定性选校清单、时间倒挂核查与完整时间轴（配置右上角 API Key 后可解锁 AI 顾问深度点评与实时网页解读）",
        )
        yield StreamEvent("done", content="")
        return

    spans: list[ToolSpan] = []
    citations: list[dict] = []

    kw = build_combined_keyword(state) or "Master admission requirements"
    yield StreamEvent("status", name="crag_retrieve", content="🔍 正在交叉核验学校官网原文库与录取细则…")
    ts = time.perf_counter()
    top_uni = det["matched_programs"][0]["university"] if det["matched_programs"] else None
    hits = await asyncio.to_thread(
        tools.search_knowledge,
        f"{kw} admission deadline ECTS language requirements",
        top_uni if top_uni and any(x in top_uni.lower() for x in ("dresden", "darmstadt", "kit", "freiburg", "munich", "aachen", "stuttgart")) else None,
        5,
        [state.target_extra] if state.target_extra and not URL_RE.search(state.target_extra) else None,
        rc,
    )
    dur_k = round((time.perf_counter() - ts) * 1000, 1)
    spans.append(ToolSpan("search_knowledge", {"query": kw}, dur_k, False, f"{len(hits)} passages"))
    for h in hits:
        if h.get("url"):
            citations.append(h)

    live_block = ""
    url_match = URL_RE.search(state.target_extra or "")
    if url_match:
        target_url = url_match.group(0)
        yield StreamEvent("status", name="inspect_url", content=f"🌐 正在实时解析你提供的官网页面：{target_url}…")
        ts2 = time.perf_counter()
        page_res = await asyncio.to_thread(tools.inspect_official_url, target_url, kw)
        dur_u = round((time.perf_counter() - ts2) * 1000, 1)
        spans.append(ToolSpan("inspect_official_url", {"url": target_url}, dur_u, not page_res.get("ok"), str(page_res)[:200]))
        if page_res.get("ok"):
            live_block = f"\n\n### 用户指定官网实时抓取内容 ({page_res.get('title')})\nURL: {target_url}\n{page_res.get('content', '')[:4500]}"
            citations.insert(
                0,
                {
                    "chunk_id": "live-wizard-url",
                    "title": page_res.get("title") or target_url,
                    "section": "Live Official Webpage",
                    "url": target_url,
                    "university": "指定链接",
                    "score": 1.0,
                    "text": str(page_res.get("content", ""))[:900],
                },
            )

    if citations:
        yield StreamEvent("citations", content=citations[:8])

    yield StreamEvent("status", name="synthesize", content="✍️ AI 顾问正在结合你的背景与专业契合度生成定校策略…")
    prog_brief = "\n".join(
        f"- [{p['tier_label']}] {p['university']} — {p['degree']} {p['name']} | 学费: {p.get('tuition_non_eu_eur')}€ | 入学: {','.join(p.get('intakes') or [])} | 截止: {p.get('deadline_note') or p.get('deadlines')} | 语言: {p.get('language_requirement')} | 链接: {p.get('url')}"
        for p in det["matched_programs"][:10]
    )
    cite_brief = "\n\n".join(
        f"[{i}] {c.get('university') or 'Official'} | {c.get('title')}\nURL: {c.get('url')}\n{c.get('text', '')[:700]}"
        for i, c in enumerate(citations[:6], 1)
    )

    sys_prompt = (
        "你是 DeStudy 德国硕士申请资深规划顾问。系统已通过确定性规则为用户生成了冲刺/主申/保底候选项目卡片、成绩换算与时间轴（已在界面上方展示，切勿重复罗列枯燥大表）。\n"
        "请用简洁、犀利、可执行的中文 Markdown 为用户输出 **《AI 深度定校策略与行动建议》**（控制在 350–600 字以内），聚焦以下三点：\n"
        "1. **冲刺 / 主申 / 稳妥梯度组合点评**：从上方候选项目中点名最值得优先投递的 3–4 个项目，指出各自的先修课模块（ECTS）审查特点、笔试/面试机制或跨专业友好度，引用上方编号来源如 `[1]`。\n"
        "2. **针对用户特殊背景的关键破局建议**：结合用户的本科学制（大陆/合办/海本/德本）、专业契合度及入学季时间余量给出针对性方案。\n"
        "3. **未来 30 天内最优先的 3 个立即行动项**。\n"
        "严禁编造任何未在候选数据或引用原文中出现的截止日期、学费数字或政策。"
    )
    user_prompt = (
        f"## 用户引导画像\n{det['synced_profile']}\n"
        f"入学季可行性核查：{det['intake_feasibility']}\n"
        f"用户附加诉求/学校：{state.target_extra or '无'}\n\n"
        f"## 均衡配比筛选出的候选项目\n{prog_brief or '暂无直接命中项目'}\n\n"
        f"## 官方原文参考证据\n{cite_brief or '无额外段落'}{live_block}"
    )

    llm = get_async_llm(rc)
    messages = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}]
    try:
        stream = await llm.chat.completions.create(
            model=rc.llm_model,
            messages=messages,
            temperature=0.2,
            stream=True,
            stream_options={"include_usage": True},
        )
    except Exception:
        stream = await llm.chat.completions.create(
            model=rc.llm_model,
            messages=messages,
            temperature=0.2,
            stream=True,
        )

    parts: list[str] = []
    p_tok = c_tok = t_tok = 0
    first_tok_ms: float | None = None
    synth_start_ms = round((time.perf_counter() - t0) * 1000, 1)
    async for chunk in stream:
        if getattr(chunk, "usage", None):
            p_tok = getattr(chunk.usage, "prompt_tokens", 0) or 0
            c_tok = getattr(chunk.usage, "completion_tokens", 0) or 0
            t_tok = getattr(chunk.usage, "total_tokens", 0) or (p_tok + c_tok)
        if not getattr(chunk, "choices", None):
            continue
        delta = chunk.choices[0].delta
        if getattr(delta, "content", None):
            if first_tok_ms is None:
                first_tok_ms = round((time.perf_counter() - t0) * 1000, 1)
            parts.append(delta.content)
            yield StreamEvent("token", content=delta.content)

    full_text = "".join(parts)
    total_ms = round((time.perf_counter() - t0) * 1000, 1)
    node_spans.append(
        NodeSpan(
            "wizard_synthesizer",
            "synthesizer",
            synth_start_ms,
            max(0.1, round(total_ms - synth_start_ms, 1)),
            tokens=t_tok or (p_tok + c_tok),
        )
    )
    tr = TurnTrace(
        question=f"[GuidedWizard] {det['synced_profile'].get('major')} ({state.intake})",
        answer=full_text,
        model=rc.llm_model,
        latency_ms=total_ms,
        ttft_ms=first_tok_ms if first_tok_ms is not None else total_ms,
        num_llm_calls=1,
        prompt_tokens=p_tok,
        completion_tokens=c_tok,
        total_tokens=t_tok or (p_tok + c_tok),
        tool_spans=spans,
        node_spans=node_spans,
        grounding_status="verified" if citations else "partial",
        workspace_id=workspace_id,
        engine="guided_wizard",
        meta={"route": "wizard", "matched_count": det["total_matched"], "degree_fit": state.degree_fit},
    )
    append_trace(tr)
    yield StreamEvent("trace", content=tr.to_dict())
    yield StreamEvent("done", content=full_text)
