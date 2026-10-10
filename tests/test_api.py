import pytest

from app import storage
from app.config import settings

from helpers import PDF, seed_doc, wait_status


def upload(client, name="faktura.pdf", content=PDF, **form):
    return client.post("/api/documents", files={"file": (name, content)}, data=form)


# --- upload -----------------------------------------------------------------------

@pytest.mark.parametrize("name,content", [
    ("faktura.txt", b"hello"),
    ("faktura.pdf", b"\x89PNG\r\n\x1a\n...."),  # content does not match the extension
])
def test_upload_rejects_unsupported_files(client, name, content):
    assert upload(client, name, content).status_code == 415


def test_upload_rejects_large_files(client, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 0)
    assert upload(client).status_code == 413


@pytest.mark.parametrize("form,code", [
    ({"provider": "nope"}, 400),
    ({"provider": "openai", "cloud_consent": "true"}, 400),  # no key configured
])
def test_upload_checks_provider(client, monkeypatch, form, code):
    monkeypatch.setattr(settings, "openai_api_key", None)
    assert upload(client, **form).status_code == code


def test_cloud_upload_needs_consent(client, monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    r = upload(client, provider="openai")
    assert r.status_code == 400
    assert "souhlas" in r.json()["detail"]


def test_upload_is_queued_and_processed(client, fake_processing):
    r = upload(client)
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "queued" and body["queue_position"] == 0
    doc = wait_status(client, body["id"], "parsed")
    assert doc["invoice"]["invoice_number"] == "FV-2025-0042"
    assert doc["meta"]["pending_provider"] is None


# --- queue ------------------------------------------------------------------------

def test_queue_positions_cancel_and_conflicts(client, fake_processing):
    fake_processing.gate.clear()  # hold the worker on the first document
    ids = [upload(client).json()["id"] for _ in range(3)]
    wait_status(client, ids[0], "processing")
    listed = {d["id"]: d["queue_position"] for d in client.get("/api/documents").json()}
    assert [listed[i] for i in ids] == [0, 1, 2]

    assert client.post(f"/api/documents/{ids[1]}/extract", json={}).status_code == 409
    assert client.put(f"/api/documents/{ids[1]}/draft", json={}).status_code == 409
    assert client.post(f"/api/documents/{ids[1]}/approve", json={}).status_code == 409
    assert client.delete(f"/api/documents/{ids[0]}").status_code == 409  # running
    assert client.delete(f"/api/documents/{ids[1]}").status_code == 204  # waiting → cancelled

    fake_processing.gate.set()
    wait_status(client, ids[2], "parsed")
    assert ids[1] not in fake_processing.calls


def test_restart_requeues_local_jobs_only(data_dir, fake_processing):
    from fastapi.testclient import TestClient

    from app.main import app

    local = storage.create("a.pdf", "pdf", PDF).id
    storage.update_meta(local, status="queued", pending_provider="ollama")
    cloud = storage.create("b.pdf", "pdf", PDF).id
    storage.update_meta(cloud, status="queued", pending_provider="openai")
    running = storage.create("c.pdf", "pdf", PDF).id
    storage.update_meta(running, status="processing", pending_provider="ollama")

    with TestClient(app) as c:
        wait_status(c, local, "parsed")
        assert storage.load_meta(cloud).status == "failed"
        assert storage.load_meta(running).status == "failed"


def test_reextract_queues_document(client, fake_processing):
    doc_id = seed_doc("parsed")
    r = client.post(f"/api/documents/{doc_id}/extract", json={"provider": "ollama"})
    assert r.status_code == 202 and r.json()["status"] == "queued"
    wait_status(client, doc_id, "parsed")
    assert fake_processing.calls == [doc_id]


def test_unknown_or_invalid_ids(client):
    assert client.get("/api/documents/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get("/api/documents/..%2F..%2Fetc").status_code == 404


# --- approve / export -------------------------------------------------------------

def test_approve_and_export_json(client):
    doc_id = seed_doc("parsed")
    assert client.get(f"/api/documents/{doc_id}/export").status_code == 409
    inv = client.get(f"/api/documents/{doc_id}").json()["invoice"]
    r = client.post(f"/api/documents/{doc_id}/approve", json=inv)
    assert r.status_code == 200
    r = client.get(f"/api/documents/{doc_id}/export")
    assert r.status_code == 200
    assert r.json()["invoice"]["invoice_number"] == "FV-2025-0042"
    assert 'filename="faktura.json"' in r.headers["content-disposition"]
