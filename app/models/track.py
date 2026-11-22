import uuid
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


class Artist(Base):
    __tablename__ = "artists"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    primary_genre: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    secondary_genres: Mapped[Optional[List[str]]] = mapped_column(JSON, default=list)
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
    artist_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("artists.id", ondelete="CASCADE"), nullable=False, index=True
    )
    genre: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    subgenre: Mapped[str] = mapped_column(String(100), index=True, default="General")
    release_year: Mapped[int] = mapped_column(Integer, default=2024)
    cover_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    artist: Mapped["Artist"] = relationship("Artist", back_populates="albums")
    tracks: Mapped[List["Track"]] = relationship("Track", back_populates="album", cascade="all, delete-orphan")


class Track(Base):
    """
    Core Track entity (UUID PK):
    - id (UUID, PK), isrc (String, Indexed), title (String), artist_id (UUID), album_id (UUID)
    - genre (String), subgenre (String)
    - spotify_id (String), youtube_video_id (String)
    - preview_url (String, Nullable)
    - crowd_trust_score (Float): Calculated by crowd engagement
    """

    __tablename__ = "tracks"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        index=True,
    )
    isrc: Mapped[Optional[str]] = mapped_column(String(32), index=True, nullable=True)
    title: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    artist_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("artists.id", ondelete="CASCADE"), nullable=False, index=True
    )
    album_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("albums.id", ondelete="CASCADE"), nullable=False, index=True
    )
    genre: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    subgenre: Mapped[str] = mapped_column(String(100), index=True, nullable=False, default="Synthwave")
    track_number: Mapped[int] = mapped_column(Integer, default=1)

    # Platform IDs & Preview
    spotify_id: Mapped[Optional[str]] = mapped_column(String(128), index=True, nullable=True)
    youtube_video_id: Mapped[Optional[str]] = mapped_column(String(128), index=True, nullable=True)
    apple_music_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    preview_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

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

    # Audio & Chorus Metadata
    duration_seconds: Mapped[int] = mapped_column(Integer, default=210)
    chorus_start_sec: Mapped[int] = mapped_column(Integer, default=45)
    bpm: Mapped[float] = mapped_column(Float, default=120.0)
    energy: Mapped[float] = mapped_column(Float, default=0.75)
    valence: Mapped[float] = mapped_column(Float, default=0.65)
    mood_tags: Mapped[Optional[List[str]]] = mapped_column(JSON, default=list)
    cover_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    platform_links_cache: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    artist: Mapped["Artist"] = relationship("Artist", back_populates="tracks")
    album: Mapped["Album"] = relationship("Album", back_populates="tracks")
