import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app import registry
from app.config import settings
from helpers import sample_invoice

DATA = Path(__file__).parent / "data" / "registry"
ARES = json.loads((DATA / "ares_27074358.json").read_text("utf-8"))
ADIS = (DATA / "adis_v2_27074358.xml").read_bytes()  # recorded answer for DIČ 27074358 and 12345679


class Registers:
    """Fake ARES + VAT register behind httpx.MockTransport; records the requests."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.ares: dict[str, tuple[int, dict]] = {"27074358": (200, ARES)}
        self.adis: bytes = ADIS
        self.fail: type[Exception] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            raise self.fail("offline", request=request)
        if request.method == "GET":
            ico = request.url.path.rsplit("/", 1)[-1]
            status, body = self.ares.get(ico, (404, {"kod": "NENALEZENO"}))
            return httpx.Response(status, json=body)
        return httpx.Response(200, content=self.adis)


@pytest.fixture
def registers(monkeypatch):
    fake = Registers()
    client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    monkeypatch.setattr(registry, "_client", lambda: client)
    registry.clear_cache()
    yield fake
    registry.clear_cache()


def asseco(**overrides):
    data = dict(supplier_ico="27074358", supplier_dic="CZ27074358", supplier_name="Asseco Central Europe, a.s.",
                supplier_bank_account="802660000/2700", taxable_supply_date=date(2025, 3, 3))
    return sample_invoice(**(data | overrides))


def messages(issues, field=None):
    return [i.message for i in issues if field is None or i.field == field]


# --- parsing recorded answers ------------------------------------------------------------

def test_parse_ares():
    a = registry.parse_ares(ARES)
    assert (a.name, a.dic, a.street, a.building_number, a.city, a.zip, a.country) == (
        "Asseco Central Europe, a.s.", "CZ27074358", "Budějovická", "778/3a", "Praha 4", "14000", "CZ")
    assert a.vat_registered is True and a.dissolved is None
    village = registry.parse_ares({"ico": "1", "obchodniJmeno": "X", "sidlo": {
        "nazevCastiObce": "Lhota", "cisloDomovni": 5, "psc": 1234, "nazevObce": "Lhota"}})
    assert (village.street, village.building_number, village.zip, village.city) == ("Lhota", "5", "01234", "Lhota")


def test_parse_vat_register():
    payers = registry.parse_vat_register(ADIS)
    assert [(p.dic, p.status) for p in payers] == [("27074358", "NE"), ("12345679", "NENALEZEN")]
    accounts = payers[0].accounts
    assert len(accounts) == 8 and accounts[0].key() == ("cz", "", "802660000", "2700")
    assert accounts[1].other == "CZ3703000000000056781282"
    assert accounts[1].key() == ("cz", "", "56781282", "0300")  # a CZ IBAN equals its account


def test_vat_register_error_status():
    outage = b'<Envelope><Body><R><status statusCode="2" statusText="Technologicka odstavka"/></R></Body></Envelope>'
    with pytest.raises(ValueError, match="odstavka"):
        registry.parse_vat_register(outage)


# --- verify -------------------------------------------------------------------------------

def test_verify_queries_both_registers(registers):
    rep = registry.verify(asseco())
    assert rep.ares_status == "ok" and rep.vat_status == "ok"
    assert rep.ares.name == "Asseco Central Europe, a.s."
    soap = registers.requests[1]
    assert b"<dic>27074358</dic>" in soap.content and b"CZ27074358" not in soap.content
    assert soap.headers["SOAPAction"].endswith('getStatusNespolehlivySubjektRozsirenyV2"')
    assert not registry.issues(asseco(), rep)


def test_verify_caches_answers(registers):
    registry.verify(asseco())
    registry.verify(asseco())
    assert len(registers.requests) == 2
    registry.verify(asseco(), force=True)
    assert len(registers.requests) == 4


def test_ares_not_found_is_cached_and_reported(registers):
    inv = sample_invoice(supplier_ico="00000019", supplier_dic=None)
    rep = registry.verify(inv)
    registry.verify(inv)
    assert rep.ares_status == "not_found" and rep.vat_status == "skipped"
    assert len(registers.requests) == 1
    assert messages(registry.issues(inv, rep)) == ["IČO nebylo nalezeno v ARES"]


def test_offline_is_an_error_not_an_exception(registers, monkeypatch):
    registers.fail = httpx.ConnectTimeout
    rep = registry.verify(asseco())
    assert (rep.ares_status, rep.vat_status) == ("error", "error")
    assert "ARES není dostupný" in rep.error
    assert not registry.issues(asseco(), rep)  # unknown is not a finding
    # Errors are cached briefly, then retried.
    registry.verify(asseco())
    assert len(registers.requests) == 2
    now = registry.time.monotonic()
    monkeypatch.setattr(registry.time, "monotonic", lambda: now + registry.ERROR_TTL_S + 1)
    registry.verify(asseco())
    assert len(registers.requests) == 4


def test_foreign_and_invalid_suppliers_are_not_looked_up(registers):
    assert registry.verify(sample_invoice(supplier_ico="56789012", supplier_dic="SK2345678901")) is None
    assert registry.verify(sample_invoice(supplier_ico="12345678", supplier_dic=None)) is None
    assert registers.requests == []


# --- findings ---------------------------------------------------------------------------

def test_names_compared_loosely():
    assert registry.same_name("ŠIMEK proficentrum s.r.o.", "Šimek proficentrum, s. r. o.")
    assert registry.same_name("Firma spol. s r.o.", "FIRMA s.r.o.")
    assert registry.same_name("Asseco Central Europe", "Asseco Central Europe, a.s.")
    assert not registry.same_name("Asseco Central Europe", "Asseco Solutions, a.s.")


def test_name_and_dic_mismatch(registers):
    inv = asseco(supplier_name="Jiná firma s.r.o.", supplier_dic="CZ27074359")
    rep = registry.verify(inv)
    assert messages(registry.issues(inv, rep), "supplier_name") == ["Název se liší od ARES: „Asseco Central Europe, a.s.“"]
    assert messages(registry.issues(inv, rep), "supplier_dic") == ["DIČ se liší od ARES (CZ27074358)"]


def test_vat_group_dic_accepted(registers):
    registers.ares["27074358"] = (200, ARES | {"dicSkDph": "CZ699000001"})
    inv = asseco(supplier_dic="CZ699000001")
    assert "supplier_dic" not in {i.field for i in registry.issues(inv, registry.verify(inv))}


def unreliable(since: str) -> bytes:
    return ADIS.replace(b'nespolehlivyPlatce="NE"', f'nespolehlivyPlatce="ANO" datumZverejneniNespolehlivosti="{since}"'.encode())


@pytest.mark.parametrize("since,level", [("2024-01-01", "error"), ("2025-06-01", "warning")])
def test_unreliable_payer(registers, since, level):
    registers.adis = unreliable(since)
    inv = asseco()  # DUZP 2025-03-03
    found = [i for i in registry.issues(inv, registry.verify(inv)) if i.field == "supplier_dic"]
    assert [i.level for i in found] == [level]
    assert "Nespolehlivý plátce DPH" in found[0].message


def test_published_accounts(registers):
    rep = registry.verify(asseco())
    for account in ("802660000/2700", "56781282/0300", "CZ3703000000000056781282"):
        inv = asseco(supplier_bank_account=account if "/" in account else None,
                     supplier_iban=None if "/" in account else account)
        assert not registry.issues(inv, rep), account
    inv = asseco(supplier_bank_account="19-2000145399/0800", supplier_iban="CZ6508000000192000145399")
    assert messages(registry.issues(inv, rep)) == ["Účet není mezi účty zveřejněnými v registru plátců DPH"]
    big = asseco(supplier_bank_account="19-2000145399/0800", total_amount=Decimal("600000"))
    assert messages(registry.issues(big, rep))[0].endswith("hrozí ručení za DPH")


def test_ended_and_unlisted_accounts(registers):
    registers.adis = ADIS.replace(b'<ucet datumZverejneni="2013-04-19"><standardniUcet cislo="802660000"',
                                  b'<ucet datumZverejneni="2013-04-19" datumZverejneniUkonceni="2020-01-01">'
                                  b'<standardniUcet cislo="802660000"')
    inv = asseco()
    assert messages(registry.issues(inv, registry.verify(inv))) == \
        ["Účet není mezi účty zveřejněnými v registru plátců DPH"]
    registry.clear_cache()
    registers.adis = ADIS.replace(b'statusText="OK"', b'statusText="OK" bezVypisuUctu="true"')
    assert not registry.issues(asseco(supplier_bank_account="1/0100"), registry.verify(inv))


def test_dic_not_in_register(registers):
    inv = sample_invoice(supplier_ico="00000019", supplier_dic="CZ12345679")
    rep = registry.verify(inv)
    assert "DIČ není v registru plátců DPH" in messages(registry.issues(inv, rep), "supplier_dic")


def test_stale_report_gives_no_findings(registers):
    inv = asseco(supplier_name="Jiná firma")
    rep = registry.verify(inv)
    assert registry.issues(inv, rep)
    assert registry.issues(inv.model_copy(update={"supplier_ico": "12345679"}), rep) == []


def test_supplier_check_summary(registers):
    rep = registry.verify(asseco())
    check = registry.supplier_check(rep, asseco())
    assert (check.ares_found, check.ares_name, check.vat_payer, check.unreliable_payer, check.account_published) == \
        (True, "Asseco Central Europe, a.s.", True, False, True)
    assert registry.supplier_check(rep, asseco(supplier_bank_account=None)).account_published is None


# --- API -------------------------------------------------------------------------------------

def test_verify_endpoint_disabled(client):
    from helpers import seed_doc

    doc_id = seed_doc()
    assert client.post(f"/api/documents/{doc_id}/verify", json={}).status_code == 409


def test_verify_endpoint_and_approval(client, registers, monkeypatch):
    from app import storage
    from helpers import seed_doc

    monkeypatch.setattr(settings, "registry_enabled", True)
    doc_id = seed_doc(invoice=asseco())
    data = asseco(supplier_name="Jiná firma").model_dump(mode="json")
    r = client.post(f"/api/documents/{doc_id}/verify", json=data).json()
    assert r["registry"]["ares"]["name"] == "Asseco Central Europe, a.s."
    assert any(i["field"] == "supplier_name" for i in r["issues"])
    # Live validation reads the stored report without calling out.
    n = len(registers.requests)
    v = client.post(f"/api/documents/{doc_id}/validate", json=data).json()
    assert any(i["field"] == "supplier_name" for i in v["issues"]) and len(registers.requests) == n
    assert client.get(f"/api/documents/{doc_id}").json()["registry"]["ares_status"] == "ok"
    # Approval with a changed IČO re-checks and stores the state with the export.
    approved = asseco(supplier_ico="00000019", supplier_dic=None).model_dump(mode="json")
    client.post(f"/api/documents/{doc_id}/approve", json=approved)
    env = storage.load_approved(doc_id)
    assert env.supplier_check.ares_found is False


def test_processing_verifies_when_enabled(data_dir, registers, monkeypatch):
    from app import main, storage
    from app.confidence import ConfidenceReport
    from app.schema import ExtractionInfo
    from helpers import PDF

    monkeypatch.setattr(settings, "registry_enabled", True)
    monkeypatch.setattr(main, "extract_invoice", lambda md, provider, doc_id, ocr, own_ico: (
        asseco(), ExtractionInfo(provider="ollama", model="m"), ConfidenceReport(), None))
    doc_id = storage.create("a.pdf", "pdf", PDF, org_id="org").id
    storage.save_markdown(doc_id, "text")
    storage.save_layout(doc_id, main.layout.Layout(pages=[], lines=[]))
    main.process_document(doc_id, "ollama")
    assert storage.load_meta(doc_id).status == "parsed"
    assert storage.load_registry(doc_id).ares.ico == "27074358"
