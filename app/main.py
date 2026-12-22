from contextlib import asynccontextmanager
from typing import Any, Dict

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1 import auth, playlists, recommendations, search, tracks
from app.core.config import settings
from app.core.db_bootstrap import (
    bootstrap_database_schema,
    ensure_postgresql_database_exists,
)
from app.services.catalog_expansion import (
    CatalogExpansionService,
    start_catalog_scheduler_if_enabled,
    stop_catalog_scheduler,
)

__all__ = ["app", "ensure_postgresql_database_exists"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Self-contained PostgreSQL schema bootstrap (zero dependency on `scripts/`)
    await bootstrap_database_schema()
    # 2. Start Track-1 daily quota-aware background catalog expansion scheduler
    start_catalog_scheduler_if_enabled()
    try:
        yield
    finally:
        await stop_catalog_scheduler()


app = FastAPI(
    title=settings.PROJECT_NAME,
    version="1.1.0",
    description=(
        "Crowd Wisdom + LLM Music Recommendation & Multi-Streaming Platform Aggregation System "
        "featuring Cloud-Ready Zero-Script Schema Bootstrap, Dual-Track Hybrid Catalog Expansion, "
        "In-App Independent Platform OAuth Binding, Hierarchical Closed Progressive Recommendation, "
        "Audio Stream Disambiguation, and Linkfire Cards with 15-Second Chorus Preview."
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
        "catalog_expansion": CatalogExpansionService.get_quota_status(),
        "features": [
            "zero_script_schema_bootstrap",
            "dual_track_hybrid_catalog_expansion",
            "crowd_wisdom_llm_recommender",
            "in_app_oauth_binding_httponly_cookie",
            "closed_hierarchical_progression_album_artist_subgenre",
            "audio_disambiguation_heuristic_trust",
            "linkfire_15s_chorus_preview",
        ],
    }
