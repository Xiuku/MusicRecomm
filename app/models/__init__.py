"""Database ORM models for Artists, Albums, Tracks, Users, OAuth Tokens, and Interaction History."""

from app.models.base import AsyncSessionLocal, Base, engine, get_db
from app.models.history import UserHistory
from app.models.track import (
    Album,
    Artist,
    Track,
    compute_track_dedup_fingerprint,
    normalize_music_text,
)
from app.models.user import User, UserPlatformAuth

__all__ = [
    "AsyncSessionLocal",
    "Base",
    "engine",
    "get_db",
    "Artist",
    "Album",
    "Track",
    "User",
    "UserPlatformAuth",
    "UserHistory",
    "compute_track_dedup_fingerprint",
    "normalize_music_text",
]
