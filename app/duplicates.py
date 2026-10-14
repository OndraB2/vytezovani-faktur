"""Possible duplicates: another document with the same supplier and invoice number.

Compared through the keys cached in each document's summary, so no other files are read.
Kept apart from validation.py, which must stay free of storage (layout imports validation).
"""

from typing import Literal

from pydantic import BaseModel

from . import storage, summary
from .schema import Invoice
from .validation import Issue

_STATUS = {"parsed": "čeká na kontrolu", "approved": "schváleno", "queued": "ve frontě",
           "processing": "zpracovává se", "failed": "chyba zpracování", "uploaded": "nahráno"}


class Duplicate(BaseModel):
    id: str
    source_filename: str
    status: str
    match: Literal["invoice_number", "variable_symbol"]


def find(doc_id: str, inv: Invoice, org_id: str) -> list[Duplicate]:
    """Documents of the same company only: another company receiving the same invoice is no duplicate."""
    mine = set(summary.duplicate_keys(inv))
    if not mine:
        return []
    out = []
    for m in storage.list_all(org_id):
        if m.id == doc_id:
            continue
        m = summary.ensure(m)
        if m.summary and (common := mine & set(m.summary.duplicate_keys)):
            match = next(iter(common)).split("|")[1]
            out.append(Duplicate(id=m.id, source_filename=m.source_filename, status=m.status, match=match))
    return out


def issues(dups: list[Duplicate]) -> list[Issue]:
    what = {"invoice_number": "stejné číslo faktury", "variable_symbol": "stejný variabilní symbol"}
    return [
        Issue(field=d.match, level="warning",
              message=f"Možná duplicita: {what[d.match]} od tohoto dodavatele má i „{d.source_filename}“ "
                      f"({_STATUS.get(d.status, d.status)})")
        for d in dups
    ]
