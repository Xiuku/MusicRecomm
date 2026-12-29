import html
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.security import (
    AUTH_COOKIE_NAME,
    clear_active_auth_cookie,
    create_access_token,
    decode_access_token,
    get_current_user,
    hash_password,
    oauth2_scheme,
    parse_uuid,
    read_account_vault_cookie,
    remove_account_from_vault_cookie,
    safe_json_for_html_script,
    sanitize_user_text,
    set_auth_cookies,
    verify_password,
)
from app.models.base import get_db
from app.models.history import UserHistory
from app.models.track import Track
from app.models.user import User, UserPlatformAuth
from app.services.disambiguation import DisambiguationService
from app.services.oauth_service import OAuthService

router = APIRouter(prefix="/auth", tags=["Authentication & In-App Platform OAuth"])


def _get_frontend_origin() -> str:
    parsed = urllib.parse.urlsplit(settings.FRONTEND_URL or "http://localhost:3000")
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return "http://localhost:3000"


class RegisterRequest(BaseModel):
    email: EmailStr
    username: str = Field(default="Music Lover", min_length=1, max_length=80)
    password: str = Field(..., min_length=6, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)


class SwitchAccountRequest(BaseModel):
    email: EmailStr


class DeleteAccountRequest(BaseModel):
    email: Optional[EmailStr] = None
    confirm_username: Optional[str] = Field(default=None, max_length=120)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: Dict[str, Any]


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register_user(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Register a new user account (UUID PK), sanitize display fields, and set an HttpOnly session cookie."""
    existing = await db.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="帳號已註冊")

    clean_username = sanitize_user_text(payload.username, max_length=80, default="Music Lover")
    user = User(
        email=payload.email,
        username=clean_username,
        hashed_password=hash_password(payload.password),
        is_active=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    token = create_access_token(subject=str(user.id))
    set_auth_cookies(response=response, user_id=str(user.id), access_token=token, request=request)
    return TokenResponse(
        access_token=token,
        user={"id": str(user.id), "email": user.email, "username": user.username},
    )


@router.post("/login", response_model=TokenResponse)
async def login_user(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Authenticate an existing active user and set an HttpOnly session cookie."""
    result = await db.execute(select(User).where(User.email == payload.email))
    user = result.scalar_one_or_none()
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Email 或 密碼 錯誤",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="此帳號已被停用",
        )

    token = create_access_token(subject=str(user.id))
    set_auth_cookies(response=response, user_id=str(user.id), access_token=token, request=request)
    return TokenResponse(
        access_token=token,
        user={"id": str(user.id), "email": user.email, "username": user.username},
    )


@router.post("/switch-account")
async def switch_authenticated_account(
    payload: SwitchAccountRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Switch between previously authenticated accounts on this browser using ONLY the
    Fernet-encrypted `HttpOnly` vault cookie (`crowdsonic_account_vault`) — zero tokens in localStorage.
    """
    res = await db.execute(select(User).where(User.email == payload.email))
    target_user = res.scalar_one_or_none()
    if not target_user or not target_user.is_active:
        clear_active_auth_cookie(response)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="找不到有效帳號 或 帳號已停用")

    vault = read_account_vault_cookie(request)
    stored_jwt = vault.get(str(target_user.id))
    if not stored_jwt:
        clear_active_auth_cookie(response)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="請重新輸入密碼登入")

    claims = decode_access_token(stored_jwt)
    if claims.get("sub") != str(target_user.id):
        clear_active_auth_cookie(response)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="驗證失敗，請重新嘗試登入")

    fresh_token = create_access_token(subject=str(target_user.id))
    set_auth_cookies(response=response, user_id=str(target_user.id), access_token=fresh_token, request=request)
    return {
        "status": "switched",
        "user": {
            "id": str(target_user.id),
            "email": target_user.email,
            "username": target_user.username,
        },
    }


@router.post("/logout")
async def logout_current_session(response: Response) -> Dict[str, str]:
    """Clear active HttpOnly session cookie."""
    clear_active_auth_cookie(response)
    return {"status": "logged_out"}


@router.delete("/account")
async def delete_current_user_account(
    request: Request,
    response: Response,
    payload: Optional[DeleteAccountRequest] = Body(default=None),
    bearer_token: Optional[str] = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Permanently delete a user account owned by this browser session (verified via either
    the active `crowdsonic_access_token` cookie/Bearer JWT or this browser's encrypted
    `crowdsonic_account_vault` HttpOnly cookie), verify `confirm_username` when supplied,
    roll back active crowd votes, delete `user_history` / `user_platform_auths` / `user`,
    and clean up HttpOnly cookies.
    """
    active_raw_token = request.cookies.get(AUTH_COOKIE_NAME) or bearer_token
    active_sub: Optional[str] = None
    authorized_user_ids: Set[str] = set()

    if active_raw_token:
        try:
            claims = decode_access_token(active_raw_token)
            sub_val = claims.get("sub")
            if sub_val:
                active_sub = str(sub_val)
                authorized_user_ids.add(active_sub)
        except HTTPException:
            active_sub = None

    vault = read_account_vault_cookie(request)
    for vault_uid, vault_jwt in vault.items():
        try:
            v_claims = decode_access_token(vault_jwt)
            if v_claims.get("sub") == str(vault_uid):
                authorized_user_ids.add(str(vault_uid))
        except HTTPException:
            continue

    if not authorized_user_ids:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="此帳號的登入憑證已過期，請先重新登入後再刪除帳號",
        )

    target_user: Optional[User] = None
    if payload and payload.email:
        normalized_email = payload.email.strip().lower()
        res = await db.execute(select(User).where(func.lower(User.email) == normalized_email))
        candidate = res.scalar_one_or_none()
        if not candidate or str(candidate.id) not in authorized_user_ids:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="此帳號的登入憑證已過期，請先重新登入後再刪除帳號",
            )
        target_user = candidate
    else:
        if not active_sub:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="此帳號的登入憑證已過期，請先重新登入後再刪除帳號",
            )
        res = await db.execute(select(User).where(User.id == parse_uuid(active_sub)))
        target_user = res.scalar_one_or_none()
        if not target_user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到此帳號")

    if payload and payload.confirm_username is not None:
        if payload.confirm_username != target_user.username:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"輸入名稱不符，請輸入「{target_user.username}」以確認刪除帳號",
            )

    uid = target_user.id
    deleted_email = target_user.email
    is_deleting_active = active_sub == str(uid)

    vote_rows_res = await db.execute(
        select(UserHistory.track_id, UserHistory.note)
        .where(
            UserHistory.user_id == uid,
            UserHistory.track_id.is_not(None),
            UserHistory.note.in_(["vote:upvote", "vote:downvote"]),
        )
        .order_by(UserHistory.timestamp.desc())
    )
    latest_votes_by_track: Dict[uuid.UUID, str] = {}
    for track_id, note in vote_rows_res.all():
        if track_id and note and track_id not in latest_votes_by_track:
            latest_votes_by_track[track_id] = note.replace("vote:", "")

    if latest_votes_by_track:
        tracks_res = await db.execute(
            select(Track)
            .options(selectinload(Track.artist), selectinload(Track.album))
            .where(Track.id.in_(list(latest_votes_by_track.keys())))
        )
        for track in tracks_res.scalars().all():
            vote_kind = latest_votes_by_track.get(track.id)
            if vote_kind == "upvote":
                track.crowd_upvotes = max(0, track.crowd_upvotes - 1)
                track.view_count = max(1, track.view_count - 25_000)
            elif vote_kind == "downvote":
                track.crowd_downvotes = max(0, track.crowd_downvotes - 1)
            metrics = DisambiguationService.compute_disambiguation_metrics(track)
            track.crowd_trust_score = metrics["crowd_trust_score"]

    await db.execute(delete(UserHistory).where(UserHistory.user_id == uid))
    await db.execute(delete(UserPlatformAuth).where(UserPlatformAuth.user_id == uid))
    del_user_res = await db.execute(delete(User).where(User.id == uid))
    if (del_user_res.rowcount or 0) == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到此帳號")

    await db.commit()
    remove_account_from_vault_cookie(
        response=response,
        request=request,
        user_id=str(uid),
        clear_active=is_deleting_active,
    )

    return {
        "status": "deleted",
        "deleted_user_id": str(uid),
        "email": deleted_email,
        "cleared_active_session": is_deleting_active,
        "message": "帳號及相關資料已永久刪除。",
    }


@router.get("/me")
async def get_me(
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Return current authenticated user profile, proactively verify/refresh near-expired
    platform OAuth tokens, and slide-refresh the HttpOnly session cookie.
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
        else:
            # Verify stored ciphertext is decryptable under current ENCRYPTION_KEY
            try:
                await OAuthService.get_valid_access_token(db, current_user.id, auth.platform)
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
    set_auth_cookies(
        response=response,
        user_id=str(current_user.id),
        access_token=refreshed_jwt,
        request=request,
    )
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
    Generate OAuth 2.0 authorize URL with Fernet-encrypted `state` (`user_id` + `platform` + `nonce`).
    Authenticates via HttpOnly Cookie or Authorization Bearer header (no URL `?token=` leakage).
    """
    platform_norm = platform.lower()
    if platform_norm not in ("spotify", "google"):
        raise HTTPException(status_code=400, detail="請使用 'spotify' or 'google' 等平台")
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
    Exchange OAuth code for tokens, encrypt at rest in `UserPlatformAuth`, and render
    strictly HTML-escaped & Origin-locked callback response (zero Reflected/Stored XSS).
    """
    platform_norm = platform.lower()
    if platform_norm not in ("spotify", "google"):
        raise HTTPException(status_code=400, detail="平台授權錯誤")

    target_origin = _get_frontend_origin()

    if error or not code or not state:
        clean_err_code = sanitize_user_text(error, max_length=64, default="缺少授權碼")
        err_msg = (
            "請重新確認Google Cloud OAuth授權設定"
            if error == "access_denied"
            else f"授權未完成或已取消（{clean_err_code}）。"
        )
        if format == "json":
            raise HTTPException(status_code=400, detail=err_msg)

        escaped_err_html = html.escape(err_msg, quote=True)
        err_script_json = safe_json_for_html_script(
            {
                "payload": {
                    "type": "CROWDSONIC_OAUTH_ERROR",
                    "platform": platform_norm,
                    "message": err_msg,
                },
                "targetOrigin": target_origin,
            }
        )
        error_html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8" />
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';" />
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
        <p style="font-size: 13px; line-height: 1.6; color: #E2E8F0;">{escaped_err_html}</p>
        <button type="button" onclick="window.close()">關閉視窗</button>
    </div>
    <script>
        (function() {{
            const cfg = {err_script_json};
            if (window.opener) {{
                window.opener.postMessage(cfg.payload, cfg.targetOrigin);
            }}
        }})();
    </script>
</body>
</html>"""
        return HTMLResponse(
            content=error_html,
            status_code=400,
            headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
            },
        )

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

    safe_platform_title = html.escape(auth_record.platform.title(), quote=True)
    safe_display_str = sanitize_user_text(
        auth_record.platform_display_name, max_length=120, default="已驗證帳號"
    )
    escaped_display_html = html.escape(safe_display_str, quote=True)
    fallback_redirect = f"{settings.FRONTEND_URL}?oauth_connected={urllib.parse.quote(auth_record.platform)}"
    success_script_json = safe_json_for_html_script(
        {
            "payload": {
                "type": "CROWDSONIC_OAUTH_SUCCESS",
                "platform": auth_record.platform,
                "displayName": safe_display_str,
            },
            "targetOrigin": target_origin,
            "fallbackUrl": fallback_redirect,
        }
    )

    html_content = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8" />
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';" />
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
        <div class="badge">授權綁定完成</div>
        <h2>已成功連結 {safe_platform_title}</h2>
        <p>綁定帳號：<strong>{escaped_display_html}</strong></p>
        <p style="font-size: 12px; color: #9CA3AF;">此授權視窗將自動關閉...</p>
    </div>
    <script>
        (function() {{
            const cfg = {success_script_json};
            if (window.opener) {{
                window.opener.postMessage(cfg.payload, cfg.targetOrigin);
                setTimeout(() => window.close(), 650);
            }} else {{
                setTimeout(() => {{
                    window.location.href = cfg.fallbackUrl;
                }}, 900);
            }}
        }})();
    </script>
</body>
</html>"""
    return HTMLResponse(
        content=html_content,
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )


class RecordViewRequest(BaseModel):
    track_id: uuid.UUID


@router.get("/library")
async def get_user_music_library(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Return the user's Sidebar Music Library (`view_history`, `liked_tracks`, `votes_map`).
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
