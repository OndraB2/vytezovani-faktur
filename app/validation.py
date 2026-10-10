"""Deterministic business checks. They produce issues for the reviewer; they
never block approval — the human in the loop has the final say."""

import re
from collections import defaultdict
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

from .schema import ACCOUNT_RE, Invoice, account_key, parse_account

ISO_CURRENCIES = {
    "CZK", "EUR", "USD", "GBP", "PLN", "HUF", "CHF", "SEK", "NOK", "DKK",
    "JPY", "CNY", "CAD", "AUD", "RON", "BGN", "UAH",
}
REQUIRED_FIELDS = ("invoice_number", "issue_date", "due_date", "total_amount", "currency")
DIC_RE = re.compile(r"^[A-Z]{2}[0-9A-Z]{8,12}$")
CZ_DIC_RE = re.compile(r"^CZ\d{8,10}$")
IBAN_RE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{10,30}$")
DUZP_MAX_DAYS = 31  # DUZP usually is the issue date or close to it; far apart often means a misread date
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


def account_checksum_ok(prefix: str | None, number: str) -> bool:
    """Czech bank account check digits (mod 11), separately for the prefix and the number."""
    def ok(digits: str, weights: tuple[int, ...]) -> bool:
        return sum(int(d) * w for d, w in zip(digits.zfill(len(weights)), weights)) % 11 == 0

    return (not prefix or ok(prefix, (10, 5, 8, 4, 2, 1))) and ok(number, (6, 3, 7, 9, 10, 5, 8, 4, 2, 1))


def iban_checksum_ok(iban: str) -> bool:
    s = iban[4:] + iban[:4]
    return int("".join(str(int(ch, 36)) for ch in s)) % 97 == 1


def _plausible_rate(rate: Decimal) -> bool:
    # 0 < rate < 1 is almost certainly a fraction (0.21) instead of a percentage.
    return rate == 0 or 1 <= rate <= 30


def _is_domestic(inv: Invoice) -> bool:
    if inv.supplier_dic:
        return inv.supplier_dic[:2] in ("CZ", "SK")
    return inv.currency in (None, "CZK")


def _vat_multiplier(rate: Decimal) -> Decimal:
    return 1 + rate / 100


def _doc_rates(inv: Invoice) -> set[Decimal]:
    """VAT rates the document states: the summary rate and the recap rows."""
    rates = {r.rate for r in inv.vat_breakdown if r.rate is not None}
    if inv.vat_rate is not None:
        rates.add(inv.vat_rate)
    return rates


def _row_multipliers(li, doc_rates: set[Decimal]) -> list[Decimal]:
    """Row total may be stated without VAT (×1) or with VAT (× 1 + rate)."""
    if li.vat_rate is not None:
        return [Decimal(1), _vat_multiplier(li.vat_rate)]
    if doc_rates:
        return [Decimal(1)] + [_vat_multiplier(r) for r in doc_rates]
    return [_vat_multiplier(r) for r in EU_VAT_RATES]


def _total_candidates(inv: Invoice) -> list[Decimal]:
    """Plausible invoice totals given the row totals (with or without VAT)."""
    rows = [li for li in inv.line_items if li.total is not None]
    plain = sum((li.total for li in rows), Decimal(0))
    candidates = [plain]
    if all(li.vat_rate is not None for li in rows):
        # Row totals without VAT, possibly mixed rates.
        candidates.append(sum((li.total * _vat_multiplier(li.vat_rate) for li in rows), Decimal(0)))
    elif rates := _doc_rates(inv):
        candidates += [plain * _vat_multiplier(r) for r in rates]
    else:
        candidates += [plain * _vat_multiplier(r) for r in EU_VAT_RATES]
    # Rows without VAT plus the stated VAT (also covers several rates without per-row rates).
    if vats := [r.vat for r in inv.vat_breakdown if r.vat is not None]:
        candidates.append(plain + sum(vats, Decimal(0)))
    if inv.vat_amount is not None:
        candidates.append(plain + inv.vat_amount)
    return candidates


def _check_vat_summary(inv: Invoice, add) -> None:
    """Base + VAT = total, base × rate = VAT, rows add up to the base (or to the total)."""
    if inv.vat_rate is not None and not _plausible_rate(inv.vat_rate):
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


def _check_vat_breakdown(inv: Invoice, add) -> None:
    """Each recap row (base × rate = VAT), the recap against the summary, and the items per rate."""
    rows = inv.vat_breakdown
    if not rows:
        return
    rates: set[Decimal] = set()
    for i, r in enumerate(rows):
        p = f"vat_breakdown.{i}"
        if r.rate is None:
            add(f"{p}.rate", "warning", "Chybí sazba DPH")
        elif not _plausible_rate(r.rate):
            add(f"{p}.rate", "warning", "Neobvyklá sazba DPH (zadává se v procentech, např. 21)")
        elif r.rate in rates:
            add(f"{p}.rate", "warning", "Sazba je v rekapitulaci uvedena dvakrát")
        else:
            rates.add(r.rate)
        if r.rate is not None and r.base is not None and r.vat is not None \
                and abs(r.base * r.rate / 100 - r.vat) > TOTAL_TOLERANCE:
            add(f"{p}.vat", "warning", f"DPH neodpovídá {r.rate} % ze základu")

    # Sums only when every row has the amount; a half-filled recap would warn about the summary instead.
    base = sum((r.base for r in rows), Decimal(0)) if all(r.base is not None for r in rows) else None
    vat = sum((r.vat for r in rows), Decimal(0)) if all(r.vat is not None for r in rows) else None
    if base is not None and inv.subtotal is not None and abs(base - inv.subtotal) > TOTAL_TOLERANCE:
        add("subtotal", "warning", f"Základ neodpovídá součtu rekapitulace DPH ({base})")
    if vat is not None and inv.vat_amount is not None and abs(vat - inv.vat_amount) > TOTAL_TOLERANCE:
        add("vat_amount", "warning", f"DPH celkem neodpovídá součtu rekapitulace ({vat})")
    if base is not None and vat is not None and inv.total_amount is not None \
            and abs(base + vat - inv.total_amount) > TOTAL_TOLERANCE:
        add("total_amount", "warning", f"Rekapitulace DPH ({base} + {vat}) neodpovídá celkové částce")

    if inv.vat_rate is not None:
        if len(rates) >= 2:
            add("vat_rate", "warning", "Doklad má více sazeb DPH — sazbu nechte prázdnou")
        elif rates and inv.vat_rate not in rates:
            add("vat_rate", "warning", "Sazba neodpovídá rekapitulaci DPH")

    priced = [li for li in inv.line_items if li.total is not None]
    if not rates or not priced or any(li.vat_rate is None for li in priced):
        return
    by_rate: dict[Decimal, Decimal] = defaultdict(Decimal)
    for li in priced:
        by_rate[li.vat_rate] += li.total
    for i, li in enumerate(inv.line_items):
        if li.total is not None and li.vat_rate not in rates:
            add(f"line_items.{i}.vat_rate", "warning", "Sazba není v rekapitulaci DPH")
    for i, r in enumerate(rows):
        if r.rate is not None and r.base is not None:
            s = by_rate.get(r.rate, Decimal(0))
            # Rows without VAT add up to the base, rows with VAT to base + VAT.
            targets = [r.base] + ([r.base + r.vat] if r.vat is not None else [])
            if all(abs(s - t) > TOTAL_TOLERANCE for t in targets):
                add(f"vat_breakdown.{i}.base", "warning",
                    f"Součet položek v sazbě {r.rate} % ({s}) neodpovídá základu")


def _check_dic(field: str, dic: str, ico: str | None, add, level: str) -> None:
    if not DIC_RE.match(dic):
        add(field, level, "DIČ nemá platný formát (např. CZ12345678)")
    elif dic.startswith("CZ"):
        if not CZ_DIC_RE.match(dic):
            add(field, level, "České DIČ musí být CZ + 8–10 číslic")
        elif ico and len(dic) == 10 and dic[2:] != ico:
            add(field, "warning", "DIČ neodpovídá IČO (u právnických osob bývá CZ + IČO)")


def _check_ico(field: str, ico: str, add, level: str) -> None:
    if not re.fullmatch(r"\d{8}", ico):
        add(field, level, "IČO musí mít přesně 8 číslic")
    elif not ico_checksum_ok(ico):
        add(field, level, "IČO nemá platný kontrolní součet")


def _check_payment(inv: Invoice, add) -> None:
    if inv.supplier_bank_account:
        m = ACCOUNT_RE.match(inv.supplier_bank_account)
        if not m:
            add("supplier_bank_account", "warning", "Číslo účtu má tvar [předčíslí-]číslo/kód banky")
        elif not account_checksum_ok(m[1], m[2]):
            add("supplier_bank_account", "warning", "Číslo účtu nemá platný kontrolní součet")
    if inv.supplier_iban:
        iban = inv.supplier_iban
        if not IBAN_RE.match(iban) or not iban_checksum_ok(iban):
            add("supplier_iban", "warning", "IBAN nemá platný formát nebo kontrolní součet")
        elif iban.startswith("CZ") and parse_account(inv.supplier_bank_account) \
                and account_key(iban) != account_key(inv.supplier_bank_account):
            add("supplier_iban", "warning", "IBAN neodpovídá číslu účtu")
    if inv.variable_symbol and not re.fullmatch(r"\d{1,10}", inv.variable_symbol):
        add("variable_symbol", "warning", "Variabilní symbol má nejvýše 10 číslic")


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
        _check_ico("supplier_ico", inv.supplier_ico, add, "error")
    if inv.supplier_dic:
        _check_dic("supplier_dic", inv.supplier_dic, inv.supplier_ico, add, "error")
    # The buyer is informational on a received invoice: problems there are warnings.
    if inv.buyer_ico:
        _check_ico("buyer_ico", inv.buyer_ico, add, "warning")
        if inv.buyer_ico == inv.supplier_ico:
            add("buyer_ico", "warning", "IČO odběratele je stejné jako dodavatele")
    if inv.buyer_dic:
        _check_dic("buyer_dic", inv.buyer_dic, inv.buyer_ico, add, "warning")
    _check_payment(inv, add)

    if inv.issue_date and inv.due_date and inv.due_date < inv.issue_date:
        add("due_date", "error", "Datum splatnosti je před datem vystavení")
    if inv.issue_date and inv.taxable_supply_date \
            and abs((inv.taxable_supply_date - inv.issue_date).days) > DUZP_MAX_DAYS:
        add("taxable_supply_date", "warning", "DUZP je daleko od data vystavení — zkontrolujte")

    if inv.currency and inv.currency not in ISO_CURRENCIES:
        add("currency", "warning", f"Neznámý kód měny „{inv.currency}“")

    if inv.total_amount is not None and inv.total_amount <= 0:
        add("total_amount", "warning", "Celková částka není kladná")

    doc_rates = _doc_rates(inv)
    for i, li in enumerate(inv.line_items):
        prefix = f"line_items.{i}"
        if not li.name.strip():
            add(f"{prefix}.name", "warning", "Položka nemá název")
        for key, label in (("quantity", "počet"), ("unit_price", "cena za kus"), ("total", "celková cena")):
            if getattr(li, key) is None:
                add(f"{prefix}.{key}", "warning", f"Chybí {label}")
        if li.vat_rate is not None and not _plausible_rate(li.vat_rate):
            add(f"{prefix}.vat_rate", "warning", "Neobvyklá sazba DPH (zadává se v procentech, např. 21)")
        if li.quantity is not None and li.unit_price is not None and li.total is not None:
            base = li.quantity * li.unit_price
            # Rounding to cents, possibly of a per-unit price with VAT.
            tol = Decimal("0.01") + abs(li.quantity) * Decimal("0.005")
            if not any(abs(base * m - li.total) <= tol for m in _row_multipliers(li, doc_rates)):
                add(f"{prefix}.total", "warning", "Počet × cena neodpovídá celkové ceně řádku (ani s DPH)")

    _check_vat_summary(inv, add)
    _check_vat_breakdown(inv, add)

    totals = [li.total for li in inv.line_items if li.total is not None]
    if totals and inv.total_amount is not None:
        s = sum(totals, Decimal(0))
        if not any(abs(c - inv.total_amount) <= TOTAL_TOLERANCE for c in _total_candidates(inv)):
            add(
                "total_amount", "warning",
                f"Součet položek ({s}) neodpovídá celkové částce ani po připočtení DPH",
            )

    return issues
