"""Data models.

`Invoice` is the source of truth for the exported JSON. `InvoiceLLM` is a
deliberately simpler mirror used as the structured-output schema for LLMs:
OpenAI strict mode requires every field to be present (nullable) and does not
support Decimal/date formats, so numbers are floats and dates are strings
there and get normalized into `Invoice` by `from_llm`.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, field_validator

# Exact decimal, serialized as a plain digit string in JSON (never "3.509E+4").
Amount = Annotated[Decimal, PlainSerializer(lambda d: format(d, "f"), return_type=str, when_used="json")]


class LineItem(BaseModel):
    name: str = ""
    quantity: Amount | None = None
    unit_price: Amount | None = None
    vat_rate: Amount | None = None  # percent, e.g. 21
    total: Amount | None = None


ITEM_FIELDS = tuple(LineItem.model_fields)


class VatLine(BaseModel):
    """One row of the VAT recap (rekapitulace DPH)."""

    rate: Amount | None = None  # percent, e.g. 21
    base: Amount | None = None  # základ daně in this rate
    vat: Amount | None = None  # DPH in this rate


VAT_FIELDS = tuple(VatLine.model_fields)
# List fields and their item keys: confidence, tracing and the benchmark walk these alike.
LIST_FIELDS = {"vat_breakdown": VAT_FIELDS, "line_items": ITEM_FIELDS}

_TEXT_FIELDS = (
    "supplier_name", "supplier_address", "supplier_ico", "supplier_dic", "supplier_bank_account", "supplier_iban",
    "buyer_name", "buyer_ico", "buyer_dic", "invoice_number", "variable_symbol", "currency",
)


class Invoice(BaseModel):
    # Fields added after schema 1.0 default to empty, so older drafts and approvals still load.
    supplier_name: str | None = None
    supplier_ico: str | None = None
    supplier_dic: str | None = None
    supplier_address: str | None = None  # one line as printed; ARES gives the structured address
    supplier_bank_account: str | None = None  # Czech "[předčíslí-]číslo/kód banky"
    supplier_iban: str | None = None
    buyer_name: str | None = None
    buyer_ico: str | None = None
    buyer_dic: str | None = None
    invoice_number: str | None = None
    variable_symbol: str | None = None
    issue_date: date | None = None
    taxable_supply_date: date | None = None  # DUZP; may be missing when it equals the issue date
    due_date: date | None = None
    subtotal: Amount | None = None  # total without VAT
    vat_rate: Amount | None = None  # document-level rate in %, when the invoice has a single one
    vat_amount: Amount | None = None  # VAT total
    total_amount: Amount | None = None
    currency: str | None = None
    vat_breakdown: list[VatLine] = Field(default_factory=list)  # only when the document has a recap table
    line_items: list[LineItem] = Field(default_factory=list)

    @field_validator(*_TEXT_FIELDS, mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        if isinstance(v, str):
            v = re.sub(r"\s+", " ", v).strip()
            return v or None
        return v

    @field_validator("supplier_ico", "supplier_dic", "buyer_ico", "buyer_dic", "supplier_iban", mode="after")
    @classmethod
    def _strip_spaces(cls, v):
        return v.replace(" ", "").upper() if v else v

    @field_validator("supplier_bank_account", "variable_symbol", mode="after")
    @classmethod
    def _no_spaces(cls, v):
        return v.replace(" ", "") if v else v  # "168067890 / 0300" -> "168067890/0300"

    @field_validator("currency", mode="after")
    @classmethod
    def _upper_currency(cls, v):
        return v.upper() if v else v


class ExtractionInfo(BaseModel):
    provider: str
    model: str


class SupplierCheck(BaseModel):
    """Registry state at approval — the audit trail of checking the supplier (ARES, VAT register)."""

    checked_at: datetime
    ares_found: bool | None = None
    ares_name: str | None = None
    vat_payer: bool | None = None
    unreliable_payer: bool | None = None
    account_published: bool | None = None  # None: no account on the invoice or not listed by the register


class ExportEnvelope(BaseModel):
    schema_version: str = "1.1"  # stored 1.0 approvals keep their version when read
    document_id: str
    source_filename: str
    approved_at: datetime
    extraction: ExtractionInfo | None
    supplier_check: SupplierCheck | None = None
    invoice: Invoice


# --- bank accounts and the VAT recap ------------------------------------------------

@dataclass(frozen=True)
class CzAccount:
    prefix: str | None
    number: str
    bank_code: str

    def __str__(self) -> str:
        return f"{self.prefix}-{self.number}/{self.bank_code}" if self.prefix else f"{self.number}/{self.bank_code}"


ACCOUNT_RE = re.compile(r"^(?:(\d{1,6})-)?(\d{2,10})/(\d{4})$")


def parse_account(value: str | None) -> CzAccount | None:
    """A Czech account "[předčíslí-]číslo/kód banky", also decoded from a CZ IBAN
    (CZkk + bank code 4 + prefix 6 + number 10)."""
    s = re.sub(r"\s+", "", value or "").upper()
    if m := ACCOUNT_RE.match(s):
        return CzAccount(m[1].lstrip("0") or None if m[1] else None, m[2], m[3])
    if re.fullmatch(r"CZ\d{22}", s):
        return CzAccount(s[8:14].lstrip("0") or None, s[14:].lstrip("0") or "0", s[4:8])
    return None


def account_key(value: str | None) -> tuple | None:
    """Comparable form of an account or IBAN: leading zeros don't matter, CZ IBANs equal their account."""
    if acc := parse_account(value):
        return ("cz", (acc.prefix or "").lstrip("0"), acc.number.lstrip("0"), acc.bank_code)
    s = re.sub(r"\s+", "", value or "").upper()
    return ("iban", s) if s else None


def vat_lines(inv: "Invoice") -> list[VatLine]:
    """The VAT recap: the stated one, else a single row from the document-level summary."""
    if inv.vat_breakdown:
        return inv.vat_breakdown
    if inv.vat_rate is not None and (inv.subtotal is not None or inv.vat_amount is not None):
        return [VatLine(rate=inv.vat_rate, base=inv.subtotal, vat=inv.vat_amount)]
    return []


# --- LLM-facing schema -------------------------------------------------------

class LineItemLLM(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(description="Název položky / popis zboží nebo služby")
    quantity: float | None = Field(description="Počet kusů / množství")
    unit_price: float | None = Field(description="Jednotková cena")
    vat_rate: float | None = Field(
        description="Sazba DPH v procentech (např. 21, ne 0.21) — jen pokud ji uvádí přímo tento řádek, jinak null"
    )
    total: float | None = Field(description="Celková cena řádku")


class InvoiceLLM(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supplier_ico: str | None = Field(description="IČO dodavatele, 8 číslic")
    supplier_dic: str | None = Field(description="DIČ dodavatele včetně prefixu země, např. CZ12345678")
    invoice_number: str | None = Field(description="Číslo faktury / variabilní symbol dokladu")
    issue_date: str | None = Field(description="Datum vystavení ve formátu YYYY-MM-DD")
    due_date: str | None = Field(description="Datum splatnosti ve formátu YYYY-MM-DD")
    total_amount: float | None = Field(description="Celková částka k úhradě včetně DPH")
    currency: str | None = Field(description="Měna jako ISO 4217 kód, např. CZK, EUR")
    subtotal: float | None = Field(description="Celkem bez DPH (základ daně) ze souhrnu faktury")
    vat_rate: float | None = Field(
        description="Sazba DPH/daně v procentech ze souhrnu, pokud má doklad jedinou sazbu (např. „Tax (8.5%)“); při více sazbách null"
    )
    vat_amount: float | None = Field(description="DPH/daň celkem ze souhrnu faktury")
    line_items: list[LineItemLLM] = Field(description="Řádkové položky faktury")


_DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d. %m. %Y", "%d/%m/%Y", "%d-%m-%Y")


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    s = re.sub(r"\s+", " ", value.strip())
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def to_decimal(value) -> Decimal | None:
    if value is None:
        return None
    try:
        if isinstance(value, str):
            value = value.replace(" ", "").replace(" ", "").replace(",", ".")
        d = Decimal(str(value)).quantize(Decimal("0.0001")).normalize()
        # normalize() may yield exponent notation (35090 -> 3.509E+4); keep plain digits.
        return Decimal(format(d, "f"))
    except (InvalidOperation, ValueError):
        return None


_CURRENCY_ALIASES = {"KČ": "CZK", "KC": "CZK", ",-": "CZK", "€": "EUR", "$": "USD"}


def from_llm(raw: InvoiceLLM) -> Invoice:
    currency = (raw.currency or "").strip().upper() or None
    if currency:
        currency = _CURRENCY_ALIASES.get(currency, currency)
    return Invoice(
        supplier_ico=re.sub(r"\D", "", raw.supplier_ico) if raw.supplier_ico else None,
        supplier_dic=raw.supplier_dic,
        invoice_number=raw.invoice_number,
        issue_date=parse_date(raw.issue_date),
        due_date=parse_date(raw.due_date),
        subtotal=to_decimal(raw.subtotal),
        vat_rate=to_decimal(raw.vat_rate),
        vat_amount=to_decimal(raw.vat_amount),
        total_amount=to_decimal(raw.total_amount),
        currency=currency,
        line_items=[
            LineItem(
                name=li.name or "",
                quantity=to_decimal(li.quantity),
                unit_price=to_decimal(li.unit_price),
                vat_rate=to_decimal(li.vat_rate),
                total=to_decimal(li.total),
            )
            for li in raw.line_items
        ],
    )
