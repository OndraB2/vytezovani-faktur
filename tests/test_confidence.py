import json
import math
from decimal import Decimal

from app.confidence import _SpanParser, build_report, level, model_probabilities
from app.schema import Invoice


def tokens(text: str, logprob_for: dict[str, float]) -> list[dict]:
    """Tokenize per character; chars inside listed substrings get the given logprob."""
    lps = [0.0] * len(text)
    for sub, lp in logprob_for.items():
        i = text.index(sub)
        for j in range(i, i + len(sub)):
            lps[j] = lp
    return [{"token": c, "logprob": lp, "bytes": list(c.encode())} for c, lp in zip(text, lps)]


def test_span_parser_paths():
    text = json.dumps({"a": "xy", "n": None, "items": [{"q": 2.5}]})
    spans = _SpanParser(text).parse()
    assert text[slice(*spans["a"])] == "xy"
    assert text[slice(*spans["n"])] == "null"
    assert text[slice(*spans["items.0.q"])] == "2.5"


def test_model_probability_is_weakest_token():
    text = json.dumps({"supplier_ico": "12345679", "currency": "CZK"})
    probs = model_probabilities(text, tokens(text, {"5679": math.log(0.5)}))
    assert probs["supplier_ico"] == 0.5
    assert probs["currency"] == 1.0


def test_multibyte_values_map_correctly():
    text = json.dumps({"name": "Školení", "x": "a"}, ensure_ascii=False)
    # "Š" is 2 bytes in UTF-8; token offsets are byte-based, value spans char-based.
    toks = [{"token": t, "logprob": math.log(0.3) if t == "Š" else 0.0, "bytes": list(t.encode())} for t in text]
    probs = model_probabilities(text, toks)
    assert abs(probs["name"] - 0.3) < 1e-9
    assert probs["x"] == 1.0


SOURCE = """IČO: 12345679 DIČ: CZ12345679
Číslo faktury: FV-2025-0042  Datum vystavení: 3. 3. 2025
| Školení uživatelů | 2 | 2 500,00 | 5 000,00 |
Celkem k úhradě: 35 090,00 Kč"""


def test_grounding_normalizes_formats():
    inv = Invoice.model_validate({
        "supplier_ico": "12345679", "invoice_number": "FV-2025-0042", "issue_date": "2025-03-03",
        "total_amount": "35090", "currency": "CZK",
        "line_items": [{"name": "Školení uživatelů", "quantity": "2", "unit_price": "2500", "total": "5000"}],
    })
    rep = build_report(inv, SOURCE, {})
    assert all(f.grounded for f in rep.fields.values()), {k: f.grounded for k, f in rep.fields.items()}


def test_ungrounded_value_is_penalized():
    inv = Invoice(total_amount=Decimal("99999"))
    rep = build_report(inv, SOURCE, {"total_amount": 0.99})
    f = rep.fields["total_amount"]
    assert f.grounded is False
    assert level(f.score) != "high"


def test_empty_values_have_no_score():
    rep = build_report(Invoice(supplier_ico=None), SOURCE, {"supplier_ico": 0.99})
    assert "supplier_ico" not in rep.fields


def test_grounding_decodes_markdown_entities():
    src = '| 2 ks | Apple iMac 5K 2020 &#124; 27"  | 40 413,22 Kč |'
    inv = Invoice.model_validate({"line_items": [{"name": 'Apple iMac 5K 2020 | 27"'}]})
    assert build_report(inv, src, {}).fields["line_items.0.name"].grounded


def test_without_logprobs_grounding_decides():
    inv = Invoice(invoice_number="FV-2025-0042", total_amount=Decimal("99999"))
    rep = build_report(inv, SOURCE, {})
    assert level(rep.fields["invoice_number"].score) == "high"
    assert level(rep.fields["total_amount"].score) == "medium"


def test_grounding_us_invoice():
    src = """Invoice #: INV-2026-10042
Date: October 6, 2026
Due Date: November 5, 2026
| Server Migration (Hours) | 85 | $150.00 | $12,750.00 |
Total Due (USD) $66,890.25"""
    inv = Invoice.model_validate({
        "invoice_number": "INV-2026-10042", "issue_date": "2026-10-06", "due_date": "2026-11-05",
        "total_amount": "66890.25", "currency": "USD",
        "line_items": [{"name": "Server Migration (Hours)", "quantity": "85", "unit_price": "150", "total": "12750"}],
    })
    rep = build_report(inv, src, {})
    assert all(f.grounded for f in rep.fields.values()), {k: f.grounded for k, f in rep.fields.items()}


def test_number_notations():
    from app.confidence import _numbers
    nums = _numbers("12,750.00 | 12.750,00 | 35 090,00 | 2,5 | 1'500.00")
    assert {Decimal("12750"), Decimal("35090"), Decimal("2.5"), Decimal("1500")} <= nums


def test_czech_month_names():
    from datetime import date

    from app.confidence import _dates
    assert date(2026, 10, 6) in _dates("Datum vystavení: 6. října 2026")
