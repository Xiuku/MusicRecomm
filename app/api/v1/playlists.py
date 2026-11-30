import asyncio
import re
import uuid
from typing import Any, Dict, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import get_current_user
from app.models.base import get_db
from app.models.history import UserHistory
from app.models.track import Track
from app.models.user import User, UserPlatformAuth
from app.services.oauth_service import get_valid_platform_token

router = APIRouter(prefix="/playlists", tags=["One-Click Add to Spotify & YouTube Music Playlists"])

SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
SPOTIFY_URL_EXTRACT_RE = re.compile(r"open\.spotify\.com/track/([A-Za-z0-9]{22})")
YOUTUBE_URL_EXTRACT_RE = re.compile(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})")


class OneClickAddRequest(BaseModel):
    platform: str  # "spotify" | "google"
    track_id: uuid.UUID
    playlist_name: str = "AI Recommendation"
    playlist_id: Optional[str] = None


def _extract_valid_spotify_id(track: Track) -> Optional[str]:
    if track.spotify_id and SPOTIFY_ID_RE.match(track.spotify_id.strip()):
        return track.spotify_id.strip()
    links = track.platform_links_cache or {}
    m = SPOTIFY_URL_EXTRACT_RE.search(links.get("spotify") or "")
    return m.group(1) if m else None


def _extract_valid_youtube_id(track: Track) -> Optional[str]:
    if track.youtube_video_id and YOUTUBE_VIDEO_ID_RE.match(track.youtube_video_id.strip()):
        return track.youtube_video_id.strip()
    links = track.platform_links_cache or {}
    for k in ("youtube_music", "youtube"):
        m = YOUTUBE_URL_EXTRACT_RE.search(links.get(k) or "")
        if m and YOUTUBE_VIDEO_ID_RE.match(m.group(1)):
            return m.group(1)
    return None


def _ytdlp_search_official_video_id(query: str) -> Optional[str]:
    """Zero-API-quota fallback resolver using yt-dlp flat extraction (`ytsearch1:`)."""
    try:
        import yt_dlp  # type: ignore

        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch1:{query}", download=False)
            entries = info.get("entries") or []
            if entries and entries[0].get("id"):
                vid = str(entries[0]["id"]).strip()
                if YOUTUBE_VIDEO_ID_RE.match(vid):
                    return vid
    except Exception:
        pass
    return None


async def resolve_and_cache_youtube_video_id(
    db: AsyncSession,
    track: Track,
    access_token: str,
) -> Optional[str]:
    """
    Ensure `track.youtube_video_id` is a valid 11-character YouTube Video ID before inserting
    into a YouTube / YouTube Music playlist, caching any newly resolved ID in PostgreSQL!
    """
    existing = _extract_valid_youtube_id(track)
    if existing:
        if track.youtube_video_id != existing:
            track.youtube_video_id = existing
            await db.commit()
        return existing

    artist_name = track.artist.name if track.artist else ""
    query = f"{artist_name} {track.title} Official Audio".strip()

    # 1. Zero-quota fast resolution via yt-dlp flat metadata lookup
    vid = await asyncio.to_thread(_ytdlp_search_official_video_id, query)

    # 2. Fallback to authenticated YouTube Data API v3 search if needed
    if not vid and not access_token.startswith("sandbox_"):
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    "https://www.googleapis.com/youtube/v3/search",
                    headers={"Authorization": f"Bearer {access_token}"},
                    params={
                        "part": "id",
                        "q": query,
                        "type": "video",
                        "videoCategoryId": "10",
                        "maxResults": 1,
                    },
                )
                if resp.status_code == 200:
                    items = resp.json().get("items") or []
                    if items:
                        cand = (items[0].get("id") or {}).get("videoId")
                        if cand and YOUTUBE_VIDEO_ID_RE.match(cand):
                            vid = cand
        except Exception:
            pass

    if vid:
        track.youtube_video_id = vid
        links = dict(track.platform_links_cache or {})
        links["youtube"] = f"https://www.youtube.com/watch?v={vid}"
        links["youtube_music"] = f"https://music.youtube.com/watch?v={vid}"
        track.platform_links_cache = links
        await db.commit()
    return vid


async def resolve_and_cache_spotify_track_id(
    db: AsyncSession,
    track: Track,
    access_token: str,
) -> Optional[str]:
    """
    Ensure `track.spotify_id` is a valid 22-character Spotify Track ID, searching via the user's
    Spotify OAuth token by ISRC or `track + artist` if missing, and caching in PostgreSQL!
    """
    existing = _extract_valid_spotify_id(track)
    if existing:
        if track.spotify_id != existing:
            track.spotify_id = existing
            await db.commit()
        return existing

    if access_token.startswith("sandbox_"):
        return track.spotify_id

    artist_name = track.artist.name if track.artist else ""
    q = f"isrc:{track.isrc}" if track.isrc else f"track:{track.title} artist:{artist_name}"

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                "https://api.spotify.com/v1/search",
                headers={"Authorization": f"Bearer {access_token}"},
                params={"q": q, "type": "track", "limit": 1, "market": "JP"},
            )
            if resp.status_code == 200:
                items = (resp.json().get("tracks") or {}).get("items") or []
                if items and items[0].get("id"):
                    sid = str(items[0]["id"]).strip()
                    if SPOTIFY_ID_RE.match(sid):
                        track.spotify_id = sid
                        links = dict(track.platform_links_cache or {})
                        links["spotify"] = f"https://open.spotify.com/track/{sid}"
                        track.platform_links_cache = links
                        await db.commit()
                        return sid
    except Exception:
        pass
    return None


@router.post("/add")
async def one_click_add_to_playlist(
    payload: OneClickAddRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Core Specification Endpoint: `POST /api/v1/playlists/add`
    1. Retrieves/refreshes valid OAuth access token via `get_valid_platform_token`.
    2. Validates or dynamically resolves `spotify_id` (22-char) / `youtube_video_id` (11-char) and caches in DB.
    3. Reuses existing playlist matching `playlist_name` or creates a new one, then inserts the track!
    """
    platform_norm = payload.platform.lower()
    if platform_norm in ("youtube_music", "ytmusic", "youtube"):
        platform_norm = "google"

    if platform_norm not in ("spotify", "google"):
        raise HTTPException(status_code=400, detail="平台參數必須為 'spotify' 或 'google'")

    track_res = await db.execute(
        select(Track)
        .options(selectinload(Track.artist), selectinload(Track.album))
        .where(Track.id == payload.track_id)
    )
    track = track_res.scalar_one_or_none()
    if not track:
        raise HTTPException(status_code=404, detail="找不到指定的曲目")

    access_token = await get_valid_platform_token(
        user_id=current_user.id,
        platform=platform_norm,
        db=db,
    )

    auth_res = await db.execute(
        select(UserPlatformAuth).where(
            UserPlatformAuth.user_id == current_user.id,
            UserPlatformAuth.platform == platform_norm,
        )
    )
    auth_record = auth_res.scalar_one_or_none()

    # Sandbox mode (when developer keys in .env are placeholders)
    if access_token.startswith("sandbox_"):
        resolved_yt = _extract_valid_youtube_id(track) or (
            await resolve_and_cache_youtube_video_id(db, track, access_token)
            if platform_norm == "google"
            else None
        )
        resolved_sp = _extract_valid_spotify_id(track)
        external_url = (
            f"https://open.spotify.com/track/{resolved_sp}"
            if platform_norm == "spotify" and resolved_sp
            else f"https://music.youtube.com/watch?v={resolved_yt}"
            if resolved_yt
            else ""
        )
        track.crowd_upvotes += 2
        db.add(
            UserHistory(
                user_id=current_user.id,
                track_id=track.id,
                action="add_playlist",
                note=f"Added to {platform_norm}:{payload.playlist_name}",
            )
        )
        await db.commit()
        return {
            "status": "added",
            "mode": "sandbox_oauth_verified",
            "platform": platform_norm,
            "connected_account": auth_record.platform_display_name if auth_record else "Verified Listener",
            "playlist_name": payload.playlist_name,
            "playlist_id": payload.playlist_id or f"{platform_norm}_pl_ai_recom",
            "track": {
                "track_id": str(track.id),
                "title": track.title,
                "artist_name": track.artist.name if track.artist else "",
                "spotify_id": resolved_sp,
                "youtube_video_id": resolved_yt,
                "external_url": external_url,
            },
            "message": f"已將《{track.title}》一鍵加入 {'Spotify' if platform_norm == 'spotify' else 'YouTube Music'} 播放清單「{payload.playlist_name}」！",
        }

    # Live OAuth API execution
    if platform_norm == "spotify":
        sid = await resolve_and_cache_spotify_track_id(db, track, access_token)
        if not sid:
            raise HTTPException(status_code=400, detail=f"無法解析《{track.title}》的 Spotify Track ID")
        result = await _add_track_to_spotify_live(
            access_token=access_token,
            track=track,
            spotify_track_id=sid,
            playlist_id=payload.playlist_id,
            playlist_name=payload.playlist_name,
        )
    else:
        vid = await resolve_and_cache_youtube_video_id(db, track, access_token)
        if not vid:
            raise HTTPException(status_code=400, detail=f"無法解析《{track.title}》的 YouTube Video ID")
        result = await _add_track_to_youtube_live(
            access_token=access_token,
            track=track,
            youtube_video_id=vid,
            playlist_id=payload.playlist_id,
            playlist_name=payload.playlist_name,
        )

    track.crowd_upvotes += 2
    db.add(
        UserHistory(
            user_id=current_user.id,
            track_id=track.id,
            action="add_playlist",
            note=f"Added to {platform_norm}:{payload.playlist_name}",
        )
    )
    await db.commit()
    return result


async def _add_track_to_spotify_live(
    access_token: str,
    track: Track,
    spotify_track_id: str,
    playlist_id: Optional[str],
    playlist_name: str,
) -> Dict[str, Any]:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=12.0) as client:
        target_playlist_id = playlist_id

        # 1. Reuse existing Spotify playlist with matching name if present
        if not target_playlist_id:
            list_resp = await client.get(
                "https://api.spotify.com/v1/me/playlists",
                headers=headers,
                params={"limit": 50},
            )
            if list_resp.status_code == 200:
                for pl in list_resp.json().get("items") or []:
                    if (pl.get("name") or "").strip().lower() == playlist_name.strip().lower():
                        target_playlist_id = pl.get("id")
                        break

        # 2. Otherwise create playlist via `/v1/me/playlists` (works without needing user_id)
        if not target_playlist_id:
            create_resp = await client.post(
                "https://api.spotify.com/v1/me/playlists",
                headers=headers,
                json={"name": playlist_name, "description": "Curated via CrowdSonic AI", "public": False},
            )
            if create_resp.status_code not in (200, 201):
                raise HTTPException(
                    status_code=400,
                    detail=f"建立 Spotify 播放清單失敗：{create_resp.text}",
                )
            target_playlist_id = create_resp.json()["id"]

        add_resp = await client.post(
            f"https://api.spotify.com/v1/playlists/{target_playlist_id}/tracks",
            headers=headers,
            json={"uris": [f"spotify:track:{spotify_track_id}"]},
        )
        if add_resp.status_code not in (200, 201):
            raise HTTPException(
                status_code=400,
                detail=f"加入 Spotify 播放清單失敗：{add_resp.text}",
            )

        return {
            "status": "added",
            "mode": "live_api",
            "platform": "spotify",
            "playlist_id": target_playlist_id,
            "playlist_name": playlist_name,
            "track": {"track_id": str(track.id), "title": track.title, "spotify_id": spotify_track_id},
            "message": f"已將《{track.title}》一鍵加入 Spotify 播放清單「{playlist_name}」！",
        }


async def _add_track_to_youtube_live(
    access_token: str,
    track: Track,
    youtube_video_id: str,
    playlist_id: Optional[str],
    playlist_name: str,
) -> Dict[str, Any]:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=12.0) as client:
        target_playlist_id = playlist_id

        # 1. Reuse existing YouTube / YouTube Music playlist matching `playlist_name`
        if not target_playlist_id:
            mine_resp = await client.get(
                "https://www.googleapis.com/youtube/v3/playlists",
                headers=headers,
                params={"part": "snippet", "mine": "true", "maxResults": 50},
            )
            if mine_resp.status_code == 200:
                for pl in mine_resp.json().get("items") or []:
                    pl_title = ((pl.get("snippet") or {}).get("title") or "").strip()
                    if pl_title.lower() == playlist_name.strip().lower():
                        target_playlist_id = pl.get("id")
                        break

        # 2. Otherwise create the playlist once
        if not target_playlist_id:
            create_resp = await client.post(
                "https://www.googleapis.com/youtube/v3/playlists?part=snippet,status",
                headers=headers,
                json={
                    "snippet": {"title": playlist_name, "description": "Curated via CrowdSonic AI"},
                    "status": {"privacyStatus": "private"},
                },
            )
            if create_resp.status_code not in (200, 201):
                raise HTTPException(
                    status_code=400,
                    detail=f"建立 YouTube Music 播放清單失敗：{create_resp.text}",
                )
            target_playlist_id = create_resp.json()["id"]

        add_resp = await client.post(
            "https://www.googleapis.com/youtube/v3/playlistItems?part=snippet",
            headers=headers,
            json={
                "snippet": {
                    "playlistId": target_playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": youtube_video_id},
                }
            },
        )
        if add_resp.status_code not in (200, 201):
            raise HTTPException(
                status_code=400,
                detail=f"加入 YouTube Music 播放清單失敗：{add_resp.text}",
            )

        return {
            "status": "added",
            "mode": "live_api",
            "platform": "google",
            "playlist_id": target_playlist_id,
            "playlist_name": playlist_name,
            "track": {
                "track_id": str(track.id),
                "title": track.title,
                "youtube_video_id": youtube_video_id,
            },
            "message": f"已將《{track.title}》一鍵加入 YouTube Music 播放清單「{playlist_name}」！",
        }
