"""Guided Wizard v2.6 tests: German native grades, UK Honours scale, cross-major tiering,
Lisbon GRE exemption, intake time-inversion guard, dynamic intakes, and balanced portfolio."""
from __future__ import annotations

from datetime import date

from fastapi.testclient import TestClient

from agent.wizard_engine import (
    WizardState,
    _build_db_filter_kwargs,
    build_deterministic_diagnosis,
    check_intake_feasibility,
    compute_german_grade_info,
    compute_upcoming_intakes,
)
from backend.app import app


def test_german_native_grade_direct_entry_skips_bavarian_and_aps():
    st = WizardState(
        bachelor_region="germany",
        citizenship="non_eu",
        subject_ids=["cs"],
        grade_scale_mode="german_native",
        grade_score=1.9,
        grade_max=4.0,
        grade_min_pass=4.0,
        intake="WS2027",
    )
    g = compute_german_grade_info(st)
    assert g["german_grade"] == 1.9
    assert "无需巴伐利亚" in g["formula"]

    det = build_deterministic_diagnosis(st)
    titles = " ".join(r["title"] for r in det["risks"])
    assert "德国本土本科" in titles
    assert "APS 留德人员审核（C-Verfahren）尚未启动" not in titles
    assert det["synced_profile"]["aps_status"] == "免 APS"


def test_uk_honours_scale_uses_40_pass_line():
    # UK 68 (upper 2:1) must NOT be mis-scored as a ~3.4 with a 60 pass line
    st = WizardState(bachelor_region="overseas", grade_scale_mode="uk_honours", grade_score=68, grade_max=80, grade_min_pass=40)
    g = compute_german_grade_info(st)
    assert g["german_grade"] <= 2.0


def test_cross_major_downgrades_top_programs_and_warns():
    base = dict(bachelor_region="cn_mainland", aps_status="passed", subject_ids=["cs"], grade_score=88, intake="WS2028")
    same = build_deterministic_diagnosis(WizardState(**base, degree_fit="same"))
    cross = build_deterministic_diagnosis(WizardState(**base, degree_fit="cross"))

    assert any("跨大类转专业" in r["title"] for r in cross["risks"])
    assert not any("跨大类转专业" in r["title"] for r in same["risks"])
    cross_tiers = {p["tier_key"] for p in cross["matched_programs"]}
    assert "safe" not in cross_tiers  # cross-major never yields a "safe" tier


def test_missing_critical_pillar_raises_ects_gap():
    st = WizardState(
        bachelor_region="cn_mainland",
        aps_status="passed",
        subject_ids=["cs"],
        completed_pillars=["higher_math", "algo_swe"],  # missing theo_cs
        intake="WS2028",
    )
    det = build_deterministic_diagnosis(st)
    assert any("核心先修模块缺口" in r["title"] and "理论计算机" in r["title"] for r in det["risks"])


def test_lisbon_bachelor_not_filtered_by_no_gre():
    cn = WizardState(bachelor_region="cn_mainland", subject_ids=["cs"], gre_willing="no")
    uk = WizardState(bachelor_region="overseas", subject_ids=["cs"], gre_willing="no")
    assert _build_db_filter_kwargs(cn)["gre_policy"] == "no_gre"
    assert _build_db_filter_kwargs(uk)["gre_policy"] is None

    det = build_deterministic_diagnosis(WizardState(bachelor_region="overseas", subject_ids=["cs"], intake="WS2028"))
    all_warn = " ".join(w for p in det["matched_programs"] for w in p["match_warnings"])
    assert "非里斯本公约国强制要求 GRE" not in all_warn


def test_intake_time_inversion_detected():
    today = date(2026, 11, 30)
    tight = WizardState(bachelor_region="cn_mainland", aps_status="not_started", intake="SS2027")
    fc = check_intake_feasibility(tight, today=today)
    assert fc["is_inverted"] is True
    assert fc["suggested_intake"] == "WS2027"

    relaxed = WizardState(bachelor_region="germany", intake="WS2027", lang_test_type="german_c1")
    assert check_intake_feasibility(relaxed, today=today)["is_inverted"] is False


def test_dynamic_upcoming_intakes_from_today():
    intakes = compute_upcoming_intakes(date(2026, 11, 30))
    assert [i["id"] for i in intakes] == ["SS2027", "WS2027", "SS2028", "WS2028"]
    assert sum(1 for i in intakes if i["recommended"]) == 1
    assert next(i for i in intakes if i["recommended"])["id"] == "WS2027"


def test_balanced_portfolio_has_tier_keys_and_fit_scores():
    det = build_deterministic_diagnosis(
        WizardState(bachelor_region="cn_mainland", aps_status="passed", subject_ids=["cs", "ai_ds"], grade_score=85, intake="WS2028")
    )
    progs = det["matched_programs"]
    assert 0 < len(progs) <= 12
    assert all(p["tier_key"] in ("reach", "match", "safe") and isinstance(p["fit_score"], float) for p in progs)
    assert len({p["tier_key"] for p in progs}) >= 2


def test_wizard_api_accepts_new_fields_and_returns_intakes():
    client = TestClient(app)
    meta = client.get("/api/wizard/categories").json()
    assert len(meta["upcoming_intakes"]) == 4
    assert any(c.get("core_pillars") for c in meta["categories"])

    prev = client.post(
        "/api/wizard/preview",
        json={
            "bachelor_region": "germany",
            "subject_ids": ["mech"],
            "degree_fit": "related",
            "grade_scale_mode": "german_native",
            "grade_score": 2.2,
            "lang_test_type": "toefl",
            "toefl_score": 95,
            "intake": "WS2027",
        },
    ).json()
    assert prev["german_grade"]["german_grade"] == 2.2
    assert "intake_feasibility" in prev


def test_strict_ielts_75_and_1500_tuition_recalls_full_pool_and_all_three_tiers():
    """Exact regression test for Overseas CS, GPA 3.333/4.0 (German 1.6), IELTS 7.5 (strict), WS2027, <=1500 EUR."""
    st = WizardState(
        bachelor_region="overseas",
        citizenship="non_eu",
        subject_ids=["cs"],
        degree_fit="same",
        grade_scale_mode="gpa4",
        grade_score=3.333,
        grade_max=4.0,
        grade_min_pass=1.0,
        teaching_lang="English",
        lang_test_type="ielts",
        ielts_score=7.5,
        strict_lang_filter=True,
        gre_willing="yes",
        intake="WS2027",
        max_tuition_eur=1500,
    )
    det = build_deterministic_diagnosis(st)
    assert det["german_grade"]["german_grade"] == 1.6
    # Must recall 50+ CS programs (NOT 2!) and populate all 3 tiers: reach, match, safe
    assert det["total_matched"] >= 50
    tiers = {p["tier_key"] for p in det["matched_programs"]}
    assert tiers == {"reach", "match", "safe"}


def test_superseded_daad_twins_and_phased_out_rwth_excluded():
    from mcp_server import tools

    assert tools.get_program("rwth-cs") is None
    assert tools.get_program("rwth-ds") is not None

    dresden_cs = tools.search_programs(university="Dresden", keyword="Computer Science", limit=20)
    ids = {p["id"] for p in dresden_cs}
    assert "tud-cs" in ids
    assert "daad-10354" not in ids  # duplicate twin suppressed!
