import asyncio
import logging
import re
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.security import get_current_user, sanitize_user_text
from app.models.base import get_db
from app.models.history import UserHistory
from app.models.track import Album, Track, normalize_music_text
from app.models.user import User, UserPlatformAuth
from app.services.catalog_expansion import CatalogExpansionService, _has_real_credential
from app.services.disambiguation import (
    SEARCH_EXPANSION_MAP,
    DisambiguationService,
    channel_matches_artist,
    classify_track_authenticity,
)
from app.services.oauth_service import get_valid_platform_token

router = APIRouter(prefix="/playlists", tags=["One-Click Add to Spotify & YouTube Music Playlists"])
logger = logging.getLogger("uvicorn.error")

SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLAYLIST_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
SPOTIFY_URL_EXTRACT_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z-]+/)?track/([A-Za-z0-9]{22})")
YOUTUBE_URL_EXTRACT_RE = re.compile(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})")

NON_BILINGUAL_RHS_MODIFIER_RE = re.compile(
    r"^(?:single|ep|live|acoustic|instrumental|off\s*vocal|remix|remaster(?:ed)?|ver\.?|version|"
    r".*\b(?:ver\.?|version|live|edition|mix|edit)\b)$",
    re.IGNORECASE,
)
TITLE_NOISE_STRIP_RE = re.compile(
    r"(?:【[^】]*(?:official|mv|pv|video|audio|オリジナル)[^】]*】|"
    r"\[[^\]]*(?:official|mv|pv|video|audio)[^\]]*\]|"
    r"\([^\)]*(?:official\s*(?:mv|music\s*video|video|audio))[^\)]*\))",
    re.IGNORECASE,
)
UNWANTED_COVER_VARIANT_RE = re.compile(
    r"(?:"
    r"歌ってみた|弾いてみた|叩いてみた|踊ってみた|翻唱|二創|二次創作|合唱版|空耳|"
    r"歌唱カバー|[\(\[（【]\s*カバー\s*[\)\]）】]|"
    r"\bcovered\s+by\b|(?<![a-z])covers?(?![a-z])|\btribute\b|\bparody\b|"
    r"ベース\s*tab|ギター\s*tab|(?<![a-z])tabs?(?![a-z])|"
    r"\bcrossover\b|\bmashup\b|\breaction\b|animesong\s*cover|j-?pop\s*remake|"
    r"(?<![a-z])(?:instrumental|off\s*vocal|karaoke|sped\s*up|slowed|nightcore|8d\s*audio|8-?bit|lofi|lo-fi)(?![a-z])|"
    r"カラオケ|オフボーカル|伴奏|純音樂|演奏版|鋼琴編曲|鋼琴版|オルゴール|music\s*box|"
    r"中日歌詞|羅馬拼音|가사|해석|lyrics\s*video"
    r")",
    re.IGNORECASE,
)
LIVE_MARKER_RE = re.compile(r"(?:(?<![a-z])live(?![a-z])|ライブ|budokan|武道館|tour\b|first\s*take)", re.IGNORECASE)
ACOUSTIC_MARKER_RE = re.compile(r"(?:(?<![a-z])acoustic(?![a-z])|弾き語り|アコースティック)", re.IGNORECASE)
SYNTHETIC_BUCKET_ALBUM_RE = re.compile(
    r"(?:\bvocaloid\s+works$|\bsingles$|^hatsune\s+miku\s+official\s+39ch$|10-year\s+music\s+library)",
    re.IGNORECASE,
)


def _format_spotify_api_error(status_code: int, body_text: str, action_label: str) -> HTTPException:
    body_low = (body_text or "").lower()
    if status_code == 403 and "active premium subscription required" in body_low:
        return HTTPException(
            status_code=400,
            detail=(
                "Spotify API 限制"
            ),
        )
    if status_code == 403 and (
        "not registered" in body_low
        or "developer.spotify.com" in body_low
        or "user may not be registered" in body_low
    ):
        return HTTPException(
            status_code=400,
            detail=(
                "Spotify 開發測試模式限制"
            ),
        )
    if status_code == 401:
        return HTTPException(
            status_code=401,
            detail="Spotify 授權已過期或失效，請重新點擊連結授權。",
        )
    logger.warning(f"[SpotifyAPI] {action_label} (status={status_code}): {(body_text or '')[:300]}")
    return HTTPException(
        status_code=400,
        detail=f"{action_label}，請稍後再試。",
    )


def _sanitize_search_phrase(text_val: str) -> str:
    """Replace hyphens/dashes with spaces so `-word` never acts as a boolean NOT operator in Spotify/YouTube search."""
    cleaned = TITLE_NOISE_STRIP_RE.sub(" ", text_val or "")
    cleaned = re.sub(r"[-–—／/|｜]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_core_title_variants(raw_title: str) -> List[str]:
    """
    Extract canonical title variants for matching & search:
      - `"晩餐歌 - Bansanka"` -> `["晩餐歌", "Bansanka", "晩餐歌 Bansanka"]`
      - `"カラカラ -We will B- Live ver."` -> `["カラカラ We will B Live ver.", "カラカラ"]`
    """
    base = TITLE_NOISE_STRIP_RE.sub(" ", (raw_title or "").strip()).strip()
    variants: List[str] = []

    def _add(v: str) -> None:
        s = re.sub(r"\s+", " ", v).strip()
        if s and s not in variants:
            variants.append(s)

    if " - " in base:
        lhs, rhs = [p.strip() for p in base.split(" - ", 1)]
        if lhs and rhs and not NON_BILINGUAL_RHS_MODIFIER_RE.match(rhs):
            has_non_ascii_lhs = any(ord(c) > 127 for c in lhs)
            has_ascii_rhs = all(ord(c) < 128 for c in rhs)
            if has_non_ascii_lhs and has_ascii_rhs:
                _add(lhs)
                _add(rhs)

    # Base song title stripped of `-We will B- Live ver.` or `(Acoustic Version)` for core title verification
    stripped_mod = re.sub(r"\s*-[^-]+-\s*(?:live\s*ver\.?|live\s*version)?$", "", base, flags=re.IGNORECASE).strip()
    stripped_mod = re.sub(r"\s*[\(\[（【][^)\]）】]*(?:ver\.?|version|feat\.?|ft\.?|live|acoustic)[^)\]）】]*[\)\]）】]", "", stripped_mod, flags=re.IGNORECASE).strip()

    _add(_sanitize_search_phrase(base))
    if stripped_mod and stripped_mod != base:
        _add(_sanitize_search_phrase(stripped_mod))
    _add(base)
    return variants


def _get_expected_artist_aliases(track: Track) -> Set[str]:
    raw_name = (track.artist.name if track.artist else "").strip()
    aliases: Set[str] = set()
    if raw_name:
        for base_k in {raw_name.lower(), raw_name.rstrip(".").lower()}:
            if base_k:
                aliases.add(base_k)
                for exp in SEARCH_EXPANSION_MAP.get(base_k, []):
                    aliases.add(exp.lower())

    pubs = track.platform_publishers or {}
    prod_cred = pubs.get("producer_credit") or {}
    for p_field in ("producer", "producer_name", "producer_key"):
        pv = str(prod_cred.get(p_field) or "").strip().lower()
        if pv:
            aliases.add(pv)
            for exp in SEARCH_EXPANSION_MAP.get(pv, []):
                aliases.add(exp.lower())
    for pa in prod_cred.get("aliases") or []:
        if pa:
            aliases.add(str(pa).strip().lower())
    return {a for a in aliases if a}


def _candidate_matches_track_artist(
    track: Track,
    cand_artists: List[str],
    cand_channel: str = "",
) -> bool:
    expected_aliases = _get_expected_artist_aliases(track)
    if not expected_aliases:
        return True

    norm_expected = {normalize_music_text(a) for a in expected_aliases if normalize_music_text(a)}
    sources = [a for a in cand_artists if a] + ([cand_channel] if cand_channel else [])

    for src in sources:
        src_clean = re.sub(r"\s*-\s*topic$", "", src.strip(), flags=re.IGNORECASE)
        norm_src = normalize_music_text(src_clean)
        if not norm_src:
            continue
        for ne in norm_expected:
            if norm_src == ne:
                return True
            if len(ne) >= 3 and (ne in norm_src or (len(norm_src) >= 3 and norm_src in ne)):
                return True
        if track.artist and channel_matches_artist(src, track.artist.name):
            return True
    return False


def _score_platform_track_candidate(
    *,
    track: Track,
    cand_title: str,
    cand_artists: List[str],
    cand_album: str = "",
    cand_channel: str = "",
    cand_duration_sec: Optional[int] = None,
    allow_title_embedded_artist: bool = False,
) -> Optional[float]:
    """
    Strictly verify & score a Spotify or YouTube Music track candidate against `track`.
    Returns `None` (hard reject) if the candidate is a cover/karaoke/TAB/mashup, belongs to
    a different artist (e.g. a cover singer), or fails to match the core song title!
    """
    if not cand_title:
        return None

    seed_text = f"{track.title or ''} {track.version_tag or ''} {track.album.title if track.album else ''}"
    cand_combined = f"{cand_title} {cand_album}"

    # 1. Anti-cover / anti-TAB / anti-karaoke / anti-mashup guard for official tracks
    if track.is_official_release:
        m_cov = UNWANTED_COVER_VARIANT_RE.search(cand_combined)
        if m_cov and not UNWANTED_COVER_VARIANT_RE.search(seed_text):
            return None
        for a_str in cand_artists + ([cand_channel] if cand_channel else []):
            if re.search(r"(?:karaoke|カラオケ|オルゴール|music\s*box|\bcovers?\b|歌ってみた|翻唱)", a_str, re.IGNORECASE):
                return None

    # 2. Artist ownership verification (blocks same-named songs or covers by other singers!)
    artist_ok = _candidate_matches_track_artist(track, cand_artists, cand_channel)
    if not artist_ok and allow_title_embedded_artist:
        # For official MVs on label channels (e.g. Aniplex / TOHO animation), check if expected artist is explicitly credited in MV title
        expected_aliases = _get_expected_artist_aliases(track)
        is_trusted_label_ch = bool(
            re.search(r"(?:aniplex|toho|sony|avex|lantis|pony\s*canyon|king|victor|warner|universal|official)", cand_channel, re.IGNORECASE)
        )
        if is_trusted_label_ch:
            norm_ct = normalize_music_text(cand_title)
            artist_ok = any(
                len(normalize_music_text(al)) >= 3 and normalize_music_text(al) in norm_ct
                for al in expected_aliases
            )
    if not artist_ok:
        return None

    # 3. Core title match verification (prevents mapping 6 different album songs to one popular single!)
    norm_cand_title = normalize_music_text(TITLE_NOISE_STRIP_RE.sub(" ", cand_title))
    if not norm_cand_title:
        return None

    title_variants = _extract_core_title_variants(track.title)
    best_title_score = 0.0
    for idx, tv in enumerate(title_variants):
        norm_tv = normalize_music_text(tv)
        if not norm_tv:
            continue
        if norm_cand_title == norm_tv:
            best_title_score = max(best_title_score, 65.0 - idx * 2.0)
        elif len(norm_tv) >= 2 and norm_tv in norm_cand_title:
            best_title_score = max(best_title_score, 45.0 - idx * 2.0)
        elif len(norm_cand_title) >= 3 and norm_cand_title in norm_tv:
            best_title_score = max(best_title_score, 35.0 - idx * 2.0)

    if best_title_score <= 0.0:
        return None

    score = best_title_score

    # 4. Topic / Official channel & Album alignment bonuses
    if " - topic" in (cand_channel or "").lower():
        score += 25.0
    if track.album and cand_album:
        norm_seed_alb = normalize_music_text(re.sub(r"\s*-\s*(?:single|ep)$", "", track.album.title, flags=re.IGNORECASE))
        norm_cand_alb = normalize_music_text(re.sub(r"\s*-\s*(?:single|ep)$", "", cand_album, flags=re.IGNORECASE))
        if norm_seed_alb and norm_cand_alb:
            if norm_seed_alb == norm_cand_alb:
                score += 24.0
            elif norm_seed_alb in norm_cand_alb or norm_cand_alb in norm_seed_alb:
                score += 12.0

    # 5. Studio vs Live / Acoustic alignment
    seed_is_live = bool(LIVE_MARKER_RE.search(seed_text))
    cand_is_live = bool(LIVE_MARKER_RE.search(cand_combined))
    if seed_is_live and cand_is_live:
        score += 22.0
    elif not seed_is_live and cand_is_live:
        score -= 22.0
    elif seed_is_live and not cand_is_live:
        score -= 12.0

    seed_is_acoustic = bool(ACOUSTIC_MARKER_RE.search(seed_text))
    cand_is_acoustic = bool(ACOUSTIC_MARKER_RE.search(cand_combined))
    if seed_is_acoustic and cand_is_acoustic:
        score += 22.0
    elif not seed_is_acoustic and cand_is_acoustic:
        score -= 22.0

    # 6. Duration sanity check (rejects 1-hour mixes or short 30s teasers)
    if cand_duration_sec and cand_duration_sec > 0:
        if cand_duration_sec < 45 or cand_duration_sec > 720:
            return None
        if track.duration_seconds and track.duration_seconds > 0:
            diff = abs(cand_duration_sec - track.duration_seconds)
            if diff <= 15:
                score += 12.0
            elif diff > 95:
                score -= 25.0

    return score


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


def _resolve_verified_ytmusic_or_ytdlp_sync(track: Track) -> Optional[str]:
    """
    Zero-API-quota verified YouTube Music official track resolver:
      1. Primary: `ytmusicapi.YTMusic().search(..., filter="songs")` (Official Art Tracks / Topic Masters)
      2. Secondary: `ytmusicapi.YTMusic().search(..., filter="videos")` (Official Artist / Vocaloid MVs)
      3. Tertiary: `yt-dlp` `ytsearch5:` multi-candidate scan
    Every single candidate is strictly verified by `_score_platform_track_candidate` to block covers,
    TAB videos, wrong artists, and duplicate fallback songs.
    """
    artist_name = (track.artist.name if track.artist else "").strip()
    search_artist = "初音ミク" if artist_name.lower() == "miku" else artist_name
    title_variants = _extract_core_title_variants(track.title)
    primary_q = f"{search_artist} {title_variants[0]}".strip() if title_variants else f"{search_artist} {track.title}".strip()
    primary_q = _sanitize_search_phrase(primary_q)

    best_vid: Optional[str] = None
    best_score: float = -999.0

    # 1 & 2: Official YouTube Music catalog (`songs` first, then `videos` if no verified song found)
    try:
        from ytmusicapi import YTMusic  # type: ignore

        ytm = YTMusic()
        queries_to_try = [primary_q]
        if len(title_variants) >= 2:
            alt_q = _sanitize_search_phrase(f"{search_artist} {title_variants[1]}")
            if alt_q and alt_q not in queries_to_try:
                queries_to_try.append(alt_q)

        for flt in ("songs", "videos"):
            for q_str in queries_to_try:
                hits = ytm.search(q_str, filter=flt, limit=8) or []
                for h in hits:
                    vid = str(h.get("videoId") or "").strip()
                    if not YOUTUBE_VIDEO_ID_RE.match(vid):
                        continue
                    c_artists = [
                        str(a.get("name") or "").strip()
                        for a in (h.get("artists") or [])
                        if a.get("name")
                    ]
                    c_album = str((h.get("album") or {}).get("name") or "")
                    c_dur = h.get("duration_seconds")
                    sc = _score_platform_track_candidate(
                        track=track,
                        cand_title=str(h.get("title") or ""),
                        cand_artists=c_artists,
                        cand_album=c_album,
                        cand_channel=(f"{c_artists[0]} - Topic" if flt == "songs" and c_artists else (c_artists[0] if c_artists else "")),
                        cand_duration_sec=int(c_dur) if isinstance(c_dur, (int, float)) else None,
                        allow_title_embedded_artist=(flt == "videos"),
                    )
                    if sc is not None:
                        effective_sc = sc + (15.0 if flt == "songs" else 0.0)
                        if effective_sc > best_score:
                            best_score = effective_sc
                            best_vid = vid
                if best_vid is not None and flt == "songs":
                    return best_vid
            if best_vid is not None:
                return best_vid
    except Exception:
        pass

    # 3. Fallback: yt-dlp `ytsearch5:` (inspects 5 candidates with anti-cover & artist check, NEVER blind ytsearch1)
    try:
        import yt_dlp  # type: ignore

        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch5:{primary_q}", download=False)
            for entry in (info.get("entries") or []):
                vid = str(entry.get("id") or "").strip()
                if not YOUTUBE_VIDEO_ID_RE.match(vid):
                    continue
                ch = str(entry.get("channel") or entry.get("uploader") or "")
                dur = entry.get("duration")
                sc = _score_platform_track_candidate(
                    track=track,
                    cand_title=str(entry.get("title") or ""),
                    cand_artists=[ch] if ch else [],
                    cand_channel=ch,
                    cand_duration_sec=int(dur) if isinstance(dur, (int, float)) else None,
                    allow_title_embedded_artist=True,
                )
                if sc is not None and sc > best_score:
                    best_score = sc
                    best_vid = vid
    except Exception:
        pass

    return best_vid


async def _resolve_verified_youtube_id_async(
    track: Track,
    access_token: str,
) -> Optional[str]:
    vid = await asyncio.to_thread(_resolve_verified_ytmusic_or_ytdlp_sync, track)
    if vid:
        return vid

    # Authenticated YouTube Data API v3 multi-candidate fallback (strictly verified against covers!)
    if not access_token.startswith("sandbox_"):
        artist_name = (track.artist.name if track.artist else "").strip()
        title_variants = _extract_core_title_variants(track.title)
        q_str = _sanitize_search_phrase(
            f"{artist_name} {title_variants[0] if title_variants else track.title}"
        )
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    "https://www.googleapis.com/youtube/v3/search",
                    headers={"Authorization": f"Bearer {access_token}"},
                    params={
                        "part": "snippet",
                        "q": q_str,
                        "type": "video",
                        "videoCategoryId": "10",
                        "maxResults": 6,
                    },
                )
                if resp.status_code == 200:
                    best_v: Optional[str] = None
                    best_sc = -999.0
                    for item in resp.json().get("items") or []:
                        cand = (item.get("id") or {}).get("videoId")
                        if not cand or not YOUTUBE_VIDEO_ID_RE.match(cand):
                            continue
                        snip = item.get("snippet") or {}
                        ch_title = str(snip.get("channelTitle") or "")
                        sc = _score_platform_track_candidate(
                            track=track,
                            cand_title=str(snip.get("title") or ""),
                            cand_artists=[ch_title] if ch_title else [],
                            cand_channel=ch_title,
                            allow_title_embedded_artist=True,
                        )
                        if sc is not None and sc > best_sc:
                            best_sc = sc
                            best_v = cand
                    return best_v
        except Exception:
            pass
    return None


async def resolve_and_cache_youtube_video_id(
    db: AsyncSession,
    track: Track,
    access_token: str,
) -> Optional[str]:
    """
    Ensure `track.youtube_video_id` is a verified official 11-character YouTube Video ID
    before inserting into a YouTube / YouTube Music playlist, caching any newly resolved ID in PostgreSQL.
    """
    existing = _extract_valid_youtube_id(track)
    if existing:
        if track.youtube_video_id != existing:
            track.youtube_video_id = existing
            await db.commit()
        return existing

    vid = await _resolve_verified_youtube_id_async(track, access_token)
    if vid:
        track.youtube_video_id = vid
        links = dict(track.platform_links_cache or {})
        links["youtube"] = f"https://www.youtube.com/watch?v={vid}"
        links["youtube_music"] = f"https://music.youtube.com/watch?v={vid}"
        track.platform_links_cache = links
        await db.commit()
    return vid


def _build_spotify_search_queries(track: Track) -> List[str]:
    queries: List[str] = []
    if track.isrc and track.isrc.strip():
        queries.append(f"isrc:{track.isrc.strip()}")

    raw_artist = (track.artist.name if track.artist else "").strip()
    clean_artist = "初音ミク" if raw_artist.lower() == "miku" else raw_artist.rstrip(".")
    title_variants = _extract_core_title_variants(track.title)

    for tv in title_variants[:2]:
        clean_tv = _sanitize_search_phrase(tv)
        if not clean_tv:
            continue
        q_quoted = f'"{clean_tv}" "{clean_artist}"' if clean_artist else f'"{clean_tv}"'
        if q_quoted not in queries:
            queries.append(q_quoted)
        q_plain = f"{clean_tv} {clean_artist}".strip()
        if q_plain and q_plain not in queries:
            queries.append(q_plain)

    return queries[:4]


async def _resolve_verified_spotify_id_async(
    track: Track,
    access_token: str,
) -> Optional[str]:
    """
    Multi-stage anti-cover Spotify Track ID resolver:
      1. Returns existing valid 22-char `spotify_id` if present.
      2. Queries Odesli if `ODESLI_API_KEY` is configured.
      3. Queries Spotify `/v1/search` (`limit=10`) with bilingual hyphen-sanitized queries and
         scores every candidate via `_score_platform_track_candidate` to reject covers & wrong artists.
      4. Surfaces a clear `HTTPException(400)` if Spotify blocks `/v1/search` with HTTP 403
         (`Active premium subscription required for the owner of the app`).
    """
    existing = _extract_valid_spotify_id(track)
    if existing:
        return existing

    # 1. Cross-platform resolution via Odesli when ODESLI_API_KEY is configured
    if _has_real_credential(settings.ODESLI_API_KEY):
        g_low = (track.genre or "").lower()
        apple_country = str(
            (track.platform_publishers or {}).get("itunes_country")
            or ("tw" if "chinese" in g_low else "kr" if "k-pop" in g_low else "us" if "western" in g_low else "jp")
        )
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
                        params={"url": source_lookup_url, "key": settings.ODESLI_API_KEY.strip()},
                    )
                    if od_resp.status_code == 200:
                        sp_link = (
                            ((od_resp.json().get("linksByPlatform") or {}).get("spotify") or {}).get("url")
                            or ""
                        )
                        m_sp = SPOTIFY_URL_EXTRACT_RE.search(sp_link)
                        if m_sp and SPOTIFY_ID_RE.match(m_sp.group(1)):
                            return m_sp.group(1)
            except Exception:
                pass

    if access_token.startswith("sandbox_"):
        return track.spotify_id

    queries = _build_spotify_search_queries(track)
    tokens_to_try = [access_token]

    async with httpx.AsyncClient(timeout=8.0) as client:
        app_tok = await CatalogExpansionService._get_spotify_client_token(client)
        if app_tok and app_tok not in tokens_to_try:
            tokens_to_try.append(app_tok)

        last_403_error: Optional[HTTPException] = None
        best_sid: Optional[str] = None
        best_score: float = -999.0

        for tok in tokens_to_try:
            token_blocked_403 = False
            for q_str in queries:
                try:
                    resp = await client.get(
                        "https://api.spotify.com/v1/search",
                        headers={"Authorization": f"Bearer {tok}"},
                        params={"q": q_str, "type": "track", "limit": 10},
                    )
                except Exception:
                    continue

                if resp.status_code == 403:
                    last_403_error = _format_spotify_api_error(403, resp.text, "Spotify 曲目搜尋失敗")
                    token_blocked_403 = True
                    break

                if resp.status_code != 200:
                    continue

                try:
                    items = (resp.json().get("tracks") or {}).get("items") or []
                except Exception:
                    items = []

                for it in items:
                    sid = str(it.get("id") or "").strip()
                    if not SPOTIFY_ID_RE.match(sid):
                        continue
                    c_artists = [
                        str(a.get("name") or "").strip()
                        for a in (it.get("artists") or [])
                        if a.get("name")
                    ]
                    c_album = str((it.get("album") or {}).get("name") or "")
                    c_dur = int((it.get("duration_ms") or 0) // 1000) or None

                    # Exact ISRC match gets immediate high priority if artist/anti-cover check passes
                    isrc_bonus = (
                        35.0
                        if track.isrc
                        and str((it.get("external_ids") or {}).get("isrc") or "").upper()
                        == track.isrc.strip().upper()
                        else 0.0
                    )
                    sc = _score_platform_track_candidate(
                        track=track,
                        cand_title=str(it.get("name") or ""),
                        cand_artists=c_artists,
                        cand_album=c_album,
                        cand_duration_sec=c_dur,
                    )
                    if sc is not None:
                        total_sc = sc + isrc_bonus + float(it.get("popularity") or 0) * 0.1
                        if total_sc > best_score:
                            best_score = total_sc
                            best_sid = sid

                if best_sid is not None:
                    return best_sid

            if not token_blocked_403 and best_sid is not None:
                return best_sid

        if best_sid is None and last_403_error is not None:
            raise last_403_error

    return best_sid


async def resolve_and_cache_spotify_track_id(
    db: AsyncSession,
    track: Track,
    access_token: str,
) -> Optional[str]:
    """
    Ensure `track.spotify_id` is a verified official 22-character Spotify Track ID,
    preventing cover/homonym pollution and caching newly resolved IDs in PostgreSQL.
    """
    existing = _extract_valid_spotify_id(track)
    if existing:
        if track.spotify_id != existing:
            track.spotify_id = existing
            await db.commit()
        return existing

    sid = await _resolve_verified_spotify_id_async(track, access_token)
    if sid:
        track.spotify_id = sid
        links = dict(track.platform_links_cache or {})
        links["spotify"] = f"https://open.spotify.com/track/{sid}"
        track.platform_links_cache = links
        await db.commit()
    return sid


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
        raise HTTPException(status_code=400, detail="目前可用平台必須為 'spotify' 或 'google'")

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
        raise HTTPException(status_code=404, detail="找不到該曲目")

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
            if list_resp.status_code in (401, 403):
                raise _format_spotify_api_error(list_resp.status_code, list_resp.text, "讀取 Spotify 播放清單失敗")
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
                raise _format_spotify_api_error(
                    create_resp.status_code, create_resp.text, "建立 Spotify 播放清單失敗"
                )
            target_playlist_id = create_resp.json()["id"]

        add_resp = await client.post(
            f"https://api.spotify.com/v1/playlists/{target_playlist_id}/tracks",
            headers=headers,
            json={"uris": [f"spotify:track:{spotify_track_id}"]},
        )
        if add_resp.status_code not in (200, 201):
            raise _format_spotify_api_error(
                add_resp.status_code, add_resp.text, "加入 Spotify 播放清單失敗"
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
                    detail="請重新登入Youtube Music",
                )
            if create_resp.status_code not in (200, 201):
                if "youtubeSignupRequired" in create_resp.text:
                    raise HTTPException(
                        status_code=400,
                        detail="該 Google 帳號尚未建立 YouTube 頻道，請先登入 YouTube 建立個人頻道後再試。",
                    )
                logger.warning(
                    f"[YouTubeAPI] Create playlist failed (status={create_resp.status_code}): {create_resp.text[:300]}"
                )
                raise HTTPException(
                    status_code=400,
                    detail="建立 YouTube Music 播放清單失敗，請稍後再試。",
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
                detail="請重新登入Youtube Music",
            )
        if add_resp.status_code not in (200, 201):
            logger.warning(
                f"[YouTubeAPI] Add track failed (status={add_resp.status_code}): {add_resp.text[:300]}"
            )
            raise HTTPException(
                status_code=400,
                detail="加入 YouTube Music 播放清單失敗，請稍後再試。",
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

    # Guard against synthetic catch-all non-album buckets (e.g. 'Miku Singles', 'Vocaloid Works')
    if SYNTHETIC_BUCKET_ALBUM_RE.search(album_title.strip()):
        return target_album_id, album_title, [seed_track]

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
            Track.artist_id == seed_track.artist_id,
            or_(Track.is_official_release.is_(True), Track.id == seed_track.id),
        )
        .order_by(
            Track.track_number.asc(),
            Track.crowd_trust_score.desc(),
            Track.created_at.asc(),
        )
    )
    raw_tracks = list(tracks_res.scalars().all())

    # Double-verify authenticity so no cover/instrumental/derivative track sneaks into an official album
    filtered_tracks: List[Track] = []
    for t in raw_tracks:
        if t.id == seed_track.id:
            filtered_tracks.append(t)
            continue
        if seed_track.is_official_release:
            pubs = t.platform_publishers or {}
            auth_chk = classify_track_authenticity(
                title=t.title or "",
                artist_name=t.artist.name if t.artist else "",
                album_title=t.album.title if t.album else album_title,
                version_tag=t.version_tag or "",
                channel_name=t.channel_name or "",
                copyright_text=str(pubs.get("copyright") or ""),
                is_known_vocaloid_producer=bool(t.genre == "Vocaloid" or pubs.get("producer_credit")),
            )
            if not auth_chk["is_official_release"]:
                continue
        filtered_tracks.append(t)

    if all(t.id != seed_track.id for t in filtered_tracks):
        filtered_tracks.insert(0, seed_track)

    by_norm_title: Dict[str, Track] = {}
    ordered_keys: List[str] = []
    for t in filtered_tracks:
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
    Resolve verified official Spotify Track IDs or YouTube Music Video IDs for every track in the album
    using bounded concurrency, anti-cover candidate scoring, and album-wide duplicate ID prevention.
    """
    sem = asyncio.Semaphore(4)

    # Detect if pre-cached IDs in this album were polluted by identical fallback video IDs
    cached_counts: Dict[str, int] = {}
    for t in album_tracks:
        cid = _extract_valid_spotify_id(t) if platform_norm == "spotify" else _extract_valid_youtube_id(t)
        if cid:
            cached_counts[cid] = cached_counts.get(cid, 0) + 1

    async def _resolve_single(t: Track) -> Tuple[Track, Optional[str], bool]:
        if platform_norm == "spotify":
            existing_sp = _extract_valid_spotify_id(t)
            if existing_sp and cached_counts.get(existing_sp, 0) <= 1:
                return t, existing_sp, (t.spotify_id != existing_sp)
            if access_token.startswith("sandbox_"):
                return t, t.spotify_id, False

            async with sem:
                sid = await _resolve_verified_spotify_id_async(t, access_token)
                return t, sid, bool(sid and sid != t.spotify_id)

        existing_yt = _extract_valid_youtube_id(t)
        if existing_yt and cached_counts.get(existing_yt, 0) <= 1:
            return t, existing_yt, (t.youtube_video_id != existing_yt)

        async with sem:
            vid = await _resolve_verified_youtube_id_async(t, access_token)
            return t, vid, bool(vid and vid != t.youtube_video_id)

    results = await asyncio.gather(*(_resolve_single(t) for t in album_tracks))

    resolved_pairs: List[Tuple[Track, Optional[str]]] = []
    used_platform_ids: Set[str] = set()
    for t, resolved_id, changed in results:
        if resolved_id and resolved_id in used_platform_ids:
            # Never insert the exact same video/track ID twice for two different album tracks
            resolved_pairs.append((t, None))
            continue
        if resolved_id:
            used_platform_ids.add(resolved_id)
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
        raise HTTPException(status_code=400, detail="可用平台必須為 'spotify' 或 'google'")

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
        raise HTTPException(status_code=404, detail="找不到該曲目")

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
        raise HTTPException(status_code=404, detail="找不到此專輯")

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
            "message": f"已完整檢索專輯《{album_title}》共 {len(effective_pairs)} 首曲目，一鍵加入 {platform_label} 播放清單「{safe_playlist_name}」！",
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
            if list_resp.status_code in (401, 403):
                raise _format_spotify_api_error(list_resp.status_code, list_resp.text, "讀取 Spotify 播放清單失敗")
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
                raise _format_spotify_api_error(
                    create_resp.status_code, create_resp.text, "建立 Spotify 播放清單失敗"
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
                raise _format_spotify_api_error(
                    add_resp.status_code, add_resp.text, "批次加入 Spotify 播放清單失敗"
                )

        msg = (
            f"已完整檢索專輯《{album_title}》共 {len(track_pairs)} 首曲目，一鍵加入 Spotify 播放清單「{playlist_name}」！"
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
                    detail="請重新登入YouTube Music",
                )
            if create_resp.status_code not in (200, 201):
                if "youtubeSignupRequired" in create_resp.text:
                    raise HTTPException(
                        status_code=400,
                        detail="此 Google 帳號尚未建立 YouTube 頻道，請先登入 YouTube 建立個人頻道後再試。",
                    )
                logger.warning(
                    f"[YouTubeAPI] Create album playlist failed (status={create_resp.status_code}): {create_resp.text[:300]}"
                )
                raise HTTPException(
                    status_code=400,
                    detail="建立 YouTube Music 播放清單失敗，請稍後再試。",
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
                    detail="請重新登入YouTube Music",
                )
            if add_resp.status_code not in (200, 201):
                logger.warning(
                    f"[YouTubeAPI] Batch add album failed (status={add_resp.status_code}): {add_resp.text[:300]}"
                )
                raise HTTPException(
                    status_code=400,
                    detail="批次加入 YouTube Music 播放清單失敗，請稍後再試。",
                )

        msg = (
            f"已完整檢索專輯《{album_title}》共 {len(track_pairs)} 首曲目，一鍵加入 YouTube Music 播放清單「{playlist_name}」！"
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
