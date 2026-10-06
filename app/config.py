from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    data_dir: Path = BASE_DIR / "data"
    max_upload_mb: int = 20

    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_timeout_s: float = 300.0

    # Cloud provider — only used when the key is set AND the user opts in per request.
    openai_api_key: str | None = None
    openai_model: str = "gpt-4o-mini"

    ocr_languages: list[str] = ["cs", "en"]
    # Small GPUs are better left to the LLM; set "auto" or "cuda" if VRAM allows.
    docling_device: str = "cpu"

    @property
    def openai_enabled(self) -> bool:
        return bool(self.openai_api_key)


settings = Settings()
