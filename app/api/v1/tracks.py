import uuid
from typing import Any, Dict, List

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.base import get_db
from app.models.track import Track
from app.services.aggregator import AggregatorService
from app.services.catalog_expansion import CatalogExpansionService
from app.services.disambiguation import DisambiguationService
from app.services.preview_service import PreviewService

router = APIRouter(prefix="/tracks", tags=["Linkfire Aggregation & 15s Chorus Preview"])


@router.get("")
async def list_catalog_tracks(
    official_only: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """List catalog tracks (UUID PK) with artist, album, subgenre, chorus offset, and crowd trust scores."""
    stmt = (
        select(Track)
        .options(selectinload(Track.artist), selectinload(Track.album))
        .order_by(Track.crowd_trust_score.desc())
    )
    if official_only:
        stmt = stmt.where(Track.is_official_release.is_(True))

    result = await db.execute(stmt)
    tracks = list(result.scalars().all())

    items: List[Dict[str, Any]] = []
    for t in tracks:
        metrics = DisambiguationService.compute_disambiguation_metrics(t)
        items.append(
            {
                "track_id": str(t.id),
                "title": t.title,
                "artist_id": str(t.artist_id),
                "artist_name": t.artist.name if t.artist else "",
                "album_id": str(t.album_id),
                "album_title": t.album.title if t.album else "",
                "genre": t.genre,
                "subgenre": t.subgenre,
                "track_number": t.track_number,
                "version_tag": t.version_tag,
                "is_official_release": t.is_official_release,
                "duration_seconds": t.duration_seconds,
                "chorus_start_sec": t.chorus_start_sec,
                "bpm": t.bpm,
                "mood_tags": t.mood_tags or [],
                "cover_url": t.cover_url or (t.album.cover_url if t.album else None),
                "spotify_id": t.spotify_id,
                "youtube_video_id": t.youtube_video_id,
                "crowd_trust_score": t.crowd_trust_score,
                "trust_metrics": metrics,
            }
        )

    return {"total": len(items), "tracks": items}


@router.get("/{track_id}/links")
async def get_track_links(
    track_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    live_odesli: bool = Query(default=False, description="Query live Odesli API if available"),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Core Specification Endpoint: `GET /api/v1/tracks/{track_id}/links`
    Calls Odesli API (`https://api.song.link/v1-alpha.1/links?url=...`) with Redis caching
    to return streaming platform URLs (Spotify, Apple Music, YouTube Music) and 15s chorus metadata.
    Also triggers non-blocking background full-album hydration if this track was added on-demand.
    """
    result = await db.execute(
        select(Track)
        .options(selectinload(Track.artist), selectinload(Track.album))
        .where(Track.id == track_id)
    )
    track = result.scalar_one_or_none()
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")

    pubs = track.platform_publishers or {}
    if not pubs.get("album_hydrated") and (
        pubs.get("itunes_collection_id") or pubs.get("spotify_album_id")
    ):
        background_tasks.add_task(
            CatalogExpansionService.hydrate_album_for_track_background,
            track.id,
        )

    card = await AggregatorService.resolve_linkfire_card(track, fetch_live_odesli=live_odesli)
    card["trust_metrics"] = DisambiguationService.compute_disambiguation_metrics(track)
    card["preview_metadata"] = PreviewService.get_preview_metadata(track)
    return card


@router.get("/{track_id}/preview")
async def stream_15s_chorus_preview(
    track_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """
    Stream an authentic 15-second chorus preview (`audio/mp4` or `audio/mpeg`).
    If no official preview stream is available, returns HTTP 404 with a clear Chinese error detail
    so the frontend player displays a '無法試聽' popup/message instead of playing broken/synthetic audio.
    """
    result = await db.execute(
        select(Track).options(selectinload(Track.artist)).where(Track.id == track_id)
    )
    track = result.scalar_one_or_none()
    if not track:
        raise HTTPException(status_code=404, detail="找不到此曲目資料")

    artist_name = track.artist.name if track.artist else ""
    audio_bytes, media_type, new_preview_url, new_apple_id = (
        await PreviewService.fetch_authentic_preview_stream(
            track=track,
            artist_name=artist_name,
            duration_seconds=15,
        )
    )

    # Persist newly discovered official preview_url / apple_music_id so future plays are instant
    if new_preview_url and not track.preview_url:
        track.preview_url = new_preview_url
        if new_apple_id and not track.apple_music_id:
            track.apple_music_id = new_apple_id
        await db.commit()

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(len(audio_bytes)),
        "Cache-Control": "public, max-age=3600",
        "X-Chorus-Start-Sec": str(track.chorus_start_sec),
        "X-Preview-Duration-Sec": "15",
    }
    return Response(content=audio_bytes, media_type=media_type, headers=headers)
