"""Application configuration loaded from environment variables."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Starr Health Claims Copilot"
    environment: str = "development"
    debug: bool = False

    # Storage / database
    data_dir: Path = Path("./data")
    database_url: str = ""
    policy_dir: Path = Path("./policies")
    rules_dir: Path = Path("./app/rules/policies")
    max_upload_mb: int = 50
    max_pages_per_claim: int = 80
    encryption_key: str = ""
    retention_days: int = 365
    # Optional Redis for sharing SOAP session tokens across workers (in-memory fallback when empty)
    redis_url: str = ""

    # Async processing
    worker_enabled: bool = True          # in-process worker thread
    worker_poll_seconds: float = 0.5
    max_retries: int = 3
    job_lease_seconds: int = 600
    processing_timeout_seconds: int = 300

    # Mandatory evaluation hook
    eval_hook_enabled: bool = False

    # Auth / RBAC
    auth_enabled: bool = False
    admin_api_key: str = ""
    officer_api_key: str = ""
    viewer_api_key: str = ""

    # AI provider abstraction
    llm_provider: Literal["none", "local", "openai_compatible", "bedrock", "anthropic"] = "none"
    llm_model: str = "qwen2.5:7b"
    llm_base_url: str = "http://localhost:11434"
    llm_api_key: str = ""
    llm_timeout_seconds: int = 120
    # Data residency guard: non-India providers are refused unless explicitly opted in.
    allow_non_india_ai: bool = False
    bedrock_region: str = "ap-south-1"
    bedrock_model: str = ""
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-4-5"

    # OCR / vision
    ocr_provider: Literal["auto", "none", "tesseract", "local_vision"] = "auto"
    vision_model: str = "qwen2.5vl:7b"
    tesseract_cmd: str = "tesseract"

    # SOAP core system
    core_url: str = "https://d1zpa9eaxy19y4.cloudfront.net/core"
    core_username: str = "sandbox"
    core_password: str = "starr-sandbox"
    core_lookup_enabled: bool = True
    core_push_enabled: bool = True
    core_timeout_seconds: int = 30
    core_max_retries: int = 3

    # Anomaly / fraud thresholds
    total_tolerance_abs: float = 1.0
    total_tolerance_pct: float = 0.01

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'app.db').resolve()}"

    @property
    def documents_dir(self) -> Path:
        return self.data_dir / "documents"

    @property
    def pages_dir(self) -> Path:
        return self.data_dir / "pages"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.documents_dir, self.pages_dir):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings
