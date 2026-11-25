import logging
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict

import asyncpg
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import auth, playlists, recommendations, search, tracks
from app.core.config import settings
from app.models.base import AsyncSessionLocal, Base, engine
from app.models.history import UserHistory  # noqa: F401
from app.models.track import Album, Artist, Track
from app.models.user import User, UserPlatformAuth  # noqa: F401
from app.services.disambiguation import DisambiguationService

SEED_TRACK_UUID = uuid.UUID("00000000-0000-0000-0000-000000000001")


async def seed_initial_catalog(db: AsyncSession) -> None:
    """
    Populate a multi-artist, multi-album, multi-genre catalog (UUID PKs) with official masters and
    unofficial variants (cover, remix, karaoke, sped-up) to showcase:
      1. Hierarchical Closed Progressive Recommendation (Same Album -> Same Artist -> Same Subgenre)
      2. Audio Stream Disambiguation (+50 verified/Topic, +20*log10(views), -40 noise patterns)
      3. Linkfire Multi-Platform Cards with 15s Chorus Previews
    """
    existing = await db.execute(select(Track).limit(1))
    if existing.scalar_one_or_none():
        return

    # --- Artists ---
    a_daft = Artist(
        id=uuid.UUID("10000000-0000-0000-0000-000000000001"),
        name="Daft Punk",
        primary_genre="Electronic",
        secondary_genres=["French Synthwave", "Nu-Disco"],
        verified=True,
        popularity_score=98.0,
    )
    a_kavinsky = Artist(
        id=uuid.UUID("10000000-0000-0000-0000-000000000002"),
        name="Kavinsky",
        primary_genre="Electronic",
        secondary_genres=["French Synthwave", "Outrun"],
        verified=True,
        popularity_score=89.0,
    )
    a_justice = Artist(
        id=uuid.UUID("10000000-0000-0000-0000-000000000003"),
        name="Justice",
        primary_genre="Electronic",
        secondary_genres=["French Synthwave"],
        verified=True,
        popularity_score=91.0,
    )
    a_tame = Artist(
        id=uuid.UUID("10000000-0000-0000-0000-000000000004"),
        name="Tame Impala",
        primary_genre="Indie",
        secondary_genres=["Psychedelic Synth-Pop"],
        verified=True,
        popularity_score=94.0,
    )
    a_mgmt = Artist(
        id=uuid.UUID("10000000-0000-0000-0000-000000000005"),
        name="MGMT",
        primary_genre="Indie",
        secondary_genres=["Psychedelic Synth-Pop"],
        verified=True,
        popularity_score=88.0,
    )
    db.add_all([a_daft, a_kavinsky, a_justice, a_tame, a_mgmt])
    await db.flush()

    # --- Albums ---
    alb_ram = Album(
        id=uuid.UUID("20000000-0000-0000-0000-000000000001"),
        title="Random Access Memories",
        artist_id=a_daft.id,
        genre="Electronic",
        subgenre="French Synthwave",
        release_year=2013,
        cover_url="https://images.unsplash.com/photo-1511671782779-c97d3d27a1d4?w=600&auto=format&fit=crop&q=80",
    )
    alb_discovery = Album(
        id=uuid.UUID("20000000-0000-0000-0000-000000000002"),
        title="Discovery",
        artist_id=a_daft.id,
        genre="Electronic",
        subgenre="French Synthwave",
        release_year=2001,
        cover_url="https://images.unsplash.com/photo-1514525253161-7a46d19cd819?w=600&auto=format&fit=crop&q=80",
    )
    alb_outrun = Album(
        id=uuid.UUID("20000000-0000-0000-0000-000000000003"),
        title="OutRun",
        artist_id=a_kavinsky.id,
        genre="Electronic",
        subgenre="French Synthwave",
        release_year=2013,
        cover_url="https://images.unsplash.com/photo-1508700115892-45ecd05ae2ad?w=600&auto=format&fit=crop&q=80",
    )
    alb_cross = Album(
        id=uuid.UUID("20000000-0000-0000-0000-000000000004"),
        title="Cross",
        artist_id=a_justice.id,
        genre="Electronic",
        subgenre="French Synthwave",
        release_year=2007,
        cover_url="https://images.unsplash.com/photo-1470225620780-dba8ba36b745?w=600&auto=format&fit=crop&q=80",
    )
    alb_currents = Album(
        id=uuid.UUID("20000000-0000-0000-0000-000000000005"),
        title="Currents",
        artist_id=a_tame.id,
        genre="Indie",
        subgenre="Psychedelic Synth-Pop",
        release_year=2015,
        cover_url="https://images.unsplash.com/photo-1518609878373-06d740f60d8b?w=600&auto=format&fit=crop&q=80",
    )
    alb_slow_rush = Album(
        id=uuid.UUID("20000000-0000-0000-0000-000000000006"),
        title="The Slow Rush",
        artist_id=a_tame.id,
        genre="Indie",
        subgenre="Psychedelic Synth-Pop",
        release_year=2020,
        cover_url="https://images.unsplash.com/photo-1459749411175-04bf5292ceea?w=600&auto=format&fit=crop&q=80",
    )
    alb_oracular = Album(
        id=uuid.UUID("20000000-0000-0000-0000-000000000007"),
        title="Oracular Spectacular",
        artist_id=a_mgmt.id,
        genre="Indie",
        subgenre="Psychedelic Synth-Pop",
        release_year=2007,
        cover_url="https://images.unsplash.com/photo-1493225457124-a3eb161ffa5f?w=600&auto=format&fit=crop&q=80",
    )
    db.add_all([alb_ram, alb_discovery, alb_outrun, alb_cross, alb_currents, alb_slow_rush, alb_oracular])
    await db.flush()

    catalog_tracks = [
        # Seed & Same-Album Tracks (Random Access Memories - Daft Punk)
        Track(
            id=SEED_TRACK_UUID,
            title="Instant Crush",
            artist_id=a_daft.id,
            album_id=alb_ram.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=5,
            isrc="USQX91300105",
            duration_seconds=337,
            chorus_start_sec=62,
            bpm=110.0,
            energy=0.76,
            valence=0.58,
            mood_tags=["nostalgic", "vocoder", "melancholic", "analog-synth"],
            version_tag="Official Studio Master",
            channel_name="Daft Punk - Topic",
            view_count=580_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=1420,
            crowd_downvotes=14,
            completion_rate=0.96,
            spotify_id="2cGxRwrMyEAp8dEbuZaVv6",
            youtube_video_id="a5uQMwRMHcs",
            apple_music_id="617154366",
            cover_url=alb_ram.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
            title="Get Lucky",
            artist_id=a_daft.id,
            album_id=alb_ram.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=8,
            isrc="USQX91300108",
            duration_seconds=369,
            chorus_start_sec=48,
            bpm=116.0,
            energy=0.84,
            valence=0.88,
            mood_tags=["funk", "analog-synth", "euphoric", "groove"],
            version_tag="Official Studio Master",
            channel_name="Daft Punk - Topic",
            view_count=820_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=2150,
            crowd_downvotes=19,
            completion_rate=0.97,
            spotify_id="69kOkLUCkxIZYexIgSG8rq",
            youtube_video_id="5NV6Rdv1a3I",
            apple_music_id="617154372",
            cover_url=alb_ram.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
            title="Giorgio by Moroder",
            artist_id=a_daft.id,
            album_id=alb_ram.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=3,
            isrc="USQX91300103",
            duration_seconds=544,
            chorus_start_sec=112,
            bpm=113.0,
            energy=0.82,
            valence=0.69,
            mood_tags=["arpeggio", "cinematic", "analog-synth", "progressive"],
            version_tag="Official Studio Master",
            channel_name="Daft Punk - Topic",
            view_count=95_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=980,
            crowd_downvotes=11,
            completion_rate=0.93,
            spotify_id="0oks4FnzhNp5QPTZtoet7c",
            youtube_video_id="zhl-Cs1-sG4",
            apple_music_id="617154361",
            cover_url=alb_ram.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000004"),
            title="Lose Yourself to Dance",
            artist_id=a_daft.id,
            album_id=alb_ram.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=6,
            isrc="USQX91300106",
            duration_seconds=353,
            chorus_start_sec=44,
            bpm=100.0,
            energy=0.81,
            valence=0.84,
            mood_tags=["funk", "vocoder", "groove"],
            version_tag="Official Studio Master",
            channel_name="Daft Punk - Topic",
            view_count=150_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=890,
            crowd_downvotes=15,
            completion_rate=0.91,
            spotify_id="5CMjjywI0eZMixPeqNd75R",
            youtube_video_id="NF-kLy44Hls",
            apple_music_id="617154367",
            cover_url=alb_ram.cover_url,
        ),
        # Tier 2: Same Artist (Daft Punk - Discovery Album)
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000005"),
            title="Digital Love",
            artist_id=a_daft.id,
            album_id=alb_discovery.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=3,
            isrc="GBDUW0000055",
            duration_seconds=301,
            chorus_start_sec=55,
            bpm=124.0,
            energy=0.80,
            valence=0.77,
            mood_tags=["nostalgic", "vocoder", "euphoric", "analog-synth"],
            version_tag="Official Studio Master",
            channel_name="Daft Punk - Topic",
            view_count=140_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=1340,
            crowd_downvotes=12,
            completion_rate=0.95,
            spotify_id="2VEZx7NWsZ1D0eJ4uv5Fym",
            youtube_video_id="FxzBvqY5PP0",
            apple_music_id="697195787",
            cover_url=alb_discovery.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000006"),
            title="One More Time",
            artist_id=a_daft.id,
            album_id=alb_discovery.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=1,
            isrc="GBDUW0000053",
            duration_seconds=320,
            chorus_start_sec=60,
            bpm=123.0,
            energy=0.88,
            valence=0.90,
            mood_tags=["euphoric", "french-house", "vocoder"],
            version_tag="Official Studio Master",
            channel_name="Daft Punk - Topic",
            view_count=510_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=1890,
            crowd_downvotes=18,
            completion_rate=0.96,
            spotify_id="0DiWol3AO6WpXZgp0goxAV",
            youtube_video_id="FGBhQbmPwH8",
            apple_music_id="697195785",
            cover_url=alb_discovery.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000007"),
            title="Veridis Quo",
            artist_id=a_daft.id,
            album_id=alb_discovery.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=11,
            isrc="GBDUW0000063",
            duration_seconds=345,
            chorus_start_sec=38,
            bpm=110.0,
            energy=0.68,
            valence=0.52,
            mood_tags=["melancholic", "nostalgic", "arpeggio", "analog-synth"],
            version_tag="Official Studio Master",
            channel_name="Daft Punk - Topic",
            view_count=98_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=1120,
            crowd_downvotes=9,
            completion_rate=0.94,
            spotify_id="2LD2gT7gwAurzdQDQtILds",
            youtube_video_id="TCd6PfxOy0Y",
            apple_music_id="697195795",
            cover_url=alb_discovery.cover_url,
        ),
        # Tier 3: Same Subgenre (French Synthwave - Kavinsky & Justice)
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000008"),
            title="Nightcall",
            artist_id=a_kavinsky.id,
            album_id=alb_outrun.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=5,
            isrc="FRUM71000015",
            duration_seconds=258,
            chorus_start_sec=52,
            bpm=91.0,
            energy=0.74,
            valence=0.54,
            mood_tags=["nostalgic", "vocoder", "melancholic", "analog-synth"],
            version_tag="Official Studio Master",
            channel_name="Kavinsky - Topic",
            view_count=410_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=1760,
            crowd_downvotes=14,
            completion_rate=0.97,
            spotify_id="0U0ldCRmgCqhVvD6ksG63j",
            youtube_video_id="MV_3Dpw-BRY",
            apple_music_id="1440812582",
            cover_url=alb_outrun.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000009"),
            title="D.A.N.C.E.",
            artist_id=a_justice.id,
            album_id=alb_cross.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=2,
            isrc="GBBKS0700151",
            duration_seconds=242,
            chorus_start_sec=40,
            bpm=113.0,
            energy=0.87,
            valence=0.82,
            mood_tags=["groove", "analog-synth", "euphoric"],
            version_tag="Official Studio Master",
            channel_name="Justice - Topic",
            view_count=75_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=960,
            crowd_downvotes=13,
            completion_rate=0.92,
            spotify_id="33yAEqzKXexYM3WlOYtTfQ",
            youtube_video_id="sy1dYFGkPUE",
            apple_music_id="258742014",
            cover_url=alb_cross.cover_url,
        ),
        # Disambiguation Noisy Variants for "Instant Crush" (cover, remix, karaoke, reaction)
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000010"),
            title="Instant Crush (TikTok Remix & Sped Up Karaoke Edit)",
            artist_id=a_daft.id,
            album_id=alb_ram.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=99,
            isrc=None,
            duration_seconds=168,
            chorus_start_sec=35,
            bpm=142.0,
            energy=0.91,
            valence=0.60,
            mood_tags=["sped-up"],
            version_tag="Unofficial Remix / Karaoke Edit",
            channel_name="RandomBootlegUploader",
            view_count=8_500,
            is_official_release=False,
            channel_verified=False,
            crowd_upvotes=24,
            crowd_downvotes=115,
            completion_rate=0.31,
            spotify_id=None,
            youtube_video_id="instant_crush_spedup_fake",
            cover_url=alb_ram.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000011"),
            title="Instant Crush (8-Bit AI Cover & Reaction Video)",
            artist_id=a_daft.id,
            album_id=alb_ram.id,
            genre="Electronic",
            subgenre="French Synthwave",
            track_number=100,
            isrc=None,
            duration_seconds=140,
            chorus_start_sec=30,
            bpm=110.0,
            energy=0.60,
            valence=0.50,
            mood_tags=["8-bit"],
            version_tag="AI Cover / Low Bitrate Upload",
            channel_name="FanCoverChannel",
            view_count=1_200,
            is_official_release=False,
            channel_verified=False,
            crowd_upvotes=9,
            crowd_downvotes=94,
            completion_rate=0.22,
            spotify_id=None,
            youtube_video_id="instant_crush_aicover_fake",
            cover_url=alb_ram.cover_url,
        ),
        # Second Separate Closed Subgenre Cluster (Psychedelic Synth-Pop - Tame Impala & MGMT)
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000012"),
            title="The Less I Know The Better",
            artist_id=a_tame.id,
            album_id=alb_currents.id,
            genre="Indie",
            subgenre="Psychedelic Synth-Pop",
            track_number=7,
            isrc="AUUM71500303",
            duration_seconds=216,
            chorus_start_sec=46,
            bpm=117.0,
            energy=0.78,
            valence=0.75,
            mood_tags=["psychedelic", "groovy-bass", "indie"],
            version_tag="Official Studio Master",
            channel_name="Tame Impala - Topic",
            view_count=690_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=1950,
            crowd_downvotes=16,
            completion_rate=0.97,
            spotify_id="6K4t31amVTZDgR3sKmwUJJ",
            youtube_video_id="sBzrzS1Ag_g",
            apple_music_id="1440838039",
            cover_url=alb_currents.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000013"),
            title="Let It Happen",
            artist_id=a_tame.id,
            album_id=alb_currents.id,
            genre="Indie",
            subgenre="Psychedelic Synth-Pop",
            track_number=1,
            isrc="AUUM71500297",
            duration_seconds=467,
            chorus_start_sec=75,
            bpm=125.0,
            energy=0.85,
            valence=0.66,
            mood_tags=["psychedelic", "progressive", "indie"],
            version_tag="Official Studio Master",
            channel_name="Tame Impala - Topic",
            view_count=220_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=1520,
            crowd_downvotes=11,
            completion_rate=0.95,
            spotify_id="2X485T9Z5Ly0xyaghN73ed",
            youtube_video_id="pFptt7Cargc",
            apple_music_id="1440838028",
            cover_url=alb_currents.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000014"),
            title="Borderline",
            artist_id=a_tame.id,
            album_id=alb_slow_rush.id,
            genre="Indie",
            subgenre="Psychedelic Synth-Pop",
            track_number=3,
            isrc="AUUM71900756",
            duration_seconds=237,
            chorus_start_sec=42,
            bpm=110.0,
            energy=0.81,
            valence=0.72,
            mood_tags=["psychedelic", "groovy-bass", "indie"],
            version_tag="Official Studio Master",
            channel_name="Tame Impala - Topic",
            view_count=170_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=1280,
            crowd_downvotes=12,
            completion_rate=0.94,
            spotify_id="5hM5arv9KDbCHS0k9uqwjr",
            youtube_video_id="2g5xkLqIElU",
            apple_music_id="1497230760",
            cover_url=alb_slow_rush.cover_url,
        ),
        Track(
            id=uuid.UUID("00000000-0000-0000-0000-000000000015"),
            title="Electric Feel",
            artist_id=a_mgmt.id,
            album_id=alb_oracular.id,
            genre="Indie",
            subgenre="Psychedelic Synth-Pop",
            track_number=5,
            isrc="USSM10704156",
            duration_seconds=229,
            chorus_start_sec=49,
            bpm=103.0,
            energy=0.80,
            valence=0.78,
            mood_tags=["psychedelic", "groovy-bass", "indie"],
            version_tag="Official Studio Master",
            channel_name="MGMT - Topic",
            view_count=260_000_000,
            is_official_release=True,
            channel_verified=True,
            crowd_upvotes=1390,
            crowd_downvotes=15,
            completion_rate=0.95,
            spotify_id="3FtYbEfBqAlGO46NUDQSAt",
            youtube_video_id="MmZexg8sxyk",
            apple_music_id="264720008",
            cover_url=alb_oracular.cover_url,
        ),
    ]

    for t in catalog_tracks:
        metrics = DisambiguationService.compute_disambiguation_metrics(t)
        t.crowd_trust_score = metrics["crowd_trust_score"]

    db.add_all(catalog_tracks)
    await db.commit()


logger = logging.getLogger("uvicorn.error")


async def ensure_postgresql_database_exists() -> None:
    """
    Automatically create the target PostgreSQL database (e.g. `music_recom`) if it does not exist yet.
    """
    parsed = urllib.parse.urlparse(
        settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://", 1)
    )
    target_db = (parsed.path or "/music_recom").lstrip("/") or "music_recom"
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
        # Target database does not exist yet -> connect to default 'postgres' DB and create it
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
            "請打開專案根目錄的 .env 檔案，修改第 9 行 DATABASE_URL 中的密碼為您安裝 PostgreSQL 時設定的密碼：\n"
            f'   DATABASE_URL="postgresql+asyncpg://{user}:您的PostgreSQL密碼@{host}:{port}/{target_db}"\n'
            "（注意：若密碼含有 @ # % : / 等特殊字元，請將其 URL-encode，例如 @ 改寫為 %40）\n"
            "======================================================================"
        )
        raise exc


@asynccontextmanager
async def lifespan(app: FastAPI):
    await ensure_postgresql_database_exists()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as session:
        await seed_initial_catalog(session)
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
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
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
