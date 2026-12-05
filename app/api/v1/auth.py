import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, EmailStr
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.security import (
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from app.models.base import get_db
from app.models.history import UserHistory
from app.models.track import Track
from app.models.user import User, UserPlatformAuth
from app.services.oauth_service import OAuthService

router = APIRouter(prefix="/auth", tags=["Authentication & In-App Platform OAuth"])


class RegisterRequest(BaseModel):
    email: EmailStr
    username: str = "Music Lover"
    password: str


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: Dict[str, Any]


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register_user(
    payload: RegisterRequest,
    db: AsyncSession = Depends(get_db),
):
    """Register a new user account (UUID PK) and issue a session JWT."""
    existing = await db.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email already registered")

    user = User(
        email=payload.email,
        username=payload.username,
        hashed_password=hash_password(payload.password),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    token = create_access_token(subject=str(user.id))
    return TokenResponse(
        access_token=token,
        user={"id": str(user.id), "email": user.email, "username": user.username},
    )


@router.post("/login", response_model=TokenResponse)
async def login_user(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
):
    """Authenticate an existing user and return a JWT token."""
    result = await db.execute(select(User).where(User.email == payload.email))
    user = result.scalar_one_or_none()
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
        )

    token = create_access_token(subject=str(user.id))
    return TokenResponse(
        access_token=token,
        user={"id": str(user.id), "email": user.email, "username": user.username},
    )


@router.post("/demo-session", response_model=TokenResponse)
async def create_or_get_demo_session(db: AsyncSession = Depends(get_db)):
    """
    Zero-friction demo login so evaluators and frontend users can immediately test
    In-App Spotify & Google OAuth Binding and One-Click Add to Playlist without typing credentials.
    """
    demo_email = "demo@crowdsonic.ai"
    result = await db.execute(select(User).where(User.email == demo_email))
    user = result.scalar_one_or_none()
    if not user:
        user = User(
            email=demo_email,
            username="Alex Rivera (Demo Curator)",
            hashed_password=hash_password("crowdsonic-demo-pass"),
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    token = create_access_token(subject=str(user.id))
    return TokenResponse(
        access_token=token,
        user={"id": str(user.id), "email": user.email, "username": user.username},
    )


@router.get("/me")
async def get_me(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Return current authenticated user profile, proactively verify/refresh near-expired
    platform OAuth tokens (marking revoked/7-day-expired Google tokens inactive automatically),
    and issue a sliding refreshed JWT token so active local accounts do not silently expire.
    """
    result = await db.execute(
        select(UserPlatformAuth).where(
            UserPlatformAuth.user_id == current_user.id,
            UserPlatformAuth.is_active.is_(True),
        )
    )
    bound_platforms = list(result.scalars().all())
    connections: Dict[str, Any] = {
        "spotify": {"connected": False, "display_name": None, "updated_at": None, "expired_message": None},
        "google": {"connected": False, "display_name": None, "updated_at": None, "expired_message": None},
    }

    now = datetime.now(timezone.utc)
    for auth in bound_platforms:
        expires_at = auth.token_expires_at
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)

        if expires_at and expires_at <= now + timedelta(minutes=5):
            try:
                auth = await OAuthService.silent_refresh_token(db, auth)
            except HTTPException as exc:
                connections[auth.platform] = {
                    "connected": False,
                    "display_name": None,
                    "updated_at": None,
                    "expired_message": exc.detail,
                }
                continue

        connections[auth.platform] = {
            "connected": True,
            "platform_user_id": auth.platform_user_id,
            "display_name": auth.platform_display_name,
            "token_expires_at": auth.token_expires_at.isoformat() if auth.token_expires_at else None,
            "updated_at": auth.updated_at.isoformat() if auth.updated_at else None,
            "expired_message": None,
        }

    refreshed_jwt = create_access_token(subject=str(current_user.id))
    return {
        "user": {
            "id": str(current_user.id),
            "email": current_user.email,
            "username": current_user.username,
        },
        "access_token": refreshed_jwt,
        "platforms": connections,
    }


@router.get("/{platform}/connect")
async def connect_platform_oauth(
    platform: str,
    current_user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Core Specification Endpoint: `GET /api/v1/auth/{platform}/connect?token=<user_jwt>`
    (Also accepts `Authorization: Bearer <user_jwt>`).
    Generates OAuth authorize URL with `state` parameter containing Fernet-encrypted `user_id` (UUID).
    Spotify scopes: `playlist-modify-public playlist-modify-private user-read-email`
    Google scopes: `https://www.googleapis.com/auth/youtube`
    """
    platform_norm = platform.lower()
    if platform_norm not in ("spotify", "google"):
        raise HTTPException(status_code=400, detail="Platform must be 'spotify' or 'google'")
    return OAuthService.get_authorization_url(user_id=current_user.id, platform=platform_norm)


@router.get("/{platform}/callback")
async def platform_oauth_callback(
    platform: str,
    code: Optional[str] = Query(default=None, description="OAuth 2.0 authorization code"),
    state: Optional[str] = Query(default=None, description="Encrypted user_id state"),
    error: Optional[str] = Query(default=None, description="OAuth error code if denied"),
    format: Optional[str] = Query(default="html", description="'html' for popup close or 'json' for API test"),
    db: AsyncSession = Depends(get_db),
):
    """
    Core Specification Endpoint: `GET /api/v1/auth/{platform}/callback`
    Exchanges code for access & refresh tokens, encrypts and saves them into `UserPlatformAuth`.
    """
    platform_norm = platform.lower()
    if error or not code or not state:
        err_msg = (
            "Google 拒絕授權（access_denied）：若您的 Google Cloud OAuth 處於「測試階段（Testing）」，請確認已將此 Google 信箱加入 Google Cloud Console 的「Test users（測試使用者）」白名單，或於授權畫面勾選允許 YouTube 權限。"
            if error == "access_denied"
            else f"授權未完成或已取消（{error or '缺少授權碼'}）。"
        )
        if format == "json":
            raise HTTPException(status_code=400, detail=err_msg)
        err_payload_json = json.dumps(
            {"type": "CROWDSONIC_OAUTH_ERROR", "platform": platform_norm, "message": err_msg}
        )
        error_html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8" />
            <title>授權未完成 · CrowdSonic</title>
            <style>
                body {{
                    background: #090A0F; color: #F3F4F6;
                    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                    display: flex; align-items: center; justify-content: center;
                    height: 100vh; margin: 0; padding: 20px; box-sizing: border-box;
                }}
                .card {{
                    max-width: 420px; background: #121521;
                    border: 1px solid rgba(244,63,94,0.35); border-radius: 16px;
                    padding: 28px; text-align: center;
                }}
                .badge {{
                    display: inline-block; background: rgba(244,63,94,0.15);
                    color: #FDA4AF; padding: 6px 14px; border-radius: 9999px;
                    font-size: 13px; font-weight: 600; margin-bottom: 12px;
                }}
                button {{
                    margin-top: 16px; background: rgba(255,255,255,0.1);
                    color: #fff; border: 1px solid rgba(255,255,255,0.2);
                    border-radius: 10px; padding: 8px 18px; cursor: pointer;
                }}
            </style>
        </head>
        <body>
            <div class="card">
                <div class="badge">授權未完成</div>
                <p style="font-size: 13px; line-height: 1.6; color: #E2E8F0;">{err_msg}</p>
                <button onclick="window.close()">關閉視窗</button>
            </div>
            <script>
                (function() {{
                    const payload = {err_payload_json};
                    if (window.opener) {{
                        window.opener.postMessage(payload, "*");
                    }}
                }})();
            </script>
        </body>
        </html>
        """
        return HTMLResponse(content=error_html, status_code=400)

    auth_record = await OAuthService.exchange_code_and_bind(
        db=db,
        platform=platform_norm,
        code=code,
        state=state,
    )

    if format == "json":
        return {
            "status": "bound",
            "platform": auth_record.platform,
            "user_id": str(auth_record.user_id),
            "platform_user_id": auth_record.platform_user_id,
            "display_name": auth_record.platform_display_name,
            "token_expires_at": (
                auth_record.token_expires_at.isoformat() if auth_record.token_expires_at else None
            ),
            "is_active": auth_record.is_active,
        }

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8" />
        <title>Platform Connected · CrowdSonic</title>
        <style>
            body {{
                background: #090A0F;
                color: #F3F4F6;
                font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                display: flex;
                align-items: center;
                justify-content: center;
                height: 100vh;
                margin: 0;
            }}
            .card {{
                background: #121521;
                border: 1px solid rgba(255,255,255,0.1);
                border-radius: 16px;
                padding: 28px 36px;
                text-align: center;
                box-shadow: 0 20px 45px rgba(0,0,0,0.5);
            }}
            .badge {{
                display: inline-block;
                background: rgba(16, 185, 129, 0.15);
                color: #34D399;
                padding: 6px 14px;
                border-radius: 9999px;
                font-size: 13px;
                font-weight: 600;
                margin-bottom: 12px;
            }}
        </style>
    </head>
    <body>
        <div class="card">
            <div class="badge">✓ OAuth 2.0 授權綁定完成</div>
            <h2>已成功連結 {auth_record.platform.title()}</h2>
            <p>綁定帳號：<strong>{auth_record.platform_display_name}</strong></p>
            <p style="font-size: 12px; color: #9CA3AF;">此授權視窗將自動關閉...</p>
        </div>
        <script>
            (function() {{
                const payload = {{
                    type: "CROWDSONIC_OAUTH_SUCCESS",
                    platform: "{auth_record.platform}",
                    displayName: "{auth_record.platform_display_name}"
                }};
                if (window.opener) {{
                    window.opener.postMessage(payload, "*");
                    setTimeout(() => window.close(), 650);
                }} else {{
                    setTimeout(() => {{
                        window.location.href = "{settings.FRONTEND_URL}?oauth_connected={auth_record.platform}";
                    }}, 900);
                }}
            }})();
        </script>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)


class RecordViewRequest(BaseModel):
    track_id: uuid.UUID


@router.get("/library")
async def get_user_music_library(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Return the user's Sidebar Music Library:
    1. `view_history`: Ordered list of tracks clicked to open in Linkfire Card (`action == 'view_card'`).
    2. `liked_tracks`: Ordered list of tracks liked/upvoted by the user (`note == 'vote:upvote'`).
    3. `votes_map`: Map of `{track_id: 'upvote' | 'downvote'}` to sync button state across sessions.
    """
    stmt = (
        select(UserHistory, Track)
        .join(Track, UserHistory.track_id == Track.id)
        .options(selectinload(Track.artist), selectinload(Track.album))
        .where(UserHistory.user_id == current_user.id)
        .order_by(UserHistory.timestamp.desc())
    )
    rows = (await db.execute(stmt)).all()

    view_history: List[Dict[str, Any]] = []
    seen_views: set = set()

    liked_tracks: List[Dict[str, Any]] = []
    votes_map: Dict[str, str] = {}

    for hist, track in rows:
        tid = str(track.id)
        item_payload = {
            "track_id": tid,
            "title": track.title,
            "artist_name": track.artist.name if track.artist else "Unknown Artist",
            "album_title": track.album.title if track.album else "",
            "genre": track.genre,
            "subgenre": track.subgenre,
            "duration_seconds": track.duration_seconds,
            "chorus_start_sec": track.chorus_start_sec,
            "cover_url": track.cover_url or (track.album.cover_url if track.album else None),
        }

        if hist.action == "view_card" and tid not in seen_views:
            seen_views.add(tid)
            view_history.append(item_payload)

        if hist.note in ("vote:upvote", "vote:downvote") and tid not in votes_map:
            vote_val = hist.note.replace("vote:", "")
            votes_map[tid] = vote_val
            if vote_val == "upvote":
                liked_tracks.append(item_payload)

    return {
        "view_history": view_history[:50],
        "liked_tracks": liked_tracks[:50],
        "votes_map": votes_map,
    }


@router.post("/library/view")
async def record_card_view_history(
    payload: RecordViewRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Record or bump timestamp when the user clicks a track to view its Linkfire Card."""
    existing_res = await db.execute(
        select(UserHistory).where(
            UserHistory.user_id == current_user.id,
            UserHistory.track_id == payload.track_id,
            UserHistory.action == "view_card",
        )
    )
    existing = existing_res.scalars().first()
    if existing:
        existing.timestamp = datetime.now(timezone.utc)
    else:
        db.add(
            UserHistory(
                user_id=current_user.id,
                track_id=payload.track_id,
                action="view_card",
                dwell_seconds=0.0,
            )
        )
    await db.commit()
    return {"status": "recorded", "track_id": str(payload.track_id)}


@router.delete("/library/view")
async def clear_card_view_history(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Clear the user's Linkfire Card view history."""
    await db.execute(
        delete(UserHistory).where(
            UserHistory.user_id == current_user.id,
            UserHistory.action == "view_card",
        )
    )
    await db.commit()
    return {"status": "cleared"}


@router.delete("/{platform}/disconnect")
async def disconnect_platform(
    platform: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Unbind a connected streaming platform and delete its encrypted OAuth tokens."""
    platform_norm = platform.lower()
    result = await db.execute(
        select(UserPlatformAuth).where(
            UserPlatformAuth.user_id == current_user.id,
            UserPlatformAuth.platform == platform_norm,
        )
    )
    record = result.scalar_one_or_none()
    if record:
        await db.delete(record)
        await db.commit()
    return {"status": "disconnected", "platform": platform_norm}
