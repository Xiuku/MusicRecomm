import asyncio
import json
import logging
import math
import time
import uuid
from collections import OrderedDict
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

logger = logging.getLogger("uvicorn.error")

PROVIDER_DEFAULT_CONFIG = {
    "gemini_decision": (
        "https://generativelanguage.googleapis.com/v1beta/decisions",
        "gemini-decision-2",
    ),
    "gemini": (
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini-2.0-flash",
    ),
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "groq": ("https://api.groq.com/openai/v1", "llama-3.3-70b-versatile"),
    "ollama": ("http://localhost:11434/v1", "llama3.1"),
}

# Structured `choice` criteria evaluated in the same zero-output-token prefill pass by `gemini-decision-2`
RATIONALE_CHOICE_CRITERIA: Dict[str, str] = {
    "groove_bpm": "Strong tempo, BPM pacing, and chorus rhythmic groove alignment between the two tracks.",
    "arrangement_texture": "Shared instrumental arrangement, synth/production palette, and sonic texture.",
    "melodic_mood": "Cohesive melodic contour, harmonic warmth, and emotional mood resonance.",
    "dynamic_energy": "Matching high-energy dynamic drive, uplifting momentum, and performance intensity.",
    "creator_lineage": "Closely aligned album narrative, creator artistry, or era-defining stylistic lineage.",
    "crowd_acclaim": "Canonical high-trust community favorite representing the purest essence of this subgenre.",
}

# Shared Keep-Alive HTTP/1.1 & HTTP/2 Pool + L1/L2 Decision Cache + Singleflight Concurrency Controls
_SHARED_LLM_CLIENT: Optional[httpx.AsyncClient] = None
_SHARED_CLIENT_LOOP: Optional[asyncio.AbstractEventLoop] = None

_L1_DECISION_CACHE_MAX = 2000
_L1_DECISION_CACHE: "OrderedDict[str, Tuple[float, Dict[str, Dict[str, Any]]]]" = OrderedDict()
_REDIS_DECISION_BACKOFF_UNTIL: float = 0.0
_DECISION_API_BACKOFF_UNTIL: float = 0.0

_INFLIGHT_SEED_LOCKS: Dict[str, asyncio.Lock] = {}
_DECISION_SEMAPHORE: Optional[asyncio.Semaphore] = None
_DECISION_SEMAPHORE_LOOP: Optional[asyncio.AbstractEventLoop] = None


def get_shared_llm_http_client() -> httpx.AsyncClient:
    """
    Return a process-wide shared `httpx.AsyncClient` with persistent TCP/TLS keep-alive pooling
    so high-traffic recommendation requests never pay repeated TLS handshake overhead.
    """
    global _SHARED_LLM_CLIENT, _SHARED_CLIENT_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if (
        _SHARED_LLM_CLIENT is None
        or _SHARED_LLM_CLIENT.is_closed
        or (_SHARED_CLIENT_LOOP is not None and current_loop is not _SHARED_CLIENT_LOOP)
    ):
        _SHARED_LLM_CLIENT = httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=64,
                max_keepalive_connections=24,
                keepalive_expiry=60.0,
            ),
            timeout=httpx.Timeout(connect=1.5, read=2.5, write=1.5, pool=1.5),
        )
        _SHARED_CLIENT_LOOP = current_loop
    return _SHARED_LLM_CLIENT


async def close_shared_llm_http_client() -> None:
    """Cleanly close the shared HTTP connection pool during FastAPI lifespan shutdown."""
    global _SHARED_LLM_CLIENT, _SHARED_CLIENT_LOOP
    if _SHARED_LLM_CLIENT is not None and not _SHARED_LLM_CLIENT.is_closed:
        await _SHARED_LLM_CLIENT.aclose()
    _SHARED_LLM_CLIENT = None
    _SHARED_CLIENT_LOOP = None


def _get_decision_semaphore() -> asyncio.Semaphore:
    global _DECISION_SEMAPHORE, _DECISION_SEMAPHORE_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if _DECISION_SEMAPHORE is None or _DECISION_SEMAPHORE_LOOP is not current_loop:
        cap = max(1, int(settings.DECISION_MAX_CONCURRENT_REQUESTS))
        _DECISION_SEMAPHORE = asyncio.Semaphore(cap)
        _DECISION_SEMAPHORE_LOOP = current_loop
    return _DECISION_SEMAPHORE


def resolve_llm_client_config() -> Tuple[Optional[str], str, str, str]:
    """
    Resolve `(api_key, endpoint_or_base_url, model, provider)`:
    Defaults to `gemini_decision` (`POST https://generativelanguage.googleapis.com/v1beta/decisions`
    with model `gemini-decision-2`).
    """
    provider = (settings.LLM_PROVIDER or "gemini_decision").strip().lower()
    default_url, default_model = PROVIDER_DEFAULT_CONFIG.get(
        provider,
        (
            settings.GEMINI_DECISIONS_API_URL,
            "gemini-decision-2",
        ),
    )

    if provider in ("gemini_decision", "decision2", "gemini-decision-2"):
        provider = "gemini_decision"
        api_key = (settings.GEMINI_API_KEY or settings.LLM_API_KEY or "").strip()
        # Google AI Studio API keys start with `AIza`; reject placeholders or OAuth session tokens (`AQ.`)
        if (
            not api_key
            or api_key.startswith("your-")
            or api_key.startswith("CHANGE_ME")
            or api_key.startswith("AQ.")
        ):
            api_key = ""
        endpoint = (settings.GEMINI_DECISIONS_API_URL or default_url).strip().rstrip("/")
        model = (settings.LLM_MODEL or "gemini-decision-2").strip()
        if model in ("gpt-4o-mini", "gemini-2.0-flash", ""):
            model = "gemini-decision-2"
        return (api_key or None), endpoint, model, provider

    api_key = (
        settings.LLM_API_KEY
        or (settings.GEMINI_API_KEY if provider == "gemini" else "")
        or (settings.DEEPSEEK_API_KEY if provider == "deepseek" else "")
        or (settings.GROQ_API_KEY if provider == "groq" else "")
        or settings.OPENAI_API_KEY
        or ("ollama-local" if provider == "ollama" else "")
    ).strip()

    if api_key and (
        api_key.startswith("sk-your-")
        or api_key.startswith("your-")
        or api_key.startswith("CHANGE_ME")
        or (provider == "gemini" and api_key.startswith("AQ."))
    ):
        api_key = ""

    base_url = settings.LLM_BASE_URL
    if provider != "openai" and base_url == "https://api.openai.com/v1":
        base_url = default_url

    model = settings.LLM_MODEL
    if provider != "openai" and model in ("gpt-4o-mini", "gemini-decision-2"):
        model = default_model

    return (api_key or None), base_url.rstrip("/"), model, provider


async def _get_cached_seed_decisions(seed_id_str: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """Read batch Decision 2 results from L1 LRU memory cache or L2 Redis cache."""
    global _REDIS_DECISION_BACKOFF_UNTIL
    cache_key = f"decision2:v1:{seed_id_str}"
    now_m = time.monotonic()

    cached_l1 = _L1_DECISION_CACHE.get(cache_key)
    if cached_l1 is not None:
        exp_ts, payload = cached_l1
        if now_m < exp_ts:
            _L1_DECISION_CACHE.move_to_end(cache_key)
            return payload
        _L1_DECISION_CACHE.pop(cache_key, None)

    if now_m < _REDIS_DECISION_BACKOFF_UNTIL:
        return None

    try:
        import redis.asyncio as aioredis  # type: ignore

        r_client = aioredis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=0.15,
            socket_timeout=0.15,
        )
        raw = await r_client.get(cache_key)
        await r_client.aclose()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                _store_l1_decision_cache(cache_key, parsed)
                return parsed
    except Exception:
        _REDIS_DECISION_BACKOFF_UNTIL = now_m + 60.0

    return None


def _store_l1_decision_cache(cache_key: str, payload: Dict[str, Dict[str, Any]]) -> None:
    ttl = max(60, int(settings.DECISION_CACHE_TTL_SECONDS))
    _L1_DECISION_CACHE[cache_key] = (time.monotonic() + ttl, payload)
    _L1_DECISION_CACHE.move_to_end(cache_key)
    while len(_L1_DECISION_CACHE) > _L1_DECISION_CACHE_MAX:
        _L1_DECISION_CACHE.popitem(last=False)


async def _set_cached_seed_decisions(
    seed_id_str: str,
    payload: Dict[str, Dict[str, Any]],
) -> None:
    """Persist batch Decision 2 results into L1 LRU memory cache and L2 Redis cache."""
    global _REDIS_DECISION_BACKOFF_UNTIL
    cache_key = f"decision2:v1:{seed_id_str}"
    _store_l1_decision_cache(cache_key, payload)

    now_m = time.monotonic()
    if now_m < _REDIS_DECISION_BACKOFF_UNTIL:
        return

    ttl = max(60, int(settings.DECISION_CACHE_TTL_SECONDS))
    try:
        import redis.asyncio as aioredis  # type: ignore

        r_client = aioredis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=0.15,
            socket_timeout=0.15,
        )
        await r_client.set(cache_key, json.dumps(payload), ex=ttl)
        await r_client.aclose()
    except Exception:
        _REDIS_DECISION_BACKOFF_UNTIL = now_m + 60.0


def clear_decision_cache() -> None:
    """Clear L1 decision cache (useful for deterministic testing or cache resets)."""
    _L1_DECISION_CACHE.clear()


def _select_deterministic_angle(
    seed: Track,
    candidate: Track,
    tier: str,
    scoring: Dict[str, Any],
) -> str:
    """Deterministic fallback angle selector when API key is unset or circuit-breaker is active."""
    if tier == "same_album":
        return "creator_lineage"
    bpm_gap = abs((seed.bpm or 120.0) - (candidate.bpm or 120.0))
    if bpm_gap <= 8.0:
        return "groove_bpm"
    if (candidate.energy or 0.7) >= 0.78 and (seed.energy or 0.7) >= 0.75:
        return "dynamic_energy"
    if scoring.get("shared_moods"):
        return "melodic_mood"
    if scoring.get("composite_trust_score", 0.0) >= 0.82:
        return "crowd_acclaim"
    return "arrangement_texture"


def render_traditional_chinese_rationale(
    seed: Track,
    candidate: Track,
    tier: str,
    scoring: Dict[str, Any],
    angle_key: Optional[str] = None,
) -> str:
    """
    Zero-output-token Traditional Chinese rationale renderer:
    Combines Gemini Decision 2's structured `choice` resonance angle (`angle_key`) with
    live track BPM, mood tags, and crowd trust metrics.
    """
    tier_label = {
        "same_album": "同張專輯延續",
        "same_artist": "同一藝人精選",
        "same_genre": f"{seed.subgenre} 風格探索",
    }.get(tier, tier)

    mood_str = "、".join((scoring.get("shared_moods") or candidate.mood_tags or ["細膩氛圍"])[:2])
    bpm_int = int(round(candidate.bpm or 120))
    chosen = angle_key if angle_key in RATIONALE_CHOICE_CRITERIA else _select_deterministic_angle(
        seed, candidate, tier, scoring
    )

    templates = {
        "groove_bpm": (
            f"【{tier_label}】副歌律動與節拍推進高度契合（{bpm_int} BPM · {mood_str}），"
            "銜接試聽流暢自然。"
        ),
        "arrangement_texture": (
            f"【{tier_label}】共享相近的編曲音色與聲場層次（{bpm_int} BPM · {mood_str}），"
            "延續一致的曲風美學。"
        ),
        "melodic_mood": (
            f"【{tier_label}】旋律線條與情緒張力緊密呼應（{mood_str} · {bpm_int} BPM），"
            "深受同好聽眾青睞。"
        ),
        "dynamic_energy": (
            f"【{tier_label}】具備同等飽滿的動態能量與爆發力（{bpm_int} BPM · {mood_str}），"
            "社群完聽表現亮眼。"
        ),
        "creator_lineage": (
            f"【{tier_label}】承襲同一創作脈絡與專輯敘事氛圍（{bpm_int} BPM · {mood_str}），"
            "為必聽正版收錄曲。"
        ),
        "crowd_acclaim": (
            f"【{tier_label}】與當前曲目具備高度聲學共鳴（{bpm_int} BPM · {mood_str}），"
            "為聽眾社群一致好評推薦的正版曲目。"
        ),
    }
    return templates.get(chosen, templates["crowd_acclaim"])


async def evaluate_candidates_with_decision2_batch(
    seed: Track,
    boundary_candidates: List[Track],
    rationale_candidates: Optional[List[Track]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Core Gemini Decision 2 Single-Pass Batch Evaluator (`POST /v1beta/decisions`):
    - Checks L1/L2 cache for `seed.id` first (<0.05ms on cache hit).
    - Coalesces concurrent requests for the same `seed.id` via Singleflight `asyncio.Lock`.
    - Bundles up to hundreds of `noul` (genre boundary) and `choice` (resonance rationale angle)
      questions into ONE single zero-output-token prefill pass!
    """
    global _DECISION_API_BACKOFF_UNTIL
    seed_id_str = str(seed.id)

    # Deduplicate target tracks to inspect
    boundary_ids: Set[str] = {str(t.id) for t in boundary_candidates}
    rationale_ids: Set[str] = {str(t.id) for t in (rationale_candidates or [])}
    all_tracks_map: Dict[str, Track] = {}
    for t in boundary_candidates:
        all_tracks_map[str(t.id)] = t
    for t in rationale_candidates or []:
        all_tracks_map[str(t.id)] = t

    if not all_tracks_map:
        return {}

    cached_map = await _get_cached_seed_decisions(seed_id_str)
    if cached_map is not None and boundary_ids.issubset(cached_map.keys()):
        return cached_map

    api_key, endpoint_url, model, provider = resolve_llm_client_config()
    now_m = time.monotonic()
    if provider != "gemini_decision" or not api_key or now_m < _DECISION_API_BACKOFF_UNTIL:
        return cached_map or {}

    seed_lock = _INFLIGHT_SEED_LOCKS.setdefault(seed_id_str, asyncio.Lock())
    async with seed_lock:
        try:
            # Re-check cache after acquiring Singleflight lock
            cached_after = await _get_cached_seed_decisions(seed_id_str)
            if cached_after is not None and boundary_ids.issubset(cached_after.keys()):
                return cached_after

            merged_decisions: Dict[str, Dict[str, Any]] = dict(cached_after or {})
            ordered_cands = [
                (cid, trk)
                for cid, trk in all_tracks_map.items()
                if cid not in merged_decisions
                or (cid in rationale_ids and "angle" not in merged_decisions.get(cid, {}))
            ]
            if not ordered_cands:
                return merged_decisions

            seed_artist = seed.artist.name if seed.artist else "Unknown"
            seed_moods = ",".join(seed.mood_tags or [])
            input_lines: List[str] = [
                "Evaluate musical style boundary consistency and recommendation resonance angles.",
                (
                    f"SEED TRACK: title='{seed.title}' | artist='{seed_artist}' | "
                    f"genre='{seed.genre}' | subgenre='{seed.subgenre}' | "
                    f"bpm={round(seed.bpm or 120, 1)} | energy={seed.energy} | "
                    f"valence={seed.valence} | moods=[{seed_moods}]"
                ),
                "CANDIDATES:",
            ]

            questions_payload: Dict[str, Dict[str, Any]] = {}
            idx_to_cid: Dict[int, str] = {}

            for idx, (cid, cand) in enumerate(ordered_cands):
                idx_to_cid[idx] = cid
                c_artist = cand.artist.name if cand.artist else "Unknown"
                c_moods = ",".join(cand.mood_tags or [])
                input_lines.append(
                    f"[C{idx}] title='{cand.title}' | artist='{c_artist}' | "
                    f"genre='{cand.genre}' | subgenre='{cand.subgenre}' | "
                    f"bpm={round(cand.bpm or 120, 1)} | energy={cand.energy} | "
                    f"valence={cand.valence} | moods=[{c_moods}]"
                )
                if cid in boundary_ids:
                    questions_payload[f"b_{idx}"] = {
                        "type": "noul",
                        "instructions": (
                            f"Does candidate [C{idx}] strictly belong to the closed musical style "
                            f"'{seed.genre} / {seed.subgenre}' without cross-genre drift?"
                        ),
                    }
                if cid in rationale_ids:
                    questions_payload[f"r_{idx}"] = {
                        "type": "choice",
                        "instructions": (
                            f"Which musical resonance dimension best connects candidate [C{idx}] "
                            "to the SEED TRACK?"
                        ),
                        "criteria": RATIONALE_CHOICE_CRITERIA,
                    }

            if not questions_payload:
                return merged_decisions

            request_body = {
                "model": model,
                "input": "\n".join(input_lines),
                "questions": questions_payload,
            }

            sem = _get_decision_semaphore()
            async with sem:
                client = get_shared_llm_http_client()
                resp = await client.post(
                    endpoint_url,
                    headers={
                        "x-goog-api-key": api_key,
                        "Content-Type": "application/json",
                    },
                    json=request_body,
                )

            if resp.status_code == 429:
                # Free-tier / burst RPM protection: back off 20s and degrade cleanly with 0 downtime
                _DECISION_API_BACKOFF_UNTIL = time.monotonic() + 20.0
                logger.warning("[GeminiDecision2] Rate limit (429) reached; activating 20s fast fallback.")
                return merged_decisions
            if resp.status_code in (401, 403):
                _DECISION_API_BACKOFF_UNTIL = time.monotonic() + 120.0
                logger.warning(f"[GeminiDecision2] Auth rejected ({resp.status_code}); check GEMINI_API_KEY.")
                return merged_decisions
            if resp.status_code != 200:
                return merged_decisions

            answers = resp.json().get("answers") or {}
            for idx, cid in idx_to_cid.items():
                entry = dict(merged_decisions.get(cid) or {})
                b_ans = answers.get(f"b_{idx}")
                if isinstance(b_ans, dict) and "noul" in b_ans:
                    entry["noul"] = float(b_ans.get("noul", 1.0))
                    entry["confidence"] = float(b_ans.get("confidence", entry["noul"]))
                r_ans = answers.get(f"r_{idx}")
                if isinstance(r_ans, dict) and r_ans.get("choice"):
                    entry["angle"] = str(r_ans["choice"])
                    entry["angle_confidence"] = float(r_ans.get("confidence", 0.8))
                if entry:
                    merged_decisions[cid] = entry

            await _set_cached_seed_decisions(seed_id_str, merged_decisions)
            return merged_decisions
        except Exception as exc:
            logger.debug(f"[GeminiDecision2] Fast fallback on exception: {exc}")
            return cached_map or {}
        finally:
            if not seed_lock.locked() or len(_INFLIGHT_SEED_LOCKS) > 1000:
                _INFLIGHT_SEED_LOCKS.pop(seed_id_str, None)


def _passes_deterministic_genre_boundary(seed_track: Track, candidate_track: Track) -> bool:
    """Deterministic primary genre, subgenre, and official-release check."""
    if not seed_track or not candidate_track:
        return False

    seed_genre = (seed_track.genre or "").strip().lower()
    cand_genre = (candidate_track.genre or "").strip().lower()
    if seed_genre != cand_genre:
        return False

    seed_sub = (seed_track.subgenre or "").strip().lower()
    cand_sub = (candidate_track.subgenre or "").strip().lower()
    if seed_sub and cand_sub and seed_sub != cand_sub:
        return False

    if not candidate_track.is_official_release:
        return False

    return True


async def verify_genre_boundary(seed_track: Track, candidate_track: Track) -> bool:
    """
    AI Style Boundary Guardrail: `verify_genre_boundary(seed_track, candidate_track)`
    Ensures zero genre/subgenre drift in Tier 3 recommendations:
      - Uses Google Gemini Decision 2 (`noul` probability >= `DECISION_BOUNDARY_THRESHOLD`)
        with shared HTTP pooling & L1/L2 caching by default.
      - Maintains backward compatibility if a legacy `/chat/completions` provider is configured.
    """
    if not _passes_deterministic_genre_boundary(seed_track, candidate_track):
        return False

    api_key, endpoint_or_base, model, provider = resolve_llm_client_config()
    if not api_key:
        return True

    if provider == "gemini_decision":
        decisions = await evaluate_candidates_with_decision2_batch(
            seed=seed_track,
            boundary_candidates=[candidate_track],
        )
        cand_decision = decisions.get(str(candidate_track.id))
        if cand_decision and "noul" in cand_decision:
            return float(cand_decision["noul"]) >= float(settings.DECISION_BOUNDARY_THRESHOLD)
        return True

    # Legacy generative provider fallback (`openai` / `gemini` OpenAI-compat / `deepseek` / `groq` / `ollama`)
    try:
        client = get_shared_llm_http_client()
        prompt = (
            f"Seed track: '{seed_track.title}' (Genre: {seed_track.genre}, Subgenre: {seed_track.subgenre}). "
            f"Candidate track: '{candidate_track.title}' (Genre: {candidate_track.genre}, Subgenre: {candidate_track.subgenre}). "
            "Do these belong to the exact same closed musical style without genre drift? Reply ONLY 'YES' or 'NO'."
        )
        resp = await client.post(
            f"{endpoint_or_base}/chat/completions",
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
    - Step 1 (Album): Same `album_id` excluding explicit skip/dwell/add_playlist & downvoted tracks.
    - Step 2 (Artist): Top crowd-scored tracks by same `artist_id` within closed genre/subgenre.
    - Step 3 (Genre): Same `subgenre` evaluated in a SINGLE batch pass via `gemini-decision-2`
      (or `verify_genre_boundary`) to guarantee zero genre drift.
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
        hist_res = await db.execute(
            select(UserHistory.track_id).where(
                UserHistory.user_id == u_uuid,
                (UserHistory.action.in_(["dwell", "skip", "add_playlist"]))
                | (UserHistory.note == "vote:downvote"),
            )
        )
        excluded_ids.update(hist_res.scalars().all())

    results: List[Track] = []

    # Step 1 (Album)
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
    for cand in (await db.execute(album_stmt)).scalars().all():
        if len(results) >= limit:
            break
        results.append(cand)
        excluded_ids.add(cand.id)

    # Step 2 (Artist)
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
        for cand in (await db.execute(artist_stmt)).scalars().all():
            if len(results) >= limit:
                break
            results.append(cand)
            excluded_ids.add(cand.id)

    # Step 3 (Genre / Subgenre): Single-pass batch Decision 2 verification
    if len(results) < limit:
        needed = limit - len(results)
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
            .limit(max(25, needed * 4))
        )
        genre_candidates = [
            c
            for c in (await db.execute(genre_stmt)).scalars().all()
            if _passes_deterministic_genre_boundary(seed, c)
        ]

        _, _, _, provider = resolve_llm_client_config()
        if provider == "gemini_decision" and genre_candidates:
            batch_decisions = await evaluate_candidates_with_decision2_batch(
                seed=seed,
                boundary_candidates=genre_candidates,
            )
            threshold = float(settings.DECISION_BOUNDARY_THRESHOLD)
            for cand in genre_candidates:
                if len(results) >= limit:
                    break
                d_info = batch_decisions.get(str(cand.id))
                if d_info is None or float(d_info.get("noul", 1.0)) >= threshold:
                    results.append(cand)
                    excluded_ids.add(cand.id)
        else:
            for cand in genre_candidates:
                if len(results) >= limit:
                    break
                if await verify_genre_boundary(seed, cand):
                    results.append(cand)
                    excluded_ids.add(cand.id)

    return results


class HierarchicalRecommenderService:
    """
    Three-tier closed progressive recommendation engine powered by Google Gemini Decision 2
    single-pass batch evaluation, shared HTTP connection pooling, and L1/L2 decision caching.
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
    def score_candidate(
        cls,
        seed: Track,
        candidate: Track,
        tier: str,
        decision_probability: Optional[float] = None,
    ) -> Dict[str, Any]:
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

        if decision_probability is not None:
            final_score = round(
                0.44 * crowd_trust
                + 0.26 * vibe_sim
                + 0.16 * cohesion
                + 0.14 * float(decision_probability),
                4,
            )
        else:
            final_score = round(0.50 * crowd_trust + 0.30 * vibe_sim + 0.20 * cohesion, 4)

        return {
            "final_score": final_score,
            "crowd_trust_score": trust_metrics["crowd_trust_score"],
            "composite_trust_score": crowd_trust,
            "acoustic_similarity": vibe_sim,
            "cohesion_score": round(cohesion, 4),
            "decision_probability": (
                round(float(decision_probability), 4)
                if decision_probability is not None
                else None
            ),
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
        decision_angle: Optional[str] = None,
    ) -> str:
        api_key, endpoint_or_base, model, provider = resolve_llm_client_config()

        # Default Gemini Decision 2 path: 0 output tokens, 0 generative latency!
        if provider == "gemini_decision" or not api_key:
            return render_traditional_chinese_rationale(
                seed=seed,
                candidate=candidate,
                tier=tier,
                scoring=scoring,
                angle_key=decision_angle,
            )

        # Optional legacy generative LLM fallback only when user explicitly configures a text-gen provider
        tier_label = {
            "same_album": "同張專輯延續",
            "same_artist": "同一藝人精選",
            "same_genre": f"{seed.subgenre} 風格探索",
        }.get(tier, tier)

        try:
            client = get_shared_llm_http_client()
            prompt = (
                f"種子歌曲：'{seed.title}' - {seed.artist.name if seed.artist else ''} "
                f"（專輯：{seed.album.title if seed.album else ''}，子曲風：{seed.subgenre}）。"
                f"推薦歌曲（{tier_label}）：'{candidate.title}' - "
                f"{candidate.artist.name if candidate.artist else ''} "
                f"（專輯：{candidate.album.title if candidate.album else ''}，BPM：{candidate.bpm}）。"
                "請用繁體中文寫出一句精煉的推薦理由（35字以內），說明兩首歌的音樂風格連結與群眾推薦依據。"
            )
            resp = await client.post(
                f"{endpoint_or_base}/chat/completions",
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

        return render_traditional_chinese_rationale(
            seed=seed,
            candidate=candidate,
            tier=tier,
            scoring=scoring,
            angle_key=decision_angle,
        )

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

        disliked_or_skipped_ids: Set[uuid.UUID] = {seed.id}
        if user_id:
            hist_res = await db.execute(
                select(UserHistory.track_id).where(
                    UserHistory.user_id == parse_uuid(user_id),
                    (UserHistory.action == "skip") | (UserHistory.note == "vote:downvote"),
                )
            )
            disliked_or_skipped_ids.update(hist_res.scalars().all())

        # Tier 1: Same Album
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

        # Tier 2: Same Artist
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

        # Tier 3: Same Subgenre pre-filtered deterministically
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
                    .limit(limit_per_tier * 4)
                )
            ).scalars().all()
        )
        seen_genre_keys: Set[Tuple[uuid.UUID, str]] = set()
        det_genre_candidates: List[Track] = []
        for cand in raw_genre_tracks:
            if not _passes_deterministic_genre_boundary(seed, cand):
                continue
            dedup_k = (cand.artist_id, cand.title.strip().lower())
            if dedup_k not in seen_genre_keys:
                seen_genre_keys.add(dedup_k)
                det_genre_candidates.append(cand)

        # Pre-select top album & artist candidates so ONE single Gemini Decision 2 request
        # evaluates all Tier-3 `noul` boundaries AND all Tier-1/2/3 `choice` resonance angles!
        album_prelim = sorted(
            album_tracks,
            key=lambda c: cls.score_candidate(seed, c, "same_album")["final_score"],
            reverse=True,
        )[:limit_per_tier]
        artist_prelim = sorted(
            artist_tracks,
            key=lambda c: cls.score_candidate(seed, c, "same_artist")["final_score"],
            reverse=True,
        )[:limit_per_tier]

        _, _, _, provider = resolve_llm_client_config()
        decision_map: Dict[str, Dict[str, Any]] = {}

        if provider == "gemini_decision":
            rationale_targets = [*album_prelim, *artist_prelim, *det_genre_candidates]
            decision_map = await evaluate_candidates_with_decision2_batch(
                seed=seed,
                boundary_candidates=det_genre_candidates,
                rationale_candidates=rationale_targets,
            )
            threshold = float(settings.DECISION_BOUNDARY_THRESHOLD)
            genre_tracks = [
                cand
                for cand in det_genre_candidates
                if str(cand.id) not in decision_map
                or float(decision_map[str(cand.id)].get("noul", 1.0)) >= threshold
            ]
        else:
            if det_genre_candidates:
                checks = await asyncio.gather(
                    *(verify_genre_boundary(seed, cand) for cand in det_genre_candidates)
                )
                genre_tracks = [c for c, ok in zip(det_genre_candidates, checks) if ok]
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

            pre_scored: List[Tuple[Track, Dict[str, Any]]] = []
            for cand in tier_buckets[tier_key]:
                d_entry = decision_map.get(str(cand.id))
                d_prob = (
                    float(d_entry["noul"])
                    if (tier_key == "same_genre" and d_entry and "noul" in d_entry)
                    else None
                )
                pre_scored.append(
                    (cand, cls.score_candidate(seed, cand, tier_key, decision_probability=d_prob))
                )

            pre_scored.sort(key=lambda pair: pair[1]["final_score"], reverse=True)
            if tier_key == "same_genre":
                artist_quota: Dict[uuid.UUID, int] = {}
                top_pairs: List[Tuple[Track, Dict[str, Any]]] = []
                for cand, sc in pre_scored:
                    if len(top_pairs) >= limit_per_tier:
                        break
                    cnt = artist_quota.get(cand.artist_id, 0)
                    if cnt < 2:
                        artist_quota[cand.artist_id] = cnt + 1
                        top_pairs.append((cand, sc))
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
                    cls.generate_llm_or_crowd_rationale(
                        seed,
                        cand,
                        tier_key,
                        scoring,
                        decision_angle=(decision_map.get(str(cand.id)) or {}).get("angle"),
                    )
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
                "decision_model": settings.LLM_MODEL,
            },
            "active_tier": active_tier,
            "tiers": structured_tiers,
            "progressive_queue": progressive_flat_queue,
        }
