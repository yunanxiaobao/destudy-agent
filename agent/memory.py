"""Strongly-typed Workspace Memory (`ApplicantProfile` + `ApplicationBoard`) with
100% backward-compatible `Profile` interface for CLI, tests, and multi-tenant sessions.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from settings import PROFILE_PATH

ShortlistTier = Literal["reach", "match", "safe", "undecided"]
ShortlistStatus = Literal[
    "interested",
    "preparing",
    "docs_ready",
    "ready_for_submit",
    "submitted",
    "under_review",
    "action_required",
    "admitted",
    "rejected",
]
VALID_SHORTLIST_STATUSES: set[str] = {
    "interested",
    "preparing",
    "docs_ready",
    "ready_for_submit",
    "submitted",
    "under_review",
    "action_required",
    "admitted",
    "rejected",
}

# Canonical alias mapping so free-form LLM updates merge cleanly into typed fields
_FIELD_ALIASES: dict[str, str] = {
    "undergrad_major": "major",
    "bachelor_major": "major",
    "field": "major",
    "subject": "major",
    "gpa": "gpa_score",
    "average": "gpa_score",
    "average_score": "gpa_score",
    "score": "gpa_score",
    "ielts": "language_score",
    "toefl": "language_score",
    "testdaf": "language_score",
    "language": "language_score",
    "aps": "aps_status",
    "intake": "target_intake",
    "semester": "target_intake",
    "budget": "budget_note",
    "tuition_limit": "budget_note",
    "courses": "core_courses_ects",
    "ects": "core_courses_ects",
    "modules": "core_courses_ects",
    "research": "research_experience",
    "internship": "research_experience",
    "gre": "gre_status",
    "vorname": "given_name",
    "first_name": "given_name",
    "firstname": "given_name",
    "passport_given_name": "given_name",
    "nachname": "family_name",
    "last_name": "family_name",
    "lastname": "family_name",
    "surname": "family_name",
    "passport_family_name": "family_name",
}


class ApplicantProfile(BaseModel):
    """Canonical typed applicant profile shared across Wizard, Multi-Agent Chat, and Storage."""

    given_name: str = ""
    family_name: str = ""
    citizenship: str = ""
    bachelor_background: str = ""
    major: str = ""
    gpa_score: str = ""
    german_grade: float | None = None
    language_score: str = ""
    gre_status: str = ""
    aps_status: str = ""
    target_intake: str = ""
    budget_note: str = ""
    core_courses_ects: str = ""
    research_experience: str = ""
    target_universities: str = ""
    preferences: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: dict[str, Any] | None) -> "ApplicantProfile":
        if not raw:
            return cls()
        known = set(cls.model_fields.keys()) - {"extra"}
        init_kw: dict[str, Any] = {}
        extra: dict[str, Any] = {}
        for k, v in raw.items():
            if v in (None, ""):
                continue
            if k == "extra" and isinstance(v, dict):
                extra.update({ek: ev for ek, ev in v.items() if ev not in (None, "")})
                continue
            canon = _FIELD_ALIASES.get(str(k).strip().lower(), k)
            if canon == "german_grade":
                try:
                    init_kw["german_grade"] = float(v)
                except (TypeError, ValueError):
                    extra[k] = v
            elif canon in known:
                init_kw[canon] = str(v) if not isinstance(v, str) else v
            else:
                extra[k] = v
        init_kw["extra"] = extra
        return cls(**init_kw)

    def to_flat_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for fname in self.__class__.model_fields:
            if fname == "extra":
                continue
            val = getattr(self, fname)
            if val not in (None, ""):
                out[fname] = val
        for k, v in self.extra.items():
            if v not in (None, "") and k not in out:
                out[k] = v
        return out


class ShortlistItem(BaseModel):
    """One candidate Master's program on the user's cross-session ApplicationBoard."""

    program_id: str
    university: str = ""
    name: str = ""
    label: str = ""
    tier: ShortlistTier = "undecided"
    status: ShortlistStatus = "interested"
    notes: str = ""
    url: str = ""

    def display_label(self) -> str:
        if self.label:
            return self.label
        if self.university and self.name:
            return f"{self.university} - {self.name}"
        return self.name or self.program_id


class ApplicationBoard(BaseModel):
    """Workspace-level candidate shortlist & status tracker synced between Agent and UI."""

    items: list[ShortlistItem] = Field(default_factory=list)

    def upsert(
        self,
        program_id: str,
        *,
        university: str = "",
        name: str = "",
        label: str = "",
        tier: str | None = None,
        status: str | None = None,
        notes: str | None = None,
        url: str = "",
    ) -> ShortlistItem:
        pid = program_id.strip()
        valid_tiers = {"reach", "match", "safe", "undecided"}
        valid_status = VALID_SHORTLIST_STATUSES
        t_val: ShortlistTier = tier if tier in valid_tiers else "undecided"  # type: ignore[assignment]
        s_val: ShortlistStatus = status if status in valid_status else "interested"  # type: ignore[assignment]

        for item in self.items:
            if item.program_id == pid:
                if university:
                    item.university = university
                if name:
                    item.name = name
                if label:
                    item.label = label
                if tier in valid_tiers:
                    item.tier = t_val
                if status in valid_status:
                    item.status = s_val
                if notes is not None and notes != "":
                    item.notes = notes
                if url:
                    item.url = url
                if not item.label and (item.university or item.name):
                    item.label = item.display_label()
                return item

        created = ShortlistItem(
            program_id=pid,
            university=university,
            name=name,
            label=label or (f"{university} - {name}".strip(" -") if (university or name) else pid),
            tier=t_val,
            status=s_val,
            notes=notes or "",
            url=url,
        )
        self.items.append(created)
        return created

    def remove(self, program_id: str) -> bool:
        before = len(self.items)
        self.items = [x for x in self.items if x.program_id != program_id.strip()]
        return len(self.items) < before

    def to_list(self) -> list[dict[str, Any]]:
        return [item.model_dump() for item in self.items]

    def render(self) -> str:
        if not self.items:
            return "(empty shortlist)"
        lines = []
        for it in self.items[:15]:
            note_part = f" | 备注: {it.notes}" if it.notes else ""
            lines.append(
                f"- [{it.tier.upper()} / {it.status}] {it.display_label()} (id={it.program_id}){note_part}"
            )
        return "\n".join(lines)


# Forbidden secret keys that must NEVER enter user profile memory
_FORBIDDEN_MEMORY_KEYS = {
    "llm_api_key",
    "rag_api_key",
    "api_key",
    "openai_api_key",
    "password",
    "secret",
    "portal_password",
    "imap_password",
    "auth_code",
    "credential_secret",
}


@dataclass
class Profile:
    """Session-safe applicant profile + shortlist board wrapper."""

    data: dict[str, Any] = field(default_factory=dict)
    persist_path: Path | None = None
    board: ApplicationBoard = field(default_factory=ApplicationBoard)

    def __post_init__(self) -> None:
        self._sync_typed()

    def _sync_typed(self) -> None:
        clean = {
            k: v
            for k, v in (self.data or {}).items()
            if v not in (None, "") and str(k).lower() not in _FORBIDDEN_MEMORY_KEYS
        }
        self.typed = ApplicantProfile.from_raw(clean)
        # Preserve both canonical typed fields AND caller-supplied keys so legacy callers see exact keys
        merged = self.typed.to_flat_dict()
        for k, v in clean.items():
            if k not in merged:
                merged[k] = v
        self.data = merged

    @classmethod
    def load(cls, path: Path = PROFILE_PATH) -> "Profile":
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                board_raw = raw.pop("_board", []) if isinstance(raw, dict) else []
                board = ApplicationBoard(items=[ShortlistItem(**x) for x in board_raw if isinstance(x, dict)])
                return cls(raw if isinstance(raw, dict) else {}, persist_path=path, board=board)
            except Exception:
                return cls({}, persist_path=path)
        return cls({}, persist_path=path)

    @classmethod
    def from_session(
        cls,
        data: dict[str, Any] | None = None,
        board_items: list[dict[str, Any]] | None = None,
    ) -> "Profile":
        clean = {
            k: v
            for k, v in (data or {}).items()
            if v not in (None, "") and str(k).lower() not in _FORBIDDEN_MEMORY_KEYS
        }
        parsed_items: list[ShortlistItem] = []
        for raw_it in board_items or []:
            if not isinstance(raw_it, dict):
                continue
            pid = str(raw_it.get("program_id") or raw_it.get("id") or "").strip()
            if not pid:
                continue
            parsed_items.append(
                ShortlistItem(
                    program_id=pid,
                    university=str(raw_it.get("university") or ""),
                    name=str(raw_it.get("name") or ""),
                    label=str(raw_it.get("label") or ""),
                    tier=raw_it.get("tier") if raw_it.get("tier") in ("reach", "match", "safe", "undecided") else "undecided",
                    status=raw_it.get("status") if raw_it.get("status") in VALID_SHORTLIST_STATUSES else "interested",
                    notes=str(raw_it.get("notes") or ""),
                    url=str(raw_it.get("url") or ""),
                )
            )
        return cls(clean, persist_path=None, board=ApplicationBoard(items=parsed_items))

    def update(self, updates: dict[str, Any]) -> None:
        filtered = {
            k: v
            for k, v in (updates or {}).items()
            if v not in (None, "") and str(k).lower() not in _FORBIDDEN_MEMORY_KEYS
        }
        self.data.update(filtered)
        self._sync_typed()
        self._flush_disk_if_needed()

    def _flush_disk_if_needed(self) -> None:
        if self.persist_path is not None:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            payload = dict(self.data)
            if self.board.items:
                payload["_board"] = self.board.to_list()
            self.persist_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    def major_hint(self) -> str:
        """Return clean English/Chinese major hint for dynamic routing (replaces hardcoded CS bias)."""
        return (self.typed.major or "").strip()

    def render(self) -> str:
        from automation.vault import SECRET_REDACTOR

        parts: list[str] = []
        if self.data:
            parts.append("\n".join(f"- {k}: {v}" for k, v in self.typed.to_flat_dict().items()))
        else:
            parts.append("(empty – ask for key info when it matters)")
        if self.board.items:
            parts.append("\n### Shortlisted Candidate Programs (ApplicationBoard)\n" + self.board.render())
        return SECRET_REDACTOR.scrub_text("\n".join(parts))
