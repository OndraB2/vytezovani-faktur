"""Compare extraction models on approved invoices.

Ground truth = the reviewer-approved invoice (data/<id>/approved.json). Every
model gets the same stored OCR text, so only the semantic parsing is compared.
OpenAI models receive the extracted text of the invoices — run only on
documents that may be sent to the cloud. LangSmith tracing is disabled.

Usage:
  PYTHONPATH=. .venv/bin/python scripts/benchmark_models.py \\
      ollama:qwen2.5:3b openai:gpt-4o-mini openai:gpt-5.4-mini openai:gpt-6-sol
"""

import json
import re
import sys
import time
from decimal import Decimal
from pathlib import Path

from langsmith import tracing_context

from app import storage
from app.confidence import build_report, level, model_probabilities
from app.llm import ExtractionError, GroqProvider, OllamaProvider, OpenAIProvider
from app.schema import ExportEnvelope, Invoice

SCALARS = ("supplier_ico", "supplier_dic", "invoice_number", "issue_date", "due_date", "total_amount", "currency")
ITEM_KEYS = ("name", "quantity", "unit_price", "total")  # vat_rate is newer than most approvals
ROUND = Decimal("0.01")
CORRECTIONS = Path(__file__).with_name("benchmark_corrections.json")


def ground_truth() -> list[tuple[str, str, Invoice]]:
    """Latest approved version per source file (skipping the generated sample)."""
    latest: dict[str, tuple] = {}
    for m in storage.list_all():
        if m.status != "approved" or m.source_filename.startswith("sample_invoice"):
            continue
        env = ExportEnvelope.model_validate_json(storage.approved_path(m.id).read_text("utf-8"))
        if m.source_filename not in latest or env.approved_at > latest[m.source_filename][0]:
            latest[m.source_filename] = (env.approved_at, m.id, env.invoice)
    fixes = json.loads(CORRECTIONS.read_text("utf-8")) if CORRECTIONS.is_file() else {}
    return [
        (name, doc_id, inv.model_copy(update=Invoice.model_validate(fixes.get(name, {})).model_dump(include=set(fixes.get(name, {})))))
        for name, (_, doc_id, inv) in sorted(latest.items())
    ]


def norm_text(s) -> str:
    return re.sub(r"[\s\-–—]+", " ", str(s or "")).strip().casefold()


def same(a, b) -> bool:
    if isinstance(a, Decimal) or isinstance(b, Decimal):
        return a is not None and b is not None and abs(Decimal(a) - Decimal(b)) <= ROUND
    return norm_text(a) == norm_text(b)


def item_total_ok(got, truth) -> bool:
    """A row total is right if it is the stated total — with or without VAT."""
    if same(got.total, truth.total):
        return True
    if got.total is None or truth.quantity is None or truth.unit_price is None:
        return False
    base = truth.quantity * truth.unit_price
    rates = [truth.vat_rate] if truth.vat_rate is not None else [Decimal(r) for r in (0, 10, 12, 15, 21, 23)]
    return any(abs(base * (1 + r / 100) - got.total) <= Decimal("0.02") for r in rates)


def score(got: Invoice, truth: Invoice) -> dict[str, bool]:
    """Field path -> correct?"""
    res = {f: same(getattr(got, f), getattr(truth, f)) for f in SCALARS}
    for i in range(max(len(got.line_items), len(truth.line_items))):
        g = got.line_items[i] if i < len(got.line_items) else None
        t = truth.line_items[i] if i < len(truth.line_items) else None
        for k in ITEM_KEYS:
            path = f"line_items.{i}.{k}"
            if g is None or t is None:
                res[path] = False
            elif k == "total":
                res[path] = item_total_ok(g, t)
            else:
                res[path] = same(getattr(g, k), getattr(t, k))
    return res


def make(spec: str):
    provider, model = spec.split(":", 1)
    providers = {"ollama": OllamaProvider, "openai": OpenAIProvider, "groq": GroqProvider}
    return providers[provider](model)


def main(specs: list[str]) -> None:
    docs = ground_truth()
    print(f"{len(docs)} schválených faktur: {', '.join(n for n, _, _ in docs)}\n", flush=True)
    summary = []
    for spec in specs:
        p = make(spec)
        n_ok = n_all = flagged_wrong = n_wrong = flagged_right = 0
        secs, failures, perfect = [], 0, 0
        print(f"== {spec}", flush=True)
        for name, doc_id, truth in docs:
            md = storage.load_markdown(doc_id)
            t0 = time.time()
            try:
                with tracing_context(enabled=False):
                    raw = p.extract(md)
            except ExtractionError as e:
                failures += 1
                print(f"   {name:28} SELHALO: {e}", flush=True)
                continue
            secs.append(time.time() - t0)
            res = score(raw.invoice, truth)
            conf = build_report(raw.invoice, md, model_probabilities(raw.content, raw.logprobs)).fields
            wrong = [f for f, ok in res.items() if not ok]
            for f, ok in res.items():
                flagged = f in conf and level(conf[f].score) != "high"
                if ok:
                    flagged_right += flagged
                else:
                    n_wrong += 1
                    flagged_wrong += flagged or f not in conf  # empty value = reported by validation
            n_ok += len(res) - len(wrong)
            n_all += len(res)
            perfect += not wrong
            print(f"   {name:28} {100 * (len(res) - len(wrong)) / len(res):5.1f} %  {secs[-1]:5.1f}s"
                  f"  chyby: {', '.join(wrong) if wrong else '—'}", flush=True)
        summary.append((spec, n_ok, n_all, perfect, len(docs), failures, secs, flagged_wrong, n_wrong, flagged_right))
        print(flush=True)

    print("SOUHRN")
    print(f"{'model':26} {'přesnost':>9} {'bez chyby':>10} {'Ø čas':>7} {'chyby zachycené jistotou':>26} {'plané poplachy':>15}")
    for spec, ok, tot, perf, nd, fail, secs, fw, nw, fr in summary:
        acc = f"{100 * ok / tot:.1f} %" if tot else "—"
        avg = f"{sum(secs) / len(secs):.1f}s" if secs else "—"
        caught = f"{fw}/{nw}" if nw else "0/0"
        print(f"{spec:26} {acc:>9} {f'{perf}/{nd}':>10} {avg:>7} {caught:>26} {fr:>15}"
              + (f"   ({fail} selhalo)" if fail else ""))


if __name__ == "__main__":
    main(sys.argv[1:] or ["ollama:qwen2.5:3b", "openai:gpt-4o-mini", "openai:gpt-5.4-mini", "openai:gpt-6-sol"])
