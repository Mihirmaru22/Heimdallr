"""All settings come from the environment (or a .env file); every limit has a safe default."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="WEBDATA_", extra="ignore")

    env: str = "development"
    database_url: str = "postgresql+psycopg://webdata:webdata@localhost:5432/webdata"
    # The company database (app/kb). Empty = the same Postgres as the app, in its own "kb" schema.
    kb_database_url: str = ""
    redis_url: str = "redis://localhost:6379/0"
    secret_key: str = "change-me-in-.env"  # noqa: S105 - signs export links; must be overridden outside dev
    cookie_secure: bool = False  # True when served over HTTPS
    cors_origins: list[str] = ["http://localhost:5173"]
    data_dir: str = "./var"  # exports and optional page bodies live here
    celery_eager: bool = False  # run tasks inline (tests, single-process demo)

    # Crawler identity and politeness
    user_agent: str = "Heimdallr/0.1 (+http://localhost/crawler-info; contact: admin@example.invalid)"
    # Sent only to hosts that answer the crawler's own User-Agent with 403 (CDN bot walls refuse every bot name,
    # even on pages robots.txt allows); robots.txt is still read and obeyed under user_agent's name. Empty = off.
    fallback_user_agent: str = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36")
    respect_robots: bool = True
    per_domain_concurrency: int = 2
    per_domain_delay_seconds: float = 1.0
    global_concurrency: int = 8
    connect_timeout: float = 10.0
    read_timeout: float = 20.0
    max_page_bytes: int = 3_000_000
    max_redirects: int = 5
    url_retry_limit: int = 3
    allowed_ports: list[int] = [80, 443]
    # Narrow admin exception to SSRF rules, e.g. ["127.0.0.1:8765"] for the local test sites.
    allow_private_targets: list[str] = Field(default_factory=list)
    # Optional outbound proxy for sandboxes that only allow egress through a proxy. DNS is still
    # validated locally, but the proxy makes the final connection, so prefer direct egress.
    crawl_proxy: str | None = None
    # Self-hosted SearXNG for website discovery, e.g. http://searxng:8080 (empty = not available).
    searxng_url: str = ""
    # Free web-search APIs, combined with SearXNG by app/search (empty key = that API is not used). Keenable's
    # keyless public endpoint is free but shared; keenable_enabled turns it on, keenable_use_key uses the key.
    keenable_enabled: bool = True
    # Scored benchmark runs: Brahman leaves out earlier runs' proof (heimdallr_proof) and nothing is written back.
    brahman_eval: bool = False
    keenable_api_key: SecretStr = SecretStr("")
    keenable_use_key: bool = False
    tavily_api_key: SecretStr = SecretStr("")
    linkup_api_key: SecretStr = SecretStr("")
    exa_api_key: SecretStr = SecretStr("")
    # Optional Companies House API key. Keep it in the runtime environment, never in source control.
    companies_house_api_key: SecretStr = SecretStr("")

    # Free language models through OpenRouter (empty key = no model calls). Only ":free" models with zero
    # prices are ever used; see app/llm/openrouter.py. Optional preferred model ids, best first.
    openrouter_api_key: SecretStr = SecretStr("")
    llm_preferred_models: list[str] = Field(default_factory=list)
    # Google AI Studio (app/llm/google.py), tried before OpenRouter when a key is set. Gemma models are free on
    # every tier; Gemini models only on a project with billing off, so they also need google_allow_gemini.
    google_ai_api_key: SecretStr = SecretStr("")
    google_models: list[str] = Field(default_factory=lambda: ["gemma-4-31b-it", "gemma-4-26b-a4b-it"])
    google_allow_gemini: bool = False
    groq_api_key: SecretStr = SecretStr("")
    groq_models: list[str] = Field(default_factory=lambda: ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    # While this file exists an eval is running, and the Brahman Gemma/Groq loop pauses (app/kb/gemma_profile.py).
    eval_flag_path: str = str(Path.home() / ".eval_running.flag")

    # Job limits (org overrides can only lower these)
    max_pages_per_job: int = 2000
    max_depth: int = 3
    max_job_seconds: int = 3600
    max_active_jobs_per_org: int = 3
    max_pages_per_org_month: int = 50_000
    max_records_per_job: int = 10_000
    max_export_rows: int = 100_000
    export_ttl_hours: int = 24
    retention_days: int = 90

    # Auth
    session_ttl_hours: int = 24 * 7
    login_attempts_per_15min: int = 10


@lru_cache
def get_settings() -> Settings:
    return Settings()
