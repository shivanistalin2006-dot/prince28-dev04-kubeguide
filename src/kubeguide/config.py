"""All settings come from environment variables (or a local .env file)."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from kubeguide.db.url import to_asyncpg_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "kubeguide"
    # No default on purpose: if APP_ENV is missing, the app refuses to start (fail fast).
    app_env: Literal["local", "ci", "production"]
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    data_file: Path = Path("data/sample_records.json")
    database_url: str = "postgresql://localhost:5432/kubeguide"
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout_seconds: int = 30
    # The commit this image was built from. CI sets it (Dockerfile ARG GIT_SHA); locally "dev".
    git_sha: str = "dev"

    # LLM gateway (Day 8). Keys default to empty so tests and CI never need them.
    gemini_api_key: str = ""
    groq_api_key: str = ""
    llm_primary_model: str = "gemini-3.8-flash"
    llm_fallback_model: str = "openai/gpt-oss-20b"
    # Both providers speak the OpenAI API, so any compatible server works (Ollama, a test fake).
    llm_primary_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    llm_fallback_base_url: str = "https://api.groq.com/openai/v1"
    llm_timeout_seconds: float = 30.0
    usd_inr: float = 95.0  # rupees per US dollar, for cost estimates
    prompts_dir: Path = Path("prompts")

    # Queue and worker (Day 10). One Redis; the worker is a second process.
    redis_url: str = "redis://localhost:6379"
    manifest_file: Path = Path("data/manifest.jsonl")
    admin_token: str = ""  # whoever sends this in X-Admin-Token may start an ingestion
    worker_in_api: bool = False  # True where no separate worker service exists (Render free)
    ingest_concurrency: int = 2  # documents a worker handles at the same time
    ingest_rpm: float = 12.0  # model calls per minute, shared by those documents
    ingest_job_timeout: int = 60  # seconds; a longer job is stopped and tried again
    ingest_max_tries: int = 3

    # Chunking (Day 11). Sizes are in tokens: about 4 characters each.
    chunk_strategy: Literal["fixed", "structure"] = "structure"
    chunk_tokens: int = 400  # the most a chunk may hold
    chunk_overlap: int = 60  # tokens repeated between two neighbours (fixed only)

    # Embeddings (Day 12). The Gemini key is used unless EMBED_API_KEY is set.
    embed_model: str = "gemini-embedding-001"
    embed_dims: int = 768  # the model makes 3072 numbers; we keep the first 768
    embed_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    embed_api_key: str = ""
    embed_batch: int = 16  # texts per request
    embed_tpm: int = 25000  # tokens a minute (the free limit is a little higher)

    # Answers (Day 14). Below ask_min_score no chunk is close enough (M5 midpoint: 0.65).
    ask_k: int = 5
    ask_min_score: float = 0.65
    ask_router: bool = True  # route the question first (Day 9's classify prompt)
    ask_parent_context: bool = True
    ask_max_context_tokens: int = 2400

    @property
    def is_production(self) -> bool:
        """Return True if running in production mode."""
        return self.app_env == "production"

    @field_validator("database_url")
    @classmethod
    def fix_database_url(cls, v: str) -> str:
        return to_asyncpg_url(v)


@lru_cache
def get_settings() -> Settings:
    """Build the settings once and reuse them."""
    return Settings()
