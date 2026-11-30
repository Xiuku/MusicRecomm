import hashlib
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


def normalize_music_text(text: str) -> str:
    """Normalize song/artist/publisher strings for deterministic deduplication."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip().lower())
    return re.sub(r"[^\w\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]+", "", cleaned)


def compute_track_dedup_fingerprint(
    *,
    isrc: Optional[str],
    title: str,
    artist_name: str,
    platform: str = "canonical",
    publisher_id_or_name: str = "official",
    is_official_canonical: bool = True,
) -> str:
    """
    Deterministic Deduplication Key (`dedup_fingerprint`):
    1. Same song across multiple platforms (Spotify / Apple Music / YouTube / MusicBrainz)
       that belongs to the canonical official release shares ONE record keyed by ISRC
       (or normalized `title + artist` when ISRC is not yet assigned).
    2. Same song on the same/any platform uploaded by a DIFFERENT publisher
       (cover artist, remix creator, karaoke channel, or alternate official release channel)
       receives a distinct `variant:{platform}:{norm_title}:{publisher_key}` fingerprint so it is
       stored as a separate `Track` row for disambiguation!
    """
    norm_title = normalize_music_text(title)
    norm_artist = normalize_music_text(artist_name)
    norm_pub = normalize_music_text(publisher_id_or_name) or "unknown"

    if is_official_canonical:
        if isrc and isrc.strip():
            raw_key = f"canonical:isrc:{isrc.strip().upper()}"
        else:
            raw_key = f"canonical:meta:{norm_artist}:{norm_title}"
    else:
        raw_key = f"variant:{platform.lower()}:{norm_artist}:{norm_title}:{norm_pub}"

    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


class Artist(Base):
    __tablename__ = "artists"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    musicbrainz_artist_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    primary_genre: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    secondary_genres: Mapped[Optional[List[str]]] = mapped_column(JSONB, default=list)
    avatar_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    verified: Mapped[bool] = mapped_column(Boolean, default=True)
    popularity_score: Mapped[float] = mapped_column(Float, default=80.0)

    albums: Mapped[List["Album"]] = relationship("Album", back_populates="artist", cascade="all, delete-orphan")
    tracks: Mapped[List["Track"]] = relationship("Track", back_populates="artist", cascade="all, delete-orphan")


class Album(Base):
    __tablename__ = "albums"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    musicbrainz_release_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    artist_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("artists.id", ondelete="CASCADE"), nullable=False, index=True
    )
    genre: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    subgenre: Mapped[str] = mapped_column(String(100), index=True, default="J-Pop Mainstream")
    release_year: Mapped[int] = mapped_column(Integer, default=2024)
    cover_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    artist: Mapped["Artist"] = relationship("Artist", back_populates="albums")
    tracks: Mapped[List["Track"]] = relationship("Track", back_populates="album", cascade="all, delete-orphan")


class Track(Base):
    """
    Core Track entity (PostgreSQL UUID + JSONB):
    - Guaranteed deduplication via `dedup_fingerprint` (merges cross-platform canonical ISRC records
      into a single row while preserving distinct publisher uploads / covers / remixes as separate rows).
    - Stores MusicBrainz recording ID, release_year, track_number, ISRC, official cover_url,
      official preview_url, multi-platform IDs, per-platform publisher IDs/names (`platform_publishers`),
      full streaming links (`platform_links_cache`), and acoustic features (`bpm`, `energy`, `valence`).
    """

    __tablename__ = "tracks"
    __table_args__ = (
        UniqueConstraint("dedup_fingerprint", name="uq_tracks_dedup_fingerprint"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        index=True,
    )
    dedup_fingerprint: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    musicbrainz_recording_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    isrc: Mapped[Optional[str]] = mapped_column(String(32), index=True, nullable=True)

    title: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    artist_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("artists.id", ondelete="CASCADE"), nullable=False, index=True
    )
    album_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("albums.id", ondelete="CASCADE"), nullable=False, index=True
    )
    release_year: Mapped[int] = mapped_column(Integer, default=2024, index=True)
    track_number: Mapped[int] = mapped_column(Integer, default=1)
    genre: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    subgenre: Mapped[str] = mapped_column(String(100), index=True, nullable=False, default="J-Pop Mainstream")

    # Multi-Platform IDs & Official Preview / Cover URLs
    spotify_id: Mapped[Optional[str]] = mapped_column(String(128), index=True, nullable=True)
    youtube_video_id: Mapped[Optional[str]] = mapped_column(String(128), index=True, nullable=True)
    apple_music_id: Mapped[Optional[str]] = mapped_column(String(128), index=True, nullable=True)
    preview_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    cover_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    # Per-platform publisher ID & publisher name registry + cached streaming links (PostgreSQL JSONB)
    platform_publishers: Mapped[Dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    platform_links_cache: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, nullable=True)

    # Crowd Wisdom & Disambiguation Signals
    crowd_trust_score: Mapped[float] = mapped_column(Float, default=150.0, index=True)
    view_count: Mapped[int] = mapped_column(Integer, default=5_000_000)
    channel_name: Mapped[str] = mapped_column(String(255), default="Official Artist - Topic")
    version_tag: Mapped[str] = mapped_column(String(64), default="Official Studio Master")
    is_official_release: Mapped[bool] = mapped_column(Boolean, default=True)
    channel_verified: Mapped[bool] = mapped_column(Boolean, default=True)
    crowd_upvotes: Mapped[int] = mapped_column(Integer, default=100)
    crowd_downvotes: Mapped[int] = mapped_column(Integer, default=2)
    completion_rate: Mapped[float] = mapped_column(Float, default=0.92)

    # Required Acoustic Features & Chorus Metadata
    duration_seconds: Mapped[int] = mapped_column(Integer, default=210)
    chorus_start_sec: Mapped[int] = mapped_column(Integer, default=45)
    bpm: Mapped[float] = mapped_column(Float, default=120.0, nullable=False)
    energy: Mapped[float] = mapped_column(Float, default=0.75, nullable=False)
    valence: Mapped[float] = mapped_column(Float, default=0.65, nullable=False)
    mood_tags: Mapped[Optional[List[str]]] = mapped_column(JSONB, default=list)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    artist: Mapped["Artist"] = relationship("Artist", back_populates="tracks")
    album: Mapped["Album"] = relationship("Album", back_populates="tracks")
