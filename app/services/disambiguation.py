import asyncio
import math
import re
import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.base import AsyncSessionLocal
from app.models.track import Album, Artist, Track

# Exact specification noise patterns (-40 penalty) + extended bootleg patterns
SPEC_NOISE_PATTERNS = ["cover", "remix", "playlist", "reaction", "karaoke"]
EXTENDED_NOISE_PATTERNS = ["sped up", "slowed", "reverb", "8d audio", "nightcore", "8-bit", "ai cover"]
ALL_NOISE_PATTERNS = SPEC_NOISE_PATTERNS + [
    kw for kw in EXTENDED_NOISE_PATTERNS if kw not in SPEC_NOISE_PATTERNS
]


def calculate_heuristic_trust_score(
    title: str,
    channel_name: str = "",
    is_verified_or_topic: bool = False,
    view_count: int = 0,
    query: str = "",
) -> Dict[str, Any]:
    """
    Core Specification Heuristic Trust Scoring:
    - Bonus for verified official artist channel / Topic channel: +50
    - Bonus for high view/stream counts: +20 * log10(views)
    - Penalty if title contains noise patterns ['cover', 'remix', 'playlist', 'reaction', 'karaoke'] (and bootleg modifiers): -40
    """
    score = 0.0
    channel_lower = (channel_name or "").lower()
    is_topic_or_verified = (
        is_verified_or_topic
        or " - topic" in channel_lower
        or "official" in channel_lower
        or "vevo" in channel_lower
    )

    verified_bonus = 50.0 if is_topic_or_verified else 0.0
    score += verified_bonus

    safe_views = max(1, int(view_count or 1))
    view_bonus = 20.0 * math.log10(safe_views)
    score += view_bonus

    title_lower = (title or "").lower()
    query_lower = (query or "").lower()
    matched_noise: List[str] = []
    penalty = 0.0

    for pattern in ALL_NOISE_PATTERNS:
        if pattern in title_lower and pattern not in query_lower:
            matched_noise.append(pattern)

    if matched_noise:
        # Apply -40 per specification for noise pattern match
        penalty = 40.0 * len(matched_noise)
        score -= penalty

    return {
        "raw_heuristic_score": round(score, 2),
        "verified_channel_bonus": verified_bonus,
        "view_count_bonus": round(view_bonus, 2),
        "noise_penalty": penalty,
        "penalties_applied": matched_noise,
        "is_topic_or_verified": is_topic_or_verified,
    }


class DisambiguationService:
    """
    Audio Stream Disambiguation Engine with Crowd Wisdom Trust Metrics.
    - Simultaneous async querying across Spotify & YouTube Music search endpoints/catalog.
    - Applies specification heuristic trust scoring (+50 verified/Topic channel, +20*log10(views), -40 noise patterns)
      alongside Bayesian Wilson Lower Bound confidence interval for normalized UI display.
    """

    @staticmethod
    def wilson_lower_bound(upvotes: int, downvotes: int, z: float = 1.96) -> float:
        """Compute 95% confidence Wilson score lower bound."""
        n = upvotes + downvotes
        if n <= 0:
            return 0.5
        p_hat = upvotes / n
        z2 = z * z
        numerator = (
            p_hat
            + z2 / (2 * n)
            - z * math.sqrt((p_hat * (1 - p_hat) + z2 / (4 * n)) / n)
        )
        denominator = 1 + z2 / n
        return max(0.0, min(1.0, numerator / denominator))

    @classmethod
    def compute_disambiguation_metrics(
        cls,
        track: Track,
        query: str = "",
        expected_duration_sec: int = 210,
    ) -> Dict[str, Any]:
        """
        Calculate both the Specification Heuristic Trust Score (+50 / +20*log10(views) / -40)
        and normalized [0.05..0.99] composite trust score for the UI badge.
        """
        heuristic = calculate_heuristic_trust_score(
            title=f"{track.title} {track.version_tag}",
            channel_name=track.channel_name or "",
            is_verified_or_topic=bool(track.channel_verified or track.is_official_release),
            view_count=track.view_count or (track.crowd_upvotes * 5000),
            query=query,
        )

        wilson = cls.wilson_lower_bound(track.crowd_upvotes, track.crowd_downvotes)
        completion = max(0.0, min(1.0, track.completion_rate))
        duration_diff = abs(track.duration_seconds - expected_duration_sec)
        duration_fidelity = max(0.0, 1.0 - (duration_diff / 180.0))

        # Normalize heuristic score (typical official master with 5M views is ~50 + 134 = 184)
        normalized_heuristic = max(0.0, min(1.0, heuristic["raw_heuristic_score"] / 195.0))
        composite_score = round(
            max(
                0.05,
                min(
                    0.99,
                    0.55 * normalized_heuristic + 0.30 * wilson + 0.15 * completion,
                ),
            ),
            4,
        )

        if heuristic["raw_heuristic_score"] >= 140 and track.is_official_release:
            badge = "Canonical Studio Master"
        elif heuristic["raw_heuristic_score"] >= 95:
            badge = "Crowd Verified Variant"
        else:
            badge = "Low-Trust / Unverified Stream"

        return {
            "crowd_trust_score": heuristic["raw_heuristic_score"],
            "composite_trust_score": composite_score,
            "verified_channel_bonus": heuristic["verified_channel_bonus"],
            "view_count_bonus": heuristic["view_count_bonus"],
            "noise_penalty": heuristic["noise_penalty"],
            "wilson_lower_bound": round(wilson, 4),
            "completion_rate": round(completion, 4),
            "duration_fidelity": round(duration_fidelity, 4),
            "is_official_release": track.is_official_release,
            "channel_verified": track.channel_verified,
            "view_count": track.view_count,
            "crowd_upvotes": track.crowd_upvotes,
            "crowd_downvotes": track.crowd_downvotes,
            "penalties_applied": heuristic["penalties_applied"],
            "trust_badge": badge,
        }

    @staticmethod
    async def _query_spotify_candidates(search_term: str, limit: int) -> List[Track]:
        async with AsyncSessionLocal() as session:
            stmt = (
                select(Track)
                .join(Artist, Track.artist_id == Artist.id)
                .join(Album, Track.album_id == Album.id)
                .options(selectinload(Track.artist), selectinload(Track.album))
                .where(Track.spotify_id.is_not(None))
            )
            if search_term:
                stmt = stmt.where(
                    or_(
                        Track.title.ilike(search_term),
                        Artist.name.ilike(search_term),
                        Album.title.ilike(search_term),
                        Track.genre.ilike(search_term),
                    )
                )
            res = await session.execute(stmt.limit(limit))
            return list(res.scalars().all())

    @staticmethod
    async def _query_youtube_music_candidates(search_term: str, limit: int) -> List[Track]:
        async with AsyncSessionLocal() as session:
            stmt = (
                select(Track)
                .join(Artist, Track.artist_id == Artist.id)
                .join(Album, Track.album_id == Album.id)
                .options(selectinload(Track.artist), selectinload(Track.album))
                .where(
                    or_(
                        Track.youtube_video_id.is_not(None),
                        Track.platform_links_cache.is_not(None),
                    )
                )
            )
            if search_term:
                stmt = stmt.where(
                    or_(
                        Track.title.ilike(search_term),
                        Artist.name.ilike(search_term),
                        Album.title.ilike(search_term),
                        Track.version_tag.ilike(search_term),
                    )
                )
            res = await session.execute(stmt.limit(limit))
            return list(res.scalars().all())

    @classmethod
    async def disambiguate_search(
        cls,
        db: AsyncSession,
        query: str,
        include_unverified: bool = True,
        limit: int = 60,
    ) -> Dict[str, Any]:
        """
        Query Spotify and YouTube Music search endpoints simultaneously via `asyncio.gather`,
        apply heuristic trust scoring (+50 verified/Topic, +20*log10(views), -40 noise patterns),
        and return the canonical track record with the highest crowd trust score.
        """
        cleaned = query.strip()
        base_token = re.sub(
            r"\b(official|audio|video|live|sped up|slowed|cover|remix|playlist|reaction|karaoke)\b",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        search_term = f"%{base_token or cleaned}%" if cleaned else ""

        # Query Spotify and YouTube Music candidate pools simultaneously
        spotify_pool, yt_pool = await asyncio.gather(
            cls._query_spotify_candidates(search_term, limit * 2),
            cls._query_youtube_music_candidates(search_term, limit * 2),
        )

        # Merge unique tracks by UUID
        merged_by_id: Dict[uuid.UUID, Track] = {}
        for t in spotify_pool + yt_pool:
            if not include_unverified and not t.is_official_release:
                continue
            merged_by_id[t.id] = t

        tracks = list(merged_by_id.values())
        official_durations = [t.duration_seconds for t in tracks if t.is_official_release]
        reference_duration = (
            int(sum(official_durations) / len(official_durations))
            if official_durations
            else 210
        )

        ranked_items: List[Dict[str, Any]] = []
        for t in tracks:
            metrics = cls.compute_disambiguation_metrics(
                track=t,
                query=cleaned,
                expected_duration_sec=reference_duration,
            )
            ranked_items.append(
                {
                    "track_id": str(t.id),
                    "title": t.title,
                    "artist_name": t.artist.name if t.artist else "Unknown Artist",
                    "album_title": t.album.title if t.album else "Unknown Album",
                    "genre": t.genre,
                    "subgenre": t.subgenre,
                    "version_tag": t.version_tag,
                    "channel_name": t.channel_name,
                    "view_count": t.view_count,
                    "duration_seconds": t.duration_seconds,
                    "chorus_start_sec": t.chorus_start_sec,
                    "isrc": t.isrc,
                    "cover_url": t.cover_url or (t.album.cover_url if t.album else None),
                    "spotify_id": t.spotify_id,
                    "youtube_video_id": t.youtube_video_id,
                    "crowd_trust_score": metrics["crowd_trust_score"],
                    "trust_metrics": metrics,
                }
            )

        ranked_items.sort(
            key=lambda item: item["trust_metrics"]["crowd_trust_score"],
            reverse=True,
        )
        sliced = ranked_items[:limit]

        return {
            "query": query,
            "total_candidates": len(sliced),
            "canonical_stream": sliced[0] if sliced else None,
            "alternative_streams": sliced[1:] if len(sliced) > 1 else [],
            "all_ranked": sliced,
        }

    @classmethod
    async def record_crowd_vote(
        cls,
        db: AsyncSession,
        track_id: uuid.UUID,
        vote_type: str,  # "upvote" | "downvote" | "cancel" | "complete_15s"
        previous_vote: Optional[str] = None,  # "upvote" | "downvote" | None
    ) -> Dict[str, Any]:
        """
        Update crowd trust counters in real time when listeners validate, flag, or unvote a stream.
        Supports:
        - Mutually exclusive upvote/downvote selection per user.
        - Canceling (`vote_type == 'cancel'`) an existing upvote or downvote back to neutral (None),
          cleanly rolling back the user's previous counter delta!
        - Repeating the exact same vote_type is idempotent.
        """
        result = await db.execute(
            select(Track)
            .options(selectinload(Track.artist), selectinload(Track.album))
            .where(Track.id == track_id)
        )
        track = result.scalar_one_or_none()
        if not track:
            raise ValueError(f"Track {track_id} not found")

        resulting_user_vote: Optional[str] = previous_vote

        if vote_type == "cancel":
            if previous_vote == "upvote":
                track.crowd_upvotes = max(0, track.crowd_upvotes - 1)
                track.view_count = max(1, track.view_count - 25_000)
            elif previous_vote == "downvote":
                track.crowd_downvotes = max(0, track.crowd_downvotes - 1)
            resulting_user_vote = None

        elif vote_type in ("upvote", "downvote"):
            if previous_vote == vote_type:
                metrics = cls.compute_disambiguation_metrics(track)
                return {
                    "track_id": str(track.id),
                    "title": track.title,
                    "version_tag": track.version_tag,
                    "user_vote": vote_type,
                    "updated_trust_metrics": metrics,
                }

            # Roll back opposite vote if user is switching sides
            if previous_vote == "upvote":
                track.crowd_upvotes = max(0, track.crowd_upvotes - 1)
                track.view_count = max(1, track.view_count - 25_000)
            elif previous_vote == "downvote":
                track.crowd_downvotes = max(0, track.crowd_downvotes - 1)

            if vote_type == "upvote":
                track.crowd_upvotes += 1
                track.view_count += 25_000
            else:
                track.crowd_downvotes += 1
            resulting_user_vote = vote_type

        elif vote_type == "complete_15s":
            track.crowd_upvotes += 1
            track.view_count += 10_000
            track.completion_rate = min(0.99, round(track.completion_rate * 0.95 + 0.05, 4))

        metrics = cls.compute_disambiguation_metrics(track)
        track.crowd_trust_score = metrics["crowd_trust_score"]
        await db.commit()
        await db.refresh(track)

        return {
            "track_id": str(track.id),
            "title": track.title,
            "version_tag": track.version_tag,
            "user_vote": resulting_user_vote,
            "updated_trust_metrics": metrics,
        }
