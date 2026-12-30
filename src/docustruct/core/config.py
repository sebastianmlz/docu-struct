"""Application configuration settings managed via Pydantic Settings."""

from functools import lru_cache
from importlib.metadata import version
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Loads .env into os.environ, where LangChain and LangSmith read their tracing variables.
load_dotenv(override=False)


class Settings(BaseSettings):
    """Global configuration settings following Twelve-Factor principles."""

    PROJECT_NAME: str = "DocuStruct - Heterogeneous Document Analyzer"
    VERSION: str = version("docustruct")
    DEBUG: bool = False

    CORS_ORIGINS: str = Field(
        default="*",
        description="Origins allowed by CORS, separated by commas. '*' allows any.",
    )

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    # Model and provider
    LLM_PROVIDER: Literal["auto", "google", "openai"] = Field(
        default="auto",
        description=(
            "'google', 'openai' or 'auto'. A model name that contains 'gemini', or starts with 'gpt', 'o1', 'o3' or "
            "'o4', decides first. 'auto' picks Google when only Gemini is configured, and OpenAI otherwise."
        ),
    )
    OPENAI_MODEL: str = Field(
        default="gemini-3.5-flash-lite",
        description=(
            "Multimodal model to call, from either provider, e.g. 'gemini-3.5-flash-lite', 'gpt-5.6-terra' or 'gpt-4o'."
        ),
    )
    OPENAI_REASONING_EFFORT: Literal["low", "medium", "high"] | None = Field(
        default="medium",
        description=(
            "Reasoning effort ('low', 'medium' or 'high') sent to OpenAI models whose name starts with 'gpt-5', 'o1', "
            "'o3' or 'o4'. Other models do not get it."
        ),
    )

    GEMINI_API_KEY: SecretStr = Field(
        default=SecretStr(""),
        description="API key of Google Gemini, from AI Studio.",
    )
    GOOGLE_API_KEY: SecretStr = Field(
        default=SecretStr(""),
        description="Used as the Gemini key when GEMINI_API_KEY is empty.",
    )

    OPENAI_API_KEY: SecretStr = Field(
        default=SecretStr(""),
        description="API key of OpenAI, or of the server at OPENAI_BASE_URL.",
    )
    OPENAI_BASE_URL: str | None = Field(
        default=None,
        description=(
            "Base URL of an OpenAI-compatible server, e.g. Ollama, vLLM or LM Studio. With it, no key is needed."
        ),
    )

    # Upload limits
    MAX_UPLOAD_SIZE_MB: int = Field(
        default=25,
        ge=1,
        le=100,
        description="Largest PDF accepted, in MB of 1024 x 1024 bytes.",
    )
    MAX_PAGES_PER_DOCUMENT: int = Field(
        default=10,
        ge=1,
        le=50,
        description="A PDF with more pages is rejected. This keeps the latency under control.",
    )

    # Rendering (pypdfium2)
    PDF_RENDER_DPI: int = Field(
        default=150,
        ge=72,
        le=300,
        description=(
            "Resolution the pages are rendered at. An image over 2048 px on its longest side is reduced to that size "
            "before it is sent to the model. 150 DPI balances tokens and legibility."
        ),
    )
    MAX_PAGE_DIMENSION_POINTS: int = Field(
        default=5000,
        ge=500,
        le=15000,
        description=(
            "A PDF with a page wider or taller than this, in points, is rejected. It guards against pixel bombs."
        ),
    )

    # Security and resource limits
    DAILY_DOCUMENT_LIMIT: int = Field(default=0, ge=0, le=2**63 - 1)
    DAILY_QUOTA_DB: Path = Path("var/quota.sqlite3")
    DATABASE_URL: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "PostgreSQL connection URL for shared daily quota storage (e.g., Neon). "
            "When empty, falls back to SQLite at DAILY_QUOTA_DB."
        ),
    )
    QUOTA_HASH_SECRET: SecretStr = SecretStr("")
    MAX_CONCURRENT_JOBS: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Documents processed at once. Others get a 503, to protect the memory.",
    )
    RATE_LIMIT_PROCESS_PER_MINUTE: int = Field(
        default=10,
        ge=1,
        le=120,
        description="Requests to process a document allowed per client IP in any 60 seconds.",
    )
    RATE_LIMIT_EXPORT_PER_MINUTE: int = Field(
        default=10,
        ge=1,
        le=120,
        description="Table export requests allowed per client IP in any 60 seconds.",
    )
    CLIENT_IP_HEADER: str | None = Field(
        default=None,
        description="Header that the reverse proxy sets with the client IP. Unset: the address of the connection.",
    )
    PAGE_EXTRACTION_CONCURRENCY: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Pages of one document sent to the model at once.",
    )
    DOCUMENT_TIMEOUT_SECONDS: int = Field(
        default=600,
        ge=10,
        le=1800,
        description="Seconds to render and extract a document before a 504.",
    )
    MODEL_TIMEOUT_SECONDS: float = Field(
        default=60,
        ge=0.001,
        allow_inf_nan=False,
        description="Network timeout in seconds for each model attempt, capped at the document timeout.",
    )
    STRICT_CSP_ENABLED: bool = Field(
        default=True,
        description="Send the Content-Security-Policy header.",
    )

    # Logging
    JSON_LOGS_ENABLED: bool = Field(
        default=False,
        description="Write the logs of the service as one JSON object per line.",
    )

    # Cache
    CACHE_ENABLED: bool = Field(
        default=True,
        description=(
            "Keep results in memory, keyed by the SHA-256 of the PDF, the model and the DPI, so that a repeated upload "
            "does not call the model again."
        ),
    )
    CACHE_MAX_ENTRIES: int = Field(
        default=50,
        ge=5,
        le=500,
        description="Results kept in the cache. The least recently used one is dropped first.",
    )
    CACHE_TTL_SECONDS: int = Field(
        default=3600,
        ge=60,
        le=86400,
        description="Seconds a cached result is valid, counted from when it was stored.",
    )

    # Metrics
    METRICS_ENABLED: bool = Field(
        default=True,
        description="Serve /metrics in the Prometheus text format. When off, it answers 404.",
    )

    # Graceful shutdown
    GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS: int = Field(
        default=15,
        ge=1,
        le=60,
        description="Seconds Uvicorn waits for active requests to finish before cancelling them during shutdown.",
    )

    @property
    def max_upload_size_bytes(self) -> int:
        return self.MAX_UPLOAD_SIZE_MB * 1024 * 1024

    @property
    def effective_gemini_key(self) -> str:
        return self.GEMINI_API_KEY.get_secret_value().strip() or self.GOOGLE_API_KEY.get_secret_value().strip()

    @property
    def effective_openai_key(self) -> str:
        """The OpenAI key. Local servers such as Ollama or vLLM need none, so they get a placeholder."""
        key = self.OPENAI_API_KEY.get_secret_value().strip()
        if not key and self.OPENAI_BASE_URL:
            return "local-model-no-key-required"
        return key

    @property
    def is_gemini_configured(self) -> bool:
        return bool(self.effective_gemini_key)

    @property
    def is_openai_configured(self) -> bool:
        return bool(self.effective_openai_key) or bool(self.OPENAI_BASE_URL)

    def get_provider_for_model(self, model_name: str) -> str:
        """The provider of a model. Its name decides, then LLM_PROVIDER, then the keys that are set."""
        m = model_name.lower().strip()
        if "gemini" in m:
            return "google"
        if any(m.startswith(p) for p in ("gpt", "o1", "o3", "o4")):
            return "openai"
        if self.LLM_PROVIDER != "auto":
            return self.LLM_PROVIDER
        if self.is_gemini_configured and not self.is_openai_configured:
            return "google"
        return "openai"

    @property
    def is_llm_configured(self) -> bool:
        provider = self.get_provider_for_model(self.OPENAI_MODEL)
        if provider == "google":
            return self.is_gemini_configured
        return self.is_openai_configured

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
