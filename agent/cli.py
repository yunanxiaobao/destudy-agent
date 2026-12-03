"""Interactive CLI-style Guided Intake Wizard + Targeted Follow-up Command Loop.

Usage:
    python -m agent.cli                    # Default: step-by-step interactive CLI wizard (like Codex/Claude CLI!)
    python -m agent.cli --freechat         # Optional raw LangGraph streaming chat loop
"""
from __future__ import annotations

import argparse
import asyncio
import json

from agent.langgraph_agent import LangGraphDeStudyAgent
from agent.memory import Profile
from agent.wizard_engine import (
    SUBJECT_CATEGORIES,
    WizardState,
    preview_wizard_pool,
    stream_wizard_evaluation,
)
from settings import RuntimeConfig


def _prompt(question: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    val = input(f"► {question}{hint}: ").strip()
    return val if val else default


def run_interactive_intake() -> WizardState:
    st = WizardState()
    print("\n╭──────────────────────────────────────────────────────────────╮")
    print("│  🇩🇪 DeStudy CLI — 德国硕士申请分步交互规划向导 (输入 s 跳过) │")
    print("╰──────────────────────────────────────────────────────────────╯\n")

    # 01 Merged Bachelor Region + Non-EU Citizenship Switch
    b = _prompt(
        "[01] 本科学历体系: [1] 大陆统招  [2] 中外合办(2+2/1+3/3+1/中德)  [3] 港澳台  [4] 纯海本  [5] 德国本土本科",
        "1",
    ).lower()
    bmap = {"1": "cn_mainland", "2": "joint_program", "3": "hk_mo_tw", "4": "overseas", "5": "germany"}
    st.bachelor_region = bmap.get(b, "cn_mainland")
    c = _prompt("     是否属于非欧盟国际生身份（需核算自保金/非欧盟学费）？ [Y/n]", "Y").lower()
    st.citizenship = "eu_de" if c == "n" else "non_eu"
    if st.bachelor_region == "germany":
        st.grade_scale_mode = "german_native"

    if st.bachelor_region == "joint_program":
        jm = _prompt(
            "[02-C] 中外合办模式: [1] 中德团体(CDHAW)  [2] 1+3/2+2境外学位  [3] 3+1/4+0国内为主  [s] 跳过",
            "2",
        ).lower()
        st.joint_mode = {"1": "cdhaw_group", "2": "2plus2_overseas", "3": "3plus1_cn"}.get(jm, "skipped")

    if st.bachelor_region == "cn_mainland" or (st.bachelor_region == "joint_program" and st.joint_mode == "3plus1_cn"):
        aps = _prompt("[02-B] 已取得 APS 审核证书？ [Y] 已拿到  [P] 排队中  [N] 未办理  [s] 跳过", "N").lower()
        st.aps_status = {"y": "passed", "p": "in_progress", "n": "not_started"}.get(aps, "skipped")

    # 03 Subject categories (STEM + Business + Humanities + Social/Law + Arts)
    print("\n可选专业大类（可输入多个编号如 6,7 或直接输入英文关键词）：")
    for cat in SUBJECT_CATEGORIES:
        print(f"  [{cat['key']}] {cat['label']}")
    subj_raw = _prompt("[03] 选择专业方向编号或英文词", "1")
    chosen_ids = []
    custom_words = []
    for part in subj_raw.replace("，", ",").split(","):
        p = part.strip()
        matched = next((c["id"] for c in SUBJECT_CATEGORIES if c["key"] == p), None)
        if matched:
            chosen_ids.append(matched)
        elif p:
            custom_words.append(p)
    st.subject_ids = chosen_ids
    st.custom_subject = " OR ".join(custom_words)
    prev = preview_wizard_pool(st)
    print(f"  ✔ 当前匹配库内项目：{prev['matched_count']} 项\n")

    # 04 Grade
    g = _prompt("[04] 本科百分制均分（如 85，直接回车或输入 s 跳过）", "s").lower()
    if g != "s":
        try:
            st.grade_score = float(g)
            p2 = preview_wizard_pool(st)
            if p2["german_grade"]:
                gg = p2["german_grade"]
                print(f"  ✔ 巴伐利亚换算德国分：{gg['german_grade']} ({gg['label']})\n")
        except ValueError:
            pass

    # 05 Language
    lang = _prompt("[05] 已有雅思分数（如 6.5 / 7.0，备考中直接回车或输入 s 跳过）", "s").lower()
    if lang != "s":
        try:
            st.ielts_score = float(lang)
            st.lang_status = "ready"
        except ValueError:
            st.lang_status = "preparing"
    else:
        st.lang_status = "skipped"

    # 06 GRE
    gre = _prompt("[06] 是否愿意考或已有 GRE？ [Y/N/s(跳过)]", "s").lower()
    st.gre_willing = "yes" if gre == "y" else ("no" if gre == "n" else "skipped")

    # 07 Intake & Tuition
    st.intake = _prompt("[07] 目标入学季 (WS2027 / SS2027 / WS2028)", "WS2027").upper()
    if st.citizenship == "non_eu":
        tui = _prompt("     每学期学费上限: [0] 仅免学费0€  [1500] 含巴符州名校  [s] 不限", "s").lower()
        st.max_tuition_eur = 0 if tui == "0" else (1500 if tui == "1500" else None)

    # 08 Optional URL / University
    extra = _prompt("[08] 可选补充心仪大学或粘贴官网 URL（直接回车开始评估）", "")
    st.target_extra = extra
    return st


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--freechat", action="store_true", help="skip guided wizard and enter open chat")
    args = ap.parse_args()

    rc = RuntimeConfig.from_overrides()
    if not args.freechat:
        st = run_interactive_intake()
        print("\n══════════════════ 正在生成留德定校与防坑评估报告 ══════════════════\n")
        async for ev in stream_wizard_evaluation(st, rc):
            if ev.kind == "diagnosis":
                det = ev.content
                print(f"🎯 数据库精准匹配：{det['total_matched']} 个项目（展示前 {min(6, len(det['matched_programs']))} 项）")
                for p in det["matched_programs"][:6]:
                    tui = "0€ 免学费" if p["tuition_non_eu_eur"] == 0 else f"{p['tuition_non_eu_eur']}€"
                    print(f"  • [{p['tier_label']}] {p['university']} — {p['name']} ({tui})")
                print("\n⚠️ 关键防坑提醒：")
                for r in det["risks"]:
                    print(f"  • [{r['level'].upper()}] {r['title']}：{r['detail'][:90]}...")
                print()
            elif ev.kind == "status":
                print(f"  {ev.content}")
            elif ev.kind == "token":
                print(ev.content, end="", flush=True)
        print("\n\n════════════════════════════════════════════════════════════════════\n")

    if not rc.has_llm_key:
        print("（提示：在 .env 中配置 OPENAI_API_KEY 后可继续进行交互式指令追问）")
        return

    async with LangGraphDeStudyAgent(profile=Profile.load(), use_inprocess_tools=True, fast_route=True, runtime_config=rc) as agent:
        print("已进入定向指令追问模式（输入 URL 或具体问题，输入 exit 退出）：\n")
        while True:
            q = input("> ").strip()
            if q.lower() in ("exit", "quit"):
                break
            if not q:
                continue
            async for ev in agent.chat_stream(q):
                if ev.kind == "status":
                    print(f"  {ev.content}")
                elif ev.kind == "specialist_status" and isinstance(ev.content, dict):
                    st_lbl = ev.content.get("label", ev.name)
                    st_val = ev.content.get("status", "")
                    if st_val == "running":
                        print(f"  🚀 并发启动：{st_lbl}")
                    elif st_val == "degraded":
                        print(f"  ⚠️ 局部降级：{st_lbl} ({ev.content.get('reason', '')})")
                elif ev.kind == "tool_call":
                    print(f"  🔧 {ev.name}({json.dumps(ev.content, ensure_ascii=False)})")
                elif ev.kind == "token":
                    print(ev.content, end="", flush=True)
                elif ev.kind == "grounding_status" and isinstance(ev.content, dict):
                    print(f"\n  [核验状态: {ev.content.get('status')} — {ev.content.get('note', '')}]")
            print("\n")


if __name__ == "__main__":
    asyncio.run(main())
