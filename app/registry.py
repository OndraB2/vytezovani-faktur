"""Supplier verification in public registers (opt-in: REGISTRY_ENABLED=true).

ARES gives the supplier's identity — name, registered address, DIČ. The VAT register of the
Ministry of Finance (ADIS) tells whether the supplier is an unreliable VAT payer and which bank
accounts it published. Buying from an unreliable payer, or paying a large amount to an
unpublished account, makes the buyer liable for the supplier's VAT (§ 109 ZDPH).

Only the supplier's IČO and DIČ leave this machine, never the invoice. Answers are cached in
memory (errors briefly, so an offline machine doesn't wait for the timeout on every edit); the
report saved per document records the state at the time of the check.
"""

import logging
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ValidationError

from .config import settings
from .schema import Invoice, SupplierCheck, account_key
from .validation import CZ_DIC_RE, Issue, ico_checksum_ok

log = logging.getLogger(__name__)

CheckStatus = Literal["ok", "not_found", "error", "skipped"]
ERROR_TTL_S = 60.0
# § 109/2c ZDPH: paying more than twice the cash payment limit (2 × 270 000 Kč) to an unpublished account.
LIABILITY_LIMIT_CZK = Decimal(540_000)

_ADIS_NS = "http://adis.mfcr.cz/rozhraniCRPDPH/"
_SOAP_ACTION = f'"{_ADIS_NS}getStatusNespolehlivySubjektRozsirenyV2"'
_ENVELOPE = (
    '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
    f'<StatusNespolehlivySubjektRozsirenyV2Request xmlns="{_ADIS_NS}">{{dics}}</StatusNespolehlivySubjektRozsirenyV2Request>'
    "</soapenv:Body></soapenv:Envelope>"
)


class AresSubject(BaseModel):
    ico: str
    name: str | None = None
    dic: str | None = None
    dic_group: str | None = None  # DIČ of the VAT group the subject belongs to
    address: str | None = None  # one line as ARES formats it
    street: str | None = None
    building_number: str | None = None  # "778/3a"
    city: str | None = None
    zip: str | None = None
    country: str | None = None  # ISO code
    vat_registered: bool | None = None
    dissolved: date | None = None


class PublishedAccount(BaseModel):
    prefix: str | None = None
    number: str | None = None
    bank_code: str | None = None
    other: str | None = None  # non-standard account (IBAN)
    published_from: date | None = None
    published_until: date | None = None

    def key(self) -> tuple | None:
        if self.number and self.bank_code:
            return account_key(f"{self.prefix + '-' if self.prefix else ''}{self.number}/{self.bank_code}")
        return account_key(self.other)

    def active(self, today: date) -> bool:
        return self.published_until is None or self.published_until >= today


class VatPayer(BaseModel):
    dic: str  # digits, without the CZ prefix
    status: Literal["NE", "ANO", "NENALEZEN"]  # nespolehlivý plátce
    subject_type: str | None = None  # PLATCE_DPH, IDENTIFIKOVANA_OSOBA, SKUPINA_DPH, ...
    unreliable_since: date | None = None
    tax_office: str | None = None
    accounts: list[PublishedAccount] = []
    accounts_listed: bool = True  # False: the register left the accounts out of this answer


class RegistryReport(BaseModel):
    ico: str | None  # what was checked: the report is stale once the invoice's IČO/DIČ differ
    dic: str | None
    checked_at: datetime
    ares_status: CheckStatus = "skipped"
    ares: AresSubject | None = None
    vat_status: CheckStatus = "skipped"
    vat: list[VatPayer] = []
    error: str | None = None  # short Czech text for the reviewer


# --- HTTP + cache -------------------------------------------------------------------

@lru_cache(maxsize=1)
def _client() -> httpx.Client:
    timeout = httpx.Timeout(settings.registry_timeout_s, connect=min(3.0, settings.registry_timeout_s))
    return httpx.Client(timeout=timeout, headers={"User-Agent": "vytezovani-faktur"})


_cache: dict[tuple[str, str], tuple[float, Any]] = {}
_cache_lock = threading.Lock()


def _cached(key: tuple[str, str], fetch, force: bool):
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
    if hit and not force and hit[0] > now:
        return hit[1]
    value = fetch()
    ttl = ERROR_TTL_S if value[0] == "error" else settings.registry_cache_hours * 3600
    with _cache_lock:
        _cache[key] = (now + ttl, value)
    return value


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


# --- ARES ----------------------------------------------------------------------------

def _city(sidlo: dict) -> str | None:
    # "Budějovická 778/3a, Michle, 14000 Praha 4": the postal city ("Praha 4") follows the PSČ.
    m = re.search(r"\b\d{3} ?\d{2} (.+)$", sidlo.get("textovaAdresa") or "")
    return m[1].strip() if m else sidlo.get("nazevObce")


def parse_ares(d: dict) -> AresSubject:
    s = d.get("sidlo") or {}
    number = str(s["cisloDomovni"]) if s.get("cisloDomovni") is not None else None
    if s.get("cisloOrientacni") is not None:
        orient = f"{s['cisloOrientacni']}{s.get('cisloOrientacniPismeno') or ''}"
        number = f"{number}/{orient}" if number else orient
    dph = (d.get("seznamRegistraci") or {}).get("stavZdrojeDph")
    return AresSubject(
        ico=d["ico"],
        name=re.sub(r"\s+", " ", d.get("obchodniJmeno") or "").strip() or None,
        dic=d.get("dic"),
        dic_group=d.get("dicSkDph"),
        address=s.get("textovaAdresa"),
        street=s.get("nazevUlice") or s.get("nazevCastiObce"),  # villages without streets
        building_number=number,
        city=_city(s),
        zip=str(s["psc"]).zfill(5) if s.get("psc") else None,
        country=s.get("kodStatu"),
        vat_registered=None if dph is None else dph == "AKTIVNI",
        dissolved=d.get("datumZaniku"),
    )


def _fetch_ares(ico: str) -> tuple[CheckStatus, AresSubject | None, str | None]:
    try:
        r = _client().get(f"{settings.ares_url}/ekonomicke-subjekty/{ico}", headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        log.warning("ARES unavailable: %s", type(e).__name__)
        return "error", None, "ARES není dostupný"
    if r.status_code == 404:
        return "not_found", None, None
    if r.status_code != 200:
        log.warning("ARES answered HTTP %d", r.status_code)
        return "error", None, f"ARES vrátil chybu {r.status_code}"
    try:
        return "ok", parse_ares(r.json()), None
    except (ValueError, KeyError, TypeError, ValidationError):
        log.warning("ARES answer could not be parsed")
        return "error", None, "Neočekávaná odpověď ARES"


# --- VAT register --------------------------------------------------------------------

def parse_vat_register(content: bytes) -> list[VatPayer]:
    """Raises ValueError for an error status or a malformed answer."""
    root = ET.fromstring(content)
    status = root.find(".//{*}status")
    if status is None:
        raise ValueError("bez stavu odpovědi")
    if status.get("statusCode") != "0":
        raise ValueError(status.get("statusText") or f"stav {status.get('statusCode')}")
    listed = (status.get("bezVypisuUctu") or "").lower() not in ("true", "ano", "1")
    payers = []
    # V2 answers with statusSubjektu, the older operation with statusPlatceDPH.
    for el in [*root.iterfind(".//{*}statusSubjektu"), *root.iterfind(".//{*}statusPlatceDPH")]:
        accounts = []
        for u in el.iterfind("{*}zverejneneUcty/{*}ucet"):
            std, other = u.find("{*}standardniUcet"), u.find("{*}nestandardniUcet")
            accounts.append(PublishedAccount(
                prefix=std.get("predcisli") if std is not None else None,
                number=std.get("cislo") if std is not None else None,
                bank_code=std.get("kodBanky") if std is not None else None,
                other=other.get("cislo") if other is not None else None,
                published_from=u.get("datumZverejneni"),
                published_until=u.get("datumZverejneniUkonceni"),
            ))
        payers.append(VatPayer(
            dic=el.get("dic"), status=el.get("nespolehlivyPlatce"), subject_type=el.get("typSubjektu"),
            unreliable_since=el.get("datumZverejneniNespolehlivosti"), tax_office=el.get("cisloFu"),
            accounts=accounts, accounts_listed=listed,
        ))
    return payers


def _fetch_vat(dics: tuple[str, ...]) -> tuple[CheckStatus, list[VatPayer], str | None]:
    body = _ENVELOPE.format(dics="".join(f"<dic>{d}</dic>" for d in dics))
    try:
        r = _client().post(settings.vat_registry_url, content=body.encode("utf-8"),
                           headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": _SOAP_ACTION})
    except httpx.HTTPError as e:
        log.warning("VAT register unavailable: %s", type(e).__name__)
        return "error", [], "Registr plátců DPH není dostupný"
    if r.status_code != 200:
        log.warning("VAT register answered HTTP %d", r.status_code)
        return "error", [], f"Registr plátců DPH vrátil chybu {r.status_code}"
    try:
        return "ok", parse_vat_register(r.content), None
    except (ET.ParseError, ValidationError):  # ValidationError first: it is a ValueError too
        log.warning("VAT register answer could not be parsed")
        return "error", [], "Neočekávaná odpověď registru plátců DPH"
    except ValueError as e:  # an error status, e.g. the nightly outage 00:00–00:10
        log.warning("VAT register answered with an error status")
        return "error", [], f"Registr plátců DPH: {e}"


# --- verification --------------------------------------------------------------------

def verify(inv: Invoice, force: bool = False) -> RegistryReport | None:
    """Look the supplier up; None when the invoice has nothing to look up. Never raises on network errors."""
    ico = inv.supplier_ico if inv.supplier_ico and ico_checksum_ok(inv.supplier_ico) else None
    dic = inv.supplier_dic
    # ARES knows Czech subjects only; a foreign DIČ would just produce a false "not found".
    ares_ico = ico if ico and (not dic or dic.startswith("CZ")) else None
    if not ares_ico and not (dic and CZ_DIC_RE.match(dic)):
        return None
    rep = RegistryReport(ico=inv.supplier_ico, dic=dic, checked_at=datetime.now(timezone.utc))
    errors = []
    if ares_ico:
        rep.ares_status, rep.ares, err = _cached(("ares", ares_ico), lambda: _fetch_ares(ares_ico), force)
        errors.append(err)
    # The invoice's DIČ and what ARES knows: natural persons' DIČ differs from CZ + IČO.
    candidates = (dic, rep.ares.dic if rep.ares else None, rep.ares.dic_group if rep.ares else None)
    dics = tuple(sorted({d[2:] for d in candidates if d and CZ_DIC_RE.match(d)}))
    if dics:
        rep.vat_status, rep.vat, err = _cached(("vat", ",".join(dics)), lambda: _fetch_vat(dics), force)
        errors.append(err)
    rep.error = "; ".join(e for e in errors if e) or None
    log.info("registry check: ARES %s, VAT %s", rep.ares_status, rep.vat_status)
    return rep


def _cz_date(d: date) -> str:
    return f"{d.day}. {d.month}. {d.year}"


def is_current(rep: RegistryReport | None, inv: Invoice) -> bool:
    return rep is not None and (rep.ico, rep.dic) == (inv.supplier_ico, inv.supplier_dic)


_LEGAL_FORMS = (
    (r"spol\.? ?s ?r\.? ?o\.?", "sro"), (r"s\.? ?r\.? ?o\.?", "sro"), (r"a\.? ?s\.?", "as"),
    (r"v\.? ?o\.? ?s\.?", "vos"), (r"k\.? ?s\.?", "ks"), (r"z\.? ?s\.?", "zs"), (r"o\.? ?p\.? ?s\.?", "ops"),
)


def _name_key(name: str) -> str:
    s = "".join(ch for ch in unicodedata.normalize("NFKD", name.lower()) if not unicodedata.combining(ch))
    for rx, form in _LEGAL_FORMS:
        s = re.sub(rf"(?<![a-z]){rx}(?![a-z])", form, s)
    return re.sub(r"[^a-z0-9]", "", s)


def same_name(a: str, b: str) -> bool:
    """Equal up to case, diacritics, punctuation and the spelling of the legal form; a name
    without its legal form matches too."""
    ka, kb = _name_key(a), _name_key(b)
    return bool(ka and kb) and (ka in kb or kb in ka)


def _payers(rep: RegistryReport) -> list[VatPayer]:
    return [p for p in rep.vat if p.status != "NENALEZEN"]


def _published(rep: RegistryReport) -> set | None:
    """Keys of the accounts published now; None when the register didn't list them."""
    payers = _payers(rep)
    if rep.vat_status != "ok" or not payers or not all(p.accounts_listed for p in payers):
        return None
    today = date.today()
    return {a.key() for p in payers for a in p.accounts if a.active(today)} - {None}


def _unpublished_fields(rep: RegistryReport, inv: Invoice) -> list[str] | None:
    published = _published(rep)
    if published is None:
        return None
    out = []
    for f in ("supplier_bank_account", "supplier_iban"):
        v = getattr(inv, f)
        if v and account_key(v) not in published:
            out.append(f)
    # The IBAN of the same domestic account is one account, reported once.
    if out == ["supplier_bank_account", "supplier_iban"] \
            and account_key(inv.supplier_iban) == account_key(inv.supplier_bank_account):
        out = ["supplier_bank_account"]
    return out


def issues(inv: Invoice, rep: RegistryReport | None) -> list[Issue]:
    if not is_current(rep, inv):
        return []
    out: list[Issue] = []

    def add(field: str, level: str, msg: str) -> None:
        out.append(Issue(field=field, level=level, message=msg))

    a = rep.ares
    if rep.ares_status == "not_found":
        add("supplier_ico", "warning", "IČO nebylo nalezeno v ARES")
    if a:
        if a.dissolved:
            add("supplier_ico", "warning", f"Subjekt podle ARES zanikl {_cz_date(a.dissolved)}")
        if inv.supplier_name and a.name and not same_name(inv.supplier_name, a.name):
            add("supplier_name", "warning", f"Název se liší od ARES: „{a.name}“")
        if inv.supplier_dic and inv.supplier_dic.startswith("CZ"):
            known = {d for d in (a.dic, a.dic_group) if d}
            if not known:
                add("supplier_dic", "warning", "Subjekt není v ARES veden jako plátce DPH")
            elif inv.supplier_dic not in known:
                add("supplier_dic", "warning", f"DIČ se liší od ARES ({', '.join(sorted(known))})")

    tax_date = inv.taxable_supply_date or inv.issue_date
    for p in rep.vat:
        if p.status == "ANO":
            since = p.unreliable_since
            # Liability arises for supplies after the publication; unknown dates count as risky.
            level = "error" if since is None or tax_date is None or since <= tax_date else "warning"
            when = f" (zveřejněno {_cz_date(since)})" if since else ""
            add("supplier_dic", level, f"Nespolehlivý plátce DPH{when} — hrozí ručení za DPH")
        elif p.status == "NENALEZEN" and inv.supplier_dic and p.dic == inv.supplier_dic[2:]:
            add("supplier_dic", "warning", "DIČ není v registru plátců DPH")

    for f in _unpublished_fields(rep, inv) or ():
        msg = "Účet není mezi účty zveřejněnými v registru plátců DPH"
        if inv.currency in (None, "CZK") and inv.total_amount is not None and inv.total_amount > LIABILITY_LIMIT_CZK:
            msg += " — při této částce hrozí ručení za DPH"
        add(f, "warning", msg)
    return out


def supplier_check(rep: RegistryReport | None, inv: Invoice) -> SupplierCheck | None:
    """The registry state stored with an approval."""
    if not is_current(rep, inv):
        return None
    vat_ok = rep.vat_status == "ok"
    unpublished = _unpublished_fields(rep, inv)
    has_account = bool(inv.supplier_bank_account or inv.supplier_iban)
    return SupplierCheck(
        checked_at=rep.checked_at,
        ares_found={"ok": True, "not_found": False}.get(rep.ares_status),
        ares_name=rep.ares.name if rep.ares else None,
        vat_payer=bool(_payers(rep)) if vat_ok else None,
        unreliable_payer=any(p.status == "ANO" for p in rep.vat) if vat_ok else None,
        account_published=None if unpublished is None or not has_account else not unpublished,
    )
