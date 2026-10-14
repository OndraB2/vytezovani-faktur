"""The client company's own settings and its users, managed by the company's admins."""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, field_validator

from . import auth, db, registry
from .accounting import ares_party
from .config import settings
from .validation import ico_checksum_ok

router = APIRouter(prefix="/api/org")


def profile_from_ares(ico: str) -> dict | None:
    """Name, DIČ and registered address by IČO (only IČO leaves for ARES); None when not found."""
    status, subject, error = registry._fetch_ares(ico)
    if status == "not_found":
        return None
    if status != "ok":
        raise HTTPException(502, error or "ARES není dostupný")
    p = ares_party(subject)
    return {"name": p.name, "dic": p.dic, "street": p.street_line or None, "city": p.city, "zip": p.zip,
            "country": p.country}


class ProfileUpdate(db.OrgProfile):
    @field_validator("ico")
    @classmethod
    def _ico(cls, v: str | None) -> str | None:
        v = (v or "").replace(" ", "") or None
        if v and not ico_checksum_ok(v):
            raise ValueError("Neplatné IČO")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Název firmy je povinný")
        return v.strip()

    @field_validator("dic", "street", "city", "zip", "pohoda_accounting", "pohoda_bank_account")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        return (v or "").strip() or None


@router.get("")
def get_org(org: db.Org = Depends(auth.current_org)):
    return org.model_dump(mode="json")


@router.put("")
def update_org(req: ProfileUpdate, user: db.User = Depends(auth.require_admin)):
    return db.update_org(user.org_id, **req.model_dump()).model_dump(mode="json")


class AresRequest(BaseModel):
    ico: str


@router.post("/ares")
def org_from_ares(req: AresRequest, _user: db.User = Depends(auth.require_admin)):
    """Details for the settings form; nothing is saved until the admin saves the form."""
    if not settings.registry_enabled:
        raise HTTPException(409, "Dotazy do ARES jsou vypnuté (REGISTRY_ENABLED=false)")
    ico = req.ico.replace(" ", "")
    if not ico_checksum_ok(ico):
        raise HTTPException(422, "Neplatné IČO")
    found = profile_from_ares(ico)
    if found is None:
        raise HTTPException(404, "IČO v ARES nenalezeno")
    return {"ico": ico, **found}


# --- users -----------------------------------------------------------------------------

@router.get("/users")
def list_users(user: db.User = Depends(auth.require_admin)):
    return [u.model_dump(mode="json") for u in db.list_users(user.org_id)]


class NewUser(BaseModel):
    email: str
    name: str | None = None
    role: db.Role = "member"

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = db.normalize_email(v)
        local, _, domain = v.partition("@")
        if not local or "." not in domain or " " in v:
            raise ValueError("Neplatný e-mail")
        return v


@router.post("/users", status_code=201)
def invite_user(req: NewUser, request: Request, admin: db.User = Depends(auth.require_admin)):
    """The admin passes the returned link on to the colleague, who sets their password with it."""
    try:
        new = db.create_user(admin.org_id, req.email, req.role, req.name)
    except db.EmailTaken:
        raise HTTPException(409, "Uživatel s tímto e-mailem už existuje")
    return {"user": new.model_dump(mode="json"), "link": auth.password_link(auth.base_url(request), new.id)}


def _member(user_id: str, admin: db.User) -> db.User:
    target = db.get_user(user_id)
    if target is None or target.org_id != admin.org_id:
        raise HTTPException(404, "Uživatel nenalezen")
    return target


@router.post("/users/{user_id}/password-link")
def reset_link(user_id: str, request: Request, admin: db.User = Depends(auth.require_admin)):
    """A new link for a forgotten password; the old password keeps working until the link is used."""
    return {"link": auth.password_link(auth.base_url(request), _member(user_id, admin).id)}


@router.delete("/users/{user_id}", status_code=204)
def remove_user(user_id: str, admin: db.User = Depends(auth.require_admin)):
    target = _member(user_id, admin)
    if target.id == admin.id:
        raise HTTPException(409, "Sami sebe odebrat nemůžete")
    db.delete_user(target.id)
