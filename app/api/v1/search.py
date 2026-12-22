import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_optional_user
from app.models.base import get_db
from app.models.history import UserHistory
from app.models.user import User
from app.services.disambiguation import DisambiguationService

router = APIRouter(prefix="/search", tags=["Audio Stream Disambiguation & Crowd Trust"])


class CrowdVoteRequest(BaseModel):
    track_id: uuid.UUID
    vote_type: str
    previous_vote: Optional[str] = None


@router.get("/tags")
async def get_style_hashtag_catalog(
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Return all `#標籤` style options for the glassmorphic Browse grid."""
    tags = await DisambiguationService.list_style_tags(db=db)
    return {"total": len(tags), "tags": tags}


@router.get("/tags/artists")
async def get_artists_by_style_hashtag(
    tag: str = Query(..., description="Selected style hashtag, e.g. '#Vocaloid', '#J-Pop', '#K-Pop'"),
    limit: int = Query(default=2000, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Return artists / P主s in the selected `#標籤` style along with each creator's most-viewed album cover."""
    return await DisambiguationService.list_artists_by_style_tag(db=db, tag_query=tag, limit=limit)


@router.get("/disambiguate")
async def disambiguate_search(
    q: str = Query(default="", description="Track title, artist, P主 alias, album, or #hashtag query"),
    artist_id: Optional[uuid.UUID] = Query(default=None, description="Optional exact artist UUID filter"),
    include_producer_works: bool = Query(
        default=False,
        description="When true alongside artist_id, also include J-Pop/tie-in tracks composed by this P主",
    ),
    include_unverified: bool = Query(
        default=True,
        description="Include unofficial/cover/remix/karaoke variants to demonstrate heuristic trust scoring",
    ),
    sort_by: str = Query(
        default="popular",
        description="Track sort order: 'newest' (最新), 'popular' (熱門), or 'oldest' (最早)",
    ),
    limit: int = Query(default=80, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Query Spotify & YouTube Music candidates simultaneously and apply heuristic trust scoring:
    - Verified official artist channel / Topic channel: `+50`
    - High view/stream counts: `+20 * log10(views)`
    - Noise pattern penalty (`['cover', 'remix', 'playlist', 'reaction', 'karaoke']`): `-40`
    Supports sorting by `popular` (default), `newest`, or `oldest`.
    """
    return await DisambiguationService.disambiguate_search(
        db=db,
        query=q,
        artist_id=artist_id,
        include_producer_works=include_producer_works,
        include_unverified=include_unverified,
        sort_by=sort_by,
        limit=limit,
    )


@router.post("/vote")
async def vote_stream_authenticity(
    payload: CrowdVoteRequest,
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Submit a crowd wisdom verification vote (`upvote`, `downvote`, or `complete_15s`)
    and record a `preview` or `dwell` action in `UserHistory`.
    """
    if payload.vote_type not in ("upvote", "downvote", "cancel", "complete_15s"):
        raise HTTPException(
            status_code=400,
            detail="vote_type must be 'upvote', 'downvote', 'cancel', or 'complete_15s'",
        )

    if payload.previous_vote is not None and payload.previous_vote not in ("upvote", "downvote"):
        raise HTTPException(status_code=400, detail="Invalid previous_vote value")
    existing_vote_entry: Optional[UserHistory] = None
    effective_previous_vote = payload.previous_vote

    if current_user and payload.vote_type in ("upvote", "downvote", "cancel"):
        hist_res = await db.execute(
            select(UserHistory)
            .where(
                UserHistory.user_id == current_user.id,
                UserHistory.track_id == payload.track_id,
                UserHistory.note.in_(["vote:upvote", "vote:downvote"]),
            )
            .order_by(UserHistory.timestamp.desc())
        )
        existing_vote_entry = hist_res.scalars().first()
        if existing_vote_entry and existing_vote_entry.note:
            effective_previous_vote = existing_vote_entry.note.replace("vote:", "")

    try:
        updated = await DisambiguationService.record_crowd_vote(
            db=db,
            track_id=payload.track_id,
            vote_type=payload.vote_type,
            previous_vote=effective_previous_vote,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if payload.vote_type == "cancel":
        if current_user:
            await db.execute(
                delete(UserHistory).where(
                    UserHistory.user_id == current_user.id,
                    UserHistory.track_id == payload.track_id,
                    UserHistory.note.in_(["vote:upvote", "vote:downvote"]),
                )
            )
    elif existing_vote_entry and payload.vote_type in ("upvote", "downvote"):
        existing_vote_entry.note = f"vote:{payload.vote_type}"
    else:
        action_name = "preview" if payload.vote_type == "complete_15s" else "vote"
        history_entry = UserHistory(
            user_id=current_user.id if current_user else None,
            track_id=payload.track_id,
            action=action_name,
            hierarchy_tier="search",
            dwell_seconds=15.0 if payload.vote_type == "complete_15s" else 0.0,
            note=f"vote:{payload.vote_type}",
        )
        db.add(history_entry)

    await db.commit()
    return updated
