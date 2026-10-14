"""Compare extraction models on approved invoices.

Ground truth = the reviewer-approved invoice (data/<id>/approved.json). Every
model gets the same stored OCR text, so only the semantic parsing is compared.
OpenAI models receive the extracted text of the invoices — run only on
documents that may be sent to the cloud. LangSmith tracing is disabled.

Only fields the ground truth knows are scored: an approval made before a field existed (its
approved.json lacks the key) and without an entry in benchmark_corrections.json doesn't count
a correct new extraction as wrong.

Usage:
  PYTHONPATH=. .venv/bin/python scripts/benchmark_models.py [--dump DIR] \\
      ollama:qwen2.5:3b openai:gpt-4o-mini openai:gpt-5.4-mini openai:gpt-6-sol
"""

import argparse
import json
import re
import time
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from langsmith import tracing_context

from app import db, storage
from app.confidence import build_report, level, model_probabilities
from app.llm import ExtractionError, GroqProvider, OllamaProvider, OpenAIProvider, postprocess
from app.schema import LIST_FIELDS, ExportEnvelope, Invoice

SCALARS = tuple(f for f in Invoice.model_fields if f not in LIST_FIELDS)
ITEM_KEYS = ("name", "quantity", "unit_price", "vat_rate", "total")
ROUND = Decimal("0.01")
CORRECTIONS = Path(__file__).with_name("benchmark_corrections.json")


def ground_truth() -> list[tuple[str, str, Invoice, set[str]]]:
    """Latest approved version per source file (skipping the generated sample), with the keys it knows."""
    latest: dict[str, tuple] = {}
    for m in storage.list_every():
        if m.status != "approved" or m.source_filename.startswith("sample_invoice"):
            continue
        raw = json.loads(storage.approved_path(m.id).read_text("utf-8"))
        env = ExportEnvelope.model_validate(raw)
        if m.source_filename not in latest or env.approved_at > latest[m.source_filename][0]:
            items = raw["invoice"].get("line_items") or [{}]
            seen = set(raw["invoice"]) | {f"line_items.{k}" for k in items[0]}
            latest[m.source_filename] = (env.approved_at, m.id, env.invoice, seen)
    fixes = json.loads(CORRECTIONS.read_text("utf-8")) if CORRECTIONS.is_file() else {}
    out = []
    for name, (_, doc_id, inv, seen) in sorted(latest.items()):
        fix = fixes.get(name, {})
        top = {k: v for k, v in fix.items() if "." not in k}
        data = inv.model_dump(mode="json") | top
        # "line_items.2.unit_price" or "line_items.*.vat_rate": one value inside the items
        for path, value in fix.items():
            if "." in path:
                name_, index, key = path.split(".")
                for i, row in enumerate(data[name_]):
                    if index in ("*", str(i)):
                        row[key] = value
        out.append((name, doc_id, Invoice.model_validate(data), seen | set(top)))
    return out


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


def score(got: Invoice, truth: Invoice, seen: set[str]) -> dict[str, bool]:
    """Field path -> correct?"""
    res = {f: same(getattr(got, f), getattr(truth, f)) for f in SCALARS if f in seen}
    keys = [k for k in ITEM_KEYS if f"line_items.{k}" in seen or not truth.line_items]
    for i in range(max(len(got.line_items), len(truth.line_items))):
        g = got.line_items[i] if i < len(got.line_items) else None
        t = truth.line_items[i] if i < len(truth.line_items) else None
        for k in keys:
            path = f"line_items.{i}.{k}"
            if g is None or t is None:
                res[path] = False
            elif k == "total":
                res[path] = item_total_ok(g, t)
            else:
                res[path] = same(getattr(g, k), getattr(t, k))
    if "vat_breakdown" in seen:
        # Rows aligned by rate: the order of a recap table carries no meaning.
        got_rows = {r.rate.normalize(): r for r in got.vat_breakdown if r.rate is not None}
        for i, t in enumerate(truth.vat_breakdown):
            g = got_rows.pop(t.rate.normalize(), None) if t.rate is not None else None
            res[f"vat_breakdown.{i}.rate"] = g is not None
            for k in ("base", "vat"):
                res[f"vat_breakdown.{i}.{k}"] = g is not None and same(getattr(g, k), getattr(t, k))
        for rate in got_rows:  # rows the document doesn't have
            res[f"vat_breakdown.+{rate}.rate"] = False
    return res


def field_name(path: str) -> str:
    return re.sub(r"\.(\d+|\+[\d.]+)\.", ".*.", path)


def make(spec: str):
    provider, model = spec.split(":", 1)
    providers = {"ollama": OllamaProvider, "openai": OpenAIProvider, "groq": GroqProvider}
    return providers[provider](model)


def main(specs: list[str], dump: Path | None = None) -> None:
    docs = ground_truth()
    print(f"{len(docs)} schválených faktur: {', '.join(n for n, *_ in docs)}\n", flush=True)
    summary, per_field = [], {}
    for spec in specs:
        p = make(spec)
        n_ok = n_all = flagged_wrong = n_wrong = flagged_right = 0
        secs, failures, perfect = [], 0, 0
        fields: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        print(f"== {spec}", flush=True)
        for name, doc_id, truth, seen in docs:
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
            org_id = storage.load_meta(doc_id).org_id
            org = db.get_org(org_id) if org_id else None
            raw.invoice = postprocess(raw.invoice, md, org.ico if org else None)  # as in production
            if dump:
                out = dump / re.sub(r"[^\w.-]+", "_", spec)
                out.mkdir(parents=True, exist_ok=True)
                (out / f"{name}.json").write_text(raw.content, "utf-8")
            res = score(raw.invoice, truth, seen)
            for f, ok in res.items():
                fields[field_name(f)][0] += ok
                fields[field_name(f)][1] += 1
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
        per_field[spec] = fields
        print(flush=True)

    print("PŘESNOST PO POLÍCH")
    names = sorted({f for fields in per_field.values() for f in fields}, key=lambda f: (f.count("*"), f))
    print(f"{'pole':26}" + "".join(f" {s[-18:]:>18}" for s in specs))
    for f in names:
        cells = []
        for s in specs:
            ok, n = per_field[s].get(f, (0, 0))
            cells.append(f"{ok}/{n} {100 * ok / n:5.1f} %" if n else "—")
        print(f"{f:26}" + "".join(f" {c:>18}" for c in cells))
    print()

    print("SOUHRN")
    print(f"{'model':26} {'přesnost':>9} {'bez chyby':>10} {'Ø čas':>7} {'chyby zachycené jistotou':>26} {'plané poplachy':>15}")
    for spec, ok, tot, perf, nd, fail, secs, fw, nw, fr in summary:
        acc = f"{100 * ok / tot:.1f} %" if tot else "—"
        avg = f"{sum(secs) / len(secs):.1f}s" if secs else "—"
        caught = f"{fw}/{nw}" if nw else "0/0"
        print(f"{spec:26} {acc:>9} {f'{perf}/{nd}':>10} {avg:>7} {caught:>26} {fr:>15}"
              + (f"   ({fail} selhalo)" if fail else ""))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dump", type=Path, help="write each model's raw JSON output here (for diffing runs)")
    ap.add_argument("specs", nargs="*", default=["ollama:qwen2.5:3b", "openai:gpt-4o-mini", "openai:gpt-5.4-mini", "openai:gpt-6-sol"])
    args = ap.parse_args()
    main(args.specs, args.dump)
