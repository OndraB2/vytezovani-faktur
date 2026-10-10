from datetime import date
from types import SimpleNamespace

from docling_core.types.doc import BoundingBox, CoordOrigin
from docling_core.types.doc.page import BoundingRectangle, PdfCellRenderingMode, PdfTextCell, TextCell

from app.extraction import _page_tokens
from app.layout import build_layout, candidates, locate_fields, payload, split_words
from app.schema import Invoice

CHAR, HEIGHT = 5.0, 10.0  # synthetic glyph width and line height in points


def page(rows: list[tuple[float, list[tuple[str, float]]]]) -> list:
    """Visual rows of (text, left) phrases -> word tokens, like digital PDF word cells."""
    tokens = []
    for top, phrases in rows:
        for text, left in phrases:
            tokens += split_words(text, (left, top, left + CHAR * len(text), top + HEIGHT))
    return [(1, 595.0, 842.0, tokens)]


# Geometry of tests/make_sample_invoice.py (as Docling read it), plus a DUZP row with the same
# date as the issue date and a variable symbol equal to the invoice number.
SAMPLE = [
    (82, [("FAKTURA – DAŇOVÝ DOKLAD", 166)]),
    (153, [("IČO: 12345679", 57), ("IČO: 00000019", 303)]),
    (165, [("DIČ: CZ12345679", 57), ("DIČ: CZ00000019", 303)]),
    (206, [("Číslo faktury:", 150), ("20250042", 320)]),
    (224, [("Datum vystavení:", 150), ("3. 3. 2025", 320)]),
    (242, [("Datum zdanitelného plnění:", 150), ("3. 3. 2025", 320)]),
    (260, [("Datum splatnosti:", 150), ("17. 3. 2025", 320)]),
    (278, [("Variabilní symbol:", 150), ("20250042", 320)]),
    (318, [("Položka", 57), ("Počet", 315), ("Cena/ks", 380), ("Celkem bez DPH", 460)]),
    (336, [("Konzultace – návrh architektury", 57), ("8", 336), ("1 500,00", 383), ("12 000,00", 487)]),
    (354, [("Licence software (roční)", 57), ("1", 336), ("12 000,00", 377), ("12 000,00", 487)]),
    (372, [("Školení uživatelů", 57), ("2", 336), ("2 500,00", 383), ("5 000,00", 493)]),
    (408, [("Základ DPH 21 %:", 275), ("29 000,00 Kč", 466)]),
    (426, [("DPH 21 %:", 275), ("6 090,00 Kč", 472)]),
    (444, [("Celkem k úhradě:", 275), ("35 090,00 Kč", 453)]),
]

SAMPLE_INVOICE = Invoice.model_validate({
    "supplier_ico": "12345679", "supplier_dic": "CZ12345679", "invoice_number": "20250042",
    "issue_date": "2025-03-03", "due_date": "2025-03-17", "subtotal": "29000", "vat_rate": "21",
    "vat_amount": "6090", "total_amount": "35090", "currency": "CZK",
    "line_items": [
        {"name": "Konzultace – návrh architektury", "quantity": "8", "unit_price": "1500", "total": "12000"},
        {"name": "Licence software (roční)", "quantity": "1", "unit_price": "12000", "total": "12000"},
        {"name": "Školení uživatelů", "quantity": "2", "unit_price": "2500", "total": "5000"},
    ],
})


def located(rows, invoice) -> dict[str, tuple[float, float, str]]:
    """Field path -> (top, left, text) of the box it points to."""
    lay = build_layout(page(rows))
    cands = candidates(lay)
    return {p: (cands[i].box[1], round(cands[i].box[0]), cands[i].text)
            for p, i in locate_fields(invoice, lay, cands).items()}


def values(text: str) -> list:
    return [c for c in candidates(build_layout(page([(100, [(text, 50)])]))) if not c.phrase]


# --- words -> phrases -------------------------------------------------------------

def test_phrases_split_at_column_gaps():
    lay = build_layout(page([(100, [("Datum vystavení:", 150), ("3. 3. 2025", 320)])]))
    assert [" ".join(w.t for w in line.words) for line in lay.lines] == ["Datum vystavení:", "3. 3. 2025"]
    assert lay.lines[0].row == lay.lines[1].row


def test_ocr_cell_is_split_proportionally():
    words = split_words("IČO: 12345679", (100.0, 0.0, 230.0, 10.0))
    assert [w for w, _ in words] == ["IČO:", "12345679"]
    assert words[1][1][0] == 150.0 and words[1][1][2] == 230.0


# --- Docling adapter ----------------------------------------------------------------

def rect(l, t, r, b, origin=CoordOrigin.TOPLEFT):
    return BoundingRectangle.from_bounding_box(BoundingBox(l=l, t=t, r=r, b=b, coord_origin=origin))


def pdf_cell(text, box, mode=PdfCellRenderingMode.FILL_TEXT):
    return PdfTextCell(index=0, text=text, orig=text, rect=rect(*box), rendering_mode=mode,
                       widget=False, font_key="f", font_name="f")


def test_docling_tokens_use_visible_word_boxes_and_split_ocr_lines():
    words = [pdf_cell("Celkem:", (10, 10, 45, 20)), pdf_cell("100", (50, 10, 65, 20)),
             pdf_cell("hidden", (10, 30, 40, 40), PdfCellRenderingMode.INVISIBLE)]
    lines = [pdf_cell("Celkem: 100", (10, 10, 65, 20)),
             pdf_cell("hidden", (10, 30, 40, 40), PdfCellRenderingMode.INVISIBLE),
             TextCell(index=1, text="IČO: 1234", orig="", rect=rect(10, 50, 100, 60), from_ocr=True)]
    p = SimpleNamespace(size=SimpleNamespace(width=200, height=100), cells=lines,
                        parsed_page=SimpleNamespace(word_cells=words))
    tokens = _page_tokens(p)
    assert [t for t, _ in tokens] == ["Celkem:", "100", "IČO:", "1234"]
    assert tokens[1][1] == (50, 10, 65, 20)  # exact PDF word box
    assert tokens[3][1][0] == 10 + 90 * 5 / 9  # OCR word interpolated by characters


def test_docling_tokens_convert_bottom_left_origin():
    cell = pdf_cell("100", (50, 90, 65, 80))
    cell.rect = rect(50, 90, 65, 80, CoordOrigin.BOTTOMLEFT)
    p = SimpleNamespace(size=SimpleNamespace(width=200, height=100), cells=[cell],
                        parsed_page=SimpleNamespace(word_cells=[]))
    assert _page_tokens(p)[0][1] == (50, 10, 65, 20)


# --- candidate values -------------------------------------------------------------------

def test_dates_digital_and_ocr_without_dots():
    assert [c.date for c in values("Datum vystavení: 3. 3. 2025")] == ["2025-03-03"]
    assert [c.date for c in values("3 3 2025")] == ["2025-03-03"]
    assert [c.date for c in values("6. října 2026")] == ["2026-10-06"]


def test_amount_formatted_like_invoice_json():
    vals = values("35 090,00 Kč")
    assert [(c.amounts, c.currency) for c in vals] == [(["35090"], None), ([], "CZK")]


def test_codes_have_no_numbers_inside():
    vals = values("FV-2025-0042")
    assert [(c.code, c.amounts) for c in vals] == [("FV-2025-0042", [])]
    assert [c.amounts for c in values("110 00 Praha, 0,50")] == [["110"], ["0.5"]]  # no "00"


def test_percent_and_decimal_separator():
    assert [c.percent for c in values("DPH 21 %")] == [True]
    assert values("Množství 3,500 ks za 1 200,50")[0].amounts[0] == "3.5"
    assert values("Hours 3,500 at $12.50")[0].amounts[0] == "3500"


def test_payload_boxes_are_normalized():
    out = payload(build_layout(page([(421, [("17. 3. 2025", 297.5)])])), None)
    c = next(c for c in out["candidates"] if "date" in c["values"])
    assert c["bbox"][0] == 0.5 and c["bbox"][1] == 0.5
    assert c["values"] == {"date": "2025-03-17"} and out["sources"] == {}


# --- fields -> boxes ------------------------------------------------------------------------

def test_scalar_fields_follow_their_labels():
    src = located(SAMPLE, SAMPLE_INVOICE)
    assert src["issue_date"][0] == 224  # not the DUZP row with the same date
    assert src["due_date"][0] == 260
    assert src["invoice_number"][0] == 206  # not the equal variable symbol
    assert src["supplier_ico"][:2] == (153, 82)  # the supplier column, not the customer
    assert src["supplier_dic"][2] == "CZ12345679"
    assert src["subtotal"][0] == 408
    assert src["vat_amount"][0] == 426
    assert src["vat_rate"][0] == 426  # "DPH 21 %", not "Základ DPH 21 %"
    assert src["total_amount"][0] == 444
    assert src["currency"][:1] == (444,) and src["currency"][2] == "Kč"


def test_items_claim_their_row_and_column():
    src = located(SAMPLE, SAMPLE_INVOICE)
    assert src["line_items.0.total"][:2] == (336, 487)
    assert src["line_items.1.unit_price"][:2] == (354, 377)  # 3x "12 000,00" in the table
    assert src["line_items.1.total"][:2] == (354, 487)
    assert src["line_items.1.quantity"][:2] == (354, 336)
    assert src["line_items.2.name"] == (372, 57, "Školení uživatelů")


def test_single_item_subtotal_uses_summary_box():
    rows = [
        (318, [("Položka", 57), ("Počet", 315), ("Cena/ks", 380), ("Celkem bez DPH", 460)]),
        (336, [("Licence software", 57), ("1", 336), ("12 000,00", 377), ("12 000,00", 487)]),
        (408, [("Základ DPH:", 275), ("12 000,00 Kč", 466)]),
        (426, [("Celkem k úhradě:", 275), ("14 520,00 Kč", 453)]),
    ]
    inv = Invoice.model_validate({
        "subtotal": "12000", "total_amount": "14520",
        "line_items": [{"name": "Licence software", "quantity": "1", "unit_price": "12000", "total": "12000"}],
    })
    src = located(rows, inv)
    assert src["line_items.0.total"][:2] == (336, 487)
    assert src["subtotal"][0] == 408


def test_unlabelled_dates_issue_first_due_last():
    rows = [(100, [("1. 2. 2025", 50)]), (120, [("1. 2. 2025", 50)])]
    src = located(rows, Invoice.model_validate({"issue_date": "2025-02-01", "due_date": "2025-02-01"}))
    assert (src["issue_date"][0], src["due_date"][0]) == (100, 120)


def test_value_missing_from_document_has_no_source():
    assert "total_amount" not in located(SAMPLE, Invoice.model_validate({"total_amount": "99999"}))


def test_wrapped_item_name_spans_its_lines():
    """Row number and code in front of the name, the rest of the name on the next line."""
    rows = [
        (318, [("ř. Číslo Popis dodávky", 36), ("Množství", 261), ("Cena", 335), ("Celkem", 528)]),
        (336, [("1 89641 cidlina obtahovačka Premium 65", 36), ("1,000", 261), ("85,95", 335), ("104,00", 528)]),
        (345, [("x 150 x 0,7 mm", 74)]),
        (355, [("2 48630 Hoblovací nůž", 36), ("1,000", 261), ("404,13", 330), ("489,00", 528)]),
    ]
    inv = Invoice.model_validate({"line_items": [
        {"name": "cidlina obtahovačka Premium 65 x 150 x 0,7 mm", "quantity": "1", "total": "104"},
        {"name": "Hoblovací nůž", "quantity": "1", "total": "489"},
    ]})
    src = located(rows, inv)
    assert src["line_items.0.name"] == (336, 74, "cidlina obtahovačka Premium 65 x 150 x 0,7 mm")
    assert src["line_items.1.name"] == (355, 36 + 8 * CHAR, "Hoblovací nůž")
    lay = build_layout(page(rows))
    out = payload(lay, inv)
    c = out["candidates"][out["sources"]["line_items.0.name"]]
    assert c["values"] == {"text": "cidlina obtahovačka Premium 65 x 150 x 0,7 mm"}
    assert c["bbox"][3] == round(355 / 842, 5)  # down to the bottom of the wrapped line


def test_identical_item_rows_stay_separate():
    rows = [
        (318, [("Položka", 57), ("Počet", 315), ("Cena/ks", 380), ("Celkem", 487)]),
        (336, [("Licence software (roční)", 57), ("1", 336), ("3 950,00", 383), ("3 950,00", 487)]),
        (354, [("Licence software (roční)", 57), ("1", 336), ("3 950,00", 383), ("3 950,00", 487)]),
    ]
    item = {"name": "Licence software (roční)", "quantity": "1", "unit_price": "3950", "total": "3950"}
    src = located(rows, Invoice.model_validate({"line_items": [item, item]}))
    assert src["line_items.0.name"] == (336, 57, "Licence software (roční)")
    assert src["line_items.1.name"] == (354, 57, "Licence software (roční)")
    assert src["line_items.1.total"][:2] == (354, 487)


# --- schema 1.1 fields ------------------------------------------------------------------

def test_duzp_variable_symbol_and_buyer_located():
    inv = SAMPLE_INVOICE.model_copy(update={
        "taxable_supply_date": date(2025, 3, 3), "variable_symbol": "20250042",
        "buyer_ico": "00000019", "buyer_dic": "CZ00000019",
    })
    loc = located(SAMPLE, inv)
    assert loc["issue_date"][0] == 224 and loc["taxable_supply_date"][0] == 242
    assert loc["invoice_number"][0] == 206 and loc["variable_symbol"][0] == 278
    assert loc["buyer_ico"][0] == 153 and loc["buyer_ico"][1] > 300
    assert loc["buyer_dic"][0] == 165 and loc["buyer_dic"][1] > 300
    assert loc["supplier_ico"][1] < 300


PAYMENT = [
    (470, [("Bankovní účet:", 57), ("19 - 2000145399 / 0800", 150)]),
    (488, [("IBAN:", 57), ("CZ65 0800 0000 1920 0014 5399 GIBACZPX", 150)]),
]


def test_account_and_iban_candidates():
    assert [c.account for c in values("Účet: 168067890 / 0300") if c.account] == ["168067890/0300"]
    assert [c.iban for c in values("IBAN CZ6508000000192000145399") if c.iban] == ["CZ6508000000192000145399"]
    assert not [c for c in values("DIČ: CZ12345679 1.3.2026") if c.iban or c.account]


def test_account_and_iban_located():
    inv = SAMPLE_INVOICE.model_copy(update={
        "supplier_bank_account": "19-2000145399/0800", "supplier_iban": "CZ6508000000192000145399"})
    loc = located(SAMPLE + PAYMENT, inv)
    assert loc["supplier_bank_account"] == (470, 150, "19 - 2000145399 / 0800")
    assert loc["supplier_iban"][::2] == (488, "CZ65 0800 0000 1920 0014 5399")
    lay = build_layout(page(SAMPLE + PAYMENT))
    pub = payload(lay, inv)
    assert pub["candidates"][pub["sources"]["supplier_bank_account"]]["values"] == {"account": "19-2000145399/0800"}


# Recap of a Pohoda-style invoice: the rate row and a "Celkem" row with the same amounts.
RECAP = [
    (500, [("Sazba", 57), ("Základ", 200), ("DPH", 300), ("Celkem", 400)]),
    (518, [("Základní", 57), ("21 %", 150), ("530,58", 200), ("111,42", 300), ("642,00", 400)]),
    (536, [("Celkem :", 57), ("530,58", 200), ("111,42", 300), ("642,00", 400)]),
    (560, [("Celkem bez DPH:", 275), ("530,58", 400)]),
    (578, [("Celkem k úhradě:", 275), ("642,00 Kč", 400)]),
]


def test_vat_recap_located_on_rate_row():
    inv = Invoice.model_validate({
        "subtotal": "530.58", "vat_amount": "111.42", "total_amount": "642", "currency": "CZK",
        "vat_breakdown": [{"rate": "21", "base": "530.58", "vat": "111.42"}],
    })
    loc = located(RECAP, inv)
    assert loc["vat_breakdown.0.rate"] == (518, 150, "21")
    assert loc["vat_breakdown.0.base"] == (518, 200, "530,58")
    assert loc["vat_breakdown.0.vat"] == (518, 300, "111,42")
    assert loc["subtotal"][0] == 560


def test_party_names_located():
    rows = [
        (60, [("ŠIMEK proficentrum s.r.o., Hlavní 12, Praha", 57)]),
        (100, [("Odběratel: Firma s.r.o.", 303)]),
        (700, [("ŠIMEK proficentrum s.r.o.", 57)]),
    ]
    inv = Invoice(supplier_name="ŠIMEK proficentrum s.r.o.", buyer_name="Firma s.r.o.")
    loc = located(rows, inv)
    assert loc["supplier_name"][0] == 60 and loc["supplier_name"][2].startswith("ŠIMEK proficentrum")
    assert loc["buyer_name"][::2] == (100, "Firma s.r.o.")
