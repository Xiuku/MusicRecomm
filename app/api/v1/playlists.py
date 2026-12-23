import asyncio
import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import get_current_user, sanitize_user_text
from app.models.base import get_db
from app.models.history import UserHistory
from app.models.track import Album, Track, normalize_music_text
from app.models.user import User, UserPlatformAuth
from app.services.disambiguation import DisambiguationService
from app.services.oauth_service import get_valid_platform_token

router = APIRouter(prefix="/playlists", tags=["One-Click Add to Spotify & YouTube Music Playlists"])

SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLAYLIST_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
SPOTIFY_URL_EXTRACT_RE = re.compile(r"open\.spotify\.com/track/([A-Za-z0-9]{22})")
YOUTUBE_URL_EXTRACT_RE = re.compile(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})")


class OneClickAddRequest(BaseModel):
    platform: str = Field(..., max_length=32)  # "spotify" | "google"
    track_id: uuid.UUID
    playlist_name: str = Field(default="AI Recommendation", max_length=100)
    playlist_id: Optional[str] = Field(default=None, max_length=128)


class OneClickAddAlbumRequest(BaseModel):
    platform: str = Field(..., max_length=32)  # "spotify" | "google"
    track_id: uuid.UUID
    album_id: Optional[uuid.UUID] = None
    playlist_name: str = Field(default="AI Recommendation", max_length=100)
    playlist_id: Optional[str] = Field(default=None, max_length=128)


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

    # Keyless cross-platform resolution via Odesli (Songlink) when track has Apple Music or YouTube ID
    g_low = (track.genre or "").lower()
    apple_country = str((track.platform_publishers or {}).get("itunes_country") or (
        "tw" if "chinese" in g_low else "kr" if "k-pop" in g_low else "us" if "western" in g_low else "jp"
    ))
    source_lookup_url = (
        f"https://music.apple.com/{apple_country}/song/{track.apple_music_id}"
        if track.apple_music_id
        else (
            f"https://www.youtube.com/watch?v={track.youtube_video_id}"
            if track.youtube_video_id
            else None
        )
    )
    if source_lookup_url:
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                od_resp = await client.get(
                    "https://api.song.link/v1-alpha.1/links",
                    params={"url": source_lookup_url},
                )
                if od_resp.status_code == 200:
                    sp_link = (
                        ((od_resp.json().get("linksByPlatform") or {}).get("spotify") or {}).get("url")
                        or ""
                    )
                    m_sp = SPOTIFY_URL_EXTRACT_RE.search(sp_link)
                    if m_sp and SPOTIFY_ID_RE.match(m_sp.group(1)):
                        sid = m_sp.group(1)
                        track.spotify_id = sid
                        links = dict(track.platform_links_cache or {})
                        links["spotify"] = f"https://open.spotify.com/track/{sid}"
                        track.platform_links_cache = links
                        await db.commit()
                        return sid
        except Exception:
            pass

    if access_token.startswith("sandbox_"):
        return track.spotify_id

    artist_name = track.artist.name if track.artist else ""
    q = f"isrc:{track.isrc}" if track.isrc else f"track:{track.title} artist:{artist_name}"

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                "https://api.spotify.com/v1/search",
                headers={"Authorization": f"Bearer {access_token}"},
                params={"q": q, "type": "track", "limit": 1},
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

    safe_playlist_name = sanitize_user_text(
        payload.playlist_name, max_length=100, default="AI Recommendation"
    )
    safe_playlist_id = (
        payload.playlist_id.strip()
        if payload.playlist_id and PLAYLIST_ID_SAFE_RE.match(payload.playlist_id.strip())
        else None
    )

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
        resolved_sp = _extract_valid_spotify_id(track) or (
            await resolve_and_cache_spotify_track_id(db, track, access_token)
            if platform_norm == "spotify"
            else None
        )
        external_url = (
            f"https://open.spotify.com/track/{resolved_sp}"
            if platform_norm == "spotify" and resolved_sp
            else f"https://music.youtube.com/watch?v={resolved_yt}"
            if resolved_yt
            else ""
        )
        track.crowd_upvotes += 2
        track.view_count += 30_000
        track.crowd_trust_score = DisambiguationService.compute_disambiguation_metrics(track)[
            "crowd_trust_score"
        ]
        db.add(
            UserHistory(
                user_id=current_user.id,
                track_id=track.id,
                action="add_playlist",
                note=f"Added to {platform_norm}:{safe_playlist_name}",
            )
        )
        await db.commit()
        return {
            "status": "added",
            "mode": "sandbox_oauth_verified",
            "platform": platform_norm,
            "connected_account": auth_record.platform_display_name if auth_record else "Verified Listener",
            "playlist_name": safe_playlist_name,
            "playlist_id": safe_playlist_id or f"{platform_norm}_pl_ai_recom",
            "track": {
                "track_id": str(track.id),
                "title": track.title,
                "artist_name": track.artist.name if track.artist else "",
                "spotify_id": resolved_sp,
                "youtube_video_id": resolved_yt,
                "external_url": external_url,
            },
            "message": f"已將《{track.title}》一鍵加入 {'Spotify' if platform_norm == 'spotify' else 'YouTube Music'} 播放清單「{safe_playlist_name}」！",
        }

    # Live OAuth API execution
    try:
        if platform_norm == "spotify":
            sid = await resolve_and_cache_spotify_track_id(db, track, access_token)
            if not sid:
                raise HTTPException(status_code=400, detail=f"無法解析《{track.title}》的 Spotify Track ID")
            result = await _add_track_to_spotify_live(
                access_token=access_token,
                track=track,
                spotify_track_id=sid,
                playlist_id=safe_playlist_id,
                playlist_name=safe_playlist_name,
            )
        else:
            vid = await resolve_and_cache_youtube_video_id(db, track, access_token)
            if not vid:
                raise HTTPException(status_code=400, detail=f"無法解析《{track.title}》的 YouTube Video ID")
            result = await _add_track_to_youtube_live(
                access_token=access_token,
                track=track,
                youtube_video_id=vid,
                playlist_id=safe_playlist_id,
                playlist_name=safe_playlist_name,
            )
    except HTTPException as exc:
        if exc.status_code == 401 and auth_record:
            auth_record.is_active = False
            await db.commit()
        raise

    track.crowd_upvotes += 2
    track.view_count += 30_000
    track.crowd_trust_score = DisambiguationService.compute_disambiguation_metrics(track)[
        "crowd_trust_score"
    ]
    db.add(
        UserHistory(
            user_id=current_user.id,
            track_id=track.id,
            action="add_playlist",
            note=f"Added to {platform_norm}:{safe_playlist_name}",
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
            if create_resp.status_code == 401:
                raise HTTPException(
                    status_code=401,
                    detail="YouTube Music 授權已失效或已被撤銷，請重新點擊連結授權。",
                )
            if create_resp.status_code not in (200, 201):
                if "youtubeSignupRequired" in create_resp.text:
                    raise HTTPException(
                        status_code=400,
                        detail="此 Google 帳號尚未建立 YouTube 頻道，請先登入 YouTube 建立個人頻道後再試。",
                    )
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
        if add_resp.status_code == 401:
            raise HTTPException(
                status_code=401,
                detail="YouTube Music 授權已失效或已被撤銷，請重新點擊連結授權。",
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


async def _load_authoritative_album_tracks(
    db: AsyncSession,
    seed_track: Track,
    explicit_album_id: Optional[uuid.UUID] = None,
) -> Tuple[uuid.UUID, str, List[Track]]:
    """
    Authoritatively query PostgreSQL for ALL official tracks belonging to the same album
    (including the seed track itself and any tracks split across identical album titles by the same artist),
    completely independent of frontend recommendation list limits or UserHistory exclusions.
    """
    target_album_id = explicit_album_id or seed_track.album_id
    album_res = await db.execute(select(Album).where(Album.id == target_album_id))
    target_album = album_res.scalar_one_or_none() or seed_track.album

    album_title = target_album.title if target_album else "未知專輯"
    matching_album_ids = {target_album_id, seed_track.album_id}

    if target_album and target_album.title:
        sibling_albums_res = await db.execute(
            select(Album.id).where(
                Album.artist_id == seed_track.artist_id,
                func.lower(Album.title) == target_album.title.strip().lower(),
            )
        )
        for (aid,) in sibling_albums_res.all():
            matching_album_ids.add(aid)

    tracks_res = await db.execute(
        select(Track)
        .options(selectinload(Track.artist), selectinload(Track.album))
        .where(
            Track.album_id.in_(list(matching_album_ids)),
            or_(Track.is_official_release.is_(True), Track.id == seed_track.id),
        )
        .order_by(
            Track.track_number.asc(),
            Track.crowd_trust_score.desc(),
            Track.created_at.asc(),
        )
    )
    raw_tracks = list(tracks_res.scalars().all())
    if all(t.id != seed_track.id for t in raw_tracks):
        raw_tracks.insert(0, seed_track)

    by_norm_title: Dict[str, Track] = {}
    ordered_keys: List[str] = []
    for t in raw_tracks:
        norm_key = normalize_music_text(t.title) or str(t.id)
        if norm_key not in by_norm_title:
            by_norm_title[norm_key] = t
            ordered_keys.append(norm_key)
        elif t.id == seed_track.id:
            by_norm_title[norm_key] = t

    deduped_tracks = [by_norm_title[k] for k in ordered_keys]
    deduped_tracks.sort(key=lambda t: (t.track_number or 999, (t.title or "").lower()))
    return target_album_id, album_title, deduped_tracks


async def _resolve_album_tracks_platform_ids(
    album_tracks: List[Track],
    platform_norm: str,
    access_token: str,
) -> List[Tuple[Track, Optional[str]]]:
    """
    Resolve valid Spotify Track IDs or YouTube Video IDs for every track in the album
    using bounded concurrency without mutating the SQLAlchemy AsyncSession inside worker tasks.
    """
    sem = asyncio.Semaphore(5)

    async def _resolve_single(t: Track) -> Tuple[Track, Optional[str], bool]:
        if platform_norm == "spotify":
            existing_sp = _extract_valid_spotify_id(t)
            if existing_sp:
                return t, existing_sp, (t.spotify_id != existing_sp)
            if access_token.startswith("sandbox_"):
                return t, t.spotify_id, False

            artist_name = t.artist.name if t.artist else ""
            q = f"isrc:{t.isrc}" if t.isrc else f"track:{t.title} artist:{artist_name}"
            async with sem:
                try:
                    async with httpx.AsyncClient(timeout=8.0) as client:
                        resp = await client.get(
                            "https://api.spotify.com/v1/search",
                            headers={"Authorization": f"Bearer {access_token}"},
                            params={"q": q, "type": "track", "limit": 1},
                        )
                        if resp.status_code == 200:
                            items = (resp.json().get("tracks") or {}).get("items") or []
                            if items and items[0].get("id"):
                                sid = str(items[0]["id"]).strip()
                                if SPOTIFY_ID_RE.match(sid):
                                    return t, sid, True
                except Exception:
                    pass
            return t, None, False

        existing_yt = _extract_valid_youtube_id(t)
        if existing_yt:
            return t, existing_yt, (t.youtube_video_id != existing_yt)

        artist_name = t.artist.name if t.artist else ""
        query = f"{artist_name} {t.title} Official Audio".strip()
        async with sem:
            vid = await asyncio.to_thread(_ytdlp_search_official_video_id, query)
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
            return t, vid, bool(vid)

    results = await asyncio.gather(*(_resolve_single(t) for t in album_tracks))

    resolved_pairs: List[Tuple[Track, Optional[str]]] = []
    for t, resolved_id, changed in results:
        if changed and resolved_id:
            links = dict(t.platform_links_cache or {})
            if platform_norm == "spotify":
                t.spotify_id = resolved_id
                links["spotify"] = f"https://open.spotify.com/track/{resolved_id}"
            else:
                t.youtube_video_id = resolved_id
                links["youtube"] = f"https://www.youtube.com/watch?v={resolved_id}"
                links["youtube_music"] = f"https://music.youtube.com/watch?v={resolved_id}"
            t.platform_links_cache = links
        resolved_pairs.append((t, resolved_id))

    return resolved_pairs


@router.post("/add-album")
async def one_click_add_album_to_playlist(
    payload: OneClickAddAlbumRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    DB-Authoritative Full Album Insertion: `POST /api/v1/playlists/add-album`
    Queries PostgreSQL directly for ALL official tracks in the seed track's album
    (not relying on the frontend's displayed recommendation list) and inserts the full album
    into the user's Spotify or YouTube Music playlist.
    """
    platform_norm = payload.platform.lower()
    if platform_norm in ("youtube_music", "ytmusic", "youtube"):
        platform_norm = "google"

    if platform_norm not in ("spotify", "google"):
        raise HTTPException(status_code=400, detail="平台參數必須為 'spotify' 或 'google'")

    safe_playlist_name = sanitize_user_text(
        payload.playlist_name, max_length=100, default="AI Recommendation"
    )
    safe_playlist_id = (
        payload.playlist_id.strip()
        if payload.playlist_id and PLAYLIST_ID_SAFE_RE.match(payload.playlist_id.strip())
        else None
    )

    track_res = await db.execute(
        select(Track)
        .options(selectinload(Track.artist), selectinload(Track.album))
        .where(Track.id == payload.track_id)
    )
    seed_track = track_res.scalar_one_or_none()
    if not seed_track:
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

    target_album_id, album_title, album_tracks = await _load_authoritative_album_tracks(
        db=db,
        seed_track=seed_track,
        explicit_album_id=payload.album_id,
    )
    if not album_tracks:
        raise HTTPException(status_code=404, detail="資料庫中找不到此專輯的曲目")

    resolved_pairs = await _resolve_album_tracks_platform_ids(
        album_tracks=album_tracks,
        platform_norm=platform_norm,
        access_token=access_token,
    )
    valid_pairs: List[Tuple[Track, str]] = [
        (t, pid) for t, pid in resolved_pairs if pid is not None and str(pid).strip() != ""
    ]

    # Sandbox OAuth mode
    if access_token.startswith("sandbox_"):
        effective_pairs = valid_pairs or [(t, str(t.id)) for t in album_tracks]
        serialized_tracks = []
        for t, pid in effective_pairs:
            t.crowd_upvotes += 1
            t.view_count += 15_000
            t.crowd_trust_score = DisambiguationService.compute_disambiguation_metrics(t)[
                "crowd_trust_score"
            ]
            db.add(
                UserHistory(
                    user_id=current_user.id,
                    track_id=t.id,
                    action="add_playlist",
                    note=f"Added album track to {platform_norm}:{safe_playlist_name}",
                )
            )
            serialized_tracks.append(
                {
                    "track_id": str(t.id),
                    "title": t.title,
                    "track_number": t.track_number,
                    "artist_name": t.artist.name if t.artist else "",
                    "spotify_id": pid if platform_norm == "spotify" else _extract_valid_spotify_id(t),
                    "youtube_video_id": pid if platform_norm == "google" else _extract_valid_youtube_id(t),
                }
            )

        await db.commit()
        platform_label = "Spotify" if platform_norm == "spotify" else "YouTube Music"
        return {
            "status": "added_album",
            "mode": "sandbox_oauth_verified",
            "platform": platform_norm,
            "connected_account": auth_record.platform_display_name if auth_record else "Verified Listener",
            "playlist_name": safe_playlist_name,
            "playlist_id": safe_playlist_id or f"{platform_norm}_pl_ai_recom",
            "album_id": str(target_album_id),
            "album_title": album_title,
            "total_album_tracks": len(album_tracks),
            "added_count": len(effective_pairs),
            "tracks": serialized_tracks,
            "message": f"已由資料庫完整檢索專輯《{album_title}》共 {len(effective_pairs)} 首曲目，一鍵加入 {platform_label} 播放清單「{safe_playlist_name}」！",
        }

    # Live OAuth API execution
    if not valid_pairs:
        raise HTTPException(
            status_code=400,
            detail=f"無法解析專輯《{album_title}》曲目的 {'Spotify Track ID' if platform_norm == 'spotify' else 'YouTube Video ID'}",
        )

    try:
        if platform_norm == "spotify":
            result = await _add_album_to_spotify_live(
                access_token=access_token,
                album_id=target_album_id,
                album_title=album_title,
                total_album_tracks=len(album_tracks),
                track_pairs=valid_pairs,
                playlist_id=safe_playlist_id,
                playlist_name=safe_playlist_name,
            )
        else:
            result = await _add_album_to_youtube_live(
                access_token=access_token,
                album_id=target_album_id,
                album_title=album_title,
                total_album_tracks=len(album_tracks),
                track_pairs=valid_pairs,
                playlist_id=safe_playlist_id,
                playlist_name=safe_playlist_name,
            )
    except HTTPException as exc:
        if exc.status_code == 401 and auth_record:
            auth_record.is_active = False
            await db.commit()
        raise

    for t, _ in valid_pairs:
        t.crowd_upvotes += 1
        t.view_count += 15_000
        t.crowd_trust_score = DisambiguationService.compute_disambiguation_metrics(t)[
            "crowd_trust_score"
        ]
        db.add(
            UserHistory(
                user_id=current_user.id,
                track_id=t.id,
                action="add_playlist",
                note=f"Added album track to {platform_norm}:{safe_playlist_name}",
            )
        )
    await db.commit()
    return result


async def _add_album_to_spotify_live(
    access_token: str,
    album_id: uuid.UUID,
    album_title: str,
    total_album_tracks: int,
    track_pairs: List[Tuple[Track, str]],
    playlist_id: Optional[str],
    playlist_name: str,
) -> Dict[str, Any]:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=20.0) as client:
        target_playlist_id = playlist_id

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

        existing_ids = set()
        existing_resp = await client.get(
            f"https://api.spotify.com/v1/playlists/{target_playlist_id}/tracks",
            headers=headers,
            params={"fields": "items(track(id))", "limit": 100},
        )
        if existing_resp.status_code == 200:
            for item in existing_resp.json().get("items") or []:
                tr_obj = item.get("track") or {}
                if tr_obj.get("id"):
                    existing_ids.add(str(tr_obj["id"]))

        uris_to_add: List[str] = []
        seen_sids = set()
        for _, sid in track_pairs:
            if sid not in seen_sids and sid not in existing_ids:
                seen_sids.add(sid)
                uris_to_add.append(f"spotify:track:{sid}")

        for idx in range(0, len(uris_to_add), 100):
            chunk = uris_to_add[idx : idx + 100]
            add_resp = await client.post(
                f"https://api.spotify.com/v1/playlists/{target_playlist_id}/tracks",
                headers=headers,
                json={"uris": chunk},
            )
            if add_resp.status_code not in (200, 201):
                raise HTTPException(
                    status_code=400,
                    detail=f"批次加入 Spotify 播放清單失敗：{add_resp.text}",
                )

        msg = (
            f"已由資料庫完整檢索專輯《{album_title}》共 {len(track_pairs)} 首曲目，一鍵加入 Spotify 播放清單「{playlist_name}」！"
            if uris_to_add
            else f"專輯《{album_title}》共 {len(track_pairs)} 首曲目皆已存在於 Spotify 播放清單「{playlist_name}」中！"
        )
        return {
            "status": "added_album",
            "mode": "live_api",
            "platform": "spotify",
            "playlist_id": target_playlist_id,
            "playlist_name": playlist_name,
            "album_id": str(album_id),
            "album_title": album_title,
            "total_album_tracks": total_album_tracks,
            "added_count": len(uris_to_add) if uris_to_add else len(track_pairs),
            "newly_inserted_count": len(uris_to_add),
            "tracks": [
                {"track_id": str(t.id), "title": t.title, "track_number": t.track_number, "spotify_id": sid}
                for t, sid in track_pairs
            ],
            "message": msg,
        }


async def _add_album_to_youtube_live(
    access_token: str,
    album_id: uuid.UUID,
    album_title: str,
    total_album_tracks: int,
    track_pairs: List[Tuple[Track, str]],
    playlist_id: Optional[str],
    playlist_name: str,
) -> Dict[str, Any]:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        target_playlist_id = playlist_id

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

        if not target_playlist_id:
            create_resp = await client.post(
                "https://www.googleapis.com/youtube/v3/playlists?part=snippet,status",
                headers=headers,
                json={
                    "snippet": {"title": playlist_name, "description": "Curated via CrowdSonic AI"},
                    "status": {"privacyStatus": "private"},
                },
            )
            if create_resp.status_code == 401:
                raise HTTPException(
                    status_code=401,
                    detail="YouTube Music 授權已失效或已被撤銷，請重新點擊連結授權。",
                )
            if create_resp.status_code not in (200, 201):
                if "youtubeSignupRequired" in create_resp.text:
                    raise HTTPException(
                        status_code=400,
                        detail="此 Google 帳號尚未建立 YouTube 頻道，請先登入 YouTube 建立個人頻道後再試。",
                    )
                raise HTTPException(
                    status_code=400,
                    detail=f"建立 YouTube Music 播放清單失敗：{create_resp.text}",
                )
            target_playlist_id = create_resp.json()["id"]

        existing_vids = set()
        items_resp = await client.get(
            "https://www.googleapis.com/youtube/v3/playlistItems",
            headers=headers,
            params={"part": "snippet", "playlistId": target_playlist_id, "maxResults": 50},
        )
        if items_resp.status_code == 200:
            for item in items_resp.json().get("items") or []:
                res_id = ((item.get("snippet") or {}).get("resourceId") or {}).get("videoId")
                if res_id:
                    existing_vids.add(str(res_id))

        vids_to_add: List[str] = []
        seen_vids = set()
        for _, vid in track_pairs:
            if vid not in seen_vids and vid not in existing_vids:
                seen_vids.add(vid)
                vids_to_add.append(vid)

        # Sequential insertion prevents YouTube Data API v3 409 ABORTED playlist lock conflicts
        for vid in vids_to_add:
            add_resp = await client.post(
                "https://www.googleapis.com/youtube/v3/playlistItems?part=snippet",
                headers=headers,
                json={
                    "snippet": {
                        "playlistId": target_playlist_id,
                        "resourceId": {"kind": "youtube#video", "videoId": vid},
                    }
                },
            )
            if add_resp.status_code == 401:
                raise HTTPException(
                    status_code=401,
                    detail="YouTube Music 授權已失效或已被撤銷，請重新點擊連結授權。",
                )
            if add_resp.status_code not in (200, 201):
                raise HTTPException(
                    status_code=400,
                    detail=f"批次加入 YouTube Music 播放清單失敗：{add_resp.text}",
                )

        msg = (
            f"已由資料庫完整檢索專輯《{album_title}》共 {len(track_pairs)} 首曲目，一鍵加入 YouTube Music 播放清單「{playlist_name}」！"
            if vids_to_add
            else f"專輯《{album_title}》共 {len(track_pairs)} 首曲目皆已存在於 YouTube Music 播放清單「{playlist_name}」中！"
        )
        return {
            "status": "added_album",
            "mode": "live_api",
            "platform": "google",
            "playlist_id": target_playlist_id,
            "playlist_name": playlist_name,
            "album_id": str(album_id),
            "album_title": album_title,
            "total_album_tracks": total_album_tracks,
            "added_count": len(vids_to_add) if vids_to_add else len(track_pairs),
            "newly_inserted_count": len(vids_to_add),
            "tracks": [
                {"track_id": str(t.id), "title": t.title, "track_number": t.track_number, "youtube_video_id": vid}
                for t, vid in track_pairs
            ],
            "message": msg,
        }
