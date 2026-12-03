"""Multi-query rewriting: turn a (possibly Chinese) user question into
English + German search queries so both BM25 and dense retrieval hit official pages."""
from __future__ import annotations

from rag.models import get_llm
from rag.providers import create_json_completion_sync
from settings import RuntimeConfig, load_prompt


def rewrite_queries(question: str, n: int = 3, cfg: RuntimeConfig | None = None) -> list[str]:
    rc = cfg or RuntimeConfig.from_overrides()
    data = create_json_completion_sync(
        get_llm(rc),
        model=rc.llm_model,
        temperature=0,
        messages=[
            {"role": "system", "content": load_prompt("query_rewrite").replace("{n}", str(n))},
            {"role": "user", "content": question},
        ],
    )
    return [q for q in data.get("queries", []) if isinstance(q, str) and q.strip()][:n]
