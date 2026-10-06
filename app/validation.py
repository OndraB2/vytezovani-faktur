"""Deterministic business checks. They produce issues for the reviewer; they
never block approval — the human in the loop has the final say."""

import re
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

from .schema import Invoice

ISO_CURRENCIES = {
    "CZK", "EUR", "USD", "GBP", "PLN", "HUF", "CHF", "SEK", "NOK", "DKK",
    "JPY", "CNY", "CAD", "AUD", "RON", "BGN", "UAH",
}
REQUIRED_FIELDS = (
    "supplier_ico", "invoice_number", "issue_date", "due_date", "total_amount", "currency",
)
DIC_RE = re.compile(r"^[A-Z]{2}[0-9A-Z]{8,12}$")
CZ_DIC_RE = re.compile(r"^CZ\d{8,10}$")
TOTAL_TOLERANCE = Decimal("0.05")
# Line items are often listed without VAT; Czech rates (+ common EU ones).
VAT_RATES = (Decimal("0"), Decimal("0.21"), Decimal("0.12"), Decimal("0.15"), Decimal("0.10"))
ROUNDING_TOLERANCE = Decimal("1")  # invoices are often rounded to whole crowns


class Issue(BaseModel):
    field: str
    level: Literal["error", "warning"]
    message: str


def ico_checksum_ok(ico: str) -> bool:
    if not re.fullmatch(r"\d{8}", ico):
        return False
    s = sum(int(d) * w for d, w in zip(ico[:7], range(8, 1, -1)))
    return (11 - s % 11) % 10 == int(ico[7])


def validate_invoice(inv: Invoice) -> list[Issue]:
    issues: list[Issue] = []

    def add(field: str, level: str, msg: str) -> None:
        issues.append(Issue(field=field, level=level, message=msg))

    for f in REQUIRED_FIELDS:
        if getattr(inv, f) in (None, ""):
            add(f, "error", "Chybí povinný údaj")

    if inv.supplier_ico:
        if not re.fullmatch(r"\d{8}", inv.supplier_ico):
            add("supplier_ico", "error", "IČO musí mít přesně 8 číslic")
        elif not ico_checksum_ok(inv.supplier_ico):
            add("supplier_ico", "error", "IČO nemá platný kontrolní součet")

    if inv.supplier_dic:
        dic = inv.supplier_dic
        if not DIC_RE.match(dic):
            add("supplier_dic", "error", "DIČ nemá platný formát (např. CZ12345678)")
        elif dic.startswith("CZ"):
            if not CZ_DIC_RE.match(dic):
                add("supplier_dic", "error", "České DIČ musí být CZ + 8–10 číslic")
            elif inv.supplier_ico and len(dic) == 10 and dic[2:] != inv.supplier_ico:
                add("supplier_dic", "warning", "DIČ neodpovídá IČO (u právnických osob bývá CZ + IČO)")

    if inv.issue_date and inv.due_date and inv.due_date < inv.issue_date:
        add("due_date", "error", "Datum splatnosti je před datem vystavení")

    if inv.currency and inv.currency not in ISO_CURRENCIES:
        add("currency", "warning", f"Neznámý kód měny „{inv.currency}“")

    if inv.total_amount is not None and inv.total_amount <= 0:
        add("total_amount", "warning", "Celková částka není kladná")

    for i, li in enumerate(inv.line_items):
        prefix = f"line_items.{i}"
        if not li.name.strip():
            add(f"{prefix}.name", "warning", "Položka nemá název")
        for key, label in (("quantity", "počet"), ("unit_price", "cena za kus"), ("total", "celková cena")):
            if getattr(li, key) is None:
                add(f"{prefix}.{key}", "warning", f"Chybí {label}")
        if li.quantity is not None and li.unit_price is not None and li.total is not None:
            if abs(li.quantity * li.unit_price - li.total) > TOTAL_TOLERANCE:
                add(f"{prefix}.total", "warning", "Počet × cena neodpovídá celkové ceně řádku")

    totals = [li.total for li in inv.line_items if li.total is not None]
    if totals and inv.total_amount is not None:
        s = sum(totals, Decimal(0))
        if not any(abs(s * (1 + r) - inv.total_amount) <= ROUNDING_TOLERANCE for r in VAT_RATES):
            add(
                "total_amount", "warning",
                f"Součet položek ({s}) neodpovídá celkové částce ani po připočtení DPH",
            )

    return issues
