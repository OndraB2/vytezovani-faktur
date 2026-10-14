"""Pohoda XML (Stormware dataPack 2.0): received invoices for XML import into Pohoda.

Pohoda keeps VAT rates as levels resolved by the document's date (high / low / third), so the
percentage maps to a level valid on the DUZP. Items are exported when they add up to the VAT
recap; otherwise only the recap amounts go to the summary and Pohoda creates no item lines.
Pohoda's own samples are Windows-1250; characters outside it become character references.
"""

import re
import secrets
import xml.etree.ElementTree as ET
from datetime import date, datetime
from decimal import Decimal

from .accounting import ExportError, View, czech_rates
from .validation import Issue

NS = {
    "dat": "http://www.stormware.cz/schema/version_2/data.xsd",
    "inv": "http://www.stormware.cz/schema/version_2/invoice.xsd",
    "typ": "http://www.stormware.cz/schema/version_2/type.xsd",
}
for _prefix, _uri in NS.items():
    ET.register_namespace(_prefix, _uri)

APPLICATION = "Vytěžování faktur"
# Percentage -> Pohoda rate level, by the period the rates were in force.
_LEVELS = (
    (date(2024, 1, 1), {21: "high", 12: "low"}),
    (date(2015, 1, 1), {21: "high", 15: "low", 10: "third"}),
    (date(2013, 1, 1), {21: "high", 15: "low"}),
)
_SUMMARY = {"low": ("priceLow", "priceLowVAT"), "high": ("priceHigh", "priceHighVAT"), "third": ("price3", "price3VAT")}


def _q(prefix: str, tag: str) -> str:
    return f"{{{NS[prefix]}}}{tag}"


def _sub(parent: ET.Element, prefix: str, tag: str, text=None, **attrs) -> ET.Element:
    el = ET.SubElement(parent, _q(prefix, tag), attrs)
    if text is not None:
        el.text = format(text.quantize(Decimal("0.01")), "f") if isinstance(text, Decimal) else str(text)
    return el


def _num(d: Decimal) -> str:
    return format(d.normalize(), "f")


def rate_level(rate: Decimal, on: date, domestic: bool) -> str:
    """Pohoda's rate level for a percentage on a date; foreign VAT is not deductible: "none"."""
    if not domestic or rate == 0:
        return "none"
    # Only the period in force on the date: 15 % in 2024 is not "low" any more.
    levels = next((levels for since, levels in _LEVELS if on >= since), {}) if czech_rates(on) else {}
    if rate == int(rate) and int(rate) in levels:
        return levels[int(rate)]
    raise ExportError([Issue(field="vat_breakdown", level="error",
                             message=f"Sazbu {_num(rate)} % k datu {on.day}. {on.month}. {on.year} nelze v Pohodě použít")])


def _cut(text: str, n: int, what: str, view: View) -> str:
    if len(text) > n:
        view.warnings.append(Issue(field="pohoda", level="warning", message=f"{what} zkrácen na {n} znaků"))
        return text[:n]
    return text


def _var_symbol(v: View) -> str | None:
    if v.variable_symbol:
        return v.variable_symbol[:20]
    digits = re.sub(r"\D", "", v.number)
    if 1 <= len(digits) <= 10:
        return digits
    v.warnings.append(Issue(field="variable_symbol", level="warning", message="Chybí variabilní symbol"))
    return None


def _header(inv: ET.Element, v: View, accounting: str | None, bank_account: str | None) -> None:
    h = _sub(inv, "inv", "invoiceHeader")
    _sub(h, "inv", "invoiceType", "receivedInvoice")
    if vs := _var_symbol(v):
        _sub(h, "inv", "symVar", vs)
    _sub(h, "inv", "originalDocument", _cut(v.number, 32, "Číslo dokladu", v))
    _sub(h, "inv", "date", v.issue_date.isoformat())
    _sub(h, "inv", "dateTax", v.tax_date.isoformat())
    if v.due_date:
        _sub(h, "inv", "dateDue", v.due_date.isoformat())
    if accounting:
        _sub(_sub(h, "inv", "accounting"), "typ", "ids", accounting)
    if v.domestic_supplier:
        _sub(_sub(h, "inv", "classificationVAT"), "typ", "classificationVATType", "inland")
    else:
        v.warnings.append(Issue(field="pohoda", level="warning",
                                message="Zahraniční dodavatel: členění DPH (přenesení daňové povinnosti) nastavte v Pohodě"))
    _sub(h, "inv", "text", _cut(f"{v.supplier.name or 'Dodavatel'} – faktura {v.number}", 240, "Text dokladu", v))
    addr = _sub(_sub(h, "inv", "partnerIdentity"), "typ", "address")
    p = v.supplier
    for tag, value, n in (("company", p.name, 255), ("city", p.city, 45), ("street", p.street_line, 64),
                          ("zip", p.zip, 15), ("ico", p.ico, 15), ("dic", p.dic, 18)):
        if value:
            _sub(addr, "typ", tag, _cut(value, n, f"Údaj dodavatele „{tag}“", v))
    _sub(_sub(addr, "typ", "country"), "typ", "ids", p.country)
    _sub(_sub(h, "inv", "paymentType"), "typ", "paymentType", "draft")
    if bank_account:
        _sub(_sub(h, "inv", "account"), "typ", "ids", bank_account)
    if v.account:
        pay = _sub(h, "inv", "paymentAccount")
        _sub(pay, "typ", "accountNo", f"{v.account.prefix}-{v.account.number}" if v.account.prefix else v.account.number)
        _sub(pay, "typ", "bankCode", v.account.bank_code)
    elif v.iban:
        v.warnings.append(Issue(field="supplier_iban", level="warning",
                                message="Zahraniční účet (IBAN bez kódu banky) není v Pohoda exportu — doplňte ho v Pohodě"))
    _sub(h, "inv", "intNote", f"Vytěženo aplikací {APPLICATION} (dokument {v.doc_id}, soubor {v.source_filename})")


def _items(inv: ET.Element, v: View, foreign: bool) -> None:
    detail = _sub(inv, "inv", "invoiceDetail")
    for line in v.lines:
        level = rate_level(line.rate, v.tax_date, v.domestic_supplier)
        # Foreign VAT is a cost: the line goes in without VAT at its gross price.
        with_vat = line.prices_with_vat if level != "none" or line.rate == 0 else True
        item = _sub(detail, "inv", "invoiceItem")
        _sub(item, "inv", "text", _cut(line.name, 90, "Název položky", v))
        _sub(item, "inv", "quantity", _num(line.quantity))
        _sub(item, "inv", "payVAT", "true" if with_vat else "false")
        _sub(item, "inv", "rateVAT", level)
        price = line.unit_gross if with_vat else line.unit_net
        _sub(_sub(item, "inv", "foreignCurrency" if foreign else "homeCurrency"), "typ", "unitPrice", _num(price))


def _summary(inv: ET.Element, v: View, foreign: bool, with_items: bool) -> None:
    s = _sub(inv, "inv", "invoiceSummary")
    _sub(s, "inv", "roundingDocument", "math2one" if 0 < abs(v.rounding) < 1 else "none")
    _sub(s, "inv", "roundingVAT", "none")
    if foreign:
        fc = _sub(s, "inv", "foreignCurrency")
        _sub(_sub(fc, "typ", "currency"), "typ", "ids", v.currency)
        _sub(fc, "typ", "amount", "1")
        _sub(fc, "typ", "priceSum", v.payable)
        return
    if with_items:
        return  # Pohoda adds up the items
    hc = _sub(s, "inv", "homeCurrency")
    sums: dict[str, Decimal] = {}
    for r in v.recap:
        level = rate_level(r.rate, v.tax_date, v.domestic_supplier)
        if level == "none":
            sums["priceNone"] = sums.get("priceNone", Decimal(0)) + r.base + (r.vat if r.rate else 0)
        else:
            base_tag, vat_tag = _SUMMARY[level]
            sums[base_tag] = sums.get(base_tag, Decimal(0)) + r.base
            sums[vat_tag] = sums.get(vat_tag, Decimal(0)) + r.vat
    for tag in ("priceNone", "priceLow", "priceLowVAT", "priceHigh", "priceHighVAT", "price3", "price3VAT"):
        if tag in sums:
            _sub(hc, "typ", tag, sums[tag])


def render(views: list[View], *, encoding: str = "windows-1250", own_ico: str | None = None,
           items: str = "auto", accounting: str | None = None, bank_account: str | None = None,
           pack_id: str | None = None) -> bytes:
    """One dataPack with an item per invoice. Adds format-specific warnings to each view.
    `accounting` (předkontace) and `bank_account` are shortcuts defined in the company's Pohoda."""
    attrs = {"version": "2.0", "id": pack_id or f"vf-{datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2)}"}
    if own_ico:
        attrs["ico"] = own_ico  # must match the accounting unit the file is imported into
    attrs |= {"application": APPLICATION, "note": f"Import přijatých faktur ({len(views)})"}
    root = ET.Element(_q("dat", "dataPack"), attrs)
    for v in views:
        if not own_ico:
            v.warnings.append(Issue(field="pohoda", level="warning",
                                    message="Bez IČO firmy (Nastavení) Pohoda nekontroluje účetní jednotku, do které se importuje"))
        foreign = v.currency != "CZK"
        # Foreign currency needs items: its summary has no VAT split.
        with_items = foreign or items == "always" or (items == "auto" and v.items_exported)
        pack_item = _sub(root, "dat", "dataPackItem", id=v.doc_id, version="2.0")
        inv = _sub(pack_item, "inv", "invoice", version="2.0")
        _header(inv, v, accounting, bank_account)
        if with_items:
            _items(inv, v, foreign)
        _summary(inv, v, foreign, with_items)
    return ET.tostring(root, encoding=encoding, xml_declaration=True)
