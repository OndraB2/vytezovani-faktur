"""Per-document summary for the document list, cached in meta.json.

Rebuilt after extraction, saving a draft and approval; documents from before it existed get
one the first time they are listed.
"""

import logging
import re

from . import registry, storage
from .confidence import HIGH
from .schema import Invoice
from .storage import DocSummary
from .validation import validate_invoice

log = logging.getLogger(__name__)

VERSION = 1


def duplicate_keys(inv: Invoice) -> list[str]:
    """The same supplier (IČO, else DIČ) and the same invoice number — or variable symbol when
    the number is missing: suppliers with a constant VS (a customer number) would collide."""
    supplier = inv.supplier_ico or inv.supplier_dic
    if not supplier:
        return []
    if inv.invoice_number and (number := re.sub(r"[^0-9a-z]", "", inv.invoice_number.casefold())):
        return [f"{supplier}|invoice_number|{number}"]
    if inv.variable_symbol and (vs := inv.variable_symbol.lstrip("0")):
        return [f"{supplier}|variable_symbol|{vs}"]
    return []


def _leaf(data, path: str):
    for p in path.split("."):
        data = data[int(p)] if isinstance(data, list) and p.isdigit() and int(p) < len(data) else \
            data.get(p) if isinstance(data, dict) else None
    return data


def _flags(rep: registry.RegistryReport | None, inv: Invoice) -> list[str]:
    if not registry.is_current(rep, inv):
        return []
    flags = []
    if any(p.status == "ANO" for p in rep.vat):
        flags.append("unreliable_payer")
    if registry.unpublished_fields(rep, inv):
        flags.append("account_not_published")
    if rep.ares_status == "not_found":
        flags.append("ares_not_found")
    return flags


def build(doc_id: str) -> DocSummary | None:
    meta = storage.load_meta(doc_id)
    approved = storage.load_approved(doc_id) if meta.status == "approved" else None
    inv = approved.invoice if approved else storage.load_draft(doc_id)
    if inv is None:
        return None
    rep = storage.load_registry(doc_id)
    issues = validate_invoice(inv) + registry.issues(inv, rep)
    conf, llm = storage.load_confidence(doc_id), storage.load_llm_output(doc_id)
    uncertain = 0
    if conf and llm:
        now, then = inv.model_dump(mode="json"), llm.model_dump(mode="json")
        uncertain = sum(1 for path, c in conf.fields.items()
                        if c.score < HIGH and _leaf(now, path) == _leaf(then, path))
    name = inv.supplier_name or (rep.ares.name if registry.is_current(rep, inv) and rep.ares else None)
    return DocSummary(
        version=VERSION, supplier_name=name, supplier_ico=inv.supplier_ico, invoice_number=inv.invoice_number,
        issue_date=inv.issue_date, total_amount=inv.total_amount, currency=inv.currency,
        errors=sum(i.level == "error" for i in issues), warnings=sum(i.level == "warning" for i in issues),
        confidence=conf.overall if conf else None, uncertain=uncertain, registry_flags=_flags(rep, inv),
        duplicate_keys=duplicate_keys(inv), approved_at=approved.approved_at if approved else None,
    )


def refresh(doc_id: str) -> storage.DocumentMeta:
    try:
        summary = build(doc_id)
    except Exception:  # noqa: BLE001 — the list must keep working with a broken document
        log.exception("doc %s: summary failed", doc_id)
        summary = None
    return storage.update_meta(doc_id, summary=summary)


def ensure(meta: storage.DocumentMeta) -> storage.DocumentMeta:
    """Meta with an up-to-date summary (built once for documents from before summaries)."""
    if meta.status in ("parsed", "approved") and (meta.summary is None or meta.summary.version != VERSION):
        return refresh(meta.id)
    return meta
