"""Shared test helpers (tests/ is not a package, so they are imported as `helpers`)."""

import threading
from datetime import date, datetime, timezone
from decimal import Decimal

from app import auth, db, storage
from app.config import settings
from app.schema import ExtractionInfo, Invoice, InvoiceLLM

PDF = b"%PDF-1.4\n%fake\n"
# Two client companies: the logged-in `client` is a user of A, `client_b` of B.
ORG_A = "aaaaaaaa-0000-4000-8000-000000000001"
ORG_B = "bbbbbbbb-0000-4000-8000-000000000002"
OWN_A = dict(name="Naše firma s.r.o.", ico="27082440", dic="CZ27082440", street="Vymyšlená 123/4",
             city="Praha 1", zip="110 00")
PASSWORD = "spravne-heslo-123"


def make_org(org_id: str = ORG_A, **profile) -> db.Org:
    """A company with a known id (db.create_org makes a random one)."""
    org = db.Org(**(OWN_A | profile), id=org_id, created_at=datetime.now(timezone.utc))
    with db.connect() as c:
        c.execute("INSERT INTO orgs (id, data) VALUES (?, ?)", (org.id, org.model_dump_json()))
    return org


def make_user(org_id: str, email: str, role: str = "admin", password: str | None = PASSWORD) -> db.User:
    user = db.create_user(org_id, email, role)
    if password:
        db.set_password(user.id, auth.hash_password(password))
    return user


def login(client, email: str, password: str = PASSWORD):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r


def llm_invoice(**fields) -> InvoiceLLM:
    """A model output: every field is required in the LLM schema, so unset ones are null."""
    empty = {f: None for f in InvoiceLLM.model_fields} | {"line_items": [], "vat_breakdown": []}
    return InvoiceLLM(**(empty | fields))


def sample_invoice(**overrides) -> Invoice:
    data = dict(
        supplier_ico="12345679",
        supplier_dic="CZ12345679",
        invoice_number="FV-2025-0042",
        issue_date=date(2025, 3, 3),
        due_date=date(2025, 3, 17),
        subtotal=Decimal("1000"),
        vat_rate=Decimal("21"),
        vat_amount=Decimal("210"),
        total_amount=Decimal("1210"),
        currency="CZK",
        line_items=[{"name": "Služba", "quantity": "2", "unit_price": "500", "total": "1000"}],
    )
    data.update(overrides)
    return Invoice.model_validate(data)


class FakeProcessing:
    """Stands in for OCR + LLM: writes a fixed draft. `gate` lets a test hold the worker."""

    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()
        self.done = threading.Event()
        self.calls: list[str] = []
        self.invoice = sample_invoice()

    def __call__(self, doc_id: str, provider: str) -> None:
        storage.update_meta(doc_id, status="processing")
        self.gate.wait(10)
        self.calls.append(doc_id)
        storage.save_markdown(doc_id, "Faktura FV-2025-0042")
        storage.save_llm_output(doc_id, self.invoice)
        storage.save_draft(doc_id, self.invoice)
        storage.update_meta(doc_id, status="parsed", pending_provider=None,
                            extraction=ExtractionInfo(provider=provider, model="fake"))
        self.done.set()


def seed_doc(status: str = "parsed", invoice: Invoice | None = None, filename: str = "faktura.pdf",
             org_id: str = ORG_A) -> str:
    meta = storage.create(filename, "pdf", PDF, org_id=org_id)
    inv = invoice or sample_invoice()
    storage.save_llm_output(meta.id, inv)
    storage.save_draft(meta.id, inv)
    storage.update_meta(meta.id, status=status, extraction=ExtractionInfo(provider="ollama", model="fake"))
    return meta.id


def wait_status(client, doc_id: str, status: str, timeout: float = 5) -> dict:
    import time

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        doc = client.get(f"/api/documents/{doc_id}").json()
        if doc["meta"]["status"] == status:
            return doc
        time.sleep(0.02)
    raise AssertionError(f"{doc_id} did not reach {status}: {doc['meta']['status']}")
