from decimal import Decimal

from app import duplicates, storage, summary
from app.confidence import ConfidenceReport, FieldConfidence
from helpers import ORG_A, ORG_B, sample_invoice, seed_doc


def seeded(status="parsed", **fields) -> str:
    doc_id = seed_doc(status, sample_invoice(**fields))
    summary.refresh(doc_id)
    return doc_id


def test_keys():
    assert summary.duplicate_keys(sample_invoice(invoice_number="FV 2025/0042")) == ["12345679|invoice_number|fv20250042"]
    assert summary.duplicate_keys(sample_invoice(invoice_number=None, variable_symbol="00420")) == \
        ["12345679|variable_symbol|420"]
    foreign = sample_invoice(supplier_ico=None, supplier_dic="SK2345678901")
    assert summary.duplicate_keys(foreign)[0].startswith("SK2345678901|")
    assert summary.duplicate_keys(sample_invoice(supplier_ico=None, supplier_dic=None)) == []


def test_same_supplier_and_number_is_a_duplicate(data_dir):
    first = seeded("approved", invoice_number="FV-2025-0042")
    other = seeded(invoice_number="FV-2025-0043")
    inv = sample_invoice(invoice_number="fv 2025 0042")
    found = duplicates.find("00000000-0000-0000-0000-000000000000", inv, ORG_A)
    assert [(d.id, d.match, d.status) for d in found] == [(first, "invoice_number", "approved")]
    assert other not in {d.id for d in found}
    [issue] = duplicates.issues(found)
    assert issue.field == "invoice_number" and "faktura.pdf" in issue.message and "schváleno" in issue.message


def test_document_is_not_its_own_duplicate_and_suppliers_differ(data_dir):
    doc_id = seeded()
    assert duplicates.find(doc_id, sample_invoice(), ORG_A) == []
    assert duplicates.find("x", sample_invoice(supplier_ico="00000019"), ORG_A) == []


def test_another_company_is_no_duplicate(data_dir):
    seeded()
    assert duplicates.find("x", sample_invoice(), ORG_B) == []


def test_missing_summaries_are_built_on_demand(data_dir):
    doc_id = seed_doc("parsed")  # no summary yet, like documents from before summaries
    assert storage.load_meta(doc_id).summary is None
    assert [d.id for d in duplicates.find("x", sample_invoice(), ORG_A)] == [doc_id]
    assert storage.load_meta(doc_id).summary.invoice_number == "FV-2025-0042"


def test_summary_counts(data_dir):
    doc_id = seed_doc("parsed", sample_invoice(supplier_ico="12345678"))  # bad checksum: 1 error
    storage.save_confidence(doc_id, ConfidenceReport(overall=0.7, fields={
        "invoice_number": FieldConfidence(score=0.5, grounded=True),
        "total_amount": FieldConfidence(score=0.95, grounded=True),
        "line_items.0.total": FieldConfidence(score=0.4, grounded=False),
    }))
    s = summary.build(doc_id)
    assert (s.errors, s.confidence, s.uncertain, s.total_amount) == (1, 0.7, 2, Decimal("1210"))
    # An edited value is no longer uncertain.
    storage.save_draft(doc_id, sample_invoice(supplier_ico="12345678", invoice_number="FV-2025-0099"))
    assert summary.build(doc_id).uncertain == 1


def test_list_and_detail_show_duplicates(client):
    a = seed_doc("approved")
    b = seed_doc("parsed")
    c = seed_doc("parsed", sample_invoice(invoice_number="OTHER-1"))
    listed = {d["id"]: d for d in client.get("/api/documents").json()}
    assert listed[a]["duplicates"] == [b] and listed[b]["duplicates"] == [a] and listed[c]["duplicates"] == []
    assert listed[a]["summary"]["invoice_number"] == "FV-2025-0042"
    doc = client.get(f"/api/documents/{b}").json()
    assert [d["id"] for d in doc["duplicates"]] == [a]
    assert any(i["field"] == "invoice_number" and "duplicita" in i["message"] for i in doc["issues"])
    v = client.post(f"/api/documents/{c}/validate", json=sample_invoice().model_dump(mode="json")).json()
    assert {d["id"] for d in v["duplicates"]} == {a, b}


def test_summary_follows_draft_and_approval(client):
    doc_id = seed_doc("parsed")
    client.put(f"/api/documents/{doc_id}/draft", json=sample_invoice(invoice_number="NEW-1").model_dump(mode="json"))
    assert storage.load_meta(doc_id).summary.invoice_number == "NEW-1"
    client.post(f"/api/documents/{doc_id}/approve", json=sample_invoice(invoice_number="NEW-2").model_dump(mode="json"))
    s = storage.load_meta(doc_id).summary
    assert s.invoice_number == "NEW-2" and s.approved_at is not None
