"""In-process async tool registry & executor for Web / CLI / Multi-Agent Specialists.

Executes `mcp_server.tools` functions + Workspace Memory tools (`update_user_profile`,
`manage_shortlist`) in-process via `asyncio.to_thread` — 0ms subprocess spawn overhead,
zero JSON-RPC pipe serialization cost, and safe concurrent multi-user execution.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from agent.memory import Profile
from mcp_server import tools
from settings import RuntimeConfig

PROFILE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "update_user_profile",
        "description": (
            "Save structured facts the user shares about themselves (major, gpa_score, language_score, "
            "aps_status, target_intake, budget_note, core_courses_ects, research_experience, gre_status, "
            "bachelor_background). Call this whenever the user reveals new personal info."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "updates": {
                    "type": "object",
                    "description": "Structured key/value pairs to merge into ApplicantProfile",
                    "additionalProperties": True,
                }
            },
            "required": ["updates"],
        },
    },
}

SHORTLIST_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "manage_shortlist",
        "description": (
            "Add, update, or remove a German Master's program on the user's persistent ApplicationBoard "
            "(shortlist) with tier classification ('reach', 'match', 'safe') and verification notes."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "update", "remove"],
                    "description": "Operation to perform on the shortlist",
                },
                "program_id": {
                    "type": "string",
                    "description": "Program ID from search_programs (e.g. 'tud-cs', 'kit-cs') or slug",
                },
                "university": {"type": "string"},
                "name": {"type": "string"},
                "tier": {
                    "type": "string",
                    "enum": ["reach", "match", "safe", "undecided"],
                },
                "status": {
                    "type": "string",
                    "enum": [
                        "interested",
                        "preparing",
                        "docs_ready",
                        "ready_for_submit",
                        "submitted",
                        "under_review",
                        "action_required",
                        "admitted",
                        "rejected",
                    ],
                },
                "notes": {"type": "string", "description": "Key admission/deadline/ECTS note"},
            },
            "required": ["action", "program_id"],
        },
    },
}

INPROCESS_OPENAI_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": (
                "Search official German university, DAAD, uni-assist, and APS pages with hybrid retrieval + "
                "reranking (plus DAAD catalog fallback). Queries in English or German work best."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Primary search query (English or German preferred)"},
                    "university": {"type": ["string", "null"], "description": "Optional university filter, e.g. 'TU Dresden', 'KIT'"},
                    "top_k": {"type": "integer", "default": 5, "description": "Number of passages (1-10)"},
                    "extra_queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional alternate EN/DE phrasings merged into one rerank pass",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_official_url",
            "description": (
                "Fetch and parse any public official German university / DAAD / uni-assist webpage or PDF live. "
                "Use when the user provides a URL or when checking detailed requirements on a program URL."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Public http/https URL"},
                    "focus": {"type": ["string", "null"], "description": "Optional topic focus for long pages"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_programs",
            "description": (
                "Filter the SQLite database of 1,611+ English-taught German Master's programs across all fields. "
                "Supports multi-keyword 'A OR B', university, city, WS/SS intake, max_tuition_eur (0 for free), max_ielts, gre_policy."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": ["string", "null"], "description": "Subject/title keyword; separate alternatives with ' OR '"},
                    "university": {"type": ["string", "null"]},
                    "city": {"type": ["string", "null"]},
                    "language": {"type": ["string", "null"], "description": "'English' or 'German'"},
                    "intake": {"type": ["string", "null"], "description": "'WS' or 'SS'"},
                    "max_tuition_eur": {"type": ["integer", "null"], "description": "Max non-EU tuition/semester in EUR (0 = free)"},
                    "max_ielts": {"type": ["number", "null"]},
                    "gre_policy": {"type": ["string", "null"], "description": "'mandatory', 'optional', 'recommended', 'none', or 'no_gre'"},
                    "limit": {"type": "integer", "default": 10},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_program_stats",
            "description": "Return summary statistics of the German Master's program SQLite database.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "convert_grade",
            "description": "Convert a foreign grade (e.g. Chinese 0-100 or GPA 4.0) to the German 1.0-5.0 scale via Modified Bavarian Formula.",
            "parameters": {
                "type": "object",
                "properties": {
                    "score": {"type": "number"},
                    "max_score": {"type": "number", "default": 100},
                    "min_pass": {"type": "number", "default": 60},
                },
                "required": ["score"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calc_blocked_account",
            "description": "Calculate required German student visa blocked account (Sperrkonto) amount.",
            "parameters": {
                "type": "object",
                "properties": {"months": {"type": "integer", "default": 12}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "build_timeline",
            "description": "Build a backwards-planned German Master's application timeline for target intake (e.g. 'WS2027').",
            "parameters": {
                "type": "object",
                "properties": {
                    "intake": {"type": "string", "description": "e.g. 'WS2027' or 'SS2027'"},
                    "program_ids": {"type": ["array", "null"], "items": {"type": "string"}},
                    "has_aps": {"type": "boolean", "default": False},
                    "has_language_score": {"type": "boolean", "default": False},
                },
                "required": ["intake"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "evaluate_ects_alignment",
            "description": (
                "Check undergraduate coursework & Chinese credit-to-ECTS conversion against German Master's "
                "prerequisite module pillars (Theoretical CS, Higher Math, Engineering, Quant/BWL, Humanities)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_field": {"type": "string", "description": "Target Master's discipline, e.g. 'Computer Science'"},
                    "completed_courses": {"type": "string", "description": "Comma-separated courses/credits taken by user"},
                    "program_id": {"type": ["string", "null"]},
                    "university": {"type": ["string", "null"]},
                    "total_graduation_credits": {"type": "number", "default": 160},
                },
                "required": ["target_field"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "build_document_checklist",
            "description": (
                "Build a customized German Master's application document & notarization checklist "
                "(APS/joint-program rules, uni-assist VPD, Module Handbook, Writing Sample, GRE/Language)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "program_id": {"type": ["string", "null"]},
                    "bachelor_region": {
                        "type": "string",
                        "default": "cn_mainland",
                        "description": "'cn_mainland', 'joint_program', 'hk_mo_tw', 'overseas', or 'germany'",
                    },
                    "joint_mode": {"type": "string", "default": ""},
                    "field": {"type": "string", "default": ""},
                },
            },
        },
    },
    PROFILE_TOOL,
    SHORTLIST_TOOL,
]

TOOL_MAP_BY_NAME: dict[str, dict[str, Any]] = {t["function"]["name"]: t for t in INPROCESS_OPENAI_TOOLS}


def get_tools_subset(names: list[str]) -> list[dict[str, Any]]:
    return [TOOL_MAP_BY_NAME[n] for n in names if n in TOOL_MAP_BY_NAME]


def _run_sync_tool(name: str, args: dict[str, Any], cfg: RuntimeConfig | None) -> Any:
    if name == "search_knowledge":
        return tools.search_knowledge(
            query=str(args.get("query", "")),
            university=args.get("university") or None,
            top_k=int(args.get("top_k", 5)),
            extra_queries=args.get("extra_queries") or None,
            cfg=cfg,
        )
    if name == "inspect_official_url":
        return tools.inspect_official_url(url=str(args.get("url", "")), focus=args.get("focus") or None)
    if name == "search_programs":
        return tools.search_programs(
            keyword=args.get("keyword") or None,
            university=args.get("university") or None,
            city=args.get("city") or None,
            language=args.get("language") or None,
            intake=args.get("intake") or None,
            max_tuition_eur=args.get("max_tuition_eur"),
            max_ielts=args.get("max_ielts"),
            gre_policy=args.get("gre_policy") or None,
            limit=max(1, min(int(args.get("limit", 10)), 30)),
        )
    if name == "get_program_stats":
        return tools.get_program_stats()
    if name == "convert_grade":
        return tools.convert_grade(
            score=float(args["score"]),
            max_score=float(args.get("max_score", 100)),
            min_pass=float(args.get("min_pass", 60)),
        )
    if name == "calc_blocked_account":
        return tools.calc_blocked_account(months=int(args.get("months", 12)))
    if name == "build_timeline":
        return tools.build_timeline(
            intake=str(args["intake"]),
            program_ids=args.get("program_ids") or None,
            has_aps=bool(args.get("has_aps", False)),
            has_language_score=bool(args.get("has_language_score", False)),
        )
    if name == "evaluate_ects_alignment":
        return tools.evaluate_ects_alignment(
            target_field=str(args.get("target_field", "Computer Science")),
            completed_courses=str(args.get("completed_courses") or ""),
            program_id=args.get("program_id") or None,
            university=args.get("university") or None,
            total_graduation_credits=float(args.get("total_graduation_credits") or 160.0),
        )
    if name == "build_document_checklist":
        return tools.build_document_checklist(
            program_id=args.get("program_id") or None,
            bachelor_region=str(args.get("bachelor_region") or "cn_mainland"),
            joint_mode=str(args.get("joint_mode") or ""),
            field=str(args.get("field") or ""),
        )
    raise ValueError(f"Unknown tool: {name}")


def apply_shortlist_mutation(profile: Profile, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "add").lower()
    pid = str(args.get("program_id") or "").strip()
    if not pid:
        raise ValueError("program_id is required")

    if action == "remove":
        removed = profile.board.remove(pid)
        profile._flush_disk_if_needed()
        return {"ok": True, "action": "remove", "removed": removed, "board": profile.board.to_list()}

    uni = str(args.get("university") or "")
    pname = str(args.get("name") or "")
    url = str(args.get("url") or "")
    if not (uni and pname):
        db_prog = tools.get_program(pid)
        if db_prog:
            uni = uni or db_prog.get("university", "")
            pname = pname or db_prog.get("name", "")
            url = url or db_prog.get("url", "")

    item = profile.board.upsert(
        pid,
        university=uni,
        name=pname,
        tier=args.get("tier"),
        status=args.get("status"),
        notes=args.get("notes"),
        url=url,
    )
    profile._flush_disk_if_needed()
    return {"ok": True, "action": action, "item": item.model_dump(), "board": profile.board.to_list()}


async def execute_tool_inprocess(
    name: str,
    args: dict[str, Any],
    profile: Profile,
    cfg: RuntimeConfig | None = None,
) -> tuple[str, bool, Any]:
    """Execute a tool in-process, returning `(serialized_json_str, is_error, raw_obj)`."""
    if name == "update_user_profile":
        profile.update(args.get("updates") or {})
        obj = {"ok": True, "profile": profile.data}
        return json.dumps(obj, ensure_ascii=False), False, obj
    if name == "manage_shortlist":
        try:
            obj = await asyncio.to_thread(apply_shortlist_mutation, profile, args)
            return json.dumps(obj, ensure_ascii=False), False, obj
        except Exception as exc:
            err = {"error": str(exc)}
            return json.dumps(err, ensure_ascii=False), True, err
    try:
        raw_obj = await asyncio.to_thread(_run_sync_tool, name, args, cfg)
        return json.dumps(raw_obj, ensure_ascii=False, default=str), False, raw_obj
    except Exception as exc:
        err = {"error": str(exc)}
        return json.dumps(err, ensure_ascii=False), True, err
