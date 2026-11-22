import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, List, Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

if TYPE_CHECKING:
    from app.models.history import UserHistory, UserPreference


class User(Base):
    """
    User entity with UUID Primary Key:
    - id (UUID, PK)
    - email (String)
    - hashed_password (String)
    - created_at (DateTime)
    """

    __tablename__ = "user"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        index=True,
    )
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    username: Mapped[str] = mapped_column(String(100), default="Music Lover", nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    platform_auths: Mapped[List["UserPlatformAuth"]] = relationship(
        "UserPlatformAuth", back_populates="user", cascade="all, delete-orphan"
    )
    history: Mapped[List["UserHistory"]] = relationship(
        "UserHistory", back_populates="user", cascade="all, delete-orphan"
    )
    preferences: Mapped[List["UserPreference"]] = relationship(
        "UserPreference", back_populates="user", cascade="all, delete-orphan"
    )


class UserPlatformAuth(Base):
    """
    Stores encrypted OAuth 2.0 tokens for external streaming platforms (Key for Plan B):
    - id (Integer, PK)
    - user_id (UUID, FK -> user.id)
    - platform (String): 'spotify' or 'google'
    - platform_user_id (String): User ID returned by the platform
    - access_token (Text, Encrypted)
    - refresh_token (Text, Encrypted)
    - token_expires_at (DateTime)
    - scope (Text)
    - is_active (Boolean)
    """

    __tablename__ = "user_platform_auths"
    __table_args__ = (
        UniqueConstraint("user_id", "platform", name="uq_user_platform"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    platform: Mapped[str] = mapped_column(String(50), index=True, nullable=False)  # 'spotify' | 'google'
    platform_user_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    platform_display_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # Encrypted at rest via Fernet symmetric encryption
    access_token: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    token_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    scope: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    user: Mapped["User"] = relationship("User", back_populates="platform_auths")
