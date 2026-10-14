"""One company never reaches another's documents; nothing under /api works without a login."""

import re

import pytest
from fastapi.routing import APIRoute

from app import auth, storage
from app.main import app
from helpers import ORG_A, ORG_B, PDF, sample_invoice, seed_doc

INV = "{http://www.stormware.cz/schema/version_2/invoice.xsd}"


def routes(prefix="/api"):
    for r in app.routes:
        if isinstance(r, APIRoute) and r.path.startswith(prefix):
            for method in r.methods - {"HEAD"}:
                yield method, r.path


def fill(path: str, doc_id: str) -> str:
    return re.sub(r"\{\w+\}", lambda m: doc_id if m[0] == "{doc_id}" else "1", path)


def call(c, method, url):
    return c.request(method, url, json={} if method in ("POST", "PUT") else None)


def test_every_document_route_hides_other_companies_documents(client, client_b):
    """A new /documents/{doc_id} route that forgets owned_meta fails here."""
    doc_id = seed_doc("approved", org_id=ORG_A)
    doc_routes = [(m, p) for m, p in routes() if "{doc_id}" in p]
    assert len(doc_routes) >= 10
    for method, path in doc_routes:
        r = call(client_b, method, fill(path, doc_id))
        assert r.status_code == 404, f"{method} {path}: {r.status_code}"
    assert storage.exists(doc_id) and storage.load_meta(doc_id).status == "approved"


def test_every_api_route_needs_a_login(client, anon):
    doc_id = seed_doc("approved")
    for method, path in routes():
        if path in auth.PUBLIC_PATHS:
            continue
        r = call(anon, method, fill(path, doc_id))
        assert r.status_code == 401, f"{method} {path}: {r.status_code}"


def test_list_and_upload_per_company(client, client_b):
    a = seed_doc(org_id=ORG_A)
    b = client_b.post("/api/documents", files={"file": ("b.pdf", PDF)}).json()["id"]
    assert storage.load_meta(b).org_id == ORG_B
    assert [d["id"] for d in client.get("/api/documents").json()] == [a]
    assert [d["id"] for d in client_b.get("/api/documents").json()] == [b]


def test_same_invoice_at_two_companies_is_no_duplicate(client, client_b):
    a = seed_doc(org_id=ORG_A)
    seed_doc(org_id=ORG_B)
    assert client.get(f"/api/documents/{a}").json()["duplicates"] == []
    assert client.get("/api/documents").json()[0]["duplicates"] == []


@pytest.mark.parametrize("fmt", ["json", "isdoc", "pohoda"])
def test_bulk_export_skips_other_companies_documents(client, client_b, fmt):
    mine = seed_doc("parsed")
    client.post(f"/api/documents/{mine}/approve", json=sample_invoice().model_dump(mode="json"))
    theirs = seed_doc("approved", org_id=ORG_B)
    r = client.post("/api/export", json={"ids": [mine, theirs], "format": fmt})
    assert r.status_code == 422
    assert r.json()["detail"] == [{"id": theirs, "source_filename": None, "message": "Dokument nenalezen"}]
    r = client.post("/api/export", json={"ids": [mine, theirs], "format": fmt, "skip_invalid": True})
    assert r.status_code == 200 and r.headers["x-skipped-documents"] == "1"
    assert storage.load_meta(theirs).exports == {}


def test_exports_use_the_companys_settings(client, client_b):
    import lxml.etree as ET

    client.put("/api/org", json=client.get("/api/org").json() | {"pohoda_accounting": "3Fv"})
    inv = sample_invoice(buyer_ico="45274649").model_dump(mode="json")
    ids = {}
    for c, org_id in ((client, ORG_A), (client_b, ORG_B)):
        ids[org_id] = seed_doc("parsed", org_id=org_id)
        c.post(f"/api/documents/{ids[org_id]}/approve", json=inv)
    a = ET.fromstring(client.get(f"/api/documents/{ids[ORG_A]}/export?format=pohoda").content)
    b = ET.fromstring(client_b.get(f"/api/documents/{ids[ORG_B]}/export?format=pohoda").content)
    assert (a.get("ico"), b.get("ico")) == ("27082440", "45274649")
    assert a.findtext(f".//{INV}accounting/*") == "3Fv" and b.find(f".//{INV}accounting") is None
    # The buyer on the invoice is B: a warning at A, none at B.
    warn = lambda c, i: [w["field"] for w in c.get(f"/api/documents/{i}").json()["exports"]["isdoc"]["warnings"]]
    assert "buyer_ico" in warn(client, ids[ORG_A]) and "buyer_ico" not in warn(client_b, ids[ORG_B])


def test_approval_records_the_user(client):
    doc_id = seed_doc("parsed")
    client.post(f"/api/documents/{doc_id}/approve", json=sample_invoice().model_dump(mode="json"))
    assert storage.load_meta(doc_id).approved_by == "admin@a.cz"
