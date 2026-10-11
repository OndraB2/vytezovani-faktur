import io
import os
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app import export_isdoc, export_pohoda, storage
from app.accounting import ExportError, build_view, czech_rates, split_address, split_street
from app.config import settings
from app.schema import ExportEnvelope, Invoice
from helpers import sample_invoice, seed_doc

lxml = pytest.importorskip("lxml.etree")
ISDOC_XSD = Path(__file__).parent / "schemas" / "isdoc-invoice-6.0.2.xsd"
ISDOC = "{http://isdoc.cz/namespace/2013}"
INV = "{http://www.stormware.cz/schema/version_2/invoice.xsd}"
TYP = "{http://www.stormware.cz/schema/version_2/type.xsd}"
DOC_ID = "998b3d9e-6d57-4c20-9292-dc5cfb266091"


def invoice(**overrides) -> Invoice:
    data = dict(
        supplier_name="AUTO - Remont s.r.o.", supplier_ico="43795129", supplier_dic="CZ43795129",
        supplier_address="Plynárenská 1180/3, 101 00 Praha 10", supplier_bank_account="19-2000145399/0800",
        supplier_iban="CZ6508000000192000145399", variable_symbol="2024101", invoice_number="FV-2024-101",
        issue_date="2024-04-21", taxable_supply_date="2024-04-20", due_date="2024-05-06",
        subtotal="1500", vat_amount="270", total_amount="1770", currency="CZK",
        vat_breakdown=[{"rate": "21", "base": "1000", "vat": "210"}, {"rate": "12", "base": "500", "vat": "60"}],
        line_items=[{"name": "Licence", "quantity": "1", "unit_price": "1000", "vat_rate": "21", "total": "1000"},
                    {"name": "Kniha", "quantity": "2", "unit_price": "250", "vat_rate": "12", "total": "500"}],
    )
    return Invoice.model_validate(data | overrides)


def view(inv: Invoice | None = None, **overrides):
    env = ExportEnvelope(document_id=DOC_ID, source_filename="faktura.pdf", extraction=None,
                         approved_at=datetime(2024, 4, 22, tzinfo=timezone.utc), invoice=inv or invoice(**overrides))
    return build_view(env)


@pytest.fixture(autouse=True)
def own_company(monkeypatch):
    for k, v in dict(own_ico="27082440", own_dic="CZ27082440", own_name="Naše firma s.r.o.",
                     own_street="Vymyšlená 123/4", own_city="Praha 1", own_zip="110 00").items():
        monkeypatch.setattr(settings, k, v)


# --- accounting view ---------------------------------------------------------------------

def test_view_from_full_invoice():
    v = view()
    assert [(r.rate, r.base, r.vat) for r in v.recap] == [(21, 1000, 210), (12, 500, 60)]
    assert v.items_exported and [(li.net, li.vat, li.gross) for li in v.lines] == [(1000, 210, 1210), (500, 60, 560)]
    assert (v.rounding, v.vat_applicable, v.domestic_supplier, v.tax_date) == (0, True, True, date(2024, 4, 20))
    assert (v.supplier.street, v.supplier.building_number, v.supplier.zip, v.supplier.city) == \
        ("Plynárenská", "1180/3", "10100", "Praha 10")
    assert (v.customer.ico, v.customer.street, v.customer.building_number, v.customer.zip) == \
        ("27082440", "Vymyšlená", "123/4", "11000")
    assert str(v.account) == "19-2000145399/0800" and v.warnings == []


@pytest.mark.parametrize("overrides,expected", [
    ({"vat_breakdown": [], "vat_rate": "21", "subtotal": "1000", "vat_amount": "210", "total_amount": "1210"},
     [(21, 1000, 210)]),
    ({"vat_breakdown": [], "subtotal": "1000", "vat_amount": "120", "total_amount": "1120"}, [(12, 1000, 120)]),
    ({"vat_breakdown": [], "subtotal": None, "vat_amount": None}, [(21, 1000, 210), (12, 500, 60)]),  # from items
    ({"vat_breakdown": [], "subtotal": None, "vat_amount": None, "supplier_dic": None, "line_items": [],
      "total_amount": "500"}, [(0, 500, 0)]),
])
def test_recap_sources(overrides, expected):
    assert [(r.rate, r.base, r.vat) for r in view(**overrides).recap] == expected


def test_recap_cannot_be_determined():
    with pytest.raises(ExportError, match="rekapitulaci"):
        view(vat_breakdown=[], subtotal="1000", vat_amount="137", total_amount="1137", line_items=[])


def test_items_with_vat_and_synthetic_lines():
    gross = view(line_items=[{"name": "A", "quantity": "1", "unit_price": "1210", "vat_rate": "21", "total": "1210"},
                             {"name": "B", "quantity": "2", "unit_price": "280", "vat_rate": "12", "total": "560"}])
    assert gross.items_exported and all(li.prices_with_vat for li in gross.lines)
    assert gross.lines[1].unit_gross == 280 and gross.lines[1].net == 500
    off = view(line_items=[{"name": "A", "quantity": "1", "unit_price": "999", "vat_rate": "21", "total": "999"}])
    assert not off.items_exported
    assert [li.name for li in off.lines] == ["Plnění v sazbě 21 % dle dokladu FV-2024-101",
                                             "Plnění v sazbě 12 % dle dokladu FV-2024-101"]
    assert any("jeden řádek za každou sazbu" in w.message for w in off.warnings)


def test_rounding_and_fallbacks():
    v = view(vat_breakdown=[{"rate": "21", "base": "1020.30", "vat": "214.26"}], subtotal="1020.30",
             vat_amount="214.26", total_amount="1235", line_items=[], taxable_supply_date=None, due_date=None)
    assert v.rounding == Decimal("0.44") and v.tax_date == date(2024, 4, 21)
    assert {w.field for w in v.warnings} == {"taxable_supply_date", "due_date"}


def test_rounding_row_is_not_an_item():
    v = view(vat_breakdown=[{"rate": "21", "base": "499", "vat": "104.79"}], subtotal=None, vat_amount=None,
             total_amount="604", line_items=[{"name": "Webhosting", "unit_price": "499", "vat_rate": "21",
                                              "total": "603.79"}, {"name": "Zaokrouhlení", "total": "0.21"}])
    assert v.items_exported and [(li.name, li.net, li.vat) for li in v.lines] == [("Webhosting", 499, Decimal("104.79"))]
    assert v.rounding == Decimal("0.21")


def test_missing_required_data_blocks_export():
    with pytest.raises(ExportError) as e:
        view(invoice_number=None, total_amount=None)
    assert {i.field for i in e.value.issues} == {"invoice_number", "total_amount"}


def test_without_own_company_the_buyer_is_used(monkeypatch):
    monkeypatch.setattr(settings, "own_ico", None)
    v = view(buyer_name="Firma", buyer_ico="45126489")
    assert (v.customer.name, v.customer.ico) == ("Firma", "45126489")
    assert any("OWN_ICO" in w.message for w in v.warnings)


def test_non_payer_is_not_vat_applicable():
    v = view(supplier_dic=None, vat_breakdown=[], subtotal=None, vat_amount=None, line_items=[], total_amount="500")
    assert v.vat_applicable is False


def test_address_helpers():
    assert split_address("Hlavná ulica 456/56, 034 01 Ružomberok, Slovensko") == ("Hlavná ulica", "456/56", "03401", "Ružomberok")
    assert split_address("Kal 22 | Klatovy | CZ 33901") == ("Kal", "22", "33901", "Klatovy")
    assert split_address("128 Innovation Drive, San Francisco, CA 94105")[1:] == (None, None, None)
    assert split_street("Vymyšlená 123/4") == ("Vymyšlená", "123/4")
    assert czech_rates(date(2023, 12, 31)) == (21, 15, 10, 0) and czech_rates(date(2024, 1, 1)) == (21, 12, 0)


# --- ISDOC ---------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def isdoc_schema():
    return lxml.XMLSchema(lxml.parse(str(ISDOC_XSD)))


def isdoc(v):
    return lxml.fromstring(export_isdoc.render(v))


def assert_isdoc_rules(root):
    """The Schematron rules of ISDOC 6.0.2 that apply here (XPath 2, so checked in Python)."""
    if root.find(f"{ISDOC}ForeignCurrencyCode") is None:
        assert root.findtext(f"{ISDOC}CurrRate") == "1" and root.findtext(f"{ISDOC}RefCurrRate") == "1"
        assert not [e for e in root.iter() if isinstance(e.tag, str) and e.tag.endswith("Curr")]
    if root.findtext(f"{ISDOC}VATApplicable") == "false":
        assert all(e.text == "false" for e in root.iterfind(f".//{ISDOC}ClassifiedTaxCategory/{ISDOC}VATApplicable"))


@pytest.mark.parametrize("overrides", [
    {},
    {"vat_breakdown": [], "vat_rate": "21", "subtotal": "1000", "vat_amount": "210", "total_amount": "1210",
     "line_items": []},
    {"supplier_dic": None, "vat_breakdown": [], "subtotal": None, "vat_amount": None, "line_items": [],
     "total_amount": "500", "due_date": None, "supplier_address": None},
    {"currency": "EUR", "supplier_dic": "SK2039540211", "supplier_ico": "47533713", "supplier_bank_account": None,
     "supplier_iban": "SK3112000000198742637541"},
])
def test_isdoc_is_schema_valid(isdoc_schema, overrides):
    root = isdoc(view(**overrides))
    assert isdoc_schema.validate(root), isdoc_schema.error_log
    assert_isdoc_rules(root)


def test_isdoc_values():
    root = isdoc(view())
    assert [root.findtext(f"{ISDOC}{k}") for k in ("UUID", "ID", "TaxPointDate")] == \
        [DOC_ID.upper(), "FV-2024-101", "2024-04-20"]
    subs = root.findall(f"{ISDOC}TaxTotal/{ISDOC}TaxSubTotal")
    assert [(s.findtext(f"{ISDOC}TaxCategory/{ISDOC}Percent"), s.findtext(f"{ISDOC}TaxableAmount"),
             s.findtext(f"{ISDOC}TaxAmount")) for s in subs] == [("21", "1000.00", "210.00"), ("12", "500.00", "60.00")]
    assert root.findtext(f"{ISDOC}LegalMonetaryTotal/{ISDOC}PayableAmount") == "1770.00"
    assert root.find(f"{ISDOC}LegalMonetaryTotal/{ISDOC}PayableRoundingAmount") is None
    details = root.find(f"{ISDOC}PaymentMeans/{ISDOC}Payment/{ISDOC}Details")
    assert [details.findtext(f"{ISDOC}{k}") for k in ("ID", "BankCode", "IBAN", "VariableSymbol")] == \
        ["19-2000145399", "0800", "CZ6508000000192000145399", "2024101"]
    customer = root.find(f"{ISDOC}AccountingCustomerParty/{ISDOC}Party")
    assert customer.findtext(f"{ISDOC}PartyIdentification/{ISDOC}ID") == "27082440"
    rounded = isdoc(view(vat_breakdown=[{"rate": "21", "base": "1020.30", "vat": "214.26"}], subtotal="1020.30",
                         vat_amount="214.26", total_amount="1235", line_items=[]))
    assert rounded.findtext(f"{ISDOC}LegalMonetaryTotal/{ISDOC}PayableRoundingAmount") == "0.44"


def test_isdoc_without_address_has_empty_elements():
    v = view(supplier_address=None)
    root = isdoc(v)
    assert root.findtext(f"{ISDOC}AccountingSupplierParty/{ISDOC}Party/{ISDOC}PostalAddress/{ISDOC}StreetName") == ""
    assert any(w.field == "supplier_address" for w in v.warnings)


# --- Pohoda --------------------------------------------------------------------------------

@pytest.mark.parametrize("rate,on,level", [
    ("21", "2024-01-01", "high"), ("12", "2024-01-01", "low"), ("15", "2023-12-31", "low"),
    ("10", "2023-12-31", "third"), ("0", "2024-05-01", "none"), ("21", "2014-06-01", "high"),
])
def test_pohoda_rate_levels(rate, on, level):
    assert export_pohoda.rate_level(Decimal(rate), date.fromisoformat(on), True) == level


@pytest.mark.parametrize("rate,on", [("15", "2024-01-01"), ("10", "2014-06-01"), ("20", "2012-06-01")])
def test_pohoda_rate_not_valid_on_date(rate, on):
    with pytest.raises(ExportError):
        export_pohoda.rate_level(Decimal(rate), date.fromisoformat(on), True)


def test_pohoda_foreign_rates_are_none():
    assert export_pohoda.rate_level(Decimal(23), date(2026, 4, 21), False) == "none"


def pohoda(views, **kw):
    return lxml.fromstring(export_pohoda.render(views, **{"own_ico": "27082440", **kw}))


def test_pohoda_header_and_items():
    root = pohoda([view()])
    assert root.get("ico") == "27082440" and root.get("version") == "2.0"
    h = root.find(f".//{INV}invoiceHeader")
    assert [h.findtext(f"{INV}{k}") for k in ("invoiceType", "originalDocument", "symVar", "date", "dateTax", "dateDue")] == \
        ["receivedInvoice", "FV-2024-101", "2024101", "2024-04-21", "2024-04-20", "2024-05-06"]
    addr = h.find(f"{INV}partnerIdentity/{TYP}address")
    assert [addr.findtext(f"{TYP}{k}") for k in ("company", "street", "city", "zip", "ico", "dic")] == \
        ["AUTO - Remont s.r.o.", "Plynárenská 1180/3", "Praha 10", "10100", "43795129", "CZ43795129"]
    assert h.findtext(f"{INV}paymentAccount/{TYP}accountNo") == "19-2000145399"
    items = root.findall(f".//{INV}invoiceItem")
    assert [(i.findtext(f"{INV}rateVAT"), i.findtext(f"{INV}payVAT"), i.findtext(f"{INV}homeCurrency/{TYP}unitPrice"))
            for i in items] == [("high", "false", "1000"), ("low", "false", "250")]
    assert root.find(f".//{INV}invoiceSummary/{INV}homeCurrency") is None  # Pohoda adds up the items


def test_pohoda_summary_only():
    root = pohoda([view()], items="never")
    assert root.find(f".//{INV}invoiceDetail") is None
    hc = root.find(f".//{INV}invoiceSummary/{INV}homeCurrency")
    assert {e.tag.replace(TYP, ""): e.text for e in hc} == {
        "priceLow": "500.00", "priceLowVAT": "60.00", "priceHigh": "1000.00", "priceHighVAT": "210.00"}


def test_pohoda_foreign_currency_uses_items():
    v = view(currency="EUR", supplier_dic="SK2039540211", supplier_ico="47533713",
             supplier_address="Hlavná ulica 456/56, 034 01 Ružomberok, Slovensko")
    root = pohoda([v], items="never")
    assert root.find(f".//{INV}invoiceSummary/{INV}homeCurrency") is None
    assert root.findtext(f".//{INV}invoiceSummary/{INV}foreignCurrency/{TYP}currency/{TYP}ids") == "EUR"
    items = root.findall(f".//{INV}invoiceItem")
    assert [(i.findtext(f"{INV}rateVAT"), i.findtext(f"{INV}payVAT"), i.findtext(f"{INV}foreignCurrency/{TYP}unitPrice"))
            for i in items] == [("none", "true", "1210"), ("none", "true", "280")]
    assert root.find(f".//{INV}classificationVAT") is None
    assert any("Zahraniční dodavatel" in w.message for w in v.warnings)


def test_pohoda_many_invoices_encoding_and_lengths():
    long_name = "Položka " + "x" * 100 + " ✓"
    v = view(line_items=[{"name": long_name, "quantity": "1", "unit_price": "1000", "vat_rate": "21", "total": "1000"},
                         {"name": "Kniha", "quantity": "2", "unit_price": "250", "vat_rate": "12", "total": "500"}])
    data = export_pohoda.render([v, view()], own_ico=None)
    assert data.startswith(b"<?xml version='1.0' encoding='windows-1250'?>")
    text = data.decode("cp1250")
    assert "Položka" in text
    root = lxml.fromstring(data)
    assert root.get("ico") is None
    assert len({i.get("id") for i in root.iter("{http://www.stormware.cz/schema/version_2/data.xsd}dataPackItem")}) == 1
    assert len(root.findall(".//{http://www.stormware.cz/schema/version_2/data.xsd}dataPackItem")) == 2
    assert len(root.findtext(f".//{INV}invoiceItem/{INV}text")) == 90
    assert any("zkrácen" in w.message for w in v.warnings)
    assert "&#10003;" in export_pohoda.render([view(supplier_name="Firma ✓")]).decode("cp1250")
    assert export_pohoda.render([view()], encoding="utf-8").startswith(b"<?xml version='1.0' encoding='utf-8'?>")


@pytest.mark.skipif(not os.environ.get("POHODA_XSD_DIR"), reason="Pohoda XSD not downloaded (scripts/fetch_pohoda_xsd.py)")
def test_pohoda_is_schema_valid():
    schema = lxml.XMLSchema(lxml.parse(os.path.join(os.environ["POHODA_XSD_DIR"], "data.xsd")))
    for views, kw in (([view()], {}), ([view()], {"items": "never"}),
                      ([view(currency="EUR", supplier_dic="SK2039540211")], {}), ([view(), view()], {"own_ico": None})):
        root = pohoda(views, **kw)
        assert schema.validate(root), schema.error_log


# --- API -------------------------------------------------------------------------------------

def approve(client, doc_id, inv=None):
    r = client.post(f"/api/documents/{doc_id}/approve", json=(inv or invoice()).model_dump(mode="json"))
    assert r.status_code == 200


def test_export_formats(client, isdoc_schema):
    doc_id = seed_doc("parsed", invoice(), filename="Faktura č. 1.pdf")
    assert client.get(f"/api/documents/{doc_id}/export?format=isdoc").status_code == 409
    approve(client, doc_id)
    j = client.get(f"/api/documents/{doc_id}/export")
    assert j.json()["schema_version"] == "1.1"
    assert "filename*=UTF-8''Faktura%20%C4%8D.%201.json" in j.headers["content-disposition"]
    x = client.get(f"/api/documents/{doc_id}/export?format=isdoc")
    assert x.status_code == 200 and isdoc_schema.validate(lxml.fromstring(x.content))
    p = client.get(f"/api/documents/{doc_id}/export?format=pohoda")
    assert p.headers["content-disposition"].endswith(".pohoda.xml")
    assert lxml.fromstring(p.content).findtext(f".//{INV}invoiceType") == "receivedInvoice"
    assert client.get(f"/api/documents/{doc_id}/export?format=pdf").status_code == 422
    assert set(storage.load_meta(doc_id).exports) == {"json", "isdoc", "pohoda"}
    doc = client.get(f"/api/documents/{doc_id}").json()
    assert doc["exports"]["isdoc"]["errors"] == [] and doc["exports"]["pohoda"]["errors"] == []


def test_export_blocked_by_missing_data(client):
    doc_id = seed_doc("parsed", invoice(invoice_number=None))
    approve(client, doc_id, invoice(invoice_number=None))
    r = client.get(f"/api/documents/{doc_id}/export?format=isdoc")
    assert r.status_code == 422 and r.json()["detail"][0]["field"] == "invoice_number"
    assert client.get(f"/api/documents/{doc_id}/export").status_code == 200  # JSON has no such needs
    assert client.get(f"/api/documents/{doc_id}").json()["exports"]["isdoc"]["errors"]


def test_bulk_export(client):
    a = seed_doc("parsed", invoice(), filename="faktura.pdf")
    b = seed_doc("parsed", invoice(invoice_number="FV-2024-102"), filename="faktura.pdf")
    pending = seed_doc("parsed", invoice(invoice_number="FV-2024-103"))
    approve(client, a)
    approve(client, b, invoice(invoice_number="FV-2024-102"))
    r = client.post("/api/export", json={"ids": [a, b, a], "format": "json"})
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert sorted(zipfile.ZipFile(io.BytesIO(r.content)).namelist()) == ["faktura-2.json", "faktura.json"]
    r = client.post("/api/export", json={"ids": [a, b], "format": "isdoc"})
    assert sorted(zipfile.ZipFile(io.BytesIO(r.content)).namelist()) == ["faktura-2.isdoc", "faktura.isdoc"]
    r = client.post("/api/export", json={"ids": [a, b], "format": "pohoda"})
    root = lxml.fromstring(r.content)
    assert len(root.findall(".//{http://www.stormware.cz/schema/version_2/data.xsd}dataPackItem")) == 2
    r = client.post("/api/export", json={"ids": [a, pending, "00000000-0000-0000-0000-000000000000"], "format": "isdoc"})
    assert r.status_code == 422 and {p["message"] for p in r.json()["detail"]} == {"Dokument není schválen", "Dokument nenalezen"}
    r = client.post("/api/export", json={"ids": [a, pending], "format": "isdoc", "skip_invalid": True})
    assert r.status_code == 200 and r.headers["x-skipped-documents"] == "1"
    assert "isdoc" not in storage.load_meta(pending).exports
    assert client.post("/api/export", json={"ids": [], "format": "json"}).status_code == 422
