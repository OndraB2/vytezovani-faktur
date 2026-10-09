"""Semantic parsing: extracted Markdown -> structured Invoice.

OllamaProvider is the default and keeps data on this machine. OpenAIProvider and
GroqProvider are cloud opt-ins: they receive only the extracted text, never the original file.
"""

import logging
import re
from dataclasses import dataclass
from decimal import Decimal

import httpx
from langsmith import traceable
from pydantic import ValidationError

from . import tracing
from .confidence import ConfidenceReport, OcrQuality, build_report, model_probabilities
from .config import settings
from .schema import ExtractionInfo, Invoice, InvoiceLLM, from_llm

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """Jsi systém pro vytěžování dat z přijatých faktur.
Dostaneš text faktury převedený do Markdownu (tabulky jsou zachovány).
Vrať POUZE JSON podle zadaného schématu. Pravidla:
- Údaje se týkají DODAVATELE (prodávající / vystavitel), nikoli odběratele.
- IČO = 8 číslic bez mezer. DIČ včetně prefixu země (např. CZ12345678).
- Data vrať ve formátu YYYY-MM-DD.
- Text vznikl rozpoznáním layoutu, takže popisky a hodnoty mohou být oddělené: např. nejdřív
  „Datum vystavení“, „Datum zdanitelného plnění“, „Datum splatnosti“ a o kus dál tři data za sebou.
  Hodnoty pak přiřaď k popiskům ve stejném pořadí. Datum vystavení bývá nejdřívější, splatnost nejpozdější.
- total_amount = celková částka k úhradě včetně DPH, jako číslo (desetinná tečka, bez mezer a měny).
- currency = ISO 4217 kód (Kč -> CZK, € -> EUR).
- line_items = řádky tabulky položek (ne mezisoučty ani nadpisy skupin); quantity = počet/množství,
  unit_price = cena za jednotku, vat_rate = sazba DPH řádku (jen je-li u řádku uvedena), total = cena řádku
  (pokud je uvedena s DPH i bez DPH, použij cenu s DPH).
- Nevymýšlej si: pokud údaj v textu není, vrať null."""


class ExtractionError(RuntimeError):
    pass


def _user_prompt(markdown: str) -> str:
    return f"Text faktury:\n\n{markdown}"


def _without_logprobs(outputs: dict) -> dict:
    """Keep traces readable: per-token logprobs are summarized in the confidence report instead."""
    return {k: v for k, v in outputs.items() if k != "logprobs"}


@dataclass
class RawExtraction:
    invoice: Invoice
    content: str  # the JSON exactly as generated — needed to map tokens to fields
    logprobs: list[dict]


class OllamaProvider:
    name = "ollama"

    def __init__(self, model: str | None = None):
        self.model = model or settings.ollama_model

    @traceable(name="ollama_chat", run_type="llm", process_outputs=_without_logprobs)
    def _chat(self, messages: list[dict]) -> dict:
        resp = httpx.post(
            f"{settings.ollama_url}/api/chat",
            json={
                "model": self.model,
                "messages": messages,
                "format": InvoiceLLM.model_json_schema(),
                "stream": False,
                "logprobs": True,
                "options": {"temperature": 0, "num_ctx": 8192},
            },
            timeout=settings.ollama_timeout_s,
        )
        resp.raise_for_status()
        data = resp.json()
        return {"content": data["message"]["content"], "logprobs": data.get("logprobs") or []}

    def extract(self, markdown: str) -> RawExtraction:
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _user_prompt(markdown)},
        ]
        content = ""
        for attempt in range(2):
            try:
                out = self._chat(messages)
                content = out["content"]
                parsed = from_llm(InvoiceLLM.model_validate_json(content))
                return RawExtraction(parsed, content, out["logprobs"])
            except ValidationError as e:
                log.warning("Ollama output failed validation (attempt %d)", attempt + 1)
                messages += [
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": f"Výstup neodpovídá schématu: {e}. Oprav ho a vrať jen JSON."},
                ]
            except httpx.HTTPError as e:
                raise ExtractionError(f"Ollama není dostupná: {e}") from e
        raise ExtractionError("Model nevrátil platný JSON ani po opakování")


class OpenAIProvider:
    name = "openai"
    supports_logprobs = True
    # Reasoning models (e.g. gpt-6-sol) reject logprobs; remember them to avoid a failing call each time.
    _no_logprobs: set[str] = set()

    def __init__(self, model: str | None = None):
        if not settings.openai_enabled:
            raise ExtractionError("OpenAI není nakonfigurováno (chybí OPENAI_API_KEY)")
        from langsmith.wrappers import wrap_openai
        from openai import OpenAI

        # The wrapper only records when a tracing context is enabled.
        self.client = wrap_openai(OpenAI(api_key=settings.openai_api_key))
        self.model = model or settings.openai_model

    def _parse(self, markdown: str, logprobs: bool):
        return self.client.chat.completions.parse(
            model=self.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": _user_prompt(markdown)},
            ],
            response_format=InvoiceLLM,
            **({"logprobs": True} if logprobs else {}),
        )

    def extract(self, markdown: str) -> RawExtraction:
        from openai import BadRequestError, OpenAIError

        want_logprobs = self.supports_logprobs and self.model not in self._no_logprobs
        try:
            try:
                completion = self._parse(markdown, want_logprobs)
            except BadRequestError as e:
                if not (want_logprobs and getattr(e, "param", None) == "logprobs"):
                    raise
                log.info("model %s does not support logprobs; confidence will rely on grounding only", self.model)
                self._no_logprobs.add(self.model)
                completion = self._parse(markdown, False)
        except OpenAIError as e:
            raise ExtractionError(f"Chyba {self.name} API: {e}") from e
        choice = completion.choices[0]
        msg = choice.message
        if msg.refusal or msg.parsed is None:
            raise ExtractionError(f"{self.name} odmítl/nevrátil výsledek: {msg.refusal}")
        logprobs = [
            {"token": t.token, "logprob": t.logprob, "bytes": t.bytes}
            for t in (choice.logprobs.content if choice.logprobs and choice.logprobs.content else [])
        ]
        return RawExtraction(from_llm(msg.parsed), msg.content or "", logprobs)


class GroqProvider(OpenAIProvider):
    """Groq's OpenAI-compatible API. Strict json_schema works only for some models (gpt-oss, qwen);
    logprobs are not supported by any Groq model, so confidence relies on grounding only."""

    name = "groq"
    supports_logprobs = False

    def __init__(self, model: str | None = None):
        if not settings.groq_enabled:
            raise ExtractionError("Groq není nakonfigurováno (chybí GROQ_API_KEY)")
        from langsmith.wrappers import wrap_openai
        from openai import OpenAI

        self.client = wrap_openai(OpenAI(api_key=settings.groq_api_key, base_url=settings.groq_base_url))
        self.model = model or settings.groq_model


def get_provider(name: str):
    if name == "ollama":
        return OllamaProvider()
    if name == "openai":
        return OpenAIProvider()
    if name == "groq":
        return GroqProvider()
    raise ExtractionError(f"Neznámý provider: {name}")


# "DPH 21 %", "Tax (8.5%)", "VAT 20%", "MwSt. 19 %", "Sales tax: 7.25 %"
_TAX_RATE_RE = re.compile(
    r"(?i)\b(?:dph|vat|tax|daň|dan|mwst|ust|tva|iva)\b[^%\n|]{0,20}?(\d{1,2}(?:[.,]\d{1,2})?)\s*%"
)
_TOTAL_TOLERANCE = Decimal("1")


def fill_document_vat_rate(invoice: Invoice, markdown: str) -> Invoice:
    """Set the invoice-level VAT rate from the text when the model left it empty.

    Only when the document mentions exactly one tax rate and the amounts confirm it. Done in
    code rather than in the prompt: prompt wording for this measurably hurt date extraction.
    """
    if invoice.vat_rate is not None or invoice.total_amount is None:
        return invoice
    if any(li.vat_rate is not None for li in invoice.line_items):
        return invoice  # rates are stated per row
    rates = {Decimal(m.replace(",", ".")).normalize() for m in _TAX_RATE_RE.findall(markdown)}
    rates.discard(Decimal(0))
    if len(rates) != 1:
        return invoice
    rate = rates.pop()
    base = invoice.subtotal
    if base is None and invoice.line_items and all(li.total is not None for li in invoice.line_items):
        base = sum((li.total for li in invoice.line_items), Decimal(0))
    if base is None or abs(base * (1 + rate / 100) - invoice.total_amount) > _TOTAL_TOLERANCE:
        return invoice
    return invoice.model_copy(update={"vat_rate": rate})


@traceable(name="extract_invoice", run_type="chain")
def _traced_extract(p, markdown: str, ocr: OcrQuality | None) -> tuple[Invoice, ConfidenceReport, str | None]:
    raw = p.extract(markdown)
    raw.invoice = fill_document_vat_rate(raw.invoice, markdown)
    report = build_report(raw.invoice, markdown, model_probabilities(raw.content, raw.logprobs), ocr)
    tracing.annotate({"confidence_overall": report.overall})
    return raw.invoice, report, tracing.current_run_id()


def extract_invoice(
    markdown: str, provider: str, doc_id: str | None = None, ocr: OcrQuality | None = None,
) -> tuple[Invoice, ExtractionInfo, ConfidenceReport, str | None]:
    """Returns the invoice, provider info, confidence report and the LangSmith run id (None when not traced)."""
    p = get_provider(provider)
    meta = {"document_id": doc_id, "provider": p.name, "model": p.model}
    with tracing.trace_context(p.name, meta):
        invoice, report, run_id = _traced_extract(p, markdown, ocr)
    return invoice, ExtractionInfo(provider=p.name, model=p.model), report, run_id
