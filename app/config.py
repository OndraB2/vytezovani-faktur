from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    data_dir: Path = BASE_DIR / "data"  # documents and app.db (client companies, users, sessions)
    max_upload_mb: int = 20

    # Web access: the address clients open (invitation links, the CSRF origin check) and the session cookie.
    public_url: str | None = None  # e.g. https://faktury.example.cz; unset = taken from the request
    cookie_secure: bool = True  # false only for local http:// development
    session_days: int = 14

    # Local LLM; off on a server without a GPU, where the cloud provider does the parsing.
    ollama_enabled: bool = True
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_timeout_s: float = 300.0
    # Ollama silently drops the start of a prompt that doesn't fit; long multi-page invoices may need more.
    ollama_num_ctx: int = 8192

    # Cloud provider — only used when the key is set AND there is consent: per request, or the client
    # company's recorded consent (its contract).
    openai_api_key: str | None = None
    openai_model: str = "gpt-5.4-mini"
    openai_base_url: str | None = None  # e.g. an EU data residency endpoint; unset = the default API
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
    def providers(self) -> list[str]:
        """Usable providers, the default first."""
        enabled = {"ollama": self.ollama_enabled, "openai": self.openai_enabled, "groq": self.groq_enabled}
        return [p for p, on in enabled.items() if on]

    @property
    def langsmith_enabled(self) -> bool:
        return self.langsmith_tracing and bool(self.langsmith_api_key)


settings = Settings()
