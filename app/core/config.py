from functools import lru_cache
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "CrowdSonic - Music Recommendation & Aggregation System"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"

    # Database & Redis (Defaults to PostgreSQL + asyncpg)
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/music_recom"
    REDIS_URL: str = "redis://localhost:6379/0"

    # JWT & At-Rest OAuth Token Encryption
    SECRET_KEY: str = "super-secret-jwt-signing-key-replace-in-production-env"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    ENCRYPTION_KEY: str = "Z3Jvd2Rzb25pYy1kZWZhdWx0LWZlcm5ldC1rZXktMzJieXRlcyE="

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
