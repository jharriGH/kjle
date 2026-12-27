"""
KJLE API — Application Configuration
Reads from environment variables with sensible defaults.
Set secrets via Render Environment Variables or a local .env file.
"""

from typing import List
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # ── Supabase (KJLE) ───────────────────────────────────────────────────────
    SUPABASE_URL: str
    SUPABASE_SERVICE_KEY: str

    # ── Direct Postgres connection (for startup DDL migrator via psycopg2) ───
    # Optional. If set, startup_migrations.py runs ALTER TABLE / CREATE INDEX.
    # Format: postgresql://postgres:[password]@[host]:5432/postgres
    DATABASE_URL: str = ""

    # ── App Security ──────────────────────────────────────────────────────────
    API_SECRET_KEY: str = "change-me-in-production"

    # ── CORS ──────────────────────────────────────────────────────────────────
    CORS_ORIGINS: List[str] = ["*"]

    # ── External APIs ─────────────────────────────────────────────────────────
    YELP_API_KEY: str = ""
    GOOGLE_API_KEY: str = ""
    OUTSCRAPER_API_KEY: str = ""
    FIRECRAWL_API_KEY: str = ""
    PAGESPEED_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""     # Commander still reads os.environ directly; typed here for visibility
    RESEND_API_KEY: str = ""        # Daily cost report email — kjle@kjreportz.com
    SEARCHBUG_API_KEY: str = ""     # DNC provider PASS field; CO_CODE sourced from admin_settings.dnc_searchbug_co_code

    # ── Truelist.io — email cleaning ──────────────────────────────────────────
    # Optional fallback — preferred source is admin_settings table key 'truelist_api_key'
    TRUELIST_API_KEY: str = ""
    # Shared secret for /webhooks/truelist/batch-complete?secret=... query-param auth.
    # Until Truelist's dashboard webhook is configured, the 30-min poller handles
    # ingestion; this env var only matters when the webhook is wired.
    TRUELIST_WEBHOOK_SECRET: str = ""

    # ── DemoEnginez Push ──────────────────────────────────────────────────────
    DEMOENGINEZ_SUPABASE_URL: str = ""
    DEMOENGINEZ_SUPABASE_KEY: str = ""

    # ── VoiceDrop OS Push ─────────────────────────────────────────────────────
    VOICEDROP_SUPABASE_URL: str = ""
    VOICEDROP_SUPABASE_KEY: str = ""

    class Config:
        env_file = ".env"
        extra = "ignore"


def _load_settings() -> Settings:
    # A pydantic ValidationError embeds input_value (e.g. a truncated DATABASE_URL).
    # Re-raise with field names only and drop the chained original.
    try:
        return Settings()
    except Exception as e:  # noqa: BLE001
        from pydantic import ValidationError
        if isinstance(e, ValidationError):
            fields = ", ".join(sorted({".".join(str(x) for x in err["loc"]) + ": " + err["type"] for err in e.errors()}))
            raise RuntimeError(f"Settings validation failed (values redacted): {fields}") from None
        from .lib.redact import redact
        raise RuntimeError(redact(e)) from None


settings = _load_settings()
