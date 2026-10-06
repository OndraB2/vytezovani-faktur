"""Data models.

`Invoice` is the source of truth for the exported JSON. `InvoiceLLM` is a
deliberately simpler mirror used as the structured-output schema for LLMs:
OpenAI strict mode requires every field to be present (nullable) and does not
support Decimal/date formats, so numbers are floats and dates are strings
there and get normalized into `Invoice` by `from_llm`.
"""

import re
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


class Invoice(BaseModel):
    supplier_ico: str | None = None
    supplier_dic: str | None = None
    invoice_number: str | None = None
    issue_date: date | None = None
    due_date: date | None = None
    subtotal: Amount | None = None  # total without VAT
    vat_rate: Amount | None = None  # document-level rate in %, when the invoice has a single one
    vat_amount: Amount | None = None  # VAT total
    total_amount: Amount | None = None
    currency: str | None = None
    line_items: list[LineItem] = Field(default_factory=list)

    @field_validator("supplier_ico", "supplier_dic", "invoice_number", "currency", mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @field_validator("supplier_ico", "supplier_dic", mode="after")
    @classmethod
    def _strip_spaces(cls, v):
        return v.replace(" ", "").upper() if v else v

    @field_validator("currency", mode="after")
    @classmethod
    def _upper_currency(cls, v):
        return v.upper() if v else v


class ExtractionInfo(BaseModel):
    provider: str
    model: str


class ExportEnvelope(BaseModel):
    schema_version: str = "1.0"
    document_id: str
    source_filename: str
    approved_at: datetime
    extraction: ExtractionInfo | None
    invoice: Invoice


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
