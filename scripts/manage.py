"""Operator's tool: client companies, their users and the move of older documents under a company.

There is no admin UI for the operator: companies are set up here, then each company's admin
invites colleagues and edits the company settings in the app. Links for setting a password are
printed; pass them to the user yourself (the app sends no e-mail).

Usage:
  PYTHONPATH=. .venv/bin/python scripts/manage.py create-org --name "Firma s.r.o." --ico 12345679 \\
      --admin ucetni@firma.cz [--cloud-consent]
  PYTHONPATH=. .venv/bin/python scripts/manage.py add-user --org <id> --email kolega@firma.cz [--role admin]
  PYTHONPATH=. .venv/bin/python scripts/manage.py password-link --email ucetni@firma.cz
  PYTHONPATH=. .venv/bin/python scripts/manage.py list-orgs
  PYTHONPATH=. .venv/bin/python scripts/manage.py cloud-consent --org <id> on|off
  PYTHONPATH=. .venv/bin/python scripts/manage.py migrate --org <id>
  PYTHONPATH=. .venv/bin/python scripts/manage.py delete-org --org <id>
  PYTHONPATH=. .venv/bin/python scripts/manage.py backup-db <file>
"""

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone

from dotenv import dotenv_values
from fastapi import HTTPException

from app import auth, db, storage
from app.accounts import ProfileUpdate, profile_from_ares
from app.config import BASE_DIR, settings


def _base(args) -> str:
    return (args.url or settings.public_url or "http://127.0.0.1:8010").rstrip("/")


def _org(org_id: str) -> db.Org:
    org = db.get_org(org_id)
    if org is None:
        sys.exit(f"Firma {org_id} neexistuje (viz list-orgs)")
    return org


def _add_user(args, org_id: str, email: str, role: str, name: str | None = None) -> None:
    try:
        user = db.create_user(org_id, email, role, name)
    except db.EmailTaken:
        sys.exit(f"Uživatel {email} už existuje")
    print(f"Uživatel {user.email} ({role}). Odkaz pro nastavení hesla (platí {auth.PASSWORD_LINK_DAYS} dní):")
    print(f"  {auth.password_link(_base(args), user.id)}")


def create_org(args) -> None:
    fields = {"name": args.name, "ico": args.ico}
    if args.ico and settings.registry_enabled:
        try:
            found = profile_from_ares(args.ico.replace(" ", ""))
        except HTTPException as e:
            found = None
            print(f"ARES: {e.detail} — údaje doplní správce firmy v Nastavení")
        if found:
            fields = {**found, **{k: v for k, v in fields.items() if v}}
    org = db.create_org(ProfileUpdate(**fields), cloud_consent=args.cloud_consent)
    print(f"Firma {org.name} (IČO {org.ico or '–'}): {org.id}")
    if not args.cloud_consent:
        print("Bez souhlasu s cloudovým zpracováním (cloud-consent) se uživatelů ptá aplikace při nahrání.")
    if args.admin:
        _add_user(args, org.id, args.admin, "admin")


def add_user(args) -> None:
    _add_user(args, _org(args.org).id, args.email, args.role, args.name)


def password_link(args) -> None:
    found = db.find_user(args.email)
    if found is None:
        sys.exit(f"Uživatel {args.email} neexistuje")
    print(auth.password_link(_base(args), found[0].id))


def list_orgs(_args) -> None:
    every = storage.list_every()
    for org in db.list_orgs():
        users = db.list_users(org.id)
        docs = sum(m.org_id == org.id for m in every)
        consent = f"cloud od {org.cloud_consent_at:%d. %m. %Y}" if org.cloud_consent_at else "bez souhlasu s cloudem"
        print(f"{org.id}  {org.name} (IČO {org.ico or '–'}) — {docs} dokumentů, {consent}")
        for u in users:
            state = "" if u.has_password else "  [heslo nenastaveno]"
            print(f"    {u.role:6} {u.email}{state}")
    if orphans := sum(m.org_id is None for m in every):
        print(f"\n{orphans} dokumentů nepatří žádné firmě — přiřaďte je příkazem migrate")


def cloud_consent(args) -> None:
    org = db.update_org(_org(args.org).id, cloud_consent_at=datetime.now(timezone.utc) if args.state == "on" else None)
    print(f"{org.name}: souhlas s cloudovým zpracováním {'zaznamenán' if org.cloud_consent_at else 'odebrán'}")


def migrate(args) -> None:
    """Documents from before companies (no org_id) go to the company; its empty settings are taken
    from the OWN_* and POHODA_* values that the .env used to hold."""
    org = _org(args.org)
    moved = 0
    for meta in storage.list_every():
        if meta.org_id is None:
            storage.update_meta(meta.id, org_id=org.id)
            moved += 1
    print(f"{moved} dokumentů přiřazeno firmě {org.name}")
    env = {**dotenv_values(BASE_DIR / ".env"), **os.environ}
    old = {"ico": "OWN_ICO", "dic": "OWN_DIC", "name": "OWN_NAME", "street": "OWN_STREET", "city": "OWN_CITY",
           "zip": "OWN_ZIP", "country": "OWN_COUNTRY", "pohoda_encoding": "POHODA_ENCODING",
           "pohoda_items": "POHODA_ITEMS", "pohoda_accounting": "POHODA_ACCOUNTING",
           "pohoda_bank_account": "POHODA_BANK_ACCOUNT"}
    defaults = db.OrgProfile(name="")
    changes = {k: env[v] for k, v in old.items()
               if env.get(v) and getattr(org, k) in (None, getattr(defaults, k))}
    if changes:
        org = db.update_org(org.id, **ProfileUpdate(**(org.model_dump() | changes)).model_dump())
        print(f"Z .env převzato do nastavení firmy: {', '.join(sorted(changes))} — OWN_* a POHODA_* lze z .env smazat")


def delete_org(args) -> None:
    org = _org(args.org)
    docs = storage.list_all(org.id)
    answer = input(f"Smazat firmu {org.name}, její uživatele a {len(docs)} dokumentů? Nelze vrátit. Napište název firmy: ")
    if answer.strip() != org.name:
        sys.exit("Nesmazáno")
    for meta in docs:
        storage.delete(meta.id)
    db.delete_org(org.id)
    print(f"Firma {org.name} smazána")


def backup_db(args) -> None:
    """A consistent copy of app.db while the app runs (copying the file itself could catch a write)."""
    with db.connect() as src:
        dst = sqlite3.connect(args.file)
        src.backup(dst)
        dst.close()
    print(f"Záloha databáze: {args.file}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", help="adresa aplikace pro odkazy (výchozí PUBLIC_URL)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("create-org", help="založit firmu (a jejího správce)")
    p.add_argument("--name", required=True)
    p.add_argument("--ico")
    p.add_argument("--admin", help="e-mail prvního správce firmy")
    p.add_argument("--cloud-consent", action="store_true",
                   help="smlouva povoluje posílat rozpoznaný text faktur cloudovému LLM")
    p.set_defaults(fn=create_org)

    p = sub.add_parser("add-user", help="přidat uživatele firmy")
    p.add_argument("--org", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--name")
    p.add_argument("--role", choices=["admin", "member"], default="member")
    p.set_defaults(fn=add_user)

    p = sub.add_parser("password-link", help="nový odkaz pro nastavení hesla")
    p.add_argument("--email", required=True)
    p.set_defaults(fn=password_link)

    sub.add_parser("list-orgs", help="firmy, jejich uživatelé a počty dokumentů").set_defaults(fn=list_orgs)

    p = sub.add_parser("cloud-consent", help="zaznamenat / odebrat souhlas firmy s cloudovým zpracováním")
    p.add_argument("--org", required=True)
    p.add_argument("state", choices=["on", "off"])
    p.set_defaults(fn=cloud_consent)

    p = sub.add_parser("migrate", help="přiřadit dokumenty bez firmy a převzít OWN_*/POHODA_* z .env")
    p.add_argument("--org", required=True)
    p.set_defaults(fn=migrate)

    p = sub.add_parser("delete-org", help="smazat firmu se všemi uživateli a dokumenty")
    p.add_argument("--org", required=True)
    p.set_defaults(fn=delete_org)

    p = sub.add_parser("backup-db", help="konzistentní kopie databáze uživatelů")
    p.add_argument("file")
    p.set_defaults(fn=backup_db)

    args = ap.parse_args()
    db.init()
    args.fn(args)


if __name__ == "__main__":
    main()
