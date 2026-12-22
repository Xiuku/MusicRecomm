import secrets
from functools import lru_cache
from typing import List
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

FORBIDDEN_PLACEHOLDER_KEYS = {
    "",
    "super-secret-jwt-signing-key-replace-in-production-env",
    "Z3Jvd2Rzb25pYy1kZWZhdWx0LWZlcm5ldC1rZXktMzJieXRlcyE=",
    "CHANGE_ME_GENERATE_WITH_PYTHON_SECRETS_TOKEN_URLSAFE_32",
}
_EPHEMERAL_DEV_SECRET = secrets.token_urlsafe(48)
_EPHEMERAL_DEV_ENCRYPTION = secrets.token_urlsafe(48)


class Settings(BaseSettings):
    PROJECT_NAME: str = "CrowdSonic - Music Recommendation & Aggregation System"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"

    # Database & Redis (Loaded from .env; zero credentials hardcoded in source)
    DATABASE_URL: str = ""
    REDIS_URL: str = "redis://localhost:6379/0"

    # JWT & At-Rest OAuth Token Encryption (Must be set in .env; zero static fallback keys in Git)
    SECRET_KEY: str = ""
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    ENCRYPTION_KEY: str = ""

    # Frontend CORS & Redirect Target
    FRONTEND_URL: str = "http://localhost:3000"
    CORS_ORIGINS: List[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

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

    # LLM & Aggregation (Supports OpenAI, Gemini, DeepSeek, Groq, Ollama, or any OpenAI-compatible AI)
    LLM_PROVIDER: str = "openai"  # "openai" | "gemini" | "deepseek" | "groq" | "ollama" | "custom"
    LLM_BASE_URL: str = "https://api.openai.com/v1"
    LLM_API_KEY: str = ""
    OPENAI_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    DEEPSEEK_API_KEY: str = ""
    GROQ_API_KEY: str = ""
    LLM_MODEL: str = "gpt-4o-mini"
    ODESLI_API_KEY: str = ""

    # Preview Service Settings
    PREVIEW_DURATION_SECONDS: int = 15

    @model_validator(mode="after")
    def validate_and_guard_secrets(self) -> "Settings":
        env_low = (self.ENVIRONMENT or "development").strip().lower()
        is_prod = env_low in ("production", "prod", "staging", "online")

        if not self.DATABASE_URL.strip():
            if is_prod:
                raise RuntimeError(
                    "CRITICAL SECURITY ERROR: DATABASE_URL must be configured via environment variables in production."
                )
            self.DATABASE_URL = "postgresql+asyncpg://localhost:5432/music_recom"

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
