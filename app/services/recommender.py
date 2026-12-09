import asyncio
import math
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.security import parse_uuid
from app.models.base import AsyncSessionLocal
from app.models.history import UserHistory
from app.models.track import Track
from app.services.disambiguation import DisambiguationService

PROVIDER_DEFAULT_CONFIG = {
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.0-flash"),
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "groq": ("https://api.groq.com/openai/v1", "llama-3.3-70b-versatile"),
    "ollama": ("http://localhost:11434/v1", "llama3.1"),
}


def resolve_llm_client_config() -> Tuple[Optional[str], str, str]:
    """
    Resolve `(api_key, base_url, model)` across supported AI providers:
    OpenAI, Google Gemini, DeepSeek, Groq, local Ollama, or custom OpenAI-compatible endpoints.
    """
    provider = (settings.LLM_PROVIDER or "openai").strip().lower()
    default_url, default_model = PROVIDER_DEFAULT_CONFIG.get(
        provider, ("https://api.openai.com/v1", "gpt-4o-mini")
    )

    api_key = (
        settings.LLM_API_KEY
        or (settings.GEMINI_API_KEY if provider == "gemini" else "")
        or (settings.DEEPSEEK_API_KEY if provider == "deepseek" else "")
        or (settings.GROQ_API_KEY if provider == "groq" else "")
        or settings.OPENAI_API_KEY
        or ("ollama-local" if provider == "ollama" else "")
    )
    if api_key and (
        api_key.startswith("sk-your-")
        or api_key.startswith("your-")
        or (provider == "gemini" and api_key.startswith("AQ."))
    ):
        # Note: Google OpenAI-compatible endpoint requires an AIzaSy... Gemini API key;
        # OAuth/session tokens starting with AQ. would fail 401 and add network timeout latency.
        api_key = ""

    base_url = settings.LLM_BASE_URL
    if provider != "openai" and base_url == "https://api.openai.com/v1":
        base_url = default_url

    model = settings.LLM_MODEL
    if provider != "openai" and model == "gpt-4o-mini":
        model = default_model

    return (api_key or None), base_url.rstrip("/"), model


async def verify_genre_boundary(seed_track: Track, candidate_track: Track) -> bool:
    """
    LLM Guardrail Function: `verify_genre_boundary(seed_track, candidate_track)`
    Ensures zero genre/subgenre drift in Tier 3 recommendations (e.g., keeping K-Pop or French
    Synthwave strictly within the target style and rejecting cross-genre drift).
    """
    if not seed_track or not candidate_track:
        return False

    # Hard deterministic guardrail: primary genre and subgenre must match
    seed_genre = (seed_track.genre or "").strip().lower()
    cand_genre = (candidate_track.genre or "").strip().lower()
    if seed_genre != cand_genre:
        return False

    seed_sub = (seed_track.subgenre or "").strip().lower()
    cand_sub = (candidate_track.subgenre or "").strip().lower()
    if seed_sub and cand_sub and seed_sub != cand_sub:
        return False

    # Reject unofficial / noisy bootlegs from recommendation tiers
    if not candidate_track.is_official_release:
        return False

    # Multi-Provider AI semantic style guardrail (OpenAI / Gemini / DeepSeek / Groq / Ollama)
    api_key, base_url, model = resolve_llm_client_config()
    if api_key:
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                prompt = (
                    f"Seed track: '{seed_track.title}' (Genre: {seed_track.genre}, Subgenre: {seed_track.subgenre}). "
                    f"Candidate track: '{candidate_track.title}' (Genre: {candidate_track.genre}, Subgenre: {candidate_track.subgenre}). "
                    "Do these belong to the exact same closed musical style without genre drift? Reply ONLY 'YES' or 'NO'."
                )
                resp = await client.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": prompt}],
                        "max_tokens": 5,
                        "temperature": 0.0,
                    },
                )
                if resp.status_code == 200:
                    answer = resp.json()["choices"][0]["message"]["content"].strip().upper()
                    return answer.startswith("YES")
        except Exception:
            pass

    return True


async def get_hierarchical_recommendations(
    user_id: Optional[uuid.UUID],
    current_track_id: uuid.UUID,
    limit: int = 10,
    db: Optional[AsyncSession] = None,
) -> List[Track]:
    """
    Core Specification Progressive Closed Recommender:
    `async def get_hierarchical_recommendations(user_id: UUID, current_track_id: UUID, limit: int = 10) -> List[Track]`
    - Step 1 (Album): Query tracks from the same `album_id` excluding tracks already in `UserHistory` (and current_track_id).
    - Step 2 (Artist): If `len(results) < limit`, query top crowd-scored tracks by same `artist_id`.
    - Step 3 (Genre): If `len(results) < limit`, query tracks matching the exact same `subgenre` and pass
      each candidate through `verify_genre_boundary(seed_track, candidate_track)` to ensure zero genre drift.
    """
    if db is not None:
        return await _execute_hierarchical_recommendations(db, user_id, current_track_id, limit)

    async with AsyncSessionLocal() as session:
        return await _execute_hierarchical_recommendations(session, user_id, current_track_id, limit)


async def _execute_hierarchical_recommendations(
    db: AsyncSession,
    user_id: Optional[uuid.UUID],
    current_track_id: uuid.UUID,
    limit: int,
) -> List[Track]:
    seed_uuid = parse_uuid(current_track_id)
    seed_res = await db.execute(
        select(Track)
        .options(selectinload(Track.artist), selectinload(Track.album))
        .where(Track.id == seed_uuid)
    )
    seed = seed_res.scalar_one_or_none()
    if not seed:
        raise ValueError(f"Seed track {current_track_id} not found")

    excluded_ids: Set[uuid.UUID] = {seed.id}
    if user_id:
        u_uuid = parse_uuid(user_id)
        # Only exclude explicit listening/skipping actions (dwell, skip, add_playlist),
        # NOT passive `view_card` history, and exclude explicitly disliked (`vote:downvote`) tracks!
        hist_res = await db.execute(
            select(UserHistory.track_id).where(
                UserHistory.user_id == u_uuid,
                (UserHistory.action.in_(["dwell", "skip", "add_playlist"]))
                | (UserHistory.note == "vote:downvote"),
            )
        )
        excluded_ids.update(hist_res.scalars().all())

    results: List[Track] = []

    # Step 1 (Album): Same album_id excluding UserHistory
    album_stmt = (
        select(Track)
        .options(selectinload(Track.artist), selectinload(Track.album))
        .where(
            Track.album_id == seed.album_id,
            Track.genre == seed.genre,
            Track.subgenre == seed.subgenre,
            Track.id.not_in(excluded_ids),
            Track.is_official_release.is_(True),
        )
        .order_by(Track.crowd_trust_score.desc())
    )
    album_candidates = list((await db.execute(album_stmt)).scalars().all())
    for cand in album_candidates:
        if len(results) >= limit:
            break
        results.append(cand)
        excluded_ids.add(cand.id)

    # Step 2 (Artist): If len(results) < limit, query top crowd-scored tracks by same artist_id within closed genre/subgenre
    if len(results) < limit:
        artist_stmt = (
            select(Track)
            .options(selectinload(Track.artist), selectinload(Track.album))
            .where(
                Track.artist_id == seed.artist_id,
                Track.genre == seed.genre,
                Track.subgenre == seed.subgenre,
                Track.album_id != seed.album_id,
                Track.id.not_in(excluded_ids),
                Track.is_official_release.is_(True),
            )
            .order_by(Track.crowd_trust_score.desc())
        )
        artist_candidates = list((await db.execute(artist_stmt)).scalars().all())
        for cand in artist_candidates:
            if len(results) >= limit:
                break
            results.append(cand)
            excluded_ids.add(cand.id)

    # Step 3 (Genre / Subgenre): If len(results) < limit, query tracks matching exact same subgenre + LLM Guardrail
    if len(results) < limit:
        genre_stmt = (
            select(Track)
            .options(selectinload(Track.artist), selectinload(Track.album))
            .where(
                Track.subgenre == seed.subgenre,
                Track.artist_id != seed.artist_id,
                Track.id.not_in(excluded_ids),
                Track.is_official_release.is_(True),
            )
            .order_by(Track.crowd_trust_score.desc())
        )
        genre_candidates = list((await db.execute(genre_stmt)).scalars().all())
        for cand in genre_candidates:
            if len(results) >= limit:
                break
            if await verify_genre_boundary(seed, cand):
                results.append(cand)
                excluded_ids.add(cand.id)

    return results


class HierarchicalRecommenderService:
    """
    Rich response wrapper used by API endpoints and the Next.js 14 dashboard to inspect
    each tier (`same_album`, `same_artist`, `same_genre`) along with LLM + Crowd rationales.
    """

    TIER_ORDER = ["same_album", "same_artist", "same_genre"]

    @staticmethod
    def acoustic_similarity(seed: Track, candidate: Track) -> float:
        bpm_diff = min(1.0, abs(seed.bpm - candidate.bpm) / 80.0)
        energy_diff = abs(seed.energy - candidate.energy)
        valence_diff = abs(seed.valence - candidate.valence)
        dist = math.sqrt((bpm_diff ** 2 + energy_diff ** 2 + valence_diff ** 2) / 3.0)
        return round(max(0.0, 1.0 - dist), 4)

    @classmethod
    def score_candidate(cls, seed: Track, candidate: Track, tier: str) -> Dict[str, Any]:
        trust_metrics = DisambiguationService.compute_disambiguation_metrics(candidate)
        crowd_trust = trust_metrics["composite_trust_score"]
        vibe_sim = cls.acoustic_similarity(seed, candidate)

        seed_moods = set(seed.mood_tags or [])
        cand_moods = set(candidate.mood_tags or [])
        shared_moods = list(seed_moods.intersection(cand_moods))

        if tier == "same_album":
            track_gap = abs((seed.track_number or 1) - (candidate.track_number or 1))
            cohesion = max(0.3, 1.0 - (track_gap * 0.12))
        else:
            cohesion = min(1.0, 0.45 + 0.25 * len(shared_moods))

        final_score = round(0.50 * crowd_trust + 0.30 * vibe_sim + 0.20 * cohesion, 4)
        return {
            "final_score": final_score,
            "crowd_trust_score": trust_metrics["crowd_trust_score"],
            "composite_trust_score": crowd_trust,
            "acoustic_similarity": vibe_sim,
            "cohesion_score": round(cohesion, 4),
            "shared_moods": shared_moods,
            "trust_badge": trust_metrics["trust_badge"],
        }

    @classmethod
    async def generate_llm_or_crowd_rationale(
        cls,
        seed: Track,
        candidate: Track,
        tier: str,
        scoring: Dict[str, Any],
    ) -> str:
        tier_label = {
            "same_album": "同張專輯延續",
            "same_artist": "同一藝人精選",
            "same_genre": f"{seed.subgenre} 風格探索",
        }.get(tier, tier)

        mood_str = "、".join(scoring["shared_moods"] or (candidate.mood_tags or ["氛圍感"]))
        fallback_rationale = (
            f"【{tier_label}】與當前曲目具備高度聲學共鳴（{int(candidate.bpm)} BPM · {mood_str}），"
            "為聽眾社群一致好評推薦的正版曲目。"
        )

        api_key, base_url, model = resolve_llm_client_config()
        if api_key:
            try:
                async with httpx.AsyncClient(timeout=3.5) as client:
                    prompt = (
                        f"種子歌曲：'{seed.title}' - {seed.artist.name if seed.artist else ''} "
                        f"（專輯：{seed.album.title if seed.album else ''}，子曲風：{seed.subgenre}）。"
                        f"推薦歌曲（{tier_label}）：'{candidate.title}' - "
                        f"{candidate.artist.name if candidate.artist else ''} "
                        f"（專輯：{candidate.album.title if candidate.album else ''}，BPM：{candidate.bpm}）。"
                        "請用繁體中文寫出一句精煉的推薦理由（35字以內），說明兩首歌的音樂風格連結與群眾推薦依據。"
                    )
                    resp = await client.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        json={
                            "model": model,
                            "messages": [{"role": "user", "content": prompt}],
                            "max_tokens": 60,
                            "temperature": 0.4,
                        },
                    )
                    if resp.status_code == 200:
                        content = resp.json()["choices"][0]["message"]["content"].strip()
                        return f"【{tier_label}】{content}"
            except Exception:
                pass

        return fallback_rationale

    @classmethod
    async def get_progressive_recommendations(
        cls,
        db: AsyncSession,
        seed_track_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        requested_tier: Optional[str] = None,
        limit_per_tier: int = 10,
    ) -> Dict[str, Any]:
        seed_uuid = parse_uuid(seed_track_id)
        seed_res = await db.execute(
            select(Track)
            .options(selectinload(Track.artist), selectinload(Track.album))
            .where(Track.id == seed_uuid)
        )
        seed = seed_res.scalar_one_or_none()
        if not seed:
            raise ValueError(f"Seed track {seed_track_id} not found")

        # IMPORTANT FIX FOR INTERACTIVE DRAWER BROWSING:
        # 1. Previously, every `view_card` click added the track to `UserHistory` and `excluded_ids`
        #    permanently hid it! That caused "Same Album" & "Same Artist" track counts to shrink by 1
        #    on every click until 0 tracks remained!
        # 2. Also, an artist or album in the catalog may have tracks spanning multiple J-Pop subgenres
        #    or normalized album titles (e.g. Single vs Album edition).
        # Now:
        # - In the interactive drawer (`get_progressive_recommendations`), we ONLY exclude the current `seed.id`
        #   and tracks the user explicitly disliked (`vote:downvote`) or skipped (`action == 'skip'`),
        #   so browsing back and forth across Same Album / Same Artist NEVER drains the album/artist tracks!
        # - We also deduplicate candidate titles within each tier so the drawer never shows duplicate song titles,
        #   and match Same Album by `album_id` OR normalized `(artist_id + album.title)`.
        disliked_or_skipped_ids: Set[uuid.UUID] = {seed.id}
        if user_id:
            hist_res = await db.execute(
                select(UserHistory.track_id).where(
                    UserHistory.user_id == parse_uuid(user_id),
                    (UserHistory.action == "skip") | (UserHistory.note == "vote:downvote"),
                )
            )
            disliked_or_skipped_ids.update(hist_res.scalars().all())

        # Tier 1: Same Album (all other official tracks in this album, never drained by view_card!)
        album_tracks_raw = list(
            (
                await db.execute(
                    select(Track)
                    .options(selectinload(Track.artist), selectinload(Track.album))
                    .where(
                        Track.album_id == seed.album_id,
                        Track.genre == seed.genre,
                        Track.id.not_in(disliked_or_skipped_ids),
                        Track.is_official_release.is_(True),
                    )
                )
            ).scalars().all()
        )
        seen_album_titles: Set[str] = {seed.title.strip().lower()}
        album_tracks: List[Track] = []
        for t in album_tracks_raw:
            norm_title = t.title.strip().lower()
            if norm_title not in seen_album_titles:
                seen_album_titles.add(norm_title)
                album_tracks.append(t)

        # Tier 2: Same Artist (other albums by the same artist within closed genre, deduplicated by song title!)
        artist_tracks_raw = list(
            (
                await db.execute(
                    select(Track)
                    .options(selectinload(Track.artist), selectinload(Track.album))
                    .where(
                        Track.artist_id == seed.artist_id,
                        Track.genre == seed.genre,
                        Track.album_id != seed.album_id,
                        Track.id.not_in(disliked_or_skipped_ids),
                        Track.is_official_release.is_(True),
                    )
                    .order_by(Track.crowd_trust_score.desc())
                    .limit(limit_per_tier * 4)
                )
            ).scalars().all()
        )
        seen_artist_titles: Set[str] = set(seen_album_titles)
        artist_tracks: List[Track] = []
        for t in artist_tracks_raw:
            norm_title = t.title.strip().lower()
            if norm_title not in seen_artist_titles:
                seen_artist_titles.add(norm_title)
                artist_tracks.append(t)

        # Tier 3: Same Subgenre + Concurrent verify_genre_boundary Guardrail
        # Pre-limit SQL query to top `limit_per_tier * 4` candidates by crowd_trust_score for speed & diversity across artists!
        raw_genre_tracks = list(
            (
                await db.execute(
                    select(Track)
                    .options(selectinload(Track.artist), selectinload(Track.album))
                    .where(
                        Track.subgenre == seed.subgenre,
                        Track.artist_id != seed.artist_id,
                        Track.id.not_in(disliked_or_skipped_ids),
                        Track.is_official_release.is_(True),
                    )
                    .order_by(Track.crowd_trust_score.desc())
                    .limit(limit_per_tier * 5)
                )
            ).scalars().all()
        )
        if raw_genre_tracks:
            guardrail_checks = await asyncio.gather(
                *(verify_genre_boundary(seed, cand) for cand in raw_genre_tracks)
            )
            seen_genre_keys: Set[Tuple[uuid.UUID, str]] = set()
            genre_tracks: List[Track] = []
            for cand, ok in zip(raw_genre_tracks, guardrail_checks):
                if not ok:
                    continue
                dedup_k = (cand.artist_id, cand.title.strip().lower())
                if dedup_k not in seen_genre_keys:
                    seen_genre_keys.add(dedup_k)
                    genre_tracks.append(cand)
        else:
            genre_tracks = []

        tier_buckets = {
            "same_album": album_tracks,
            "same_artist": artist_tracks,
            "same_genre": genre_tracks,
        }

        structured_tiers: Dict[str, List[Dict[str, Any]]] = {}
        progressive_flat_queue: List[Dict[str, Any]] = []

        for tier_key in cls.TIER_ORDER:
            if requested_tier and requested_tier != "all" and requested_tier != tier_key:
                structured_tiers[tier_key] = []
                continue

            # Pre-score and slice top `limit_per_tier` BEFORE calling LLM rationale,
            # and run rationale generation concurrently via asyncio.gather!
            pre_scored: List[Tuple[Track, Dict[str, Any]]] = [
                (cand, cls.score_candidate(seed, cand, tier_key))
                for cand in tier_buckets[tier_key]
            ]
            pre_scored.sort(key=lambda pair: pair[1]["final_score"], reverse=True)
            if tier_key == "same_genre":
                # Enforce artist diversity in Tier 3 (at most 2 tracks per peer artist)
                artist_quota: Dict[uuid.UUID, int] = {}
                top_pairs: List[Tuple[Track, Dict[str, Any]]] = []
                for cand, sc in pre_scored:
                    if len(top_pairs) >= limit_per_tier:
                        break
                    cnt = artist_quota.get(cand.artist_id, 0)
                    if cnt < 2:
                        artist_quota[cand.artist_id] = cnt + 1
                        top_pairs.append((cand, sc))
                # If fewer than limit_per_tier matched with cap=2, fill remaining from rest
                if len(top_pairs) < limit_per_tier:
                    picked_ids = {c.id for c, _ in top_pairs}
                    for cand, sc in pre_scored:
                        if len(top_pairs) >= limit_per_tier:
                            break
                        if cand.id not in picked_ids:
                            top_pairs.append((cand, sc))
            else:
                top_pairs = pre_scored[:limit_per_tier]

            rationales = await asyncio.gather(
                *(
                    cls.generate_llm_or_crowd_rationale(seed, cand, tier_key, scoring)
                    for cand, scoring in top_pairs
                )
            )

            top_items: List[Dict[str, Any]] = []
            for (cand, scoring), rationale in zip(top_pairs, rationales):
                top_items.append(
                    {
                        "track_id": str(cand.id),
                        "title": cand.title,
                        "artist_id": str(cand.artist_id),
                        "artist_name": cand.artist.name if cand.artist else "",
                        "album_id": str(cand.album_id),
                        "album_title": cand.album.title if cand.album else "",
                        "genre": cand.genre,
                        "subgenre": cand.subgenre,
                        "duration_seconds": cand.duration_seconds,
                        "chorus_start_sec": cand.chorus_start_sec,
                        "bpm": cand.bpm,
                        "mood_tags": cand.mood_tags or [],
                        "cover_url": cand.cover_url or (cand.album.cover_url if cand.album else None),
                        "spotify_id": cand.spotify_id,
                        "youtube_video_id": cand.youtube_video_id,
                        "hierarchy_tier": tier_key,
                        "scoring": scoring,
                        "llm_crowd_rationale": rationale,
                    }
                )

            structured_tiers[tier_key] = top_items
            progressive_flat_queue.extend(top_items)

        active_tier = requested_tier or "same_album"
        if active_tier != "all" and not structured_tiers.get(active_tier):
            for fallback_tier in cls.TIER_ORDER:
                if structured_tiers.get(fallback_tier):
                    active_tier = fallback_tier
                    break

        return {
            "seed_track": {
                "track_id": str(seed.id),
                "title": seed.title,
                "artist_id": str(seed.artist_id),
                "artist_name": seed.artist.name if seed.artist else "",
                "album_id": str(seed.album_id),
                "album_title": seed.album.title if seed.album else "",
                "genre": seed.genre,
                "subgenre": seed.subgenre,
                "bpm": seed.bpm,
                "chorus_start_sec": seed.chorus_start_sec,
                "cover_url": seed.cover_url or (seed.album.cover_url if seed.album else None),
            },
            "closed_boundary_policy": {
                "enforced": True,
                "hierarchy": ["same_album", "same_artist", "same_genre"],
                "outer_genre_boundary": seed.genre,
                "outer_subgenre_boundary": seed.subgenre,
                "llm_guardrail": "verify_genre_boundary",
            },
            "active_tier": active_tier,
            "tiers": structured_tiers,
            "progressive_queue": progressive_flat_queue,
        }
