import pytest

from app import auth, db
from app.config import settings
from helpers import ORG_A, ORG_B, FakeProcessing, login, make_org, make_user


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "cookie_secure", False)  # the test client talks plain http
    db.init()
    auth.throttle.clear()
    return tmp_path


@pytest.fixture
def fake_processing(monkeypatch):
    from app import main

    fake = FakeProcessing()
    monkeypatch.setattr(main, "process_document", fake)
    return fake


@pytest.fixture
def orgs(data_dir):
    """Company A (with its own company details) and B, each with an admin."""
    a, b = make_org(ORG_A), make_org(ORG_B, name="Jiná firma a.s.", ico="45274649", dic="CZ45274649")
    make_user(a.id, "admin@a.cz")
    make_user(b.id, "admin@b.cz")
    return a, b


@pytest.fixture
def client(orgs, fake_processing):
    """Logged in as the admin of company A; runs the app's startup (the processing queue)."""
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        login(c, "admin@a.cz")
        yield c


@pytest.fixture
def client_b(client):
    """Logged in as the admin of company B, next to `client` (whose startup it shares)."""
    from fastapi.testclient import TestClient

    from app.main import app

    c = TestClient(app)
    login(c, "admin@b.cz")
    return c


@pytest.fixture
def anon(client):
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)
