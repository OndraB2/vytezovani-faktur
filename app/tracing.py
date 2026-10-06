"""Optional LangSmith observability.

Off unless LANGSMITH_TRACING=true and LANGSMITH_API_KEY are set. Tracing sends
invoice text to LangSmith (a cloud service), so by default only runs that
already go to the cloud (OpenAI) are traced; local Ollama runs are traced only
with LANGSMITH_TRACE_LOCAL=true. LANGSMITH_HIDE_CONTENT=true keeps timings,
model and scores but strips inputs/outputs.

On approval, the reviewer's corrections are attached to the extraction run as
feedback (per-field accuracy), which measures how well each model extracts.
"""

import logging
import warnings
from functools import lru_cache
from typing import Any

from .config import settings
from .schema import Invoice

log = logging.getLogger(__name__)

# wrap_openai serializes OpenAI's parsed structured output and pydantic complains; harmless.
warnings.filterwarnings("ignore", message="Pydantic serializer warnings", category=UserWarning)

SCALAR_FIELDS = (
    "supplier_ico", "supplier_dic", "invoice_number", "issue_date", "due_date", "total_amount", "currency",
)


def enabled_for(provider: str) -> bool:
    if not settings.langsmith_enabled:
        return False
    return provider != "ollama" or settings.langsmith_trace_local


@lru_cache(maxsize=1)
def client():
    from langsmith import Client

    hide = settings.langsmith_hide_content
    return Client(
        api_key=settings.langsmith_api_key,
        api_url=settings.langsmith_endpoint,
        hide_inputs=hide,
        hide_outputs=hide,
    )


def trace_context(provider: str, metadata: dict[str, Any]):
    from langsmith import tracing_context

    if not enabled_for(provider):
        # Explicitly off, even if LANGSMITH_TRACING is exported in the shell environment.
        return tracing_context(enabled=False)
    return tracing_context(
        enabled=True,
        client=client(),
        project_name=settings.langsmith_project,
        metadata=metadata,
        tags=[provider],
    )


def current_run_id() -> str | None:
    from langsmith.run_helpers import get_current_run_tree

    rt = get_current_run_tree()
    return str(rt.id) if rt else None


def annotate(metadata: dict[str, Any]) -> None:
    """Attach metadata to the current run (no-op when not tracing)."""
    from langsmith.run_helpers import get_current_run_tree

    rt = get_current_run_tree()
    if rt:
        rt.add_metadata(metadata)


def compare(llm: Invoice, approved: Invoice) -> tuple[float, list[str]]:
    """Share of fields the reviewer left unchanged, and the names of corrected fields."""
    a, b = llm.model_dump(mode="json"), approved.model_dump(mode="json")
    corrected = [f for f in SCALAR_FIELDS if a[f] != b[f]]
    items_a, items_b = a["line_items"], b["line_items"]
    item_fields = ("name", "quantity", "unit_price", "total")
    n_items = max(len(items_a), len(items_b))
    for i in range(n_items):
        ia = items_a[i] if i < len(items_a) else {}
        ib = items_b[i] if i < len(items_b) else {}
        corrected += [f"line_items.{i}.{k}" for k in item_fields if ia.get(k) != ib.get(k)]
    total = len(SCALAR_FIELDS) + n_items * len(item_fields)
    return (total - len(corrected)) / total, corrected


def send_correction_feedback(run_id: str, llm: Invoice, approved: Invoice) -> None:
    """Best-effort: observability must never break approval."""
    if not settings.langsmith_enabled:
        return
    try:
        accuracy, corrected = compare(llm, approved)
        c = client()
        session_id = c.read_project(project_name=settings.langsmith_project).id
        c.create_feedback(
            run_id, key="field_accuracy", score=accuracy, session_id=session_id,
            comment=("Opravená pole: " + ", ".join(corrected)) if corrected else "Bez oprav",
            correction=None if settings.langsmith_hide_content else approved.model_dump(mode="json"),
        )
        c.create_feedback(
            run_id, key="approved_without_changes", score=not corrected, session_id=session_id,
        )
        c.flush()
    except Exception:  # noqa: BLE001
        log.warning("LangSmith feedback failed for run %s", run_id, exc_info=True)
