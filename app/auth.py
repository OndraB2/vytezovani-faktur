"""Login: e-mail and password, a server-side session in an HttpOnly cookie.

Deny by default: the middleware rejects every /api request without a valid session except the few
public endpoints below, so a new route can't be left open by mistake. Sessions live in the database
(not JWT) so that logging out, removing a user or resetting a password takes effect at once.
"""

import secrets
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import db
from .config import settings

COOKIE = "session"
PUBLIC_PATHS = {"/api/auth/login", "/api/auth/set-password"}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
MIN_PASSWORD, MAX_PASSWORD = 10, 1024
PASSWORD_LINK_DAYS = 7
# Attempts within the window: per e-mail and address, and per address alone (one password tried
# on many accounts); a correct password doesn't count.
FAILURE_WINDOW_S = 15 * 60
MAX_FAILURES, MAX_FAILURES_PER_IP = 5, 30
# One Argon2 check takes 64 MiB: a burst of logins (unknown e-mails aren't throttled per account)
# must not take all the server's memory.
MAX_HASHING, HASHING_WAIT_S = 4, 10

_hasher = PasswordHasher()
_hashing_slots = threading.BoundedSemaphore(MAX_HASHING)
# Verified when the e-mail is unknown, so the response time doesn't tell which e-mails have an account.
_DUMMY_HASH = _hasher.hash(secrets.token_hex(16))


@contextmanager
def _hashing_slot():
    if not _hashing_slots.acquire(timeout=HASHING_WAIT_S):
        raise HTTPException(503, "Server je přetížen, zkuste to za chvíli")
    try:
        yield
    finally:
        _hashing_slots.release()


def hash_password(password: str) -> str:
    with _hashing_slot():
        return _hasher.hash(password)


def _verify_password(pw_hash: str | None, password: str) -> bool:
    with _hashing_slot():
        try:
            return _hasher.verify(pw_hash or _DUMMY_HASH, password) and pw_hash is not None
        except (VerificationError, InvalidHashError):
            return False


def check_password_strength(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise HTTPException(422, f"Heslo musí mít alespoň {MIN_PASSWORD} znaků")


class _Throttle:
    """Attempts per key, in memory (the app runs as one process). An attempt is counted before the
    password is checked, so parallel requests can't all get past the limit."""

    def __init__(self):
        self._attempts: dict[tuple, list[float]] = {}
        self._lock = threading.Lock()
        self._swept = time.monotonic()

    def _recent(self, key, now: float) -> list[float]:
        hits = [t for t in self._attempts.get(key, ()) if now - t < FAILURE_WINDOW_S]
        if hits:
            self._attempts[key] = hits
        else:
            self._attempts.pop(key, None)
        return hits

    def attempt(self, *limits: tuple[tuple, int]) -> bool:
        """Counts an attempt under each (key, limit); False, counting nothing, when a key is at its limit."""
        with self._lock:
            now = time.monotonic()
            if now - self._swept >= FAILURE_WINDOW_S:  # keys of e-mails tried once mustn't pile up
                for key in list(self._attempts):
                    self._recent(key, now)
                self._swept = now
            if any(len(self._recent(key, now)) >= limit for key, limit in limits):
                return False
            for key, _ in limits:
                self._attempts.setdefault(key, []).append(now)
            return True

    def succeeded(self, key, *shared) -> None:
        """A correct password: the key's attempts are forgotten and this one isn't held against the
        shared keys (the address, where colleagues behind one NAT log in too)."""
        with self._lock:
            self._attempts.pop(key, None)
            for k in shared:
                if hits := self._attempts.get(k):
                    hits.pop()
                    if not hits:
                        del self._attempts[k]

    def clear(self) -> None:
        with self._lock:
            self._attempts.clear()


throttle = _Throttle()


def base_url(request: Request) -> str:
    return (settings.public_url or str(request.base_url)).rstrip("/")


def _origin_ok(request: Request) -> bool:
    """CSRF: a browser sends Origin with every POST/PUT/DELETE; it must be our own address.
    Without Origin (curl, scripts) there is no victim's browser whose cookie could be abused."""
    origin = request.headers.get("origin")
    if origin is None:
        return True
    if settings.public_url:
        want = urlsplit(settings.public_url)
        return origin.rstrip("/") == f"{want.scheme}://{want.netloc}"
    return urlsplit(origin).netloc == request.headers.get("host")


async def middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        if request.method in UNSAFE_METHODS and not _origin_ok(request):
            return JSONResponse({"detail": "Požadavek z cizí stránky byl odmítnut"}, status_code=403)
        token = request.cookies.get(COOKIE)
        user = db.session_user(token) if token else None
        if user is None and path not in PUBLIC_PATHS:
            return JSONResponse({"detail": "Přihlaste se"}, status_code=401)
        request.state.user = user
    return await call_next(request)


def current_user(request: Request) -> db.User:
    user = getattr(request.state, "user", None)
    if user is None:  # the middleware lets only the public paths through without a user
        raise HTTPException(401, "Přihlaste se")
    return user


def current_org(user: db.User = Depends(current_user)) -> db.Org:
    org = db.get_org(user.org_id)
    if org is None:
        raise HTTPException(401, "Firma uživatele neexistuje")
    return org


def require_admin(user: db.User = Depends(current_user)) -> db.User:
    if user.role != "admin":
        raise HTTPException(403, "Jen pro správce firmy")
    return user


def start_session(response: Response, user_id: str) -> None:
    token = secrets.token_urlsafe(32)
    ttl = settings.session_days * 24 * 3600
    db.create_session(user_id, token, ttl)
    response.set_cookie(COOKIE, token, max_age=ttl, httponly=True, secure=settings.cookie_secure,
                        samesite="lax", path="/")


def password_link(base: str, user_id: str) -> str:
    """A one-off link for setting the password (an invitation or a reset), valid for a week."""
    token = secrets.token_urlsafe(32)
    db.create_password_token(user_id, token, PASSWORD_LINK_DAYS * 24 * 3600)
    # In the fragment: the browser doesn't send it, so the token stays out of access logs.
    return f"{base}/login.html#token={token}"


def me(user: db.User, org: db.Org) -> dict:
    return {"user": user.model_dump(mode="json"), "org": org.model_dump(mode="json")}


# --- API -------------------------------------------------------------------------------

router = APIRouter(prefix="/api")


class LoginRequest(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=MAX_PASSWORD)


@router.post("/auth/login")
def login(req: LoginRequest, request: Request, response: Response):
    ip = request.client.host if request.client else ""
    key, ip_key = (db.normalize_email(req.email), ip), ("ip", ip)
    if not throttle.attempt((key, MAX_FAILURES), (ip_key, MAX_FAILURES_PER_IP)):
        raise HTTPException(429, "Příliš mnoho neúspěšných pokusů, zkuste to za 15 minut")
    found = db.find_user(req.email)
    user, pw_hash = found if found else (None, None)
    if not _verify_password(pw_hash, req.password) or user is None:
        raise HTTPException(401, "Nesprávný e-mail nebo heslo")
    throttle.succeeded(key, ip_key)
    if _hasher.check_needs_rehash(pw_hash):
        db.update_password_hash(user.id, hash_password(req.password))
    start_session(response, user.id)
    return me(user, db.get_org(user.org_id))


@router.post("/auth/logout", status_code=204)
def logout(request: Request, response: Response):
    if token := request.cookies.get(COOKIE):
        db.delete_session(token)
    response.delete_cookie(COOKIE, path="/")


class SetPasswordRequest(BaseModel):
    token: str = Field(max_length=128)
    password: str = Field(max_length=MAX_PASSWORD)


@router.post("/auth/set-password")
def set_password(req: SetPasswordRequest, response: Response):
    """From an invitation or reset link: sets the password, ends other sessions and logs in."""
    user = db.password_token_user(req.token)
    if user is None:
        raise HTTPException(400, "Odkaz pro nastavení hesla je neplatný nebo vypršel — požádejte o nový")
    check_password_strength(req.password)
    db.set_password(user.id, hash_password(req.password))
    start_session(response, user.id)
    return me(db.get_user(user.id), db.get_org(user.org_id))


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(max_length=MAX_PASSWORD)
    new_password: str = Field(max_length=MAX_PASSWORD)


@router.post("/auth/password")
def change_password(req: ChangePasswordRequest, request: Request, user: db.User = Depends(current_user)):
    key = ("user", user.id)  # a stolen session mustn't allow guessing the password
    if not throttle.attempt((key, MAX_FAILURES)):
        raise HTTPException(429, "Příliš mnoho neúspěšných pokusů, zkuste to za 15 minut")
    if not _verify_password(db.password_hash(user.id), req.current_password):
        raise HTTPException(400, "Současné heslo nesouhlasí")
    throttle.succeeded(key)
    check_password_strength(req.new_password)
    db.set_password(user.id, hash_password(req.new_password), keep_session=request.cookies.get(COOKIE))
    return {"ok": True}


@router.get("/me")
def get_me(user: db.User = Depends(current_user), org: db.Org = Depends(current_org)):
    return me(user, org)
