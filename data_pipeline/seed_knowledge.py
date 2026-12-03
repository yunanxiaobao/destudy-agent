"""Build out-of-the-box official knowledge chunks (`data/chunks.jsonl`).

Combines:
  1. Verified curated program guides (`data/programs.yaml`)
  2. LLM-extracted official university pages (`data/extracted_programs.json`)
  3. Authoritative German application / APS / Sperrkonto / uni-assist rules (`data/facts.yaml` + official baseline)
  4. Any raw crawled pages present in `data/raw/*/*.json`

Ensures `git clone` users immediately have a working `data/chunks.jsonl` without
running a slow web crawl first, while seamlessly incorporating full crawled pages when available.
"""
from __future__ import annotations

import json
import yaml

from data_pipeline.chunk import chunk_doc
from settings import CHUNKS_PATH, EXTRACTED_PROGRAMS_PATH, FACTS_PATH, PROGRAMS_PATH, RAW_DIR


OFFICIAL_GENERAL_GUIDES = [
    {
        "id": "guide-aps-china",
        "url": "https://www.aps.org.cn/zh/verfahren-und-services-deutschland",
        "title": "APS 留德人员审核部 — 中国申请人审核程序与费用官方指南",
        "lang": "zh",
        "source_id": "aps-china",
        "category": "general",
        "university": "",
        "program": "",
        "crawled_at": "2026-11-23T00:00:00+00:00",
        "text": (
            "# APS China 一般国内申请人程序 (C-Verfahren)\n\n"
            "## 适用对象与强制性要求 (APS-Zertifikat)\n"
            "凡持有中国大陆高校学历（本科在读或已毕业）准备申请德国大学硕士（Master）的申请人，绝大多数德国高校在申请或注册时均强制要求提交由留德人员审核部（Akademische Prüfstelle, APS）签发的 **APS 审核证书（APS-Zertifikat）**。留德审核部（北京/上海）常规一般国内申请人审核费用（Entgelte / Gebühren）为 **2,500 元人民币**，包含面谈与证书签发；官方并不存在所谓付费第三方“领馆加急绿色通道”。\n\n"
            "## 申请时间点与面谈语言\n"
            "通常修满六个学期（四年制本科大三结束）即可递交 APS 材料并排队预约面谈（Interview）。面谈语言可选择英语或德语（取决于申请英语授课还是德语授课项目），笔试约 20 分钟、口试约 20–25 分钟，重点核实成绩单核心专业课程的真实掌握程度。"
        ),
    },
    {
        "id": "guide-uni-assist-vpd",
        "url": "https://www.uni-assist.de/en/how-to-apply/",
        "title": "uni-assist & VPD (Vorprüfungsdokumentation) Official Application Guide",
        "lang": "en",
        "source_id": "uni-assist",
        "category": "general",
        "university": "",
        "program": "",
        "crawled_at": "2026-11-23T00:00:00+00:00",
        "text": (
            "# Applying via uni-assist and VPD (Vorprüfungsdokumentation)\n\n"
            "## Handling Fees and Processing Time\n"
            "uni-assist evaluates international school and university certificates for over 170 German universities. The standard handling fee (Bearbeitungsgebühr) is **75 EUR for the first desired course of study** in a semester and **30 EUR for each additional course** in the same semester.\n\n"
            "## VPD (Preliminary Review Documentation)\n"
            "Universities such as TUM (Technical University of Munich) or TU Berlin / University of Cologne require a **VPD (Vorprüfungsdokumentation)** from uni-assist in addition to applying on the university's own portal. Processing typically takes **4 to 6 weeks** for Asian/Chinese documents—submit to uni-assist well ahead of the university deadline, and always upload the APS certificate, certified transcripts, grading scale (max grade & minimum passing grade), and graduation/enrollment certificate."
        ),
    },
    {
        "id": "guide-sperrkonto-visa",
        "url": "https://www.daad.de/en/studying-in-germany/plan-your-stay/visa/",
        "title": "DAAD — Student Visa & Blocked Account (Sperrkonto / Finanzierungsnachweis)",
        "lang": "en",
        "source_id": "daad",
        "category": "general",
        "university": "",
        "program": "",
        "crawled_at": "2026-11-23T00:00:00+00:00",
        "text": (
            "# German Student Visa (§16b AufenthG) & Blocked Account (Sperrkonto)\n\n"
            "## Proof of Financial Resources (Finanzierungsnachweis)\n"
            "International non-EU students applying for a German national student visa must prove sufficient living funds, typically via a **Blocked Account (Sperrkonto)**. Following the federal BAföG rate adjustment, applicants must deposit **992 EUR per month**, totaling **11,904 EUR for a 12-month year** (plus provider setup/monthly service fees).\n\n"
            "## Tuition Fees vs Semester Contribution (Semesterbeitrag)\n"
            "Most German public universities charge **0 EUR tuition** for consecutive Master's programs, except public universities in **Baden-Württemberg** (e.g. KIT, University of Freiburg, University of Stuttgart, Heidelberg, Mannheim), which charge **1,500 EUR per semester** for non-EU international students, and **TUM (Technical University of Munich)**, which charges **4,000–6,000 EUR per semester** for non-EU Master's students. Every student additionally pays a mandatory semester contribution (Semesterbeitrag, ~150–400 EUR/semester, often covering Deutschlandsemesterticket public transport)."
        ),
    },
]


def _program_dict_to_doc(p: dict) -> dict:
    uni = p.get("university", "")
    name = p.get("name", "")
    dls = p.get("deadlines") or {}
    ws = p.get("deadline_ws") or dls.get("WS") or "Not specified"
    ss = p.get("deadline_ss") or dls.get("SS") or "Not specified"
    tuition = p.get("tuition_non_eu_eur_per_semester")
    if tuition is None:
        tuition = p.get("tuition_non_eu_eur")
    tuition_txt = f"{tuition} EUR / semester" if tuition is not None else "Check official page"

    body = (
        f"# {uni} — {p.get('degree', 'M.Sc.')} {name}\n\n"
        f"## Application Deadlines (Bewerbungsfrist) & Portal\n"
        f"- Intakes: {', '.join(p.get('intakes') or []) or 'See note'}\n"
        f"- Winter Semester (WS) Deadline: {ws}\n"
        f"- Summer Semester (SS) Deadline: {ss}\n"
        f"- Application Portal: {p.get('portal', '')}\n"
        f"- Deadline Details: {(p.get('deadline_note') or '').strip()}\n\n"
        f"## Tuition Fees, Language & GRE Requirements (Zulassungsvoraussetzungen)\n"
        f"- Non-EU Tuition Fee: {tuition_txt}. {(p.get('semester_fee_note') or '').strip()}\n"
        f"- Teaching Language: {', '.join(p.get('teaching_language') or ['English'])}\n"
        f"- Language Proof (Sprachnachweis): {(p.get('language_requirement') or '').strip()}\n"
        f"- GRE / Entrance Exam Policy: {(p.get('gre_requirement') or p.get('gre_policy') or '').strip()}\n"
        f"- APS Required for China Applicants: {'Yes' if p.get('aps_required', True) else 'No'}\n\n"
        f"## Subject Prerequisites & Selection Notes\n"
        f"{(p.get('notes') or '').strip()}"
    )
    return {
        "id": f"seed-{p['id']}",
        "url": p.get("url", ""),
        "title": f"{uni} — {name} Official Admission Summary",
        "lang": "en",
        "source_id": p["id"],
        "category": "program",
        "university": uni,
        "program": name,
        "crawled_at": str(p.get("verified_at", "2026-11-23")),
        "text": body,
    }


def build_seed_chunks() -> int:
    docs: list[dict] = list(OFFICIAL_GENERAL_GUIDES)

    if PROGRAMS_PATH.exists():
        curated = yaml.safe_load(PROGRAMS_PATH.read_text(encoding="utf-8")).get("programs", [])
        docs.extend(_program_dict_to_doc(p) for p in curated)

    if EXTRACTED_PROGRAMS_PATH.exists():
        extracted = json.loads(EXTRACTED_PROGRAMS_PATH.read_text(encoding="utf-8"))
        curated_ids = {d["source_id"] for d in docs}
        for item in extracted:
            if item["id"] not in curated_ids:
                docs.append(_program_dict_to_doc(item))

    if RAW_DIR.exists():
        for p in sorted(RAW_DIR.glob("*/*.json")):
            try:
                docs.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                continue

    CHUNKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    seen_texts: set[str] = set()
    count = 0
    with CHUNKS_PATH.open("w", encoding="utf-8") as f:
        for doc in docs:
            for c in chunk_doc(doc):
                key = c["text"][:300]
                if key in seen_texts:
                    continue
                seen_texts.add(key)
                f.write(json.dumps(c, ensure_ascii=False) + "\n")
                count += 1
    return count


if __name__ == "__main__":
    n = build_seed_chunks()
    print(f"Built {n} chunks -> {CHUNKS_PATH}")
