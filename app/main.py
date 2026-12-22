import logging
import re
import urllib.parse
from contextlib import asynccontextmanager
from typing import Any, Dict

import asyncpg
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1 import auth, playlists, recommendations, search, tracks
from app.core.config import settings
from app.models.base import Base, engine
from app.models.history import UserHistory  # noqa: F401
from app.models.track import Album, Artist, Track  # noqa: F401
from app.models.user import User, UserPlatformAuth  # noqa: F401

logger = logging.getLogger("uvicorn.error")


async def ensure_postgresql_database_exists() -> None:
    """Automatically create the target PostgreSQL database (e.g. `music_recom`) if it does not exist yet."""
    parsed = urllib.parse.urlparse(
        settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://", 1)
    )
    target_db = (parsed.path or "/music_recom").lstrip("/") or "music_recom"
    if not re.match(r"^[A-Za-z0-9_]{1,63}$", target_db):
        raise RuntimeError("Invalid PostgreSQL database identifier in DATABASE_URL.")
    user = urllib.parse.unquote(parsed.username or "postgres")
    password = urllib.parse.unquote(parsed.password or "")
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432

    try:
        conn = await asyncpg.connect(
            user=user,
            password=password,
            database=target_db,
            host=host,
            port=port,
        )
        await conn.close()
    except asyncpg.InvalidCatalogNameError:
        sys_conn = await asyncpg.connect(
            user=user,
            password=password,
            database="postgres",
            host=host,
            port=port,
        )
        try:
            await sys_conn.execute(f'CREATE DATABASE "{target_db}"')
            logger.info(f"Automatically created PostgreSQL database '{target_db}'.")
        finally:
            await sys_conn.close()
    except asyncpg.InvalidPasswordError as exc:
        logger.error(
            "\n======================================================================\n"
            f"❌ PostgreSQL 密碼驗證失敗 (user='{user}', host='{host}:{port}')！\n"
            "請確認 .env 檔案中的 DATABASE_URL 密碼正確。\n"
            "======================================================================"
        )
        raise exc


@asynccontextmanager
async def lifespan(app: FastAPI):
    await ensure_postgresql_database_exists()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield


app = FastAPI(
    title=settings.PROJECT_NAME,
    version="1.0.0",
    description=(
        "Crowd Wisdom + LLM Music Recommendation & Multi-Streaming Platform Aggregation System "
        "featuring In-App Independent Platform OAuth Binding (Plan B), Hierarchical Closed Progressive "
        "Recommendation (Same Album -> Same Artist -> Same Subgenre), Audio Stream Disambiguation, "
        "and Linkfire Cards with 15-Second Chorus Preview."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

app.include_router(auth.router, prefix=settings.API_V1_STR)
app.include_router(recommendations.router, prefix=settings.API_V1_STR)
app.include_router(search.router, prefix=settings.API_V1_STR)
app.include_router(tracks.router, prefix=settings.API_V1_STR)
app.include_router(playlists.router, prefix=settings.API_V1_STR)


@app.get("/health")
async def health_check() -> Dict[str, Any]:
    return {
        "status": "healthy",
        "service": settings.PROJECT_NAME,
        "features": [
            "crowd_wisdom_llm_recommender",
            "in_app_oauth_binding_plan_b",
            "closed_hierarchical_progression_album_artist_subgenre",
            "audio_disambiguation_heuristic_trust",
            "linkfire_15s_chorus_preview",
        ],
    }
