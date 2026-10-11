"""Accounting view of an approved invoice, shared by the ISDOC and Pohoda exports.

Works out what both formats need but an invoice may not state directly: the VAT recap, each
line's amounts without and with VAT, the rounding, the parties with their addresses and the
payment. The VAT recap is the source of truth: when the items don't add up to it per rate, the
export carries one line per rate instead, so the tax amounts always equal the invoice's.
"""

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from . import registry
from .config import settings
from .schema import CzAccount, ExportEnvelope, Invoice, LineItem, is_rounding, parse_account
from .validation import EU_VAT_RATES, Issue

log = logging.getLogger(__name__)

CENT = Decimal("0.01")
TOLERANCE = Decimal("1")  # as in validation: totals are often rounded to whole crowns
OWN_ARES_TTL_S = 30 * 24 * 3600

COUNTRY_NAMES = {
    "CZ": "Česká republika", "SK": "Slovensko", "DE": "Německo", "AT": "Rakousko", "PL": "Polsko",
    "HU": "Maďarsko", "GB": "Velká Británie", "US": "Spojené státy americké", "FR": "Francie",
    "IT": "Itálie", "NL": "Nizozemsko", "BE": "Belgie", "CH": "Švýcarsko", "ES": "Španělsko",
}
_COUNTRY_WORDS = {
    "CZ": ("česká republika", "czech republic", "czechia"), "SK": ("slovensko", "slovakia", "slovenská republika"),
    "DE": ("deutschland", "germany", "německo"), "AT": ("österreich", "austria", "rakousko"),
    "PL": ("polska", "poland", "polsko"), "FR": ("france", "francie"), "US": ("united states", "usa"),
}


def money(d: Decimal) -> Decimal:
    return d.quantize(CENT, ROUND_HALF_UP)


def czech_rates(on: date) -> tuple[Decimal, ...] | None:
    """Czech VAT rates in force on a date (None before 2013: not needed for current invoices)."""
    if on >= date(2024, 1, 1):
        rates = (21, 12, 0)
    elif on >= date(2015, 1, 1):
        rates = (21, 15, 10, 0)
    elif on >= date(2013, 1, 1):
        rates = (21, 15, 0)
    else:
        return None
    return tuple(Decimal(r) for r in rates)


@dataclass
class Party:
    ico: str | None = None
    dic: str | None = None
    name: str | None = None
    street: str | None = None
    building_number: str | None = None
    city: str | None = None
    zip: str | None = None
    country: str = "CZ"

    @property
    def street_line(self) -> str:
        return " ".join(p for p in (self.street, self.building_number) if p)


@dataclass
class Line:
    name: str
    quantity: Decimal
    rate: Decimal
    net: Decimal
    vat: Decimal
    gross: Decimal
    unit_net: Decimal
    unit_gross: Decimal
    prices_with_vat: bool  # the invoice states the line with VAT
    synthetic: bool = False  # one line per VAT rate, made from the recap


@dataclass
class VatRow:
    rate: Decimal
    base: Decimal
    vat: Decimal


@dataclass
class View:
    doc_id: str
    source_filename: str
    approved_at: datetime
    number: str
    issue_date: date
    tax_date: date
    due_date: date | None
    currency: str
    vat_applicable: bool
    domestic_supplier: bool
    supplier: Party
    customer: Party
    customer_is_own: bool
    recap: list[VatRow]
    lines: list[Line]
    items_exported: bool  # False: the lines are synthetic, one per rate
    payable: Decimal
    rounding: Decimal
    account: CzAccount | None
    iban: str | None
    variable_symbol: str | None
    warnings: list[Issue] = field(default_factory=list)

    @property
    def base_total(self) -> Decimal:
        return sum((r.base for r in self.recap), Decimal(0))

    @property
    def vat_total(self) -> Decimal:
        return sum((r.vat for r in self.recap), Decimal(0))


class ExportError(Exception):
    """The invoice lacks what an accounting document needs; `issues` say what to fill in."""

    def __init__(self, issues: list[Issue]):
        super().__init__("; ".join(i.message for i in issues))
        self.issues = issues


# --- addresses -------------------------------------------------------------------------

_ADDRESS_RES = (
    # "Hopsinkova 28, 100 00 Praha 8"
    re.compile(r"^(?P<street>.*?\D)\s*(?P<num>\d+[A-Za-z]?(?:/\d+[A-Za-z]?)?)\s*,?\s*(?P<zip>\d{3}\s?\d{2})\s+"
               r"(?P<city>[^,\d][^,]*?)\s*(?:,.*)?$"),
    # "Kal 22, Klatovy, CZ 33901": the postcode last, possibly after a country code
    re.compile(r"^(?P<street>.*?\D)\s*(?P<num>\d+[A-Za-z]?(?:/\d+[A-Za-z]?)?)\s*,\s*(?P<city>[^,\d][^,]*?)\s*,\s*"
               r"(?:[A-Z]{2}[\s-]?)?(?P<zip>\d{3}\s?\d{2})$"),
)


def _country_in(text: str) -> str | None:
    low = text.lower()
    return next((code for code, words in _COUNTRY_WORDS.items() if any(w in low for w in words)), None)


def split_address(line: str | None) -> tuple[str | None, str | None, str | None, str | None]:
    """Best-effort "Ulice 12/3, 110 00 Praha 1" -> (street, number, zip, city)."""
    if not line:
        return None, None, None, None
    text = line
    for words in _COUNTRY_WORDS.values():  # trailing country names are not part of the city
        for w in words:
            text = re.sub(rf"[,\s]*{re.escape(w)}\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*\|\s*", ", ", text.strip())  # table cells of a letterhead
    m = next((m for rx in _ADDRESS_RES if (m := rx.match(text))), None)
    if not m:
        return line.strip(), None, None, None
    return m["street"].strip(" ,"), m["num"], m["zip"].replace(" ", ""), m["city"].strip()


def split_street(s: str | None) -> tuple[str | None, str | None]:
    """"Vymyšlená 123/4" -> ("Vymyšlená", "123/4")."""
    m = re.match(r"^(.*\D)\s+(\d+[A-Za-z]?(?:/\d+[A-Za-z]?)?)$", (s or "").strip())
    return (m[1].strip(), m[2]) if m else ((s or "").strip() or None, None)


def _ares_party(a: registry.AresSubject) -> Party:
    return Party(ico=a.ico, dic=a.dic, name=a.name, street=a.street, building_number=a.building_number,
                 city=a.city, zip=a.zip, country=a.country or "CZ")


def _supplier(inv: Invoice, rep: registry.RegistryReport | None) -> Party:
    country = inv.supplier_dic[:2] if inv.supplier_dic and inv.supplier_dic[:2].isalpha() else None
    country = country or _country_in(inv.supplier_address or "") or "CZ"
    street, number, zip_, city = split_address(inv.supplier_address)
    party = Party(ico=inv.supplier_ico, dic=inv.supplier_dic, name=inv.supplier_name, street=street,
                  building_number=number, city=city, zip=zip_, country=country)
    if registry.is_current(rep, inv) and rep.ares:
        a = _ares_party(rep.ares)  # the registered address beats the parsed line
        party.name = party.name or a.name
        party.street, party.building_number, party.city, party.zip, party.country = \
            a.street, a.building_number, a.city, a.zip, a.country
    return party


def _own_from_ares() -> Party | None:
    """Our company from ARES by OWN_ICO, cached in data/own_company.json (only with REGISTRY_ENABLED)."""
    if not (settings.own_from_ares and settings.registry_enabled and settings.own_ico):
        return None
    cache = settings.data_dir / "own_company.json"
    try:
        cached = json.loads(cache.read_text("utf-8"))
        if cached.get("ico") == settings.own_ico and time.time() - cached["fetched"] < OWN_ARES_TTL_S:
            return _ares_party(registry.AresSubject.model_validate(cached["subject"]))
    except (OSError, ValueError, KeyError):
        pass
    status, subject, _ = registry._fetch_ares(settings.own_ico)
    if status != "ok":
        return None
    cache.write_text(json.dumps({"ico": settings.own_ico, "fetched": time.time(),
                                 "subject": subject.model_dump(mode="json")}, ensure_ascii=False), "utf-8")
    return _ares_party(subject)


def own_company() -> Party | None:
    s = settings
    if not s.own_ico:
        return None
    street, number = split_street(s.own_street)
    party = Party(ico=s.own_ico, dic=s.own_dic, name=s.own_name, street=street, building_number=number,
                  city=s.own_city, zip=(s.own_zip or "").replace(" ", "") or None, country=s.own_country)
    if not (party.name and party.street and party.city and party.zip) and (a := _own_from_ares()):
        for k in ("dic", "name", "street", "building_number", "city", "zip", "country"):
            if not getattr(party, k):
                setattr(party, k, getattr(a, k))
    return party


# --- VAT recap and lines ----------------------------------------------------------------

def _items(inv: Invoice) -> list[LineItem]:
    """Priced items; a rounding row is not one — the rounding comes from the total."""
    return [li for li in inv.line_items if li.total is not None and not is_rounding(li)]


def _snap_rate(base: Decimal, vat: Decimal, tax_date: date, domestic: bool) -> Decimal | None:
    rates = (czech_rates(tax_date) if domestic else None) or EU_VAT_RATES
    fits = [r for r in rates if abs(base * r / 100 - vat) <= TOLERANCE]
    return min(fits, key=lambda r: abs(base * r / 100 - vat)) if fits else None


def _recap(inv: Invoice, tax_date: date, domestic: bool, warn) -> list[VatRow]:
    total = inv.total_amount
    rows = [r for r in inv.vat_breakdown if r.rate is not None and r.base is not None]
    if rows:
        return [VatRow(r.rate, money(r.base), money(r.vat if r.vat is not None else r.base * r.rate / 100))
                for r in rows]
    base, vat = inv.subtotal, inv.vat_amount
    if base is None and vat is not None:
        base = total - vat
    if inv.vat_rate is not None and base is not None:
        return [VatRow(inv.vat_rate, money(base), money(vat if vat is not None else base * inv.vat_rate / 100))]
    if base is not None and vat is not None and (rate := _snap_rate(base, vat, tax_date, domestic)) is not None:
        return [VatRow(rate, money(base), money(vat))]
    items = _items(inv)
    if items and all(li.vat_rate is not None for li in items):
        by_rate: dict[Decimal, Decimal] = {}
        for li in items:
            by_rate[li.vat_rate] = by_rate.get(li.vat_rate, Decimal(0)) + li.total
        net = [VatRow(r, money(s), money(s * r / 100)) for r, s in by_rate.items()]
        gross = [VatRow(r, money(s / (1 + r / 100)), money(s) - money(s / (1 + r / 100))) for r, s in by_rate.items()]
        for rows in (net, gross):
            if abs(sum((r.base + r.vat for r in rows), Decimal(0)) - total) <= TOLERANCE:
                warn("vat_breakdown", "Rekapitulace DPH dopočtena z položek")
                return rows
    if not vat and inv.vat_rate in (None, Decimal(0)) and base in (None, total):
        if inv.supplier_dic and vat is None:
            warn("vat_breakdown", "Doklad neuvádí DPH: celá částka je exportována bez DPH")
        return [VatRow(Decimal(0), money(total), Decimal("0.00"))]
    raise ExportError([Issue(field="vat_breakdown", level="error",
                             message="Nelze určit rekapitulaci DPH — doplňte sazbu, základ a DPH")])


def _unit(total: Decimal, quantity: Decimal, stated: Decimal | None) -> Decimal:
    if stated is not None and abs(quantity * stated - total) <= CENT + abs(quantity) * Decimal("0.005"):
        return stated
    return (total / quantity).quantize(Decimal("0.0001")).normalize() if quantity else total


def _lines(inv: Invoice, recap: list[VatRow], warn) -> tuple[list[Line], bool]:
    rates = {r.rate for r in recap}
    items = _items(inv)
    single = next(iter(rates)) if len(rates) == 1 else None
    if items and all(li.vat_rate is not None or single is not None for li in items):
        rate_of = {id(li): li.vat_rate if li.vat_rate is not None else single for li in items}
        if all(rate_of[id(li)] in rates for li in items):
            sums: dict[Decimal, Decimal] = {}
            for li in items:
                sums[rate_of[id(li)]] = sums.get(rate_of[id(li)], Decimal(0)) + li.total
            for with_vat in (False, True):
                if all(abs(sums.get(r.rate, Decimal(0)) - (r.base + r.vat if with_vat else r.base)) <= TOLERANCE
                       for r in recap):
                    return [_line(li, rate_of[id(li)], with_vat) for li in items], True
    if items:
        warn("line_items", "Položky nesedí na rekapitulaci DPH — exportuje se jeden řádek za každou sazbu")
    number = inv.invoice_number or ""
    return [Line(name=f"Plnění v sazbě {r.rate.normalize():f} % dle dokladu {number}".strip(), quantity=Decimal(1),
                 rate=r.rate, net=r.base, vat=r.vat, gross=r.base + r.vat, unit_net=r.base,
                 unit_gross=r.base + r.vat, prices_with_vat=False, synthetic=True) for r in recap], False


def _line(li, rate: Decimal, with_vat: bool) -> Line:
    quantity = li.quantity if li.quantity not in (None, Decimal(0)) else Decimal(1)
    if with_vat:
        gross = money(li.total)
        net = money(gross / (1 + rate / 100))
    else:
        net = money(li.total)
        gross = net + money(net * rate / 100)
    unit_net = _unit(net, quantity, None if with_vat else li.unit_price)
    unit_gross = _unit(gross, quantity, li.unit_price if with_vat else None)
    return Line(name=li.name or "Položka", quantity=quantity, rate=rate, net=net, vat=gross - net, gross=gross,
                unit_net=unit_net, unit_gross=unit_gross, prices_with_vat=with_vat)


# --- the view ----------------------------------------------------------------------------

def build_view(env: ExportEnvelope, rep: registry.RegistryReport | None = None) -> View:
    inv = env.invoice
    missing = [(f, label) for f, label in (("invoice_number", "číslo faktury"), ("issue_date", "datum vystavení"),
                                           ("total_amount", "celková částka")) if getattr(inv, f) in (None, "")]
    if missing:
        raise ExportError([Issue(field=f, level="error", message=f"Pro export chybí {label}") for f, label in missing])
    warnings: list[Issue] = []

    def warn(f: str, msg: str) -> None:
        warnings.append(Issue(field=f, level="warning", message=msg))

    supplier = _supplier(inv, rep)
    domestic = supplier.country == "CZ"
    tax_date = inv.taxable_supply_date or inv.issue_date
    if inv.taxable_supply_date is None:
        warn("taxable_supply_date", "DUZP není vyplněno — použije se datum vystavení")
    recap = _recap(inv, tax_date, domestic, warn)
    lines, items_exported = _lines(inv, recap, warn)
    payable = money(inv.total_amount)
    rounding = payable - sum((r.base + r.vat for r in recap), Decimal(0))
    if abs(rounding) > TOLERANCE:
        warn("total_amount", f"Rekapitulace DPH ({payable - rounding}) neodpovídá celkové částce ({payable})")

    own = own_company()
    if own:
        customer = own
        if inv.buyer_ico and inv.buyer_ico != own.ico:
            warn("buyer_ico", f"Odběratel na faktuře ({inv.buyer_ico}) není naše firma ({own.ico})")
    else:
        customer = Party(ico=inv.buyer_ico, dic=inv.buyer_dic, name=inv.buyer_name)
        warn("buyer_ico", "Údaje odběratele (naší firmy) nejsou nastavené — doplňte OWN_ICO a další OWN_* v .env")
    if not (supplier.street and supplier.city and supplier.zip):
        warn("supplier_address", "Adresa dodavatele je neúplná — doplňte ji nebo zapněte ověření v ARES")
    if not supplier.name:
        warn("supplier_name", "Chybí název dodavatele")

    payers = [p for p in (rep.vat if registry.is_current(rep, inv) else []) if p.status != "NENALEZEN"]
    vat_total = sum((r.vat for r in recap), Decimal(0))
    vat_applicable = bool(payers) if payers else bool(inv.supplier_dic) and vat_total > 0
    currency = inv.currency or "CZK"
    if currency != "CZK":
        warn("currency", f"Doklad v měně {currency}: přepočet kurzem na CZK export neobsahuje")
    if inv.due_date is None:
        warn("due_date", "Chybí datum splatnosti — export je bez platebních údajů")

    return View(
        doc_id=env.document_id, source_filename=env.source_filename, approved_at=env.approved_at,
        number=inv.invoice_number, issue_date=inv.issue_date, tax_date=tax_date, due_date=inv.due_date,
        currency=currency, vat_applicable=vat_applicable, domestic_supplier=domestic, supplier=supplier,
        customer=customer, customer_is_own=own is not None, recap=recap, lines=lines,
        items_exported=items_exported, payable=payable, rounding=rounding,
        account=parse_account(inv.supplier_bank_account) or parse_account(inv.supplier_iban),
        iban=inv.supplier_iban, variable_symbol=inv.variable_symbol, warnings=warnings,
    )
