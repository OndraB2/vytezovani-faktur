import pytest

from app.config import settings
from helpers import FakeProcessing


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


@pytest.fixture
def fake_processing(monkeypatch):
    from app import main

    fake = FakeProcessing()
    monkeypatch.setattr(main, "process_document", fake)
    return fake


@pytest.fixture
def client(data_dir, fake_processing):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c
