from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    data_dir: Path = BASE_DIR / "data"
    max_upload_mb: int = 20

    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_timeout_s: float = 300.0
    # Ollama silently drops the start of a prompt that doesn't fit; long multi-page invoices may need more.
    ollama_num_ctx: int = 8192

    # Cloud provider — only used when the key is set AND the user opts in per request.
    openai_api_key: str | None = None
    openai_model: str = "gpt-5.4-mini"
    # Groq: OpenAI-compatible API. Needs a model with strict json_schema (gpt-oss, qwen); no logprobs on Groq.
    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-20b"
    groq_base_url: str = "https://api.groq.com/openai/v1"

    ocr_languages: list[str] = ["cs", "en"]
    # EasyOCR drops text below this confidence (Docling's default is 0.5). On GPU, short tokens such as
    # "17. 3" in a date can score ~0.4 and vanish; the LLM, validation and the reviewer catch misreads.
    ocr_confidence_threshold: float = 0.3
    # Small GPUs are better left to the LLM; set "auto" or "cuda" if VRAM allows.
    docling_device: str = "cpu"

    # Our own company: the buyer on received invoices (exports, and swapping parties the model mixed up).
    own_ico: str | None = None
    own_dic: str | None = None
    own_name: str | None = None
    own_street: str | None = None  # "Ulice 123/4"
    own_city: str | None = None
    own_zip: str | None = None
    own_country: str = "CZ"
    own_from_ares: bool = True  # fill missing own details from ARES (only with REGISTRY_ENABLED)

    # Pohoda XML import: Stormware's own samples are Windows-1250; the "ids" are shortcuts in Pohoda.
    pohoda_encoding: Literal["windows-1250", "utf-8"] = "windows-1250"
    pohoda_items: Literal["auto", "always", "never"] = "auto"
    pohoda_accounting: str | None = None  # předkontace
    pohoda_bank_account: str | None = None  # our bank account in Pohoda

    # Supplier verification in ARES and the VAT register (MF ČR) — off unless enabled; sends only IČO/DIČ.
    registry_enabled: bool = False
    registry_timeout_s: float = 5.0
    registry_cache_hours: float = 6.0
    ares_url: str = "https://ares.gov.cz/ekonomicke-subjekty-v-be/rest"
    vat_registry_url: str = "https://mojedane.gov.cz/dpr/axis2/services/rozhraniCRPDPH.rozhraniCRPDPHSOAP"

    # LangSmith observability — off unless both the flag and the key are set (see app/tracing.py).
    langsmith_tracing: bool = False
    langsmith_api_key: str | None = None
    langsmith_project: str = "vytezovani-faktur"
    langsmith_endpoint: str = "https://api.smith.langchain.com"
    langsmith_trace_local: bool = False
    langsmith_hide_content: bool = False

    @property
    def openai_enabled(self) -> bool:
        return bool(self.openai_api_key)

    @property
    def groq_enabled(self) -> bool:
        return bool(self.groq_api_key)

    @property
    def langsmith_enabled(self) -> bool:
        return self.langsmith_tracing and bool(self.langsmith_api_key)


settings = Settings()
