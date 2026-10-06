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
REQUIRED_FIELDS = ("invoice_number", "issue_date", "due_date", "total_amount", "currency")
DIC_RE = re.compile(r"^[A-Z]{2}[0-9A-Z]{8,12}$")
CZ_DIC_RE = re.compile(r"^CZ\d{8,10}$")
# Fallback when a row has no VAT rate: standard and reduced rates used across the EU (in %).
EU_VAT_RATES = tuple(Decimal(r) for r in (
    "0", "5", "6", "7", "8", "9", "10", "12", "13", "14", "15", "17", "18", "19",
    "20", "21", "22", "23", "24", "25", "25.5", "27",
))
TOTAL_TOLERANCE = Decimal("1")  # invoice totals are often rounded to whole crowns


class Issue(BaseModel):
    field: str
    level: Literal["error", "warning"]
    message: str


def ico_checksum_ok(ico: str) -> bool:
    if not re.fullmatch(r"\d{8}", ico):
        return False
    s = sum(int(d) * w for d, w in zip(ico[:7], range(8, 1, -1)))
    return (11 - s % 11) % 10 == int(ico[7])


def _is_domestic(inv: Invoice) -> bool:
    if inv.supplier_dic:
        return inv.supplier_dic[:2] in ("CZ", "SK")
    return inv.currency in (None, "CZK")


def _vat_multiplier(rate: Decimal) -> Decimal:
    return 1 + rate / 100


def _row_multipliers(li, doc_rate: Decimal | None) -> list[Decimal]:
    """Row total may be stated without VAT (×1) or with VAT (× 1 + rate)."""
    rate = li.vat_rate if li.vat_rate is not None else doc_rate
    if rate is not None:
        return [Decimal(1), _vat_multiplier(rate)]
    return [_vat_multiplier(r) for r in EU_VAT_RATES]


def _total_candidates(inv: Invoice) -> list[Decimal]:
    """Plausible invoice totals given the row totals (with or without VAT)."""
    rows = [li for li in inv.line_items if li.total is not None]
    plain = sum((li.total for li in rows), Decimal(0))
    candidates = [plain]
    if all(li.vat_rate is not None for li in rows):
        # Row totals without VAT, possibly mixed rates.
        candidates.append(sum((li.total * _vat_multiplier(li.vat_rate) for li in rows), Decimal(0)))
    elif inv.vat_rate is not None:
        candidates.append(plain * _vat_multiplier(inv.vat_rate))
    else:
        candidates += [plain * _vat_multiplier(r) for r in EU_VAT_RATES]
    return candidates


def _check_vat_summary(inv: Invoice, add) -> None:
    """Base + VAT = total, base × rate = VAT, rows add up to the base (or to the total)."""
    if inv.vat_rate is not None and not (inv.vat_rate == 0 or 1 <= inv.vat_rate <= 30):
        add("vat_rate", "warning", "Neobvyklá sazba DPH (zadává se v procentech, např. 21)")
    if inv.subtotal is not None and inv.vat_amount is not None and inv.total_amount is not None:
        if abs(inv.subtotal + inv.vat_amount - inv.total_amount) > TOTAL_TOLERANCE:
            add("total_amount", "warning",
                f"Základ ({inv.subtotal}) + DPH ({inv.vat_amount}) neodpovídá celkové částce")
    if inv.subtotal is not None and inv.vat_rate is not None and inv.vat_amount is not None:
        if abs(inv.subtotal * inv.vat_rate / 100 - inv.vat_amount) > TOTAL_TOLERANCE:
            add("vat_amount", "warning", f"DPH neodpovídá {inv.vat_rate} % ze základu")
    totals = [li.total for li in inv.line_items if li.total is not None]
    if totals and inv.subtotal is not None:
        s = sum(totals, Decimal(0))
        # Row totals may already include VAT, then they add up to the total instead.
        targets = [t for t in (inv.subtotal, inv.total_amount) if t is not None]
        if all(abs(s - t) > TOTAL_TOLERANCE for t in targets):
            add("subtotal", "warning", f"Součet položek ({s}) neodpovídá základu bez DPH")


def validate_invoice(inv: Invoice) -> list[Issue]:
    issues: list[Issue] = []

    def add(field: str, level: str, msg: str) -> None:
        issues.append(Issue(field=field, level=level, message=msg))

    for f in REQUIRED_FIELDS:
        if getattr(inv, f) in (None, ""):
            add(f, "error", "Chybí povinný údaj")
    if not inv.supplier_ico:
        # IČO exists only for Czech/Slovak companies; foreign suppliers legitimately have none.
        if _is_domestic(inv):
            add("supplier_ico", "error", "Chybí povinný údaj")
        else:
            add("supplier_ico", "warning", "Chybí IČO (u zahraničního dodavatele může chybět)")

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
        # 0 < rate < 1 is almost certainly a fraction (0.21) instead of a percentage.
        if li.vat_rate is not None and not (li.vat_rate == 0 or 1 <= li.vat_rate <= 30):
            add(f"{prefix}.vat_rate", "warning", "Neobvyklá sazba DPH (zadává se v procentech, např. 21)")
        if li.quantity is not None and li.unit_price is not None and li.total is not None:
            base = li.quantity * li.unit_price
            # Rounding to cents, possibly of a per-unit price with VAT.
            tol = Decimal("0.01") + abs(li.quantity) * Decimal("0.005")
            if not any(abs(base * m - li.total) <= tol for m in _row_multipliers(li, inv.vat_rate)):
                add(f"{prefix}.total", "warning", "Počet × cena neodpovídá celkové ceně řádku (ani s DPH)")

    _check_vat_summary(inv, add)

    totals = [li.total for li in inv.line_items if li.total is not None]
    if totals and inv.total_amount is not None:
        s = sum(totals, Decimal(0))
        if not any(abs(c - inv.total_amount) <= TOTAL_TOLERANCE for c in _total_candidates(inv)):
            add(
                "total_amount", "warning",
                f"Součet položek ({s}) neodpovídá celkové částce ani po připočtení DPH",
            )

    return issues
