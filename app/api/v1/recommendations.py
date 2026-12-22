import uuid
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_optional_user
from app.models.base import get_db
from app.models.history import UserHistory
from app.models.user import User
from app.services.recommender import HierarchicalRecommenderService

router = APIRouter(prefix="/recommendations", tags=["Hierarchical Progressive Recommendations"])


class TierInteractionRequest(BaseModel):
    seed_track_id: uuid.UUID
    recommended_track_id: uuid.UUID
    hierarchy_tier: Literal["same_album", "same_artist", "same_genre"]
    action: Literal["dwell", "preview", "add_playlist", "skip"] = "dwell"
    dwell_seconds: float = Field(default=15.0, ge=0.0, le=3600.0)


@router.get("/progressive/{seed_track_id}")
async def get_progressive_recommendations(
    seed_track_id: uuid.UUID,
    tier: Optional[str] = Query(
        default=None,
        description="Filter or start at specific tier: 'same_album', 'same_artist', 'same_genre', or 'all'",
    ),
    limit_per_tier: int = Query(default=10, ge=1, le=25),
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Hierarchical Closed Progressive Recommendation Engine:
      1. Step 1 (Album): Same `album_id` excluding tracks in `UserHistory`.
      2. Step 2 (Artist): Same `artist_id` ordered by `crowd_trust_score`.
      3. Step 3 (Genre): Exact same `subgenre` verified by LLM Guardrail `verify_genre_boundary(seed, candidate)`.
    """
    try:
        data = await HierarchicalRecommenderService.get_progressive_recommendations(
            db=db,
            seed_track_id=seed_track_id,
            user_id=current_user.id if current_user else None,
            requested_tier=tier,
            limit_per_tier=limit_per_tier,
        )
        data["hierarchical_track_ids"] = [
            item["track_id"] for item in data.get("progressive_queue", [])
        ]
        return data
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/feedback")
async def record_progressive_feedback(
    payload: TierInteractionRequest,
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Record listener interaction into `UserHistory` (`dwell`, `preview`, `add_playlist`)
    and determine the next recommended tier in the closed hierarchy.
    """
    history_entry = UserHistory(
        user_id=current_user.id if current_user else None,
        track_id=payload.recommended_track_id,
        action=payload.action,
        hierarchy_tier=payload.hierarchy_tier,
        dwell_seconds=payload.dwell_seconds,
        note=f"seed:{payload.seed_track_id}",
    )
    db.add(history_entry)
    await db.commit()

    tier_order = ["same_album", "same_artist", "same_genre"]
    try:
        idx = tier_order.index(payload.hierarchy_tier)
    except ValueError:
        idx = 0

    if payload.action == "skip" and idx < len(tier_order) - 1:
        next_tier = tier_order[idx + 1]
    else:
        next_tier = tier_order[idx]

    return {
        "status": "recorded",
        "recorded_tier": payload.hierarchy_tier,
        "recommended_next_tier": next_tier,
    }
