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


class OneClickAddRequest(BaseModel):
    platform: str  # "spotify" | "google"
    track_id: uuid.UUID
    playlist_name: str = "AI Recommendation"
    playlist_id: Optional[str] = None


@router.post("/add")
@router.post("/add-track", include_in_schema=False)
async def one_click_add_to_playlist(
    payload: OneClickAddRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Core Specification Endpoint: `POST /api/v1/playlists/add`
    Body: `{ "platform": "spotify" | "google", "track_id": "UUID", "playlist_name": "AI Recommendation" }`
    1. Calls `get_valid_platform_token(user_id, platform)` (auto-refreshing if < 5 mins to expiry).
    2. Locates or creates the playlist and appends the track using official platform REST APIs.
    3. Records `add_playlist` action into `UserHistory`.
    """
    platform_norm = payload.platform.lower()
    if platform_norm in ("youtube_music", "ytmusic", "youtube"):
        platform_norm = "google"

    if platform_norm not in ("spotify", "google"):
        raise HTTPException(status_code=400, detail="Platform must be 'spotify' or 'google' (YouTube Music)")

    track_res = await db.execute(
        select(Track)
        .options(selectinload(Track.artist), selectinload(Track.album))
        .where(Track.id == payload.track_id)
    )
    track = track_res.scalar_one_or_none()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")

    # Call specification function get_valid_platform_token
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

    # Record crowd wisdom feedback in UserHistory
    track.crowd_upvotes += 2
    history_entry = UserHistory(
        user_id=current_user.id,
        track_id=track.id,
        action="add_playlist",
        note=f"Added to {platform_norm}:{payload.playlist_name}",
    )
    db.add(history_entry)
    await db.commit()

    if access_token.startswith("sandbox_"):
        external_url = (
            f"https://open.spotify.com/track/{track.spotify_id}"
            if platform_norm == "spotify"
            else f"https://music.youtube.com/watch?v={track.youtube_video_id}"
        )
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
                "external_url": external_url,
            },
            "message": f"已將《{track.title}》一鍵加入 {'Spotify' if platform_norm == 'spotify' else 'YouTube Music'} 播放清單「{payload.playlist_name}」！",
        }

    if platform_norm == "spotify":
        return await _add_track_to_spotify_live(
            access_token=access_token,
            spotify_user_id=auth_record.platform_user_id if auth_record else None,
            track=track,
            playlist_id=payload.playlist_id,
            playlist_name=payload.playlist_name,
        )
    else:
        return await _add_track_to_youtube_live(
            access_token=access_token,
            track=track,
            playlist_id=payload.playlist_id,
            playlist_name=payload.playlist_name,
        )


async def _add_track_to_spotify_live(
    access_token: str,
    spotify_user_id: Optional[str],
    track: Track,
    playlist_id: Optional[str],
    playlist_name: str,
) -> Dict[str, Any]:
    if not track.spotify_id:
        raise HTTPException(status_code=400, detail="Track does not have a Spotify ID")

    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        target_playlist_id = playlist_id
        if not target_playlist_id:
            create_resp = await client.post(
                f"https://api.spotify.com/v1/users/{spotify_user_id}/playlists",
                headers=headers,
                json={"name": playlist_name, "description": "Curated via CrowdSonic AI", "public": False},
            )
            if create_resp.status_code not in (200, 201):
                raise HTTPException(status_code=400, detail=f"Failed to create Spotify playlist: {create_resp.text}")
            target_playlist_id = create_resp.json()["id"]

        add_resp = await client.post(
            f"https://api.spotify.com/v1/playlists/{target_playlist_id}/tracks",
            headers=headers,
            json={"uris": [f"spotify:track:{track.spotify_id}"]},
        )
        if add_resp.status_code not in (200, 201):
            raise HTTPException(status_code=400, detail=f"Spotify add track failed: {add_resp.text}")

        return {
            "status": "added",
            "mode": "live_api",
            "platform": "spotify",
            "playlist_id": target_playlist_id,
            "playlist_name": playlist_name,
            "track": {"track_id": str(track.id), "title": track.title, "spotify_id": track.spotify_id},
            "message": f"Added '{track.title}' to Spotify playlist '{playlist_name}'!",
        }


async def _add_track_to_youtube_live(
    access_token: str,
    track: Track,
    playlist_id: Optional[str],
    playlist_name: str,
) -> Dict[str, Any]:
    if not track.youtube_video_id:
        raise HTTPException(status_code=400, detail="Track does not have a YouTube Video ID")

    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        target_playlist_id = playlist_id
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
                raise HTTPException(status_code=400, detail=f"Failed to create YouTube playlist: {create_resp.text}")
            target_playlist_id = create_resp.json()["id"]

        add_resp = await client.post(
            "https://www.googleapis.com/youtube/v3/playlistItems?part=snippet",
            headers=headers,
            json={
                "snippet": {
                    "playlistId": target_playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": track.youtube_video_id},
                }
            },
        )
        if add_resp.status_code not in (200, 201):
            raise HTTPException(status_code=400, detail=f"YouTube Music add track failed: {add_resp.text}")

        return {
            "status": "added",
            "mode": "live_api",
            "platform": "google",
            "playlist_id": target_playlist_id,
            "playlist_name": playlist_name,
            "track": {"track_id": str(track.id), "title": track.title, "youtube_video_id": track.youtube_video_id},
            "message": f"Added '{track.title}' to YouTube Music playlist '{playlist_name}'!",
        }
