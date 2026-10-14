import threading
import time
from concurrent.futures import ThreadPoolExecutor

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from app import auth, db
from app.config import settings
from helpers import ORG_A, PASSWORD, login, make_user


def me(c):
    return c.get("/api/me")


def test_login_and_logout(client, anon):
    assert me(client).json()["org"]["name"] == "Naše firma s.r.o."
    assert me(anon).status_code == 401
    assert client.post("/api/auth/logout").status_code == 204
    assert me(client).status_code == 401


def test_session_cookie_flags(anon, monkeypatch):
    monkeypatch.setattr(settings, "cookie_secure", True)
    cookie = login(anon, "admin@a.cz").headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie


def test_wrong_password_and_unknown_user(anon):
    for email, password in (("admin@a.cz", "spatne-heslo-123"), ("nikdo@a.cz", PASSWORD)):
        r = anon.post("/api/auth/login", json={"email": email, "password": password})
        assert r.status_code == 401 and r.json()["detail"] == "Nesprávný e-mail nebo heslo"


def test_login_is_throttled(anon):
    for _ in range(5):
        anon.post("/api/auth/login", json={"email": "admin@a.cz", "password": "spatne-heslo-123"})
    r = anon.post("/api/auth/login", json={"email": "ADMIN@a.cz", "password": PASSWORD})
    assert r.status_code == 429


def test_parallel_login_attempts_cannot_exceed_the_limit(anon):
    from app.main import app

    def attempt(i):
        with TestClient(app) as c:
            return c.post("/api/auth/login", json={"email": "admin@a.cz", "password": f"spatne-heslo-{i}"}).status_code

    with ThreadPoolExecutor(20) as ex:
        codes = list(ex.map(attempt, range(20)))
    assert codes.count(401) == auth.MAX_FAILURES and codes.count(429) == 20 - auth.MAX_FAILURES


def test_one_address_trying_many_accounts_is_throttled(anon, monkeypatch):
    monkeypatch.setattr(auth, "MAX_FAILURES_PER_IP", 3)
    for _ in range(5):  # correct passwords (colleagues behind one NAT) don't count
        login(anon, "admin@a.cz")
    for i in range(3):
        anon.post("/api/auth/login", json={"email": f"nekdo-{i}@a.cz", "password": PASSWORD})
    assert anon.post("/api/auth/login", json={"email": "admin@a.cz", "password": PASSWORD}).status_code == 429


def test_throttle_forgets_old_attempts(monkeypatch):
    t = auth._Throttle()
    for i in range(10):
        assert t.attempt(((f"nekdo-{i}@a.cz", "1.2.3.4"), 5))
    monkeypatch.setattr(auth, "FAILURE_WINDOW_S", 0)  # the window has passed
    t.attempt((("admin@a.cz", "1.2.3.4"), 5))
    assert list(t._attempts) == [("admin@a.cz", "1.2.3.4")]


def test_password_hashing_is_limited(anon, monkeypatch):
    monkeypatch.setattr(auth, "_hashing_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(auth, "HASHING_WAIT_S", 0.01)
    auth._hashing_slots.acquire()  # every slot busy
    r = anon.post("/api/auth/login", json={"email": "admin@a.cz", "password": PASSWORD})
    assert r.status_code == 503


def test_overlong_password_is_rejected_before_hashing(anon):
    r = anon.post("/api/auth/login", json={"email": "admin@a.cz", "password": "x" * (auth.MAX_PASSWORD + 1)})
    assert r.status_code == 422


def test_rehash_keeps_other_sessions(client, anon):
    old = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash(PASSWORD)
    with db.connect() as c:
        c.execute("UPDATE users SET password_hash = ? WHERE email = 'admin@a.cz'", (old,))
    login(anon, "admin@a.cz")
    assert me(client).status_code == 200  # the other device stays logged in
    with db.connect() as c:
        new = c.execute("SELECT password_hash FROM users WHERE email = 'admin@a.cz'").fetchone()[0]
    assert new != old and not auth._hasher.check_needs_rehash(new)


def test_expired_session(client):
    with db.connect() as c:
        c.execute("UPDATE sessions SET expires_at = ?", (int(time.time()) - 1,))
    assert me(client).status_code == 401


def test_user_without_password_cannot_log_in(orgs, anon):
    make_user(ORG_A, "novy@a.cz", password=None)
    assert anon.post("/api/auth/login", json={"email": "novy@a.cz", "password": ""}).status_code == 401


def test_invitation_link_sets_password_once(client, anon):
    r = client.post("/api/org/users", json={"email": " Kolega@A.cz ", "role": "member"})
    assert r.status_code == 201
    assert "/login.html#token=" in r.json()["link"]  # in the fragment: never in the server's logs
    token = r.json()["link"].split("#token=")[1]
    assert r.json()["user"]["email"] == "kolega@a.cz" and not r.json()["user"]["has_password"]
    assert anon.post("/api/auth/set-password", json={"token": token, "password": "kratke"}).status_code == 422
    r = anon.post("/api/auth/set-password", json={"token": token, "password": "nove-heslo-456"})
    assert r.status_code == 200 and me(anon).json()["user"]["email"] == "kolega@a.cz"
    assert anon.post("/api/auth/set-password", json={"token": token, "password": "jine-heslo-789"}).status_code == 400
    assert client.post("/api/org/users", json={"email": "kolega@a.cz"}).status_code == 409


def test_reset_link_ends_other_sessions(client, anon):
    user_id = next(u["id"] for u in client.get("/api/org/users").json() if u["email"] == "admin@a.cz")
    token = client.post(f"/api/org/users/{user_id}/password-link").json()["link"].split("token=")[1]
    anon.post("/api/auth/set-password", json={"token": token, "password": "nove-heslo-456"})
    assert me(client).status_code == 401 and me(anon).status_code == 200


def test_new_password_link_replaces_the_older_one(client, anon):
    user_id = client.post("/api/org/users", json={"email": "kolega@a.cz"}).json()["user"]["id"]
    first, second = (client.post(f"/api/org/users/{user_id}/password-link").json()["link"].split("#token=")[1]
                     for _ in range(2))
    assert anon.post("/api/auth/set-password", json={"token": first, "password": "nove-heslo-456"}).status_code == 400
    assert anon.post("/api/auth/set-password", json={"token": second, "password": "nove-heslo-456"}).status_code == 200


def test_change_password(client, anon):
    login(anon, "admin@a.cz")
    bad = {"current_password": "spatne-heslo-123", "new_password": "nove-heslo-456"}
    assert client.post("/api/auth/password", json=bad).status_code == 400
    ok = {"current_password": PASSWORD, "new_password": "nove-heslo-456"}
    assert client.post("/api/auth/password", json=ok).status_code == 200
    assert me(client).status_code == 200 and me(anon).status_code == 401  # the other session ended
    login(anon, "admin@a.cz", "nove-heslo-456")


def test_change_password_is_throttled(client):
    bad = {"current_password": "spatne-heslo-123", "new_password": "nove-heslo-456"}
    for _ in range(auth.MAX_FAILURES):
        assert client.post("/api/auth/password", json=bad).status_code == 400
    ok = {"current_password": PASSWORD, "new_password": "nove-heslo-456"}
    assert client.post("/api/auth/password", json=ok).status_code == 429


def test_csrf_origin_check(client, monkeypatch):
    evil = {"origin": "https://evil.example"}
    assert client.post("/api/auth/logout", headers=evil).status_code == 403
    assert client.post("/api/auth/login", headers=evil, json={"email": "x", "password": "y"}).status_code == 403
    assert client.get("/api/me", headers=evil).status_code == 200  # reads are not state changes
    monkeypatch.setattr(settings, "public_url", "https://faktury.example.cz")
    assert client.post("/api/auth/logout", headers={"origin": "http://testserver"}).status_code == 403
    assert client.post("/api/auth/logout", headers={"origin": "https://faktury.example.cz"}).status_code == 204


def test_member_cannot_manage_the_company(client, anon):
    make_user(ORG_A, "clen@a.cz", role="member")
    login(anon, "clen@a.cz")
    assert anon.get("/api/org").status_code == 200
    assert anon.put("/api/org", json={"name": "Přejmenováno"}).status_code == 403
    assert anon.get("/api/org/users").status_code == 403
    assert anon.post("/api/org/users", json={"email": "x@a.cz"}).status_code == 403


def test_company_settings(client):
    org = client.get("/api/org").json()
    assert client.put("/api/org", json=org | {"ico": "12345678"}).status_code == 422  # bad checksum
    r = client.put("/api/org", json=org | {"name": " Nový název ", "pohoda_accounting": "3Fv", "street": " "})
    assert r.status_code == 200
    saved = client.get("/api/org").json()
    assert (saved["name"], saved["pohoda_accounting"], saved["street"]) == ("Nový název", "3Fv", None)
    assert saved["cloud_consent_at"] is None  # not the company's to change
    assert client.post("/api/org/ares", json={"ico": "27082440"}).status_code == 409  # registers off


def test_admin_removes_users_of_own_company_only(client, client_b):
    users = client.get("/api/org/users").json()
    assert [u["email"] for u in users] == ["admin@a.cz"]
    assert client.delete(f"/api/org/users/{users[0]['id']}").status_code == 409  # not oneself
    other = client.post("/api/org/users", json={"email": "kolega@a.cz"}).json()["user"]
    assert client_b.delete(f"/api/org/users/{other['id']}").status_code == 404
    assert client_b.post(f"/api/org/users/{other['id']}/password-link").status_code == 404
    assert client.delete(f"/api/org/users/{other['id']}").status_code == 204
    assert [u["email"] for u in client.get("/api/org/users").json()] == ["admin@a.cz"]


def test_company_consent_replaces_per_upload_consent(client, monkeypatch):
    from datetime import datetime, timezone

    from helpers import PDF

    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    files = {"file": ("faktura.pdf", PDF)}
    assert client.post("/api/documents", files=files, data={"provider": "openai"}).status_code == 400
    db.update_org(ORG_A, cloud_consent_at=datetime.now(timezone.utc))
    assert client.get("/api/config").json()["cloud_consent"] is True
    assert client.post("/api/documents", files=files, data={"provider": "openai"}).status_code == 201


def test_default_provider(client, monkeypatch, fake_processing):
    from helpers import PDF, wait_status

    monkeypatch.setattr(settings, "ollama_enabled", False)
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(settings, "groq_api_key", None)
    assert client.get("/api/config").json()["providers"] == ["openai"]
    files = {"file": ("faktura.pdf", PDF)}
    assert client.post("/api/documents", files=files, data={"provider": "ollama"}).status_code == 400
    r = client.post("/api/documents", files=files, data={"cloud_consent": "true"})
    assert r.status_code == 201
    assert wait_status(client, r.json()["id"], "parsed")["meta"]["extraction"]["provider"] == "openai"


def test_security_headers(anon):
    page = anon.get("/")
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert anon.get("/login.html").status_code == 200
    assert anon.get("/api/openapi.json").status_code == 401
