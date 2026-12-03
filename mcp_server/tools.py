"""Pure, deterministic & retrieval tool implementations (shared by FastAPI in-process runner & MCP server)."""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache

import yaml

from data_pipeline.programs_db import db_stats, get_program_by_id, query_programs, search_programs_page
from settings import FACTS_PATH, RuntimeConfig


@lru_cache(maxsize=1)
def load_facts() -> dict:
    return yaml.safe_load(FACTS_PATH.read_text(encoding="utf-8"))


def load_programs(limit: int = 100) -> list[dict]:
    return query_programs(limit=limit)


# ---------------------------------------------------------------- knowledge (Tier 1 + Tier 2 fallback)
def search_knowledge(
    query: str,
    university: str | None = None,
    top_k: int = 5,
    extra_queries: list[str] | None = None,
    cfg: RuntimeConfig | None = None,
) -> list[dict]:
    """Tier-1 hybrid chunk search + Tier-2 structured DAAD catalog fallback when uncrawled."""
    from rag.retriever import get_retriever

    k = max(1, min(top_k, 10))
    hits = get_retriever().search(
        query,
        extra_queries=extra_queries,
        top_k=k,
        university=university,
        cfg=cfg,
    )
    out = [h.to_dict(max_chars=1200) for h in hits]

    # Tier-2 fallback: if user asks about a university/program not deeply covered in chunks,
    # enrich low-confidence results with verified DAAD catalog entries from SQLite (1,611 programs)
    top_score = float(out[0]["score"]) if out else 0.0
    if top_score < 0.35 and (university or len(query) >= 3):
        fallback_rows = query_programs(
            keyword=None if university else query,
            university=university,
            limit=3,
        )
        for row in fallback_rows:
            tuition = (
                f"{row['tuition_non_eu_eur']} EUR/semester"
                if row.get("tuition_non_eu_eur") is not None
                else "See official website"
            )
            summary_txt = (
                f"[DAAD/Catalog Overview] {row['university']} — {row['degree']} {row['name']} ({row.get('city', '')})\n"
                f"- Teaching Language: {', '.join(row.get('teaching_language') or [])}\n"
                f"- Intakes: {', '.join(row.get('intakes') or [])} | Deadlines: {row.get('deadline_note') or row.get('deadlines') or 'See link'}\n"
                f"- Non-EU Tuition: {tuition} | Language Requirement: {row.get('language_requirement') or 'See link'}\n"
                f"- Note: Detailed module/ECTS rules for this program are not pre-crawled; inspect its official URL if needed."
            )
            out.append(
                {
                    "chunk_id": f"catalog-{row['id']}",
                    "title": f"{row['university']} — {row['name']} (Catalog)",
                    "section": "Structured Program Catalog (Tier-2 Fallback)",
                    "url": row.get("url", ""),
                    "university": row["university"],
                    "lang": "en",
                    "crawled_at": row.get("verified_at", ""),
                    "score": max(top_score, 0.32),
                    "text": summary_txt,
                }
            )
    return out[: max(k, 6)]


# ---------------------------------------------------------------- live URL (Tier 3)
def inspect_official_url(url: str, focus: str | None = None) -> dict:
    """Safely fetch and parse any official German university / DAAD / uni-assist webpage or PDF."""
    from rag.live_page import fetch_official_page

    return fetch_official_page(url=url, focus=focus)


# ---------------------------------------------------------------- grades
def convert_grade(score: float, max_score: float = 100, min_pass: float = 60) -> dict:
    """Modified Bavarian Formula: N = 1 + 3 * (Nmax - Nd) / (Nmax - Nmin)."""
    if max_score <= min_pass:
        raise ValueError("max_score must be greater than min_pass")
    raw = 1 + 3 * (max_score - score) / (max_score - min_pass)
    german = min(max(raw, 1.0), 5.0)
    german = int(german * 10 + 1e-9) / 10  # German grades are truncated, not rounded
    if german <= 1.5:
        label = "sehr gut (very good)"
    elif german <= 2.5:
        label = "gut (good)"
    elif german <= 3.5:
        label = "befriedigend (satisfactory)"
    elif german <= 4.0:
        label = "ausreichend (sufficient)"
    else:
        label = "nicht bestanden (fail)"
    return {
        "german_grade": german,
        "label": label,
        "formula": f"1 + 3 × ({max_score} − {score}) / ({max_score} − {min_pass}) = {raw:.3f}",
        "note": "German scale: 1.0 best, 4.0 lowest pass. Universities / uni-assist may use their own conversion.",
    }


# ---------------------------------------------------------------- money
def calc_blocked_account(months: int = 12) -> dict:
    ba = load_facts()["blocked_account"]
    return {
        "months": months,
        "monthly_eur": ba["monthly_eur"],
        "total_eur": ba["monthly_eur"] * months,
        "as_of": ba["as_of"],
        "source": ba["source"],
        "note": ba["note"].strip(),
    }


# ---------------------------------------------------------------- programs (SQLite)
def search_programs(
    keyword: str | None = None,
    university: str | None = None,
    city: str | None = None,
    language: str | None = None,
    intake: str | None = None,
    max_tuition_eur: int | None = None,
    max_ielts: float | None = None,
    gre_policy: str | None = None,
    limit: int = 15,
) -> list[dict]:
    """Filter the SQLite German Master's program database (1,600+ DAAD + official pages)."""
    return query_programs(
        keyword=keyword,
        university=university,
        city=city,
        language=language,
        intake=intake,
        max_tuition_eur=max_tuition_eur,
        max_ielts=max_ielts,
        gre_policy=gre_policy,
        limit=limit,
    )


def search_programs_paginated(
    keyword: str | None = None,
    university: str | None = None,
    city: str | None = None,
    language: str | None = None,
    intake: str | None = None,
    max_tuition_eur: int | None = None,
    max_ielts: float | None = None,
    gre_policy: str | None = None,
    source_type: str | None = None,
    limit: int = 24,
    offset: int = 0,
) -> dict:
    return search_programs_page(
        keyword=keyword,
        university=university,
        city=city,
        language=language,
        intake=intake,
        max_tuition_eur=max_tuition_eur,
        max_ielts=max_ielts,
        gre_policy=gre_policy,
        source_type=source_type,
        limit=limit,
        offset=offset,
    )


def get_program(program_id: str) -> dict | None:
    return get_program_by_id(program_id)


def get_program_stats() -> dict:
    return db_stats()


# ---------------------------------------------------------------- timeline
def _intake_start(intake: str) -> date:
    """'WS2027' -> 2027-10-01, 'SS2027' -> 2027-04-01."""
    intake = intake.upper().replace(" ", "")
    year = int(intake[-4:])
    return date(year, 10, 1) if intake.startswith("WS") else date(year, 4, 1)


def _parse_deadline(s: str, intake_start: date) -> date | None:
    """Program deadlines are stored as 'MM-DD' relative to the intake year."""
    try:
        m, d = map(int, s.split("-"))
    except (ValueError, AttributeError):
        return None
    dl = date(intake_start.year, m, d)
    return dl if dl < intake_start else date(intake_start.year - 1, m, d)


def build_timeline(
    intake: str,
    program_ids: list[str] | None = None,
    has_aps: bool = False,
    has_language_score: bool = False,
    today: date | None = None,
) -> dict:
    today = today or date.today()
    start = _intake_start(intake)
    w = load_facts()["durations_weeks"]

    deadlines = []
    for pid in program_ids or []:
        p = get_program(pid)
        if not p:
            continue
        dl_str = (p.get("deadlines") or {}).get(intake[:2].upper())
        dl = _parse_deadline(dl_str, start) if dl_str else None
        if dl:
            deadlines.append({"program": f"{p['university']} – {p['name']}", "deadline": dl, "note": p.get("deadline_note", "")})
    deadlines.sort(key=lambda d: d["deadline"])
    first_deadline = deadlines[0]["deadline"] if deadlines else start - timedelta(weeks=22)

    m: list[dict] = []

    def add(when: date, task: str, why: str = ""):
        m.append({"date": when, "task": task, "why": why})

    apply_ready = first_deadline - timedelta(weeks=w["uni_assist_vpd"] + 2)
    if not has_aps:
        add(apply_ready - timedelta(weeks=w["aps"]), "提交 APS 审核材料", "大多数中国学生申请德国大学前必须持有 APS 证书；处理时间较长")
    if not has_language_score:
        add(apply_ready - timedelta(weeks=w["language_test"]), "报名并参加语言考试（IELTS/TOEFL 或德语）", "需在申请前拿到成绩")
    add(apply_ready, "准备申请材料：CV、动机信、成绩单、课程描述、推荐信", "需在 uni-assist/VPD 处理之前准备齐全")
    add(first_deadline - timedelta(weeks=w["uni_assist_vpd"]), "通过 uni-assist / 学校门户提交申请（如需 VPD 请更早提交）", "uni-assist 处理需要数周")
    for d in deadlines:
        add(d["deadline"], f"申请截止：{d['program']}", d["note"])
    admit = first_deadline + timedelta(weeks=8)
    add(admit, "预计收到录取结果（因学校而异）")
    add(admit, f"开通自保金账户（Sperrkonto）并存入资金，约需 {w['blocked_account']} 周")
    add(admit + timedelta(weeks=1), "购买入境医疗保险 / 预约签证", f"签证预约可能需要等待约 {w['visa_appointment']} 周")
    add(admit + timedelta(weeks=1 + w["visa_appointment"]), "递交签证申请", f"处理时间约 {w['visa_processing']} 周")
    add(start - timedelta(weeks=w["housing_search"]), "开始找房（宿舍 Studierendenwerk / WG）")
    add(start - timedelta(weeks=2), "抵达德国，办理注册（Immatrikulation）")
    add(start, f"{intake} 学期开始")

    m.sort(key=lambda x: x["date"])
    for x in m:
        x["status"] = "已过期 ⚠️" if x["date"] < today else ""
        x["date"] = x["date"].isoformat()
    return {
        "intake": intake,
        "semester_start": start.isoformat(),
        "milestones": m,
        "disclaimer": "时间为规划估算，请以学校官网和使馆的最新信息为准。",
    }


# ---------------------------------------------------------------- ECTS & Module Alignment
_ECTS_DISCIPLINE_PILLARS: dict[str, list[dict[str, object]]] = {
    "cs": [
        {
            "pillar": "Theoretical Computer Science (Theoretische Informatik)",
            "typical_min_ects": 12,
            "keywords": ("理论计算机", "自动机", "形式语言", "可计算性", "复杂性", "离散", "逻辑", "automata", "formal", "computability", "complexity", "logic", "discrete"),
            "risk_note": "德国综合理工大学（TUM / KIT / RWTH / TU Dresden）最核心拒信高发区；算法与数据结构通常归入实践计算机而非纯理论计算机。",
        },
        {
            "pillar": "Higher Mathematics & Stochastics (Höhere Mathematik)",
            "typical_min_ects": 20,
            "keywords": ("高等数学", "微积分", "数学分析", "线性代数", "概率", "统计", "数值", "calculus", "analysis", "linear algebra", "probability", "statistics", "numerical"),
            "risk_note": "通常要求覆盖微积分、线性代数与概率统计至少 18–24 ECTS。",
        },
        {
            "pillar": "Practical CS & Software Engineering (Praktische Informatik)",
            "typical_min_ects": 24,
            "keywords": ("程序设计", "编程", "数据结构", "算法", "软件工程", "数据库", "编译", "programming", "data structures", "algorithms", "software", "database", "compiler"),
            "risk_note": "需提供模块手册证明面向对象编程、算法、数据库与软件工程实践。",
        },
        {
            "pillar": "Computer Engineering & Systems (Technische Informatik)",
            "typical_min_ects": 12,
            "keywords": ("计算机组成", "体系结构", "操作系统", "计算机网络", "嵌入式", "数字逻辑", "architecture", "operating system", "network", "digital", "embedded", "hardware"),
            "risk_note": "部分纯软工/信管背景学生容易在组成原理/数字电路模块缺分。",
        },
    ],
    "mech_ee": [
        {
            "pillar": "Engineering Mathematics (Ingenieurmathematik)",
            "typical_min_ects": 20,
            "keywords": ("高等数学", "微积分", "线性代数", "复变", "偏微分", "概率", "calculus", "linear algebra", "differential"),
            "risk_note": "RWTH / TUM / KIT 对高等工程数学与微分方程学分核查极严。",
        },
        {
            "pillar": "Mechanics / Signals / Thermodynamics Core",
            "typical_min_ects": 24,
            "keywords": ("理论力学", "材料力学", "流体", "热力学", "电路", "信号与系统", "电磁场", "自动控制", "mechanics", "thermodynamics", "fluid", "circuit", "signal", "control", "electromagnetics"),
            "risk_note": "需准备加盖公章的中英课程描述核对实验与理论课时。",
        },
    ],
    "biz": [
        {
            "pillar": "Quantitative Methods, Statistics & Econometrics",
            "typical_min_ects": 15,
            "keywords": ("微积分", "线性代数", "概率", "统计", "计量经济", "运筹", "statistics", "econometrics", "quantitative", "mathematics"),
            "risk_note": "曼海姆、LMU、法兰克福等校商科/经济硕士极其看重计量经济学与数理统计 ECTS。",
        },
        {
            "pillar": "Business Administration / Micro & Macroeconomics (BWL / VWL)",
            "typical_min_ects": 30,
            "keywords": ("微观经济", "宏观经济", "会计", "财务", "金融", "管理", "营销", "microeconomics", "macroeconomics", "accounting", "finance", "management"),
            "risk_note": "跨专业申请德国公立商科通常难以满足 30+ ECTS 经管先修门槛。",
        },
    ],
    "humanities": [
        {
            "pillar": "Discipline Core & Empirical/Textual Research Methods",
            "typical_min_ects": 36,
            "keywords": ("研究方法", "学术写作", "语言学", "文学", "传播", "社会学", "政治", "法学", "历史", "哲学", "research methods", "linguistics", "literature", "media", "sociology", "law"),
            "risk_note": "德国文社科重点核查研究方法论学分，且常要求提交英文学术写作样本（Writing Sample）。",
        },
    ],
}


def _infer_discipline_bucket(field_text: str) -> str:
    low = (field_text or "").lower()
    if any(k in low for k in ("mech", "auto", "robot", "electr", "power", "机械", "车辆", "电气", "电子", "自动化", "通信")):
        return "mech_ee"
    if any(k in low for k in ("econ", "business", "finance", "manag", "bwl", "vwl", "商", "经济", "金融", "管理", "会计")):
        return "biz"
    if any(k in low for k in ("ling", "liter", "media", "soci", "polit", "law", "hist", "phil", "art", "文", "传媒", "法", "社科", "语言", "心理")):
        return "humanities"
    return "cs"


def evaluate_ects_alignment(
    target_field: str,
    completed_courses: str = "",
    program_id: str | None = None,
    university: str | None = None,
    total_graduation_credits: float = 160.0,
) -> dict:
    """Evaluate undergraduate course alignment & Chinese-to-ECTS conversion against German Master's module pillars."""
    prog = get_program(program_id) if program_id else None
    if prog is None and university:
        matches = query_programs(keyword=target_field or None, university=university, limit=1)
        prog = matches[0] if matches else None

    effective_field = f"{target_field} {(prog or {}).get('field', '')} {(prog or {}).get('name', '')}".strip()
    bucket = _infer_discipline_bucket(effective_field)
    pillars = _ECTS_DISCIPLINE_PILLARS[bucket]
    factor = round(180.0 / max(total_graduation_credits, 100.0), 3)

    courses_low = (completed_courses or "").lower()
    matched_pillars: list[dict] = []
    risk_pillars: list[dict] = []

    for p in pillars:
        kws: tuple[str, ...] = p["keywords"]  # type: ignore[assignment]
        hits = [kw for kw in kws if kw in courses_low]
        entry = {
            "pillar": p["pillar"],
            "typical_min_ects": p["typical_min_ects"],
            "matched_keywords": hits[:6],
            "risk_note": p["risk_note"],
        }
        if hits:
            matched_pillars.append(entry)
        else:
            risk_pillars.append(entry)

    return {
        "target_program": f"{prog['university']} — {prog['name']}" if prog else (university or target_field),
        "program_url": (prog or {}).get("url", ""),
        "discipline_bucket": bucket,
        "ects_conversion_formula": f"1 中国学分 ≈ {factor} ECTS（按四年制本科毕业总学分 {total_graduation_credits:g} 折算 180 ECTS；若按 240 ECTS 折算则约 ×{round(240.0 / max(total_graduation_credits, 100.0), 2)}，具体以目标高校选拔规程 Zulassungsordnung 为准）",
        "completed_input_provided": bool(courses_low.strip()),
        "covered_pillars": matched_pillars,
        "missing_or_unverified_pillars": risk_pillars,
        "action_advice": (
            "请准备英文版《课程大纲/模块手册（Module Handbook / Course Descriptions）》，明确列出每门课的学时、学分、先修关系与核心教学大纲（尤其是离散数学、形式语言与自动机等理论模块），切勿仅交成绩单名称。"
        ),
    }


# ---------------------------------------------------------------- Personalized Document Checklist
def build_document_checklist(
    program_id: str | None = None,
    bachelor_region: str = "cn_mainland",
    joint_mode: str = "",
    field: str = "",
) -> dict:
    """Generate a structured, program- & background-aware German Master's application document checklist."""
    prog = get_program(program_id) if program_id else None
    portal = (prog or {}).get("portal") or "学校官方网申门户 / uni-assist（请以项目页为准）"
    bucket = _infer_discipline_bucket(f"{field} {(prog or {}).get('field', '')} {(prog or {}).get('name', '')}")

    items: list[dict[str, str]] = [
        {
            "category": "学历与成绩公证",
            "document": "官方中英文成绩单 + 在读证明（或毕业证 & 学位证）及学校官方评分体系说明（Grading Scale / 最低及格分证明）",
            "requirement": "巴伐利亚公式换算必须有官方最低及格分依据；若走 uni-assist 需核实是否要求公证件或学信网电子验证。",
        },
        {
            "category": "先修课核验核心材料",
            "document": "英文课程描述 / 模块手册（Module Handbook / Modulhandbuch）",
            "requirement": "德国高校学分匹配审核核心材料，须包含课程大纲、周学时/总学时及学分说明（建议院系盖章或提供官网可核验链接）。",
        },
        {
            "category": "个人陈述与履历",
            "document": "表格式英文简历（Tabular CV，无缝时间线）+ 针对本项目的动机信（Motivation Letter，通常 1–2 页）",
            "requirement": "德国高校偏好严谨学术风格，避免空泛煽情，重点论证本科先修模块与目标硕士方向的契合度。",
        },
    ]

    # APS / Bachelor region specifics
    if bachelor_region == "cn_mainland":
        items.insert(
            0,
            {
                "category": "法定前置审核 (APS)",
                "document": "APS 留德人员审核部数字/纸质审核证书（C-Verfahren）",
                "requirement": "中国大陆普通统招本科强制要求；部分院校（如弗莱堡大学、uni-assist VPD 院校）要求申请截止日前必须提交。",
            },
        )
    elif bachelor_region == "joint_program":
        if joint_mode == "cdhaw_group":
            aps_doc = "中德合作办学团体审核证明（P/S 程序）+ 中德双校完整成绩单"
            aps_req = "联系中方合作高校国际处确认团体送审批次截止时间。"
        elif joint_mode == "2plus2_overseas":
            aps_doc = "中外双校官方成绩单 & 双边评分标准 + APS 免面谈/豁免证明核实函（Befreiungsbescheinigung）"
            aps_req = "含 2 年以上境外修读并获外方学位的合办生，务必提前向 APS 审核部书面核实豁免资格，切勿漏交前两年国内阶段成绩单。"
        else:
            aps_doc = "APS 个审证书（C-Verfahren）+ 中外合办培养方案说明"
            aps_req = "3+1 / 4+0 国内为主合办生通常仍须参加常规 APS 面谈审核。"
        items.insert(0, {"category": "中外合办审核与双成绩单", "document": aps_doc, "requirement": aps_req})

    # Portal VPD check
    if "uni-assist" in portal.lower() or "vpd" in portal.lower():
        items.append(
            {
                "category": "前置初审 (VPD)",
                "document": "uni-assist VPD（Vorprüfungsdokumentation）预审文件",
                "requirement": "首申费用 75 €，每增申一所 30 €；审理周期约 4–6 周，建议在学校网申截止前至少提前 6 周递交 uni-assist。",
            }
        )

    # Language & GRE
    lang_req = (prog or {}).get("language_requirement") or "英语授课常要求 IELTS 6.5–7.0 / TOEFL 90–95+（以官网为准）"
    items.append({"category": "语言标化证明", "document": "IELTS / TOEFL / 德福 TestDaF 官方有效期内成绩单", "requirement": lang_req})

    if prog and prog.get("gre_policy") in ("mandatory", "recommended", "optional"):
        items.append(
            {
                "category": f"GRE 标化 ({prog['gre_policy']})",
                "document": "GRE General Test 官方送分成绩单",
                "requirement": prog.get("gre_requirement") or "请核对项目官方 ETS 机构代码提前送分。",
            }
        )

    if bucket == "humanities":
        items.append(
            {
                "category": "文社科专项材料",
                "document": "英文学术写作样本（Writing Sample, 2,000–5,000 词）或硕士研究设想（Exposé）",
                "requirement": "德国综合大学英语文社科项目高频要求，通常可节选改写本科毕业论文核心章节。",
            }
        )

    return {
        "program": f"{prog['university']} — {prog['name']}" if prog else "通用德国英语硕士申请清单",
        "portal": portal,
        "deadline_ws": (prog or {}).get("deadline_ws"),
        "deadline_ss": (prog or {}).get("deadline_ss"),
        "url": (prog or {}).get("url", ""),
        "checklist": items,
    }
