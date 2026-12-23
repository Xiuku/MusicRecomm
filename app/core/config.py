from functools import lru_cache
import json
import secrets
import urllib.parse
from typing import Annotated, Any, Dict, List, Tuple
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

FORBIDDEN_PLACEHOLDER_KEYS = {
    "",
    "super-secret-jwt-signing-key-replace-in-production-env",
    "Z3Jvd2Rzb25pYy1kZWZhdWx0LWZlcm5ldC1rZXktMzJieXRlcyE=",
    "CHANGE_ME_GENERATE_WITH_PYTHON_SECRETS_TOKEN_URLSAFE_32",
}
_EPHEMERAL_DEV_SECRET = secrets.token_urlsafe(48)
_EPHEMERAL_DEV_ENCRYPTION = secrets.token_urlsafe(48)


def normalize_asyncpg_database_url(
    raw_url: str,
    explicit_ssl_mode: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """
    Normalize local or cloud-managed PostgreSQL URLs (Supabase, Neon, Render, RDS, Cloud SQL)
    into a valid `postgresql+asyncpg://` URL + `asyncpg` `connect_args`:
      - Converts `postgres://` or `postgresql://` -> `postgresql+asyncpg://`
      - Translates `?sslmode=require` (unsupported directly by asyncpg) into `connect_args['ssl'] = 'require'`
      - Translates `?pgbouncer=true` (e.g. Supabase Transaction Pooler) into `statement_cache_size = 0`
      - Strips `channel_binding` and non-asyncpg query flags that would raise TypeError
    """
    url = (raw_url or "").strip()
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    parsed = urllib.parse.urlsplit(url)
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)

    connect_args: Dict[str, Any] = {}
    kept_pairs: List[Tuple[str, str]] = []
    detected_ssl = (explicit_ssl_mode or "").strip().lower()

    for k, v in query_pairs:
        k_low = k.lower()
        v_low = (v or "").strip().lower()
        if k_low in ("sslmode", "ssl"):
            if not detected_ssl:
                detected_ssl = v_low
            continue
        if k_low == "pgbouncer":
            if v_low in ("1", "true", "yes"):
                connect_args["statement_cache_size"] = 0
            continue
        if k_low in ("channel_binding",):
            continue
        kept_pairs.append((k, v))

    hostname = (parsed.hostname or "localhost").lower()
    is_local_host = hostname in ("localhost", "127.0.0.1", "::1", "postgres", "db")

    if detected_ssl in ("disable", "false", "0", "off"):
        connect_args["ssl"] = False
    elif detected_ssl in ("require", "verify-ca", "verify-full", "prefer", "true", "1"):
        connect_args["ssl"] = "require"
    elif not is_local_host and any(
        cloud_domain in hostname
        for cloud_domain in (
            "neon.tech",
            "supabase.co",
            "supabase.com",
            "render.com",
            "railway.app",
            "amazonaws.com",
            "azure.com",
            "aivencloud.com",
        )
    ):
        # Managed cloud PostgreSQL providers mandate TLS connections by default
        connect_args["ssl"] = "require"

    if (
        "pooler.supabase.com" in hostname or "-pooler." in hostname
    ) and "statement_cache_size" not in connect_args:
        connect_args["statement_cache_size"] = 0

    clean_query = urllib.parse.urlencode(kept_pairs)
    normalized_url = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, clean_query, parsed.fragment)
    )
    return normalized_url, connect_args


class Settings(BaseSettings):
    PROJECT_NAME: str = "CrowdSonic - Music Recommendation & Aggregation System"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"

    # Database & Redis (Supports Local & Cloud-Managed PostgreSQL: Supabase / Neon / Render / RDS)
    DATABASE_URL: str = ""
    DB_SSL_MODE: str = ""  # Optional override: "" (auto) | "require" | "disable"
    DB_CONNECT_ARGS: Dict[str, Any] = {}
    RAW_DATABASE_URL: str = ""
    REDIS_URL: str = "redis://localhost:6379/0"

    # JWT & At-Rest OAuth Token Encryption (Must be set in .env; zero static fallback keys in Git)
    SECRET_KEY: str = ""
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    ENCRYPTION_KEY: str = ""
    COOKIE_SAMESITE: str = "lax"  # "lax" (Plan A Vercel Rewrite same-origin) | "none" | "strict"

    # Frontend CORS & Redirect Target (Accepts JSON array, comma-separated URLs, or single plain URL)
    FRONTEND_URL: str = "http://localhost:3000"
    CORS_ORIGINS: Annotated[List[str], NoDecode] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_flexible_cors_origins(cls, value: Any) -> List[str]:
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(item).strip().rstrip("/") for item in parsed if str(item).strip()]
            return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(item).strip().rstrip("/") for item in value if str(item).strip()]
        return ["http://localhost:3000"]

    # Spotify OAuth 2.0 
    SPOTIFY_CLIENT_ID: str = ""
    SPOTIFY_CLIENT_SECRET: str = ""
    SPOTIFY_REDIRECT_URI: str = "http://localhost:8000/api/v1/auth/spotify/callback"
    SPOTIFY_SCOPES: str = "playlist-modify-public playlist-modify-private user-read-email"

    # Google / YouTube Music OAuth 2.0 
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/api/v1/auth/google/callback"
    GOOGLE_SCOPES: str = "https://www.googleapis.com/auth/youtube"

    # AI Decision & Guardrail Engine (Defaults to Google Gemini Decision 2 Single-Pass Decisions API)
    # Supported LLM_PROVIDER: "gemini_decision" (default) | "gemini" | "openai" | "deepseek" | "groq" | "ollama" | "custom"
    LLM_PROVIDER: str = "gemini_decision"
    GEMINI_DECISIONS_API_URL: str = "https://generativelanguage.googleapis.com/v1beta/decisions"
    LLM_BASE_URL: str = "https://api.openai.com/v1"
    LLM_API_KEY: str = ""
    OPENAI_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    DEEPSEEK_API_KEY: str = ""
    GROQ_API_KEY: str = ""
    LLM_MODEL: str = "gemini-decision-2"
    DECISION_BOUNDARY_THRESHOLD: float = 0.55
    DECISION_CACHE_TTL_SECONDS: int = 43200  # 12 hours L1/L2 cache per seed_track_id
    DECISION_MAX_CONCURRENT_REQUESTS: int = 16
    ODESLI_API_KEY: str = ""

    # Preview Service Settings
    PREVIEW_DURATION_SECONDS: int = 15

    # Dual-Track Hybrid Catalog Expansion Settings (Track 1: Scheduled Daily Sync + Track 2: Protected On-Demand Search)
    YOUTUBE_API_KEY: str = ""  # Optional: Only consumed when low-cost sources miss & within strict daily quota budget
    ENABLE_CATALOG_SCHEDULER: bool = True
    CATALOG_DAILY_SYNC_INTERVAL_HOURS: int = 24
    CATALOG_DAILY_BATCH_MAX_TRACKS: int = 120
    CATALOG_DAILY_LOW_COST_REQUEST_LIMIT: int = 600
    CATALOG_DAILY_YOUTUBE_QUOTA_BUDGET: int = 3500
    CATALOG_SEARCH_YOUTUBE_QUOTA_BUDGET: int = 3500
    CATALOG_SEARCH_COOLDOWN_SECONDS: int = 3

    @model_validator(mode="after")
    def validate_and_guard_secrets(self) -> "Settings":
        env_low = (self.ENVIRONMENT or "development").strip().lower()
        is_prod = env_low in ("production", "prod", "staging", "online")

        if not self.DATABASE_URL.strip():
            if is_prod:
                raise RuntimeError(
                    "CRITICAL SECURITY ERROR: DATABASE_URL must be configured via environment variables in production."
                )
            self.RAW_DATABASE_URL = "postgresql+asyncpg://localhost:5432/music_recom"
            self.DATABASE_URL = "postgresql+asyncpg://localhost:5432/music_recom"
            self.DB_CONNECT_ARGS = {}
        else:
            self.RAW_DATABASE_URL = self.DATABASE_URL
            norm_url, conn_args = normalize_asyncpg_database_url(self.DATABASE_URL, self.DB_SSL_MODE)
            self.DATABASE_URL = norm_url
            self.DB_CONNECT_ARGS = conn_args

        if self.SECRET_KEY.strip() in FORBIDDEN_PLACEHOLDER_KEYS:
            if is_prod:
                raise RuntimeError(
                    "CRITICAL SECURITY ERROR: SECRET_KEY is missing or uses an insecure placeholder in production."
                )
            self.SECRET_KEY = _EPHEMERAL_DEV_SECRET

        if self.ENCRYPTION_KEY.strip() in FORBIDDEN_PLACEHOLDER_KEYS:
            if is_prod:
                raise RuntimeError(
                    "CRITICAL SECURITY ERROR: ENCRYPTION_KEY is missing or uses an insecure placeholder in production."
                )
            self.ENCRYPTION_KEY = _EPHEMERAL_DEV_ENCRYPTION

        self.FRONTEND_URL = (self.FRONTEND_URL or "http://localhost:3000").strip().rstrip("/")
        samesite_norm = (self.COOKIE_SAMESITE or "lax").strip().lower()
        self.COOKIE_SAMESITE = samesite_norm if samesite_norm in ("lax", "strict", "none") else "lax"

        if self.FRONTEND_URL and self.FRONTEND_URL not in self.CORS_ORIGINS:
            self.CORS_ORIGINS = list(dict.fromkeys([*self.CORS_ORIGINS, self.FRONTEND_URL]))

        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
