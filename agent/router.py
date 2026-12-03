"""<1ms Deterministic Profile-Aware Hybrid Pre-Router + Specialist Detector.

Upgrades in v2.5:
  1. Eliminates hardcoded 'Master Computer Science' search bias — dynamically uses the user's
     profile major (or question subject keywords) when constructing English/German search queries.
  2. Pre-identifies multi-domain specialist combinations (`policy_crag`, `program_match`,
     `planning`, `academic_materials`) so unambiguous multi-tool queries fan out in <1ms
     without waiting on an extra Supervisor LLM round-trip!
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)

GREETING_EXACT = {
    "你好", "您好", "hi", "hello", "hey", "嗨", "哈喽", "在吗",
    "你是谁", "你能做什么", "介绍一下你自己", "谢谢", "感谢", "thanks", "thank you",
}

PROGRAM_MATCH_RE = re.compile(
    r"(均分|绩点|gpa|巴伐利亚|换算|德国分|算分"
    r"|推荐|筛选|找一下|帮我找|有哪些项目|哪些学校|几个项目|多少个项目|项目总数|免学费|0学费|零学费|不要gre|无需gre|不用gre"
    r"|收藏|加入候选|选校清单|看板|冲刺|保底|主申"
    r"|我本科|我目前|我的均分|我有雅思|我有托福|记住我|更新档案)",
    re.I,
)

PLANNING_RE = re.compile(
    r"(自保金|保证金|冻结账户|sperrkonto|bafoeg|bafög"
    r"|时间表|时间线|倒推|规划表|timeline|什么时候开始准备|申请日程|来得及吗)",
    re.I,
)

MATERIALS_RE = re.compile(
    r"(学分匹配|课程匹配|先修课|模块手册|课程描述|modulhandbuch|module handbook|ects折算|学分够不够|差多少学分"
    r"|材料清单|公证|翻译件|动机信|文书|简历|推荐信|writing sample|exposé|motivation letter|checklist)",
    re.I,
)

POLICY_RE = re.compile(
    r"(截止|deadline|bewerbungsfrist|学费|学期费|tuition|semesterbeitrag"
    r"|语言要求|雅思要求|托福要求|德福|ielts|toefl|sprachnachweis"
    r"|gre|gate|笔试|面试|aptitude|aps|审核部|vpd|uni-assist|uniassist)",
    re.I,
)

FOLLOWUP_PRONOUN_RE = re.compile(r"^(那|那么|它|这个项目|这所学校|他们|如果我|那我|顺便问下|还有一个问题)")

DEEP_UNI_ALIASES: list[tuple[str, tuple[str, ...]]] = [
    ("TU Darmstadt", ("tu darmstadt", "tuda", "达姆施塔特", "达姆")),
    ("TU Dresden", ("tu dresden", "tud", "德累斯顿")),
    ("KIT", ("kit", "karlsruhe", "卡尔斯鲁厄", "卡鲁")),
    ("University of Freiburg", ("freiburg", "弗赖堡", "弗莱堡")),
    ("Technical University of Munich (TUM)", ("tum", "tu munich", "munich technical", "慕尼黑工业", "慕工大")),
    ("RWTH Aachen", ("rwth", "aachen", "亚琛")),
    ("University of Stuttgart", ("stuttgart", "斯图加特")),
]

SUBJECT_QUERY_HINTS: list[tuple[tuple[str, ...], str]] = [
    (("计算机", "软件", "computer science", "informatics", "software"), "Computer Science"),
    (("人工智能", "机器学习", "数据科学", "artificial intelligence", "data science", "machine learning"), "Artificial Intelligence Data Science"),
    (("机械", "车辆", "机器人", "自动化", "mechanical", "automotive", "robotics"), "Mechanical Engineering"),
    (("电气", "电子", "通信", "electrical", "electronics", "communications"), "Electrical Engineering"),
    (("商科", "经济", "金融", "管理", "business", "economics", "finance", "management", "bwl", "vwl"), "Economics Business Management"),
    (("文科", "传媒", "语言学", "文学", "社科", "法学", "社会学", "media", "linguistics", "sociology", "law"), "Master Humanities Social Sciences"),
]

POLICY_TOPIC_HINTS: list[tuple[tuple[str, ...], str]] = [
    (("截止", "什么时候申", "开放申请", "deadline", "bewerbungsfrist"), "application deadline Bewerbungsfrist"),
    (("学费", "学期费", "tuition", "studiengebühren", "semesterbeitrag"), "tuition fees non-EU Semesterbeitrag"),
    (("语言", "雅思", "托福", "德福", "ielts", "toefl", "sprach"), "language requirements IELTS TOEFL C1 Sprachnachweis"),
    (("gre", "gate", "笔试", "入学考试", "面试", "entrance exam", "interview"), "GRE GATE entrance exam aptitude interview"),
    (("学分", "课程匹配", "模块手册", "课程描述", "ects", "cp", "module"), "ECTS credit requirements module handbook aptitude"),
    (("aps", "审核部", "留德人员审核"), "APS China Zertifikat Gebühren C-Verfahren"),
    (("vpd", "uni-assist", "uniassist"), "uni-assist VPD Vorprüfungsdokumentation fees processing"),
    (("材料", "公证", "推荐信", "动机信", "documents"), "required application documents portal"),
]


def _resolve_subject_phrase(q_low: str, major_hint: str = "") -> str:
    """Resolve English subject terms from current question first, then user profile major (no CS hardcoding!)."""
    for triggers, en_subj in SUBJECT_QUERY_HINTS:
        if any(t in q_low for t in triggers):
            return f"Master {en_subj}"
    if major_hint:
        m_low = major_hint.lower()
        for triggers, en_subj in SUBJECT_QUERY_HINTS:
            if any(t in m_low for t in triggers):
                return f"Master {en_subj}"
        # Keep clean ASCII tokens if user typed custom English major
        ascii_words = " ".join(re.findall(r"[A-Za-z]{2,}", major_hint))
        if ascii_words:
            return f"Master {ascii_words}"
    return "Master"


@dataclass
class RouteDecision:
    route: str  # "direct" | "crag" | "agent" | "uncertain"
    university: str | None = None
    search_query: str = ""
    by_rule: bool = True
    specialists: list[str] = field(default_factory=list)


def detect_rule_specialists(question: str) -> list[str]:
    """Identify which domain specialists clearly apply to a user message."""
    q = (question or "").strip()
    specs: list[str] = []
    if URL_RE.search(q) or POLICY_RE.search(q):
        specs.append("policy_crag")
    if PROGRAM_MATCH_RE.search(q):
        specs.append("program_match")
    if PLANNING_RE.search(q):
        specs.append("planning")
    if MATERIALS_RE.search(q):
        specs.append("academic_materials")
    return specs


def fast_pre_route(question: str, has_history: bool = False, major_hint: str = "") -> RouteDecision:
    """Attempt deterministic <1ms routing; returns `route='uncertain'` when Coordinator LLM should decide."""
    q = (question or "").strip()
    q_low = q.lower().rstrip("？?！!。.,， ")

    if q_low in GREETING_EXACT:
        return RouteDecision(route="direct", by_rule=True)

    specs = detect_rule_specialists(q)

    # Explicit URL -> agent/specialist orchestration so `inspect_official_url` + other tools can collaborate
    if URL_RE.search(q):
        if "policy_crag" not in specs:
            specs.insert(0, "policy_crag")
        return RouteDecision(route="agent", by_rule=True, specialists=specs)

    # Explicit calculation, DB filtering, timeline, ECTS alignment, checklist, or profile/shortlist update
    if any(s in specs for s in ("program_match", "planning", "academic_materials")):
        matched_unis = [canon for canon, aliases in DEEP_UNI_ALIASES if any(a in q_low for a in aliases)]
        if matched_unis and "policy_crag" not in specs:
            specs.append("policy_crag")
        return RouteDecision(route="agent", by_rule=True, specialists=specs)

    # Multi-university policy comparison -> parallel multi-specialist mode
    matched_unis = [canon for canon, aliases in DEEP_UNI_ALIASES if any(a in q_low for a in aliases)]
    if len(matched_unis) >= 2:
        return RouteDecision(route="agent", by_rule=True, specialists=["policy_crag", "program_match"])

    # Context-dependent pronoun follow-up -> let Coordinator LLM resolve with conversation history
    if has_history and FOLLOWUP_PRONOUN_RE.search(q):
        return RouteDecision(route="uncertain", by_rule=False)

    # Single deep-crawled university + clear policy keyword -> instant <1ms CRAG fast path!
    matched_topics = [en_terms for triggers, en_terms in POLICY_TOPIC_HINTS if any(t in q_low for t in triggers)]
    if len(matched_unis) == 1 and matched_topics:
        uni = matched_unis[0]
        subj_phrase = _resolve_subject_phrase(q_low, major_hint)
        sq = f"{uni} {subj_phrase} {' '.join(matched_topics[:2])}"
        return RouteDecision(route="crag", university=uni, search_query=sq, by_rule=True, specialists=["policy_crag"])

    # General APS / uni-assist / VPD policy question without personal math -> instant CRAG!
    if not matched_unis and any(k in q_low for k in ("aps", "审核部", "uni-assist", "uniassist", "vpd")):
        sq = " ".join(matched_topics) if matched_topics else q
        return RouteDecision(route="crag", university=None, search_query=sq, by_rule=True, specialists=["policy_crag"])

    return RouteDecision(route="uncertain", by_rule=False)
