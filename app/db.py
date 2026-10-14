"""Client companies (orgs), their users, login sessions and password links in SQLite (data/app.db).

Documents stay in files (see storage.py) and carry the org_id of the company they belong to.
Tokens are kept only as their SHA-256, so a copy of the database doesn't let anyone log in.
"""

import hashlib
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator, Literal

from pydantic import BaseModel

from .config import settings

Role = Literal["admin", "member"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS orgs (
    id TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    email TEXT NOT NULL UNIQUE,
    name TEXT,
    role TEXT NOT NULL,
    password_hash TEXT,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS password_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS users_org ON users(org_id);
"""


class OrgProfile(BaseModel):
    """What the company sets itself: it is the buyer on its received invoices, plus its Pohoda import."""

    name: str
    ico: str | None = None
    dic: str | None = None
    street: str | None = None  # "Ulice 123/4"
    city: str | None = None
    zip: str | None = None
    country: str = "CZ"
    pohoda_encoding: Literal["windows-1250", "utf-8"] = "windows-1250"
    pohoda_items: Literal["auto", "always", "never"] = "auto"
    pohoda_accounting: str | None = None  # předkontace
    pohoda_bank_account: str | None = None  # the company's bank account shortcut in Pohoda


class Org(OrgProfile):
    id: str
    # Set when the contract allows sending the recognized text to the cloud LLM; then no per-upload consent.
    cloud_consent_at: datetime | None = None
    created_at: datetime


class User(BaseModel):
    id: str
    org_id: str
    email: str
    name: str | None = None
    role: Role
    has_password: bool
    created_at: datetime
    last_login_at: datetime | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """One connection per use: the API threads and the processing worker each open their own."""
    conn = sqlite3.connect(settings.data_dir / "app.db", timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:  # commits, or rolls back on an exception
            yield conn
    finally:
        conn.close()


def init() -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with connect() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)


# --- orgs ------------------------------------------------------------------------------

def create_org(profile: OrgProfile, cloud_consent: bool = False) -> Org:
    org = Org(**profile.model_dump(), id=str(uuid.uuid4()), created_at=datetime.now(timezone.utc),
              cloud_consent_at=datetime.now(timezone.utc) if cloud_consent else None)
    with connect() as c:
        c.execute("INSERT INTO orgs (id, data) VALUES (?, ?)", (org.id, org.model_dump_json()))
    return org


def get_org(org_id: str) -> Org | None:
    with connect() as c:
        row = c.execute("SELECT data FROM orgs WHERE id = ?", (org_id,)).fetchone()
    return Org.model_validate_json(row["data"]) if row else None


def list_orgs() -> list[Org]:
    with connect() as c:
        rows = c.execute("SELECT data FROM orgs").fetchall()
    return sorted((Org.model_validate_json(r["data"]) for r in rows), key=lambda o: o.created_at)


def update_org(org_id: str, **changes) -> Org:
    with connect() as c:
        row = c.execute("SELECT data FROM orgs WHERE id = ?", (org_id,)).fetchone()
        if row is None:
            raise KeyError(org_id)
        org = Org.model_validate(Org.model_validate_json(row["data"]).model_dump() | changes)
        c.execute("UPDATE orgs SET data = ? WHERE id = ?", (org.model_dump_json(), org_id))
    return org


def delete_org(org_id: str) -> None:
    """Users, sessions and links go with it (ON DELETE CASCADE); documents are removed by the caller."""
    with connect() as c:
        c.execute("DELETE FROM orgs WHERE id = ?", (org_id,))


# --- users -----------------------------------------------------------------------------

def _user(row: sqlite3.Row) -> User:
    return User(id=row["id"], org_id=row["org_id"], email=row["email"], name=row["name"], role=row["role"],
                has_password=row["password_hash"] is not None, created_at=row["created_at"],
                last_login_at=row["last_login_at"])


def normalize_email(email: str) -> str:
    return email.strip().lower()


class EmailTaken(Exception):
    pass


def create_user(org_id: str, email: str, role: Role = "member", name: str | None = None) -> User:
    """Without a password: the user sets it through a password link."""
    user_id = str(uuid.uuid4())
    try:
        with connect() as c:
            c.execute("INSERT INTO users (id, org_id, email, name, role, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (user_id, org_id, normalize_email(email), name, role, _now()))
    except sqlite3.IntegrityError as e:
        raise EmailTaken(email) from e
    return get_user(user_id)


def get_user(user_id: str) -> User | None:
    with connect() as c:
        row = c.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user(row) if row else None


def find_user(email: str) -> tuple[User, str | None] | None:
    """The user with the password hash, for the login."""
    with connect() as c:
        row = c.execute("SELECT * FROM users WHERE email = ?", (normalize_email(email),)).fetchone()
    return (_user(row), row["password_hash"]) if row else None


def password_hash(user_id: str) -> str | None:
    with connect() as c:
        row = c.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    return row["password_hash"] if row else None


def list_users(org_id: str) -> list[User]:
    with connect() as c:
        rows = c.execute("SELECT * FROM users WHERE org_id = ? ORDER BY created_at", (org_id,)).fetchall()
    return [_user(r) for r in rows]


def set_password(user_id: str, pw_hash: str, keep_session: str | None = None) -> None:
    """Also ends the user's other sessions and unused password links."""
    with connect() as c:
        c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, user_id))
        c.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                  (user_id, token_hash(keep_session) if keep_session else ""))
        c.execute("DELETE FROM password_tokens WHERE user_id = ?", (user_id,))


def update_password_hash(user_id: str, pw_hash: str) -> None:
    """The same password hashed with current parameters: sessions and links stay."""
    with connect() as c:
        c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, user_id))


def delete_user(user_id: str) -> None:
    with connect() as c:
        c.execute("DELETE FROM users WHERE id = ?", (user_id,))


# --- sessions and password links -------------------------------------------------------

def create_session(user_id: str, token: str, ttl_s: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),))
        c.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                  (token_hash(token), user_id, int(time.time()) + ttl_s))
        c.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (_now(), user_id))


def session_user(token: str) -> User | None:
    with connect() as c:
        row = c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
                        "WHERE s.token_hash = ? AND s.expires_at >= ?", (token_hash(token), int(time.time()))).fetchone()
    return _user(row) if row else None


def delete_session(token: str) -> None:
    with connect() as c:
        c.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))


def create_password_token(user_id: str, token: str, ttl_s: int) -> None:
    """Replaces the user's earlier links: only the newest one works."""
    with connect() as c:
        c.execute("DELETE FROM password_tokens WHERE expires_at < ? OR user_id = ?", (int(time.time()), user_id))
        c.execute("INSERT INTO password_tokens (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                  (token_hash(token), user_id, int(time.time()) + ttl_s))


def password_token_user(token: str) -> User | None:
    with connect() as c:
        row = c.execute("SELECT u.* FROM password_tokens t JOIN users u ON u.id = t.user_id "
                        "WHERE t.token_hash = ? AND t.expires_at >= ?", (token_hash(token), int(time.time()))).fetchone()
    return _user(row) if row else None
