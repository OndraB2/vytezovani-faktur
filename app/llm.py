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
from .schema import SCHEMA_VERSION, ExtractionInfo, Invoice, InvoiceLLM, VatLine, from_llm, is_rounding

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
                "options": {"temperature": 0, "num_ctx": settings.ollama_num_ctx},
            },
            timeout=settings.ollama_timeout_s,
        )
        resp.raise_for_status()
        data = resp.json()
        used = (data.get("prompt_eval_count") or 0) + (data.get("eval_count") or 0)
        if used > 0.9 * settings.ollama_num_ctx:
            log.warning("Ollama used %d of %d context tokens; the invoice text may be cut (raise OLLAMA_NUM_CTX)",
                        used, settings.ollama_num_ctx)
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
    extra_params: dict = {}

    def __init__(self, model: str | None = None):
        if not settings.openai_enabled:
            raise ExtractionError("OpenAI není nakonfigurováno (chybí OPENAI_API_KEY)")
        from langsmith.wrappers import wrap_openai
        from openai import OpenAI

        # The wrapper only records when a tracing context is enabled.
        self.client = wrap_openai(OpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url))
        self.model = model or settings.openai_model

    def _parse(self, markdown: str, logprobs: bool):
        return self.client.chat.completions.parse(
            model=self.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": _user_prompt(markdown)},
            ],
            response_format=InvoiceLLM,
            **self.extra_params,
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
    # gpt-oss reasons first (1–3k tokens on a one-page invoice); under Groq's default limit the JSON
    # was often cut off and rejected as "Failed to validate JSON".
    extra_params = {"max_completion_tokens": 8192}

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


def _fix_vat_line(r: VatLine) -> VatLine:
    """Two slips of small models, fixed only when the amounts prove them: the rate as a fraction
    (0.085 for 8.5 %) and the base including VAT."""
    if r.rate is None or r.base is None or r.vat is None:
        return r
    if 0 < r.rate < 1 and abs(r.base * r.rate - r.vat) <= _TOTAL_TOLERANCE:
        r = r.model_copy(update={"rate": (r.rate * 100).normalize()})
    if abs(r.base * r.rate / 100 - r.vat) > _TOTAL_TOLERANCE \
            and abs((r.base - r.vat) * r.rate / 100 - r.vat) <= _TOTAL_TOLERANCE:
        r = r.model_copy(update={"base": r.base - r.vat})
    return r


def clean_vat_breakdown(invoice: Invoice) -> Invoice:
    """Drop recap rows that carry nothing: rates without amounts (some systems print every rate)
    and a "Celkem" row that only sums the others."""
    rows = [_fix_vat_line(r) for r in invoice.vat_breakdown
            if any(v is not None and v != 0 for v in (r.base, r.vat))]

    def is_sum(r) -> bool:
        others = [o for o in rows if o is not r]
        return r.rate is None and len(others) >= 2 and r.base is not None and all(o.base is not None for o in others) \
            and abs(sum((o.base for o in others), Decimal(0)) - r.base) <= _TOTAL_TOLERANCE

    rows = [r for r in rows if not is_sum(r)]
    if rows == invoice.vat_breakdown:
        return invoice
    return invoice.model_copy(update={"vat_breakdown": rows})


def drop_rounding_items(invoice: Invoice) -> Invoice:
    """A "Zaokrouhlení" row under the items rounds the total; as an item it would be exported with
    VAT on top of the rounding. Only trailing rows go: confidence maps values to items by index."""
    items = list(invoice.line_items)
    while items and is_rounding(items[-1]):
        items.pop()
    if len(items) == len(invoice.line_items):
        return invoice
    return invoice.model_copy(update={"line_items": items})


def fill_document_vat_rate(invoice: Invoice, markdown: str) -> Invoice:
    """Set the invoice-level VAT rate when the model left it empty.

    Only for a single rate — from a one-row VAT recap, else from the only rate the text mentions —
    and only when the amounts confirm it. Done in code rather than in the prompt: prompt wording
    for this measurably hurt date extraction.
    """
    if invoice.vat_rate is not None or invoice.total_amount is None:
        return invoice
    if any(li.vat_rate is not None for li in invoice.line_items):
        return invoice  # rates are stated per row
    recap = {r.rate for r in invoice.vat_breakdown if r.rate is not None}
    if recap:
        rates = recap
    else:
        rates = {Decimal(m.replace(",", ".")).normalize() for m in _TAX_RATE_RE.findall(markdown)}
        rates.discard(Decimal(0))
    if len(rates) != 1:
        return invoice
    rate = rates.pop()
    base = invoice.subtotal
    if base is None and len(invoice.vat_breakdown) == 1:
        base = invoice.vat_breakdown[0].base
    if base is None and invoice.line_items and all(li.total is not None for li in invoice.line_items):
        base = sum((li.total for li in invoice.line_items), Decimal(0))
    if base is None or abs(base * (1 + rate / 100) - invoice.total_amount) > _TOTAL_TOLERANCE:
        return invoice
    return invoice.model_copy(update={"vat_rate": rate})


_VS_LABEL_RE = re.compile(r"(?i)variab|\bv\.?\s?s\.?(?=[\s:])|payment reference")


def fill_variable_symbol(invoice: Invoice, markdown: str) -> Invoice:
    """The variable symbol is usually the invoice number's digits; small models often leave it out
    when its label and value are apart. Filled only when the text has a VS label and that number."""
    if invoice.variable_symbol or not invoice.invoice_number or not _VS_LABEL_RE.search(markdown):
        return invoice
    digits = re.sub(r"\D", "", invoice.invoice_number)
    if not 1 <= len(digits) <= 10 or not re.search(rf"(?<![\d/.-]){digits}(?![\d/.-])", markdown):
        return invoice
    return invoice.model_copy(update={"variable_symbol": digits})


_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*•]\s+|#+\s+)")
_AMOUNT_RE = re.compile(r"\d[.,]\d{2}(?![.\d])")  # "4 717,00", not the date "29.01. 2024"
_MAX_ITEM_NAME = 300


def _text_segments(markdown: str) -> set[str]:
    """Lines of the text and cells of its tables, without list markers and trailing bullets."""
    out = set()
    for line in markdown.splitlines():
        for cell in line.split("|") if line.lstrip().startswith("|") else [line]:
            if s := _LIST_MARKER_RE.sub("", cell).strip(" \t·•"):
                out.add(s)
    return out


def _compact(s: str) -> str:
    return re.sub(r"\s+", "", s).casefold()


def complete_item_names(invoice: Invoice, markdown: str) -> Invoice:
    """Small models cut a description to its first line ("Letenka Praha-Manchester" without "na termín
    29.01. 2024 pro cestující …"); told in the prompt to keep it whole, they glued other rows and VAT
    notes into it instead. So the name is completed from the text: the one line or table cell that
    starts with the name and holds all its words in order — unless it also has an amount or another
    item's name, i.e. it is the whole row or several rows."""
    segments = _text_segments(markdown)
    items, changed = [], False
    for li in invoice.line_items:
        words = li.name.split()
        others = [_compact(o.name) for o in invoice.line_items if o.name and _compact(o.name) != _compact(li.name)]
        found = set()
        if len(words) >= 2:
            pattern = re.compile(".*?".join(re.escape(_compact(w)) for w in words))
            found = {
                s for s in segments
                if len(_compact(li.name)) < len(_compact(s)) <= _MAX_ITEM_NAME and pattern.match(_compact(s))
                and not _AMOUNT_RE.search(s) and not any(o in _compact(s) for o in others)
            }
        if len(found) == 1:
            li, changed = li.model_copy(update={"name": " ".join(found.pop().split())}), True
        items.append(li)
    return invoice.model_copy(update={"line_items": items}) if changed else invoice


_PARTY_FIELDS = ("name", "ico", "dic")


def swap_parties(invoice: Invoice, own: str | None) -> Invoice:
    """A received invoice is addressed to the client company (IČO `own`): when the model took it for
    the supplier, swap."""
    if not own or invoice.supplier_ico != own or not invoice.buyer_ico or invoice.buyer_ico == own:
        return invoice
    update = {}
    for k in _PARTY_FIELDS:
        update[f"supplier_{k}"], update[f"buyer_{k}"] = getattr(invoice, f"buyer_{k}"), getattr(invoice, f"supplier_{k}")
    return invoice.model_copy(update=update)


def postprocess(invoice: Invoice, markdown: str, own_ico: str | None = None) -> Invoice:
    """Deterministic fixes after the model, kept out of the prompt (wording there hurt dates)."""
    invoice = clean_vat_breakdown(swap_parties(invoice, own_ico))
    invoice = complete_item_names(drop_rounding_items(invoice), markdown)
    return fill_variable_symbol(fill_document_vat_rate(invoice, markdown), markdown)


@traceable(name="extract_invoice", run_type="chain")
def _traced_extract(p, markdown: str, ocr: OcrQuality | None,
                    own_ico: str | None) -> tuple[Invoice, ConfidenceReport, str | None]:
    raw = p.extract(markdown)
    raw.invoice = postprocess(raw.invoice, markdown, own_ico)
    report = build_report(raw.invoice, markdown, model_probabilities(raw.content, raw.logprobs), ocr)
    tracing.annotate({"confidence_overall": report.overall})
    return raw.invoice, report, tracing.current_run_id()


def extract_invoice(
    markdown: str, provider: str, doc_id: str | None = None, ocr: OcrQuality | None = None,
    own_ico: str | None = None,
) -> tuple[Invoice, ExtractionInfo, ConfidenceReport, str | None]:
    """Returns the invoice, provider info, confidence report and the LangSmith run id (None when not traced).
    `own_ico` is the client company, the buyer."""
    p = get_provider(provider)
    meta = {"document_id": doc_id, "provider": p.name, "model": p.model, "schema_version": SCHEMA_VERSION}
    with tracing.trace_context(p.name, meta):
        invoice, report, run_id = _traced_extract(p, markdown, ocr, own_ico)
    return invoice, ExtractionInfo(provider=p.name, model=p.model), report, run_id
