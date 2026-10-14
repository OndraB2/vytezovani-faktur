from datetime import date
from decimal import Decimal

import pytest

from app.schema import (
    ExportEnvelope, Invoice, InvoiceLLM, LineItemLLM, account_key, from_llm, parse_account, parse_date, vat_lines,
)
from app.validation import account_checksum_ok, iban_checksum_ok, ico_checksum_ok, validate_invoice
from app.llm import (
    clean_vat_breakdown, complete_item_names, drop_rounding_items, fill_document_vat_rate, fill_variable_symbol, swap_parties,
)
from helpers import llm_invoice


def fields(issues, level=None):
    return {i.field for i in issues if level is None or i.level == level}


def valid_invoice(**overrides) -> Invoice:
    data = dict(
        supplier_ico="12345679",
        supplier_dic="CZ12345679",
        invoice_number="2025001",
        issue_date=date(2025, 3, 1),
        due_date=date(2025, 3, 15),
        total_amount=Decimal("1210"),
        currency="CZK",
        line_items=[{"name": "Služba", "quantity": "2", "unit_price": "605", "total": "1210"}],
    )
    data.update(overrides)
    return Invoice.model_validate(data)


@pytest.mark.parametrize("ico,ok", [
    ("12345679", True),
    ("27082440", True),
    ("00000019", True),
    ("12345678", False),
    ("1234567", False),
    ("1234567a", False),
])
def test_ico_checksum(ico, ok):
    assert ico_checksum_ok(ico) is ok


def test_valid_invoice_has_no_issues():
    assert validate_invoice(valid_invoice()) == []


def test_missing_required_fields():
    issues = validate_invoice(Invoice())
    assert {"supplier_ico", "invoice_number", "issue_date", "due_date", "total_amount", "currency"} <= fields(issues, "error")


def test_missing_ico_for_foreign_supplier_is_warning():
    issues = validate_invoice(valid_invoice(supplier_ico=None, supplier_dic=None, currency="USD"))
    assert "supplier_ico" in fields(issues, "warning")
    issues = validate_invoice(valid_invoice(supplier_ico=None, supplier_dic="DE123456789", currency="EUR"))
    assert "supplier_ico" in fields(issues, "warning")
    issues = validate_invoice(valid_invoice(supplier_ico=None, supplier_dic="SK2345678901", currency="EUR"))
    assert "supplier_ico" in fields(issues, "error")


def test_bad_ico_and_dic():
    issues = validate_invoice(valid_invoice(supplier_ico="12345678", supplier_dic="12345"))
    assert {"supplier_ico", "supplier_dic"} <= fields(issues, "error")


def test_dic_mismatch_is_warning():
    issues = validate_invoice(valid_invoice(supplier_dic="CZ27082440"))
    assert "supplier_dic" in fields(issues, "warning")


def test_due_before_issue():
    issues = validate_invoice(valid_invoice(due_date=date(2025, 2, 1)))
    assert "due_date" in fields(issues, "error")


def test_totals_mismatch_warnings():
    inv = valid_invoice(
        total_amount=Decimal("999"),
        line_items=[{"name": "X", "quantity": "2", "unit_price": "10", "total": "27"}],  # ×1.35: no VAT rate
    )
    issues = validate_invoice(inv)
    assert {"total_amount", "line_items.0.total"} <= fields(issues, "warning")


def test_row_total_with_vat_is_accepted():
    """Unit price without VAT, row total with VAT (e.g. 1 840 × 1,21 = 2 226,40)."""
    inv = valid_invoice(
        total_amount=Decimal("3060.30"),
        line_items=[
            {"name": "Olej", "quantity": "1", "unit_price": "1840", "total": "2226.4"},
            {"name": "Stěrače", "quantity": "2", "unit_price": "345", "total": "834.9"},
        ],
    )
    assert not [i for i in validate_invoice(inv) if i.field.startswith("line_items")]


def test_total_with_vat_is_accepted():
    inv = valid_invoice(
        total_amount=Decimal("35090"),
        line_items=[{"name": "X", "quantity": "1", "unit_price": "29000", "total": "29000"}],
    )
    assert "total_amount" not in fields(validate_invoice(inv))


def test_missing_item_values_flagged():
    inv = valid_invoice(line_items=[{"name": "X", "quantity": None, "unit_price": "10", "total": "10"}])
    assert "line_items.0.quantity" in fields(validate_invoice(inv), "warning")


def test_schema_normalizes_input():
    inv = Invoice.model_validate({"supplier_dic": " cz 123 456 79 ", "currency": "czk", "invoice_number": "  "})
    assert inv.supplier_dic == "CZ12345679"
    assert inv.currency == "CZK"
    assert inv.invoice_number is None


def test_decimal_exported_as_string():
    dumped = valid_invoice().model_dump(mode="json")
    assert dumped["total_amount"] == "1210"
    assert dumped["issue_date"] == "2025-03-01"


@pytest.mark.parametrize("s,expected", [
    ("2025-03-01", date(2025, 3, 1)),
    ("1.3.2025", date(2025, 3, 1)),
    ("01. 03. 2025", date(2025, 3, 1)),
    ("nonsense", None),
    (None, None),
])
def test_parse_date(s, expected):
    assert parse_date(s) == expected


def test_from_llm_conversion():
    raw = llm_invoice(
        supplier_ico="123 456 79", supplier_dic="CZ12345679", invoice_number="FV-1",
        issue_date="1.3.2025", due_date="2025-03-15", subtotal=1000.41, vat_rate=21, vat_amount=210.09,
        total_amount=1210.5, currency="Kč",
        line_items=[LineItemLLM(name="A", quantity=1, unit_price=1210.5, vat_rate=21, total=1210.5)],
    )
    inv = from_llm(raw)
    assert inv.supplier_ico == "12345679"
    assert inv.issue_date == date(2025, 3, 1)
    assert inv.total_amount == Decimal("1210.5")
    assert inv.currency == "CZK"
    assert inv.line_items[0].quantity == Decimal("1")


def test_from_llm_amounts_not_in_exponent_notation():
    raw = llm_invoice(total_amount=35090.0)
    assert from_llm(raw).model_dump(mode="json")["total_amount"] == "35090"


def test_exponent_input_serialized_plain():
    inv = Invoice.model_validate({"total_amount": "3.509E+4"})
    assert inv.model_dump(mode="json")["total_amount"] == "35090"


# Slovak invoice: 23 % VAT, unit price without VAT, row total with VAT, rounding to cents.
SK_ROWS = [
    {"name": "Diagnostika", "quantity": "0.5", "unit_price": "45", "vat_rate": "23", "total": "27.68"},
    {"name": "Výmena oleja", "quantity": "0.75", "unit_price": "45", "vat_rate": "23", "total": "41.51"},
    {"name": "Brzdové kotúče", "quantity": "2", "unit_price": "55.9", "vat_rate": "23", "total": "137.51"},
    {"name": "Motorový olej", "quantity": "5", "unit_price": "8.6", "vat_rate": "23", "total": "52.89"},
    {"name": "Likvidácia odpadu", "quantity": "1", "unit_price": "2.5", "vat_rate": "23", "total": "3.07"},
]


def item_issues(inv):
    return {i.field for i in validate_invoice(inv) if i.field.startswith("line_items")}


def test_slovak_vat_rows_pass():
    total = sum(Decimal(r["total"]) for r in SK_ROWS)
    assert item_issues(valid_invoice(total_amount=total, currency="EUR", line_items=SK_ROWS)) == set()


def test_slovak_vat_rows_pass_without_rate():
    rows = [{k: v for k, v in r.items() if k != "vat_rate"} for r in SK_ROWS]
    total = sum(Decimal(r["total"]) for r in rows)
    assert item_issues(valid_invoice(total_amount=total, line_items=rows)) == set()


def test_wrong_rate_is_not_matched_by_accident():
    """2,50 × 1,21 = 3,025 — the old ±0,05 tolerance let 3,07 pass with the wrong rate."""
    row = {"name": "X", "quantity": "1", "unit_price": "2.5", "vat_rate": "21", "total": "3.07"}
    assert "line_items.0.total" in item_issues(valid_invoice(total_amount=Decimal("3.07"), line_items=[row]))


def test_mixed_rates_total_without_vat():
    rows = [
        {"name": "A", "quantity": "1", "unit_price": "1000", "vat_rate": "21", "total": "1000"},
        {"name": "B", "quantity": "1", "unit_price": "1000", "vat_rate": "12", "total": "1000"},
    ]
    inv = valid_invoice(total_amount=Decimal("2330"), line_items=rows)
    assert "total_amount" not in fields(validate_invoice(inv))


def test_vat_rate_as_fraction_is_flagged():
    row = {"name": "A", "quantity": "1", "unit_price": "100", "vat_rate": "0.21", "total": "100"}
    assert "line_items.0.vat_rate" in item_issues(valid_invoice(total_amount=Decimal("100"), line_items=[row]))


# --- document-level VAT rate ---------------------------------------------------

def _rows(*totals):
    return [{"name": f"R{i}", "quantity": "1", "unit_price": t, "total": t} for i, t in enumerate(totals)]


def test_document_tax_rate_filled_when_amounts_agree():
    """Tax only in the summary: the rate goes to the invoice, rows stay without a rate."""
    from app.llm import fill_document_vat_rate
    inv = Invoice.model_validate({"total_amount": "66890.25", "line_items": _rows("47900", "13750")})
    out = fill_document_vat_rate(inv, "Total Subtotal $61,650.00\nTax (8.5%) $5,240.25\nTotal Due $66,890.25")
    assert out.vat_rate == Decimal("8.5")
    assert {li.vat_rate for li in out.line_items} == {None}


def test_document_tax_rate_not_filled_with_two_rates():
    from app.llm import fill_document_vat_rate
    inv = Invoice.model_validate({"total_amount": "1210", "line_items": _rows("1000")})
    out = fill_document_vat_rate(inv, "DPH 21 % ... DPH 12 %")
    assert out.vat_rate is None


def test_document_tax_rate_not_filled_when_amounts_disagree():
    from app.llm import fill_document_vat_rate
    inv = Invoice.model_validate({"total_amount": "5000", "line_items": _rows("1000")})
    out = fill_document_vat_rate(inv, "Tax (8.5%)")
    assert out.vat_rate is None


def test_vat_summary_consistent_us_invoice():
    inv = valid_invoice(
        supplier_ico=None, supplier_dic=None, currency="USD",
        subtotal=Decimal("61650"), vat_rate=Decimal("8.5"), vat_amount=Decimal("5240.25"),
        total_amount=Decimal("66890.25"), line_items=_rows("47900", "13750"),
    )
    assert not fields(validate_invoice(inv)) & {"subtotal", "vat_rate", "vat_amount", "total_amount"}


def test_vat_summary_inconsistent():
    inv = valid_invoice(
        subtotal=Decimal("1000"), vat_rate=Decimal("21"), vat_amount=Decimal("100"),
        total_amount=Decimal("1210"), line_items=_rows("1000"),
    )
    issues = fields(validate_invoice(inv), "warning")
    assert {"vat_amount", "total_amount"} <= issues


def test_rows_checked_against_document_rate():
    """Row totals with tax, rate only in the summary."""
    rows = [{"name": "A", "quantity": "2", "unit_price": "100", "total": "217"}]
    inv = valid_invoice(vat_rate=Decimal("8.5"), total_amount=Decimal("217"), line_items=rows)
    assert "line_items.0.total" not in fields(validate_invoice(inv))


# --- payment details, buyer, DUZP ------------------------------------------------

def test_new_fields_are_normalized():
    inv = valid_invoice(
        supplier_bank_account=" 168067890 / 0300 ", supplier_iban="cz78 0800 0000 0056 1451 1111",
        variable_symbol="2501 91403", buyer_ico=" 2708 2440", supplier_name="  ŠIMEK   proficentrum s.r.o. ",
    )
    assert inv.supplier_bank_account == "168067890/0300"
    assert inv.supplier_iban == "CZ7808000000005614511111"
    assert inv.variable_symbol == "250191403"
    assert inv.buyer_ico == "27082440"
    assert inv.supplier_name == "ŠIMEK proficentrum s.r.o."


@pytest.mark.parametrize("prefix,number,ok", [
    (None, "168067890", True),
    ("19", "2000145399", True),
    (None, "1234", False),
    ("18", "2000145399", False),
])
def test_account_checksum(prefix, number, ok):
    assert account_checksum_ok(prefix, number) is ok


def test_parse_account_and_iban():
    assert str(parse_account("19 - 2000145399 / 0800")) == "19-2000145399/0800"
    acc = parse_account("CZ7808000000005614511111")
    assert (acc.prefix, acc.number, acc.bank_code) == (None, "5614511111", "0800")
    assert account_key("CZ7808000000005614511111") == account_key("000000-5614511111/0800")
    assert parse_account("SK3112000000198742637541") is None
    assert iban_checksum_ok("CZ6508000000192000145399") and not iban_checksum_ok("CZ6508000000192000145398")


def test_payment_checks():
    ok = valid_invoice(supplier_bank_account="19-2000145399/0800", supplier_iban="CZ6508000000192000145399",
                       variable_symbol="2025001")
    assert not validate_invoice(ok)
    bad = valid_invoice(supplier_bank_account="1234/2010", supplier_iban="CZ6508000000192000145398",
                        variable_symbol="FV-2025-1")
    assert fields(validate_invoice(bad), "warning") == {"supplier_bank_account", "supplier_iban", "variable_symbol"}
    assert fields(validate_invoice(valid_invoice(supplier_bank_account="účet 123"))) == {"supplier_bank_account"}
    mismatch = valid_invoice(supplier_bank_account="168067890/0300", supplier_iban="CZ6508000000192000145399")
    assert [i.message for i in validate_invoice(mismatch)] == ["IBAN neodpovídá číslu účtu"]


def test_buyer_checks_are_warnings():
    issues = validate_invoice(valid_invoice(buyer_ico="12345678", buyer_dic="CZ1"))
    assert fields(issues, "warning") == {"buyer_ico", "buyer_dic"} and not fields(issues, "error")
    same = validate_invoice(valid_invoice(buyer_ico="12345679"))
    assert [i.message for i in same] == ["IČO odběratele je stejné jako dodavatele"]
    assert not validate_invoice(valid_invoice(buyer_ico="27082440", buyer_dic="CZ27082440"))


def test_duzp_far_from_issue_date():
    assert not validate_invoice(valid_invoice(taxable_supply_date=date(2025, 2, 28)))
    assert fields(validate_invoice(valid_invoice(taxable_supply_date=date(2024, 3, 1)))) == {"taxable_supply_date"}


# --- VAT recap --------------------------------------------------------------------

def multi_rate(**overrides) -> Invoice:
    """21 % + 12 % with net rows: 1000 + 210 VAT and 500 + 60 VAT."""
    data = dict(
        subtotal="1500", vat_amount="270", total_amount="1770",
        vat_breakdown=[{"rate": "21", "base": "1000", "vat": "210"}, {"rate": "12", "base": "500", "vat": "60"}],
        line_items=[
            {"name": "Licence", "quantity": "1", "unit_price": "1000", "vat_rate": "21", "total": "1000"},
            {"name": "Kniha", "quantity": "2", "unit_price": "250", "vat_rate": "12", "total": "500"},
        ],
    )
    data.update(overrides)
    return valid_invoice(**data)


def test_consistent_multi_rate_invoice():
    assert not validate_invoice(multi_rate())


def test_multi_rate_without_row_rates_matches_total():
    inv = multi_rate(line_items=[{"name": "A", "quantity": "1", "unit_price": "1000", "total": "1000"},
                                 {"name": "B", "quantity": "1", "unit_price": "500", "total": "500"}])
    assert not validate_invoice(inv)


def test_recap_row_vat_mismatch():
    inv = multi_rate(vat_breakdown=[{"rate": "21", "base": "1000", "vat": "200"}, {"rate": "12", "base": "500", "vat": "60"}],
                     vat_amount="260", total_amount="1760")
    assert "vat_breakdown.0.vat" in fields(validate_invoice(inv))


def test_recap_against_summary():
    issues = validate_invoice(multi_rate(subtotal="1600"))
    assert {"subtotal"} <= fields(issues)
    assert any("rekapitulace" in i.message for i in issues if i.field == "subtotal")


def test_single_rate_with_two_recap_rates():
    issues = validate_invoice(multi_rate(vat_rate="21"))
    assert [i.message for i in issues if i.field == "vat_rate"] == ["Doklad má více sazeb DPH — sazbu nechte prázdnou"]


def test_item_rate_missing_from_recap_and_rate_sums():
    inv = multi_rate(line_items=[
        {"name": "Licence", "quantity": "1", "unit_price": "1000", "vat_rate": "21", "total": "1000"},
        {"name": "Kniha", "quantity": "2", "unit_price": "250", "vat_rate": "15", "total": "500"},
    ])
    f = fields(validate_invoice(inv))
    assert "line_items.1.vat_rate" in f and "vat_breakdown.1.base" in f


def test_recap_duplicate_and_missing_rate():
    inv = multi_rate(vat_breakdown=[{"rate": "21", "base": "1000", "vat": "210"}, {"rate": "21", "base": "500", "vat": "105"},
                                    {"base": "0", "vat": "0"}])
    f = fields(validate_invoice(inv))
    assert {"vat_breakdown.1.rate", "vat_breakdown.2.rate"} <= f


def test_vat_lines_synthesized_from_summary():
    assert vat_lines(valid_invoice()) == []
    one = vat_lines(valid_invoice(vat_rate="21", subtotal="1000", vat_amount="210"))
    assert [(r.rate, r.base, r.vat) for r in one] == [(Decimal(21), Decimal(1000), Decimal(210))]
    assert len(vat_lines(multi_rate())) == 2


def test_old_documents_still_load():
    old = '{"supplier_ico": "12345679", "invoice_number": "1", "issue_date": "2025-03-01", ' \
          '"total_amount": "1210", "currency": "CZK", "line_items": []}'
    inv = Invoice.model_validate_json(old)
    assert inv.vat_breakdown == [] and inv.taxable_supply_date is None
    env = ExportEnvelope.model_validate({"schema_version": "1.0", "document_id": "x", "source_filename": "a.pdf",
                                         "approved_at": "2025-03-05T10:12:00Z", "extraction": None, "invoice": {}})
    assert env.schema_version == "1.0" and env.supplier_check is None
    assert ExportEnvelope(document_id="x", source_filename="a.pdf", approved_at="2025-03-05T10:12:00Z",
                          extraction=None, invoice=inv).schema_version == "1.1"


# --- post-processing of model output ---------------------------------------------

def test_from_llm_keeps_only_payment_values():
    inv = from_llm(llm_invoice(supplier_bank_account="Tatra banka a.s. 2917585968/1100", variable_symbol="Kč",
                               supplier_iban="SK47533713"))
    assert (inv.supplier_bank_account, inv.supplier_iban, inv.variable_symbol) == ("2917585968/1100", None, None)
    inv = from_llm(llm_invoice(supplier_bank_account="Česká spořitelna, a.s.", variable_symbol="INV-2026-10042",
                               buyer_ico="123 456 789"))  # an invoice number, a French SIREN
    assert (inv.supplier_bank_account, inv.variable_symbol, inv.buyer_ico) == (None, None, None)
    assert from_llm(llm_invoice(variable_symbol="2025 0457")).variable_symbol == "20250457"
    inv = from_llm(llm_invoice(supplier_bank_account="CZ78 0800 0000 0056 1451 1111"))
    assert (inv.supplier_bank_account, inv.supplier_iban) == (None, "CZ7808000000005614511111")
    inv = from_llm(llm_invoice(supplier_bank_account="19 - 2000145399 / 0800", taxable_supply_date="21.4.2023",
                               buyer_ico="CZ 2708 2440", vat_breakdown=[{"rate": 21, "base": 100.0, "vat": 21.0}]))
    assert inv.supplier_bank_account == "19-2000145399/0800" and inv.taxable_supply_date == date(2023, 4, 21)
    assert inv.buyer_ico == "27082440" and inv.vat_breakdown[0].base == Decimal(100)


def test_clean_vat_breakdown():
    inv = valid_invoice(vat_breakdown=[
        {"rate": "0.085", "base": "61650", "vat": "5240.25"},  # rate as a fraction
        {"rate": "21", "base": "7986", "vat": "1386"},  # base including VAT
        {"rate": "12", "base": "0", "vat": "0"},  # printed but unused rate
        {"rate": "15"},
    ])
    rows = clean_vat_breakdown(inv).vat_breakdown
    assert [(r.rate, r.base, r.vat) for r in rows] == [
        (Decimal("8.5"), Decimal(61650), Decimal("5240.25")), (Decimal(21), Decimal(6600), Decimal(1386))]
    total_row = valid_invoice(vat_breakdown=[{"rate": "21", "base": "1000", "vat": "210"},
                                             {"rate": "12", "base": "500", "vat": "60"}, {"base": "1500", "vat": "270"}])
    assert len(clean_vat_breakdown(total_row).vat_breakdown) == 2


def test_trailing_rounding_row_dropped():
    item = {"name": "Webhosting Premium", "unit_price": "499", "vat_rate": "21", "total": "603.79"}
    inv = valid_invoice(total_amount="604", line_items=[item, {"name": "Zaokrouhlení", "total": "0.21"}])
    assert [li.name for li in drop_rounding_items(inv).line_items] == ["Webhosting Premium"]
    for row in ({"name": "Haléřové vyrovnání", "quantity": "1", "unit_price": "-0.4", "total": "-0.4"},
                {"name": "Rounding", "total": "0.5"}):
        assert len(drop_rounding_items(valid_invoice(line_items=[item, row])).line_items) == 1
    kept = (
        [item, {"name": "Zaokrouhlení", "total": "5"}],  # not under a crown
        [item, {"name": "Zaokrouhlovací nůž", "quantity": "2", "unit_price": "0.3", "total": "0.6"}],
        [{"name": "Zaokrouhlení", "total": "0.21"}, item],  # not trailing: confidence maps by index
    )
    for rows in kept:
        assert len(drop_rounding_items(valid_invoice(line_items=rows)).line_items) == 2


def test_document_rate_from_recap():
    one = valid_invoice(vat_rate=None, subtotal=None, total_amount="1210",
                        vat_breakdown=[{"rate": "21", "base": "1000", "vat": "210"}])
    assert fill_document_vat_rate(one, "").vat_rate == Decimal(21)
    two = multi_rate(vat_rate=None)
    assert fill_document_vat_rate(two, "DPH 21 %").vat_rate is None


def test_variable_symbol_filled_from_invoice_number():
    inv = valid_invoice(invoice_number="2025-0457", variable_symbol=None)
    assert fill_variable_symbol(inv, "Variabilní symbol\n20250457").variable_symbol == "20250457"
    assert fill_variable_symbol(inv, "Faktura 2025-0457").variable_symbol is None  # no VS label
    assert fill_variable_symbol(inv, "Variabilní symbol\n99").variable_symbol is None  # number not in text
    assert fill_variable_symbol(inv, "Variabilní symbol 120250457").variable_symbol is None


def test_parties_swapped_when_model_took_us_for_supplier():
    inv = valid_invoice(supplier_ico="27082440", supplier_name="My s.r.o.", buyer_ico="12345679", buyer_name="Dodavatel")
    out = swap_parties(inv, "27082440")
    assert (out.supplier_ico, out.supplier_name, out.buyer_ico, out.buyer_name) == \
        ("12345679", "Dodavatel", "27082440", "My s.r.o.")
    assert swap_parties(valid_invoice(buyer_ico="27082440"), "27082440").supplier_ico == "12345679"
    assert swap_parties(inv, None) == inv  # another company's IČO, or none set: nothing to swap


def test_item_name_completed_from_text():
    md = ("## Fakturujeme Vám\n\n"
          "- Letenka Easyjet Praha-Manchester na termín 29.01. 2024 pro cestující Jana Nová ·\n"
          "- Letenka Ryanair Manchester-Praha na termín 31.01. 2024 pro cestující Jana Nová ·\n")
    inv = valid_invoice(line_items=[{"name": "Letenka Easyjet Praha-Manchester", "total": "4717"},
                                    {"name": "Letenka Ryanair Manchester-Praha 31.01.2024", "total": "2050"}])
    assert [li.name for li in complete_item_names(inv, md).line_items] == [
        "Letenka Easyjet Praha-Manchester na termín 29.01. 2024 pro cestující Jana Nová",
        "Letenka Ryanair Manchester-Praha na termín 31.01. 2024 pro cestující Jana Nová",
    ]
    table = "| Popis | Cena |\n|---|---|\n| Malování zdi včetně penetrace | 1 000,00 |\n"
    one = valid_invoice(line_items=[{"name": "Malování zdi", "total": "1000"}])
    assert complete_item_names(one, table).line_items[0].name == "Malování zdi včetně penetrace"


def test_item_name_kept_when_text_is_not_just_its_description():
    def name(item_names, md):
        inv = valid_invoice(line_items=[{"name": n, "total": "1"} for n in item_names])
        return complete_item_names(inv, md).line_items[0].name

    assert name(["Malování zdi"], "Malování zdi 2 ks 1 000,00 Kč") == "Malování zdi"  # whole row with amounts
    assert name(["Školení personálu", "Nový monitor"], "Školení personálu Nový monitor") == "Školení personálu"
    assert name(["Malování zdi"], "Malování zdi bílou\nMalování zdi modrou") == "Malování zdi"  # ambiguous
    assert name(["Oprava"], "Oprava střechy") == "Oprava"  # one word says too little
    assert name(["Malování zdi"], "Malování") == "Malování zdi"
