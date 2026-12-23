import json
import secrets
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

import httpx
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import decrypt_token, encrypt_token, parse_uuid, sanitize_user_text
from app.models.base import AsyncSessionLocal
from app.models.user import UserPlatformAuth

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_PROFILE_URL = "https://api.spotify.com/v1/me"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_PROFILE_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
YOUTUBE_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"


class OAuthService:
    """
    Implements Plan B: In-App Independent Platform OAuth Binding.
    - Generates OAuth authorize URL with `state` parameter containing encrypted `user_id` (UUID).
    - Spotify scopes: `playlist-modify-public playlist-modify-private user-read-email`
    - Google scopes: `https://www.googleapis.com/auth/youtube`
    - Exchanges code for access & refresh tokens and stores encrypted tokens in `UserPlatformAuth`.
    - `get_valid_platform_token(user_id: UUID, platform: str) -> str`:
      Checks `token_expires_at`. If expired or near expiration (< 5 mins), automatically issues
      refresh request using `refresh_token` and updates DB before returning valid access token.
    """

    @staticmethod
    def create_encrypted_oauth_state(user_id: uuid.UUID, platform: str) -> str:
        """Encrypt `user_id` (UUID) and `platform` into a Fernet state token."""
        payload = json.dumps(
            {
                "user_id": str(user_id),
                "platform": platform,
                "nonce": secrets.token_urlsafe(10),
            }
        )
        return encrypt_token(payload) or ""

    @staticmethod
    def _extract_url_origin(raw_url: str) -> str:
        parsed = urllib.parse.urlsplit((raw_url or "").strip())
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return ""

    @staticmethod
    def verify_encrypted_oauth_state(state: str, expected_platform: str) -> uuid.UUID:
        """Decrypt the Fernet OAuth state token (10-minute TTL), verify platform, and return `user_id` (UUID)."""
        decrypted_str = decrypt_token(state, ttl=600)
        if not decrypted_str:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty OAuth state")
        try:
            payload = json.loads(decrypted_str)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed OAuth state") from exc

        if payload.get("platform") != expected_platform:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="OAuth state platform mismatch",
            )
        return parse_uuid(payload.get("user_id"))

    @classmethod
    def get_authorization_url(cls, user_id: uuid.UUID, platform: str) -> Dict[str, Any]:
        """Generate the OAuth 2.0 Authorization URL with encrypted `user_id` in `state`."""
        state = cls.create_encrypted_oauth_state(user_id, platform)

        if platform == "spotify":
            cb_origin = cls._extract_url_origin(settings.SPOTIFY_REDIRECT_URI)
            if not settings.SPOTIFY_CLIENT_ID or settings.SPOTIFY_CLIENT_ID == "your-spotify-client-id":
                callback_params = urllib.parse.urlencode({"code": "demo_spotify_oauth_code", "state": state})
                return {
                    "platform": "spotify",
                    "mode": "sandbox_instant_oauth",
                    "authorization_url": f"{settings.SPOTIFY_REDIRECT_URI}?{callback_params}",
                    "callback_origin": cb_origin,
                    "scopes": settings.SPOTIFY_SCOPES,
                    "state": state,
                }

            params = {
                "client_id": settings.SPOTIFY_CLIENT_ID,
                "response_type": "code",
                "redirect_uri": settings.SPOTIFY_REDIRECT_URI,
                "scope": settings.SPOTIFY_SCOPES,
                "state": state,
                "show_dialog": "true",
            }
            return {
                "platform": "spotify",
                "mode": "live_oauth",
                "authorization_url": f"{SPOTIFY_AUTH_URL}?{urllib.parse.urlencode(params)}",
                "callback_origin": cb_origin,
                "scopes": settings.SPOTIFY_SCOPES,
                "state": state,
            }

        if platform == "google":
            cb_origin = cls._extract_url_origin(settings.GOOGLE_REDIRECT_URI)
            if not settings.GOOGLE_CLIENT_ID or settings.GOOGLE_CLIENT_ID.startswith("your-google-client-id"):
                callback_params = urllib.parse.urlencode({"code": "demo_google_oauth_code", "state": state})
                return {
                    "platform": "google",
                    "mode": "sandbox_instant_oauth",
                    "authorization_url": f"{settings.GOOGLE_REDIRECT_URI}?{callback_params}",
                    "callback_origin": cb_origin,
                    "scopes": settings.GOOGLE_SCOPES,
                    "state": state,
                }

            params = {
                "client_id": settings.GOOGLE_CLIENT_ID,
                "response_type": "code",
                "redirect_uri": settings.GOOGLE_REDIRECT_URI,
                "scope": settings.GOOGLE_SCOPES,
                "state": state,
                "access_type": "offline",
                "include_granted_scopes": "true",
                "prompt": "consent",
            }
            return {
                "platform": "google",
                "mode": "live_oauth",
                "authorization_url": f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}",
                "callback_origin": cb_origin,
                "scopes": settings.GOOGLE_SCOPES,
                "state": state,
            }

        raise HTTPException(status_code=400, detail=f"Unsupported platform: {platform}")

    @classmethod
    async def exchange_code_and_bind(
        cls,
        db: AsyncSession,
        platform: str,
        code: str,
        state: str,
    ) -> UserPlatformAuth:
        """Exchange authorization code for access & refresh tokens and save into `UserPlatformAuth`."""
        user_id = cls.verify_encrypted_oauth_state(state, platform)

        if code.startswith("demo_"):
            plain_access = f"sandbox_{platform}_access_{secrets.token_hex(12)}"
            plain_refresh = f"sandbox_{platform}_refresh_{secrets.token_hex(12)}"
            expires_in = 3600
            platform_user_id = f"{platform}_uid_{str(user_id)[:8]}"
            platform_display_name = (
                "Spotify Connected Listener" if platform == "spotify" else "YouTube Music Connected Listener"
            )
            scope = settings.SPOTIFY_SCOPES if platform == "spotify" else settings.GOOGLE_SCOPES
        else:
            token_data = await cls._exchange_live_code(platform, code)
            plain_access = token_data["access_token"]
            plain_refresh = token_data.get("refresh_token")
            expires_in = int(token_data.get("expires_in", 3600))
            scope = token_data.get("scope", "")
            profile = await cls._fetch_platform_profile(platform, plain_access)
            platform_user_id = sanitize_user_text(profile.get("id"), max_length=128, default="unknown")
            raw_disp = profile.get("display_name") or profile.get("name") or profile.get("email")
            platform_display_name = sanitize_user_text(
                raw_disp,
                max_length=120,
                default=f"{platform.title()} Connected User",
            )

        token_expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

        result = await db.execute(
            select(UserPlatformAuth).where(
                UserPlatformAuth.user_id == user_id,
                UserPlatformAuth.platform == platform,
            )
        )
        auth_record = result.scalar_one_or_none()

        if auth_record:
            auth_record.access_token = encrypt_token(plain_access) or ""
            if plain_refresh:
                auth_record.refresh_token = encrypt_token(plain_refresh)
            auth_record.token_expires_at = token_expires_at
            auth_record.platform_user_id = platform_user_id
            auth_record.platform_display_name = platform_display_name
            auth_record.scope = scope
            auth_record.is_active = True
        else:
            auth_record = UserPlatformAuth(
                user_id=user_id,
                platform=platform,
                platform_user_id=platform_user_id,
                platform_display_name=platform_display_name,
                access_token=encrypt_token(plain_access) or "",
                refresh_token=encrypt_token(plain_refresh),
                token_expires_at=token_expires_at,
                scope=scope,
                is_active=True,
            )
            db.add(auth_record)

        await db.commit()
        await db.refresh(auth_record)
        return auth_record

    @classmethod
    async def get_valid_access_token(
        cls,
        db: AsyncSession,
        user_id: uuid.UUID,
        platform: str,
    ) -> Tuple[str, UserPlatformAuth]:
        """
        Checks `token_expires_at`. If expired or near expiration (< 5 mins / 300 seconds),
        automatically issues refresh request using `refresh_token` and updates DB before
        returning valid access token and record.
        """
        result = await db.execute(
            select(UserPlatformAuth).where(
                UserPlatformAuth.user_id == user_id,
                UserPlatformAuth.platform == platform,
                UserPlatformAuth.is_active.is_(True),
            )
        )
        auth_record = result.scalar_one_or_none()
        if not auth_record:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"User has not connected {platform} yet.",
            )

        now = datetime.now(timezone.utc)
        expires_at = auth_record.token_expires_at
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)

        # Spec requirement: refresh if expired or near expiration (< 5 minutes)
        if expires_at and expires_at <= now + timedelta(minutes=5):
            auth_record = await cls.silent_refresh_token(db, auth_record)

        try:
            decrypted = decrypt_token(auth_record.access_token)
        except HTTPException:
            auth_record.is_active = False
            await db.commit()
            platform_label = "Spotify" if platform == "spotify" else "YouTube Music"
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"{platform_label} 加密金鑰已更新或授權已失效，請重新點擊連結授權。",
            )
        if not decrypted:
            raise HTTPException(status_code=401, detail=f"Invalid stored token for {platform}")
        return decrypted, auth_record

    @classmethod
    async def silent_refresh_token(
        cls,
        db: AsyncSession,
        auth_record: UserPlatformAuth,
    ) -> UserPlatformAuth:
        """Silently refresh an expired Spotify or Google OAuth access token using stored `refresh_token`."""
        try:
            plain_refresh = decrypt_token(auth_record.refresh_token)
        except HTTPException:
            plain_refresh = None
        if not plain_refresh:
            auth_record.is_active = False
            await db.commit()
            platform_label = "Spotify" if auth_record.platform == "spotify" else "YouTube Music"
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"{platform_label} 缺少更新權杖（Refresh Token），請重新點擊連結授權。",
            )

        if plain_refresh.startswith("sandbox_"):
            new_access = f"sandbox_{auth_record.platform}_access_{secrets.token_hex(12)}"
            auth_record.access_token = encrypt_token(new_access) or ""
            auth_record.token_expires_at = datetime.now(timezone.utc) + timedelta(seconds=3600)
            await db.commit()
            await db.refresh(auth_record)
            return auth_record

        async with httpx.AsyncClient(timeout=10.0) as client:
            if auth_record.platform == "spotify":
                resp = await client.post(
                    SPOTIFY_TOKEN_URL,
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": plain_refresh,
                        "client_id": settings.SPOTIFY_CLIENT_ID,
                        "client_secret": settings.SPOTIFY_CLIENT_SECRET,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            elif auth_record.platform == "google":
                resp = await client.post(
                    GOOGLE_TOKEN_URL,
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": plain_refresh,
                        "client_id": settings.GOOGLE_CLIENT_ID,
                        "client_secret": settings.GOOGLE_CLIENT_SECRET,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            else:
                raise HTTPException(status_code=400, detail="Unsupported platform for refresh")

            if resp.status_code != 200:
                # Automatically mark dead/revoked/expired-7-day OAuth binding inactive
                # so `/auth/me` immediately reflects disconnected state and lets the user re-bind!
                if resp.status_code in (400, 401):
                    auth_record.is_active = False
                    await db.commit()
                platform_label = "Spotify" if auth_record.platform == "spotify" else "YouTube Music"
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail=(
                        f"{platform_label} 授權已過期或已被撤銷（Google 測試模式授權每 7 天需重新驗證），"
                        "請重新點擊連結授權。"
                    ),
                )

            data = resp.json()
            auth_record.access_token = encrypt_token(data["access_token"]) or ""
            if data.get("refresh_token"):
                auth_record.refresh_token = encrypt_token(data["refresh_token"])
            auth_record.token_expires_at = datetime.now(timezone.utc) + timedelta(
                seconds=int(data.get("expires_in", 3600))
            )
            await db.commit()
            await db.refresh(auth_record)
            return auth_record

    @staticmethod
    async def _exchange_live_code(platform: str, code: str) -> Dict[str, Any]:
        async with httpx.AsyncClient(timeout=10.0) as client:
            if platform == "spotify":
                resp = await client.post(
                    SPOTIFY_TOKEN_URL,
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": settings.SPOTIFY_REDIRECT_URI,
                        "client_id": settings.SPOTIFY_CLIENT_ID,
                        "client_secret": settings.SPOTIFY_CLIENT_SECRET,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            else:
                resp = await client.post(
                    GOOGLE_TOKEN_URL,
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": settings.GOOGLE_REDIRECT_URI,
                        "client_id": settings.GOOGLE_CLIENT_ID,
                        "client_secret": settings.GOOGLE_CLIENT_SECRET,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            if resp.status_code != 200:
                raise HTTPException(status_code=400, detail=f"OAuth token exchange failed: {resp.text}")
            return resp.json()

    @staticmethod
    async def _fetch_platform_profile(platform: str, access_token: str) -> Dict[str, Any]:
        headers = {"Authorization": f"Bearer {access_token}"}
        async with httpx.AsyncClient(timeout=10.0) as client:
            if platform == "google":
                # Query YouTube Data API v3 channel info directly (matches `auth/youtube` scope)
                yt_resp = await client.get(
                    YOUTUBE_CHANNELS_URL,
                    headers=headers,
                    params={"part": "snippet", "mine": "true"},
                )
                if yt_resp.status_code == 200:
                    items = yt_resp.json().get("items") or []
                    if items:
                        ch = items[0]
                        title = ((ch.get("snippet") or {}).get("title") or "").strip()
                        return {
                            "id": ch.get("id") or "youtube_channel",
                            "display_name": title or "YouTube 已授權頻道",
                        }
                resp = await client.get(GOOGLE_PROFILE_URL, headers=headers)
                if resp.status_code == 200:
                    return resp.json()
                return {"id": "youtube_user", "display_name": "YouTube 已授權帳號"}

            resp = await client.get(SPOTIFY_PROFILE_URL, headers=headers)
            if resp.status_code != 200:
                return {"id": "unknown", "display_name": f"{platform.title()} User"}
            return resp.json()


async def get_valid_platform_token(
    user_id: uuid.UUID,
    platform: str,
    db: Optional[AsyncSession] = None,
) -> str:
    """
    Top-level specification function:
    Checks `token_expires_at`. If expired or near expiration (< 5 mins), automatically issues
    refresh request using `refresh_token` and updates DB before returning valid access token.
    """
    uid = parse_uuid(user_id)
    if db is not None:
        token, _ = await OAuthService.get_valid_access_token(db=db, user_id=uid, platform=platform)
        return token

    async with AsyncSessionLocal() as session:
        token, _ = await OAuthService.get_valid_access_token(db=session, user_id=uid, platform=platform)
        return token
