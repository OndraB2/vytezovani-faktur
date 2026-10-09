import pytest

from app import tracing
from app.config import settings
from app.schema import ITEM_FIELDS, Invoice


@pytest.fixture
def ls_settings(monkeypatch):
    def apply(**kw):
        defaults = dict(langsmith_tracing=True, langsmith_api_key="k", langsmith_trace_local=False)
        defaults.update(kw)
        for k, v in defaults.items():
            monkeypatch.setattr(settings, k, v)
    return apply


def test_disabled_without_key(ls_settings):
    ls_settings(langsmith_api_key=None)
    assert not tracing.enabled_for("openai")


def test_disabled_without_flag(ls_settings):
    ls_settings(langsmith_tracing=False)
    assert not tracing.enabled_for("openai")


def test_local_runs_not_traced_by_default(ls_settings):
    ls_settings()
    assert tracing.enabled_for("openai")
    assert not tracing.enabled_for("ollama")


def test_local_runs_traced_when_opted_in(ls_settings):
    ls_settings(langsmith_trace_local=True)
    assert tracing.enabled_for("ollama")


def test_disabled_context_blocks_env_tracing(ls_settings, monkeypatch):
    """Even with LANGSMITH_TRACING exported in the shell, a disallowed run is not traced."""
    from langsmith import traceable
    from langsmith.utils import tracing_is_enabled

    ls_settings()
    monkeypatch.setenv("LANGSMITH_TRACING", "true")

    @traceable
    def probe():
        return tracing_is_enabled()

    with tracing.trace_context("ollama", {}):
        assert probe() is False
        assert tracing.current_run_id() is None


def test_compare_counts_corrections():
    llm = Invoice.model_validate({
        "supplier_ico": "12345679", "invoice_number": "1", "currency": "CZK",
        "line_items": [{"name": "A", "quantity": "1", "unit_price": "10", "total": "10"}],
    })
    approved = llm.model_copy(deep=True)
    approved.invoice_number = "2"
    approved.line_items[0].quantity = 2
    approved.line_items.append(approved.line_items[0].model_copy())

    accuracy, corrected = tracing.compare(llm, approved)
    assert "invoice_number" in corrected
    assert "line_items.0.quantity" in corrected
    assert {f"line_items.1.{k}" for k in ("name", "quantity", "unit_price", "total")} <= set(corrected)
    total = len(tracing.SCALAR_FIELDS) + 2 * len(ITEM_FIELDS)
    assert accuracy == pytest.approx((total - len(corrected)) / total)


def test_compare_identical_is_perfect():
    inv = Invoice.model_validate({"supplier_ico": "12345679"})
    assert tracing.compare(inv, inv) == (1.0, [])


def test_openai_falls_back_without_logprobs(monkeypatch):
    """Reasoning models reject logprobs with a 400; extraction must retry without them."""
    import httpx
    from openai import BadRequestError

    from app import llm
    from app.schema import InvoiceLLM

    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    p = llm.OpenAIProvider(model="no-logprobs-model")
    calls = []

    class Msg:
        refusal = None
        parsed = InvoiceLLM(supplier_ico="12345679", supplier_dic=None, invoice_number=None, issue_date=None,
                            due_date=None, subtotal=None, vat_rate=None, vat_amount=None,
                            total_amount=None, currency=None, line_items=[])
        content = parsed.model_dump_json()

    class Choice:
        message, logprobs = Msg, None

    def fake_parse(markdown, logprobs):
        calls.append(logprobs)
        if logprobs:
            req = httpx.Request("POST", "https://api.openai.com")
            raise BadRequestError("unsupported", response=httpx.Response(400, request=req),
                                  body={"param": "logprobs"})
        return type("C", (), {"choices": [Choice]})

    monkeypatch.setattr(p, "_parse", fake_parse)
    raw = p.extract("text")
    assert raw.invoice.supplier_ico == "12345679" and raw.logprobs == []
    p.extract("text")
    assert calls == [True, False, False]  # remembered: no second failing call


def test_groq_never_requests_logprobs(monkeypatch):
    """Groq rejects logprobs on every model; the request must not include them."""
    from app import llm
    from app.schema import InvoiceLLM

    monkeypatch.setattr(settings, "groq_api_key", "gsk-test")
    p = llm.get_provider("groq")
    assert (p.name, p.model) == ("groq", settings.groq_model)
    assert str(p.client.base_url).startswith("https://api.groq.com/openai/v1")
    sent = {}

    parsed = InvoiceLLM(supplier_ico="12345679", supplier_dic=None, invoice_number=None, issue_date=None,
                        due_date=None, subtotal=None, vat_rate=None, vat_amount=None,
                        total_amount=None, currency=None, line_items=[])
    msg = type("M", (), {"refusal": None, "parsed": parsed, "content": parsed.model_dump_json()})
    choice = type("Ch", (), {"message": msg, "logprobs": None})

    def fake_create(**kwargs):
        sent.update(kwargs)
        return type("C", (), {"choices": [choice]})

    monkeypatch.setattr(p.client.chat.completions, "parse", fake_create)
    raw = p.extract("text")
    assert "logprobs" not in sent and sent["response_format"] is InvoiceLLM
    assert raw.invoice.supplier_ico == "12345679" and raw.logprobs == []
