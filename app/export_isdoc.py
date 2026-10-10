"""ISDOC 6.0.2 — the Czech e-invoice format most accounting programs import.

This is a data file made by the recipient from a received invoice, not the supplier's signed
electronic tax document. Elements follow the order of isdoc-invoice-6.0.2.xsd; the invoice's
currency is the document's local currency (no *Curr amounts, CurrRate = RefCurrRate = 1).
"""

import xml.etree.ElementTree as ET
from decimal import Decimal

from .accounting import COUNTRY_NAMES, Party, View

NS = "http://isdoc.cz/namespace/2013"
ISSUING_SYSTEM = "Vytěžování faktur"


def _amount(d: Decimal) -> str:
    return format(d.quantize(Decimal("0.01")), "f")


def _num(d: Decimal) -> str:
    return format(d.normalize(), "f")


def _sub(parent: ET.Element, tag: str, text=None) -> ET.Element:
    el = ET.SubElement(parent, tag)
    if text is not None:
        el.text = text if isinstance(text, str) else _amount(text) if isinstance(text, Decimal) else str(text)
    return el


def _bool(v: bool) -> str:
    return "true" if v else "false"


def _party(parent: ET.Element, tag: str, p: Party) -> None:
    party = _sub(_sub(parent, tag), "Party")
    _sub(_sub(party, "PartyIdentification"), "ID", p.ico or p.dic or "")
    _sub(_sub(party, "PartyName"), "Name", p.name or "")
    addr = _sub(party, "PostalAddress")
    _sub(addr, "StreetName", p.street or "")
    _sub(addr, "BuildingNumber", p.building_number or "")
    _sub(addr, "CityName", p.city or "")
    _sub(addr, "PostalZone", p.zip or "")
    country = _sub(addr, "Country")
    _sub(country, "IdentificationCode", p.country)
    _sub(country, "Name", COUNTRY_NAMES.get(p.country, p.country))
    if p.dic:
        scheme = _sub(party, "PartyTaxScheme")
        _sub(scheme, "CompanyID", p.dic)
        _sub(scheme, "TaxScheme", "VAT")


def render(view: View) -> bytes:
    v = view
    # Plain names under a default xmlns: ElementTree's default_namespace rejects the unqualified version attribute.
    root = ET.Element("Invoice", {"xmlns": NS, "version": "6.0.2"})
    _sub(root, "DocumentType", "1")
    _sub(root, "ID", v.number)
    _sub(root, "UUID", v.doc_id.upper())
    _sub(root, "IssuingSystem", ISSUING_SYSTEM)
    _sub(root, "IssueDate", v.issue_date.isoformat())
    _sub(root, "TaxPointDate", v.tax_date.isoformat())
    _sub(root, "VATApplicable", _bool(v.vat_applicable))
    _sub(root, "ElectronicPossibilityAgreementReference", "")
    _sub(root, "Note", f"Převedeno z přijatého dokladu {v.source_filename}, schváleno {v.approved_at:%Y-%m-%d}")
    _sub(root, "LocalCurrencyCode", v.currency)
    _sub(root, "CurrRate", "1")
    _sub(root, "RefCurrRate", "1")
    _party(root, "AccountingSupplierParty", v.supplier)
    _party(root, "AccountingCustomerParty", v.customer)

    lines = _sub(root, "InvoiceLines")
    for i, line in enumerate(v.lines, 1):
        el = _sub(lines, "InvoiceLine")
        _sub(el, "ID", str(i))
        _sub(el, "InvoicedQuantity", _num(line.quantity))
        _sub(el, "LineExtensionAmount", line.net)
        _sub(el, "LineExtensionAmountTaxInclusive", line.gross)
        _sub(el, "LineExtensionTaxAmount", line.vat)
        _sub(el, "UnitPrice", _num(line.unit_net))
        _sub(el, "UnitPriceTaxInclusive", _num(line.unit_gross))
        cat = _sub(el, "ClassifiedTaxCategory")
        _sub(cat, "Percent", _num(line.rate))
        _sub(cat, "VATCalculationMethod", "1" if line.prices_with_vat else "0")  # 1 = from prices with VAT
        _sub(cat, "VATApplicable", _bool(v.vat_applicable))
        _sub(_sub(el, "Item"), "Description", line.name)

    tax = _sub(root, "TaxTotal")
    for r in v.recap:
        sub = _sub(tax, "TaxSubTotal")
        for prefix in ("", "AlreadyClaimed", "Difference"):
            # Nothing was claimed by advance invoices: the difference is the full amount.
            claimed = prefix == "AlreadyClaimed"
            _sub(sub, f"{prefix}TaxableAmount", Decimal(0) if claimed else r.base)
            _sub(sub, f"{prefix}TaxAmount", Decimal(0) if claimed else r.vat)
            _sub(sub, f"{prefix}TaxInclusiveAmount", Decimal(0) if claimed else r.base + r.vat)
        cat = _sub(sub, "TaxCategory")
        _sub(cat, "Percent", _num(r.rate))
        _sub(cat, "VATApplicable", _bool(v.vat_applicable))
    _sub(tax, "TaxAmount", v.vat_total)

    total = _sub(root, "LegalMonetaryTotal")
    inclusive = v.base_total + v.vat_total
    _sub(total, "TaxExclusiveAmount", v.base_total)
    _sub(total, "TaxInclusiveAmount", inclusive)
    _sub(total, "AlreadyClaimedTaxExclusiveAmount", Decimal(0))
    _sub(total, "AlreadyClaimedTaxInclusiveAmount", Decimal(0))
    _sub(total, "DifferenceTaxExclusiveAmount", v.base_total)
    _sub(total, "DifferenceTaxInclusiveAmount", inclusive)
    if v.rounding:
        _sub(total, "PayableRoundingAmount", v.rounding)
    _sub(total, "PaidDepositsAmount", Decimal(0))
    _sub(total, "PayableAmount", v.payable)

    payment = _sub(_sub(root, "PaymentMeans"), "Payment")
    _sub(payment, "PaidAmount", v.payable)
    _sub(payment, "PaymentMeansCode", "42")  # transfer to an account
    if v.due_date:
        details = _sub(payment, "Details")
        _sub(details, "PaymentDueDate", v.due_date.isoformat())
        acc = v.account
        _sub(details, "ID", (f"{acc.prefix}-{acc.number}" if acc.prefix else acc.number) if acc else "")
        _sub(details, "BankCode", acc.bank_code if acc else "")
        _sub(details, "Name", "")
        _sub(details, "IBAN", v.iban or "")
        _sub(details, "BIC", "")
        if v.variable_symbol:
            _sub(details, "VariableSymbol", v.variable_symbol)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
