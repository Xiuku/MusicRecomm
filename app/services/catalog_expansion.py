"""
Dual-Track Hybrid Music Catalog Expansion Service (Zero `scripts/` Dependency)
==============================================================================
Implements CrowdSonic's production hybrid catalog growth architecture natively inside `app/`:

1. Track 2 — Protected On-Demand Search Expansion (`expand_catalog_on_search`):
   - Triggered ONLY on explicit user intent (`POST /api/v1/search/expand`), never on keystroke debounce.
   - 24-hour Negative & Query Cache + per-client cooldown to prevent API quota abuse.
   - Low-Cost Multi-Source Priority Routing:
       (a) Spotify Web API (Client Credentials, if configured) -> ISRC, 22-char `spotify_id`, album ID
       (b) Apple iTunes Search API (language-routed JP/KR/TW/US) -> official 30s AAC `preview_url`, cover, album ID
       (c) VocaDB Public API (Vocaloid / P主 queries) -> P主 credit + official `youtube_video_id` (0 YT quota!)
       (d) YouTube Data API v3 (optional fallback ONLY when low-cost sources < 2 hits & within daily budget)
   - Background Full-Album Hydration (`hydrate_album_for_track`):
       Automatically fetches remaining tracks of newly discovered albums in the background so
       "同張專輯推薦" and "+ 整張專輯加入歌單" always have the complete album tracklist.

2. Track 1 — Daily Quota-Aware Scheduled Sync (`run_daily_scheduled_sync`):
   - Runs periodically in the background (`ENABLE_CATALOG_SCHEDULER=True`), strictly capped by
     `CATALOG_DAILY_BATCH_MAX_TRACKS` and daily request budgets.
   - Syncs multi-region new/charting releases (US / JP / KR / TW + VocaDB latest PVs) and checks
     top-viewed artists/P主s in PostgreSQL for new releases.
"""

import asyncio
import base64
import datetime
import hashlib
import logging
import math
import re
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.security import sanitize_user_text
from app.models.base import AsyncSessionLocal
from app.models.track import (
    Album,
    Artist,
    Track,
    compute_track_dedup_fingerprint,
    normalize_music_text,
)
from app.services.disambiguation import (
    PRODUCER_ALIAS_GROUPS,
    DisambiguationService,
    channel_matches_artist,
    classify_track_authenticity,
    parse_hashtags_and_text,
)

logger = logging.getLogger("uvicorn.error")

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"
VOCADB_SONGS_URL = "https://vocadb.net/api/songs"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"
YOUTUBE_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
YOUTUBE_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"

APPLE_RSS_FEEDS: Tuple[Tuple[str, str, str], ...] = (
    ("jp", "J-Pop", "https://rss.marketingtools.apple.com/api/v2/jp/music/most-played/25/songs.json"),
    ("kr", "K-Pop", "https://rss.marketingtools.apple.com/api/v2/kr/music/most-played/25/songs.json"),
    ("us", "Western Pop", "https://rss.marketingtools.apple.com/api/v2/us/music/most-played/25/songs.json"),
)

KR_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
JP_KANA_RE = re.compile(r"[\u3040-\u30ff]")
CJK_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
YT_ID_EXTRACT_RE = re.compile(r"(?:youtube\.com/watch\?v=|youtu\.be/)([A-Za-z0-9_-]{11})")
ISO8601_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")

NON_SONG_FILTER_RE = re.compile(
    r"(crossfade|クロスフェード|teaser|trailer|予告|広告|cm\b|podcast|interview|インタビュー|"
    r"live\s*stream|配信アーカイブ|作業用\s*bgm|full\s*album|medley\s*mix|1\s*hour|1時間)",
    re.IGNORECASE,
)
VARIANT_NOISE_RE = re.compile(
    r"\b(cover|remix|karaoke|instrumental|off\s*vocal|sped\s*up|slowed|nightcore|8d\s*audio|reaction)\b",
    re.IGNORECASE,
)
VOCALOID_SYNTH_VOICE_RE = re.compile(
    r"(初音ミク|初音未来|hatsune\s*miku|鏡音リン|鏡音レン|巡音ルカ|kagamine|megurine|"
    r"gumi|megpoid|flower|v\s*flower|可不|kafu|重音テト|kasane\s*teto|ia\b|vocaloid|ボカロ)",
    re.IGNORECASE,
)

# Map normalized alias -> canonical P主 name for producer_credit linking
PRODUCER_CANONICAL_LOOKUP: Dict[str, Tuple[str, List[str]]] = {}
for _grp in PRODUCER_ALIAS_GROUPS:
    if not _grp:
        continue
    _canonical = _grp[0]
    _aliases = [a.strip() for a in _grp if a.strip()]
    for _a in _aliases:
        PRODUCER_CANONICAL_LOOKUP[_a.lower()] = (_canonical, _aliases)


@dataclass
class NormalizedCandidateTrack:
    title: str
    artist_name: str
    album_title: str
    genre: str
    subgenre: str
    release_year: int = 2024
    track_number: int = 1
    duration_seconds: int = 210
    isrc: Optional[str] = None
    spotify_id: Optional[str] = None
    youtube_video_id: Optional[str] = None
    apple_music_id: Optional[str] = None
    preview_url: Optional[str] = None
    cover_url: Optional[str] = None
    view_count: int = 250_000
    channel_name: str = "Official Artist - Topic"
    version_tag: str = "Official Studio Master"
    is_official_release: bool = True
    channel_verified: bool = True
    source_platform: str = "itunes"
    itunes_collection_id: Optional[str] = None
    itunes_country: str = "us"
    spotify_album_id: Optional[str] = None
    copyright_text: str = ""
    producer_credit: Optional[Dict[str, Any]] = None


@dataclass
class DailyQuotaState:
    utc_date: str = ""
    low_cost_requests_used: int = 0
    youtube_scheduled_units_used: int = 0
    youtube_search_units_used: int = 0
    scheduled_tracks_added_today: int = 0
    search_tracks_added_today: int = 0
    last_scheduled_sync_at: Optional[str] = None
    last_scheduled_summary: str = "尚未執行今日排程"
    query_cache: Dict[str, Tuple[float, int]] = field(default_factory=dict)
    client_last_trigger: Dict[str, float] = field(default_factory=dict)
    spotify_client_token: str = ""
    spotify_token_expires_at: float = 0.0
    hydrating_albums: Set[str] = field(default_factory=set)

    def ensure_today(self) -> None:
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        if self.utc_date != today:
            self.utc_date = today
            self.low_cost_requests_used = 0
            self.youtube_scheduled_units_used = 0
            self.youtube_search_units_used = 0
            self.scheduled_tracks_added_today = 0
            self.search_tracks_added_today = 0
            # Prune expired query cache entries
            now_m = time.monotonic()
            self.query_cache = {
                k: v for k, v in self.query_cache.items() if v[0] > now_m
            }


_QUOTA_STATE = DailyQuotaState()
_SCHEDULER_TASK: Optional[asyncio.Task] = None
_SYNC_LOCK = asyncio.Lock()


def _deterministic_acoustic_features(title: str, artist: str, genre: str) -> Tuple[float, float, float, List[str]]:
    """
    Estimate consistent acoustic defaults (`bpm`, `energy`, `valence`, `mood_tags`)
    when external streaming metadata APIs do not return raw audio analysis frames.
    """
    digest = hashlib.md5(f"{artist}:{title}".lower().encode("utf-8")).digest()
    g_low = (genre or "").lower()

    if "vocaloid" in g_low:
        base_bpm, span_bpm = 132.0, 46.0
        base_energy, base_valence = 0.76, 0.62
    elif "k-pop" in g_low:
        base_bpm, span_bpm = 118.0, 32.0
        base_energy, base_valence = 0.78, 0.68
    elif "j-pop" in g_low:
        base_bpm, span_bpm = 122.0, 38.0
        base_energy, base_valence = 0.72, 0.64
    elif "chinese" in g_low:
        base_bpm, span_bpm = 92.0, 36.0
        base_energy, base_valence = 0.52, 0.56
    else:
        base_bpm, span_bpm = 112.0, 34.0
        base_energy, base_valence = 0.70, 0.63

    bpm = round(base_bpm + (digest[0] / 255.0) * span_bpm, 1)
    energy = round(min(0.96, max(0.25, base_energy + ((digest[1] / 255.0) - 0.5) * 0.28)), 2)
    valence = round(min(0.95, max(0.22, base_valence + ((digest[2] / 255.0) - 0.5) * 0.32)), 2)

    moods: List[str] = []
    if energy >= 0.76:
        moods.append("high-energy")
    elif energy <= 0.48:
        moods.append("chill")
    else:
        moods.append("groovy")

    if valence >= 0.68:
        moods.append("uplifting")
    elif valence <= 0.42:
        moods.append("melancholic")
    else:
        moods.append("emotional")

    if bpm >= 135:
        moods.append("fast-tempo")
    return bpm, energy, valence, moods


def is_valid_music_track(title: str, duration_seconds: int) -> bool:
    """Filter out advertisements, teasers (<45s), livestreams/podcasts (>660s), and crossfades."""
    if not title or len(title.strip()) < 1:
        return False
    if NON_SONG_FILTER_RE.search(title):
        return False
    if duration_seconds and (duration_seconds < 45 or duration_seconds > 660):
        return False
    return True


def classify_genre_and_subgenre(
    *,
    title: str,
    artist_name: str,
    raw_genre_hint: str = "",
    country_hint: str = "",
    is_vocadb: bool = False,
    release_year: int = 2024,
) -> Tuple[str, str, Optional[Dict[str, Any]]]:
    """
    Classify any external track into CrowdSonic's canonical 5 major genres & 15 subgenres
    (`STYLE_TAG_CATALOG`) and attach `producer_credit` if the creator is a known Vocaloid P主.
    """
    combined = f"{title} {artist_name} {raw_genre_hint}".lower()
    hint_low = (raw_genre_hint or "").lower()
    c_low = (country_hint or "").lower()

    # Check if artist matches a known Vocaloid P主 or solo alias (excluding generic voicebank group 'miku')
    matched_producer: Optional[Dict[str, Any]] = None
    art_low = (artist_name or "").strip().lower()
    if art_low in PRODUCER_CANONICAL_LOOKUP and PRODUCER_CANONICAL_LOOKUP[art_low][0].lower() != "miku":
        p_canon, p_aliases = PRODUCER_CANONICAL_LOOKUP[art_low]
        matched_producer = {
            "producer": p_canon,
            "aliases": p_aliases,
            "search_blob": " ".join(p_aliases + [artist_name, title]),
        }
    else:
        # Sort longer specific aliases first; use word-boundary regex for short ASCII aliases (e.g. 'kz', 'ryo')
        for alias_key in sorted(PRODUCER_CANONICAL_LOOKUP.keys(), key=len, reverse=True):
            p_canon, p_aliases = PRODUCER_CANONICAL_LOOKUP[alias_key]
            if p_canon.lower() == "miku":
                continue
            if re.match(r"^[a-z0-9*+-]{2,4}$", alias_key):
                hit = bool(re.search(rf"(?<![a-z0-9]){re.escape(alias_key)}(?![a-z0-9])", art_low))
            else:
                hit = len(alias_key) >= 2 and alias_key in art_low
            if hit:
                matched_producer = {
                    "producer": p_canon,
                    "aliases": p_aliases,
                    "search_blob": " ".join(p_aliases + [artist_name, title]),
                }
                break

    # 1. Vocaloid
    if is_vocadb or "vocaloid" in hint_low or VOCALOID_SYNTH_VOICE_RE.search(combined):
        if "rock" in combined or "band" in combined:
            return "Vocaloid", "Vocaloid Rock / Band", matched_producer
        if release_year <= 2017:
            return "Vocaloid", "Vocaloid Hall of Legend", matched_producer
        return "Vocaloid", "Vocaloid Electro / Pop", matched_producer

    # 2. K-Pop
    if "k-pop" in hint_low or "korean" in hint_low or KR_HANGUL_RE.search(f"{title} {artist_name}") or c_low == "kr":
        if any(k in hint_low for k in ("hip-hop", "rap", "r&b", "soul")):
            return "K-Pop", "K-R&B / Hip-Hop", None
        if any(k in combined for k in ("ost", "soundtrack", "ballad", "band")):
            return "K-Pop", "K-Ballad / Band / OST", None
        return "K-Pop", "K-Pop Idol / Dance", None

    # 3. J-Pop (Includes Anime/アニメ/動畫 across all store regions, Japanese Kana, or known Vocaloid P主 unit)
    if (
        "j-pop" in hint_low
        or "japanese" in hint_low
        or "anime" in hint_low
        or "アニメ" in hint_low
        or "動畫" in hint_low
        or "动画" in hint_low
        or "kayokyoku" in hint_low
        or JP_KANA_RE.search(f"{title} {artist_name}")
        or matched_producer is not None
        or (c_low == "jp" and CJK_HAN_RE.search(f"{title} {artist_name}"))
    ):
        if any(k in combined for k in ("anime", "アニメ", "動畫", "动画")) or matched_producer is not None:
            return "J-Pop", "Anime J-Pop", matched_producer
        if "rock" in combined or "band" in combined:
            return "J-Pop", "J-Rock / Band Pop", matched_producer
        return "J-Pop", "J-Pop Mainstream", matched_producer

    # 4. Chinese Classic / Mandopop / Cantopop / Taiwanese (Must contain CJK or explicit Chinese genre; never pure ASCII covers)
    has_cjk_text = bool(CJK_HAN_RE.search(f"{title} {artist_name}"))
    if has_cjk_text or any(
        k in hint_low for k in ("mandopop", "cantopop", "chinese", "taiwan", "c-pop", "國語", "華語", "粵語", "台語")
    ):
        if "cantopop" in hint_low or c_low == "hk" or "粵" in combined:
            return "Chinese Classic", "Cantopop Golden Era", None
        if "taiwan" in hint_low or "台語" in combined or "folk" in hint_low:
            return "Chinese Classic", "Taiwanese / Folk Classic", None
        return "Chinese Classic", "Mandopop Classic", None

    # 5. Western Pop
    if any(k in hint_low for k in ("dance", "electronic", "house", "synth", "edm")):
        return "Western Pop", "Dance / Synth Pop", None
    if any(k in hint_low for k in ("rock", "alternative", "indie", "metal", "punk")):
        return "Western Pop", "Alt / Pop Rock", None
    return "Western Pop", "Mainstream Western Pop", None


def _has_real_credential(val: str) -> bool:
    v = (val or "").strip()
    return bool(v) and not v.lower().startswith("your-") and not v.startswith("CHANGE_ME")


class CatalogExpansionService:
    """Dual-Track Hybrid Music Catalog Expansion Engine."""

    @staticmethod
    def get_quota_status() -> Dict[str, Any]:
        _QUOTA_STATE.ensure_today()
        return {
            "utc_date": _QUOTA_STATE.utc_date,
            "scheduler_enabled": settings.ENABLE_CATALOG_SCHEDULER,
            "low_cost_requests": {
                "used": _QUOTA_STATE.low_cost_requests_used,
                "daily_limit": settings.CATALOG_DAILY_LOW_COST_REQUEST_LIMIT,
                "remaining": max(
                    0,
                    settings.CATALOG_DAILY_LOW_COST_REQUEST_LIMIT
                    - _QUOTA_STATE.low_cost_requests_used,
                ),
            },
            "youtube_search_units": {
                "used": _QUOTA_STATE.youtube_search_units_used,
                "daily_budget": settings.CATALOG_SEARCH_YOUTUBE_QUOTA_BUDGET,
                "configured": _has_real_credential(settings.YOUTUBE_API_KEY),
            },
            "youtube_scheduled_units": {
                "used": _QUOTA_STATE.youtube_scheduled_units_used,
                "daily_budget": settings.CATALOG_DAILY_YOUTUBE_QUOTA_BUDGET,
            },
            "tracks_added_today": {
                "on_demand_search": _QUOTA_STATE.search_tracks_added_today,
                "daily_scheduled": _QUOTA_STATE.scheduled_tracks_added_today,
                "daily_scheduled_cap": settings.CATALOG_DAILY_BATCH_MAX_TRACKS,
            },
            "last_scheduled_sync_at": _QUOTA_STATE.last_scheduled_sync_at,
            "last_scheduled_summary": _QUOTA_STATE.last_scheduled_summary,
        }

    @staticmethod
    def _consume_low_cost_budget(cost: int = 1) -> bool:
        _QUOTA_STATE.ensure_today()
        if (
            _QUOTA_STATE.low_cost_requests_used + cost
            > settings.CATALOG_DAILY_LOW_COST_REQUEST_LIMIT
        ):
            return False
        _QUOTA_STATE.low_cost_requests_used += cost
        return True

    @classmethod
    async def _get_spotify_client_token(cls, client: httpx.AsyncClient) -> Optional[str]:
        if not (
            _has_real_credential(settings.SPOTIFY_CLIENT_ID)
            and _has_real_credential(settings.SPOTIFY_CLIENT_SECRET)
        ):
            return None

        now = time.monotonic()
        if _QUOTA_STATE.spotify_client_token and now < _QUOTA_STATE.spotify_token_expires_at:
            return _QUOTA_STATE.spotify_client_token

        if not cls._consume_low_cost_budget(1):
            return None

        raw_basic = f"{settings.SPOTIFY_CLIENT_ID}:{settings.SPOTIFY_CLIENT_SECRET}".encode("utf-8")
        b64_auth = base64.b64encode(raw_basic).decode("ascii")
        try:
            resp = await client.post(
                SPOTIFY_TOKEN_URL,
                headers={
                    "Authorization": f"Basic {b64_auth}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={"grant_type": "client_credentials"},
                timeout=6.0,
            )
            if resp.status_code != 200:
                return None
            payload = resp.json()
            tok = payload.get("access_token")
            expires_in = int(payload.get("expires_in", 3600))
            if tok:
                _QUOTA_STATE.spotify_client_token = tok
                _QUOTA_STATE.spotify_token_expires_at = now + max(60, expires_in - 120)
                return tok
        except Exception:
            return None
        return None

    @classmethod
    async def _fetch_spotify_candidates(
        cls,
        client: httpx.AsyncClient,
        search_text: str,
        genre_override: Optional[Tuple[str, str]] = None,
        limit: int = 10,
    ) -> List[NormalizedCandidateTrack]:
        token = await cls._get_spotify_client_token(client)
        if not token or not cls._consume_low_cost_budget(1):
            return []

        try:
            resp = await client.get(
                f"{SPOTIFY_API_BASE}/search",
                headers={"Authorization": f"Bearer {token}"},
                params={"q": search_text, "type": "track", "limit": limit},
                timeout=7.0,
            )
            if resp.status_code != 200:
                return []
            items = resp.json().get("tracks", {}).get("items", []) or []
        except Exception:
            return []

        results: List[NormalizedCandidateTrack] = []
        for item in items:
            title = sanitize_user_text(item.get("name"), max_length=250, default="")
            dur_sec = int((item.get("duration_ms") or 210_000) // 1000)
            if not is_valid_music_track(title, dur_sec):
                continue

            artists_arr = item.get("artists") or []
            artist_name = sanitize_user_text(
                artists_arr[0].get("name") if artists_arr else "Unknown Artist",
                max_length=250,
                default="Unknown Artist",
            )
            album_obj = item.get("album") or {}
            album_title = sanitize_user_text(
                album_obj.get("name") or f"{title} - Single",
                max_length=250,
                default=f"{title} - Single",
            )
            rel_date = str(album_obj.get("release_date") or "2024")
            rel_year = int(rel_date[:4]) if rel_date[:4].isdigit() else 2024
            images = album_obj.get("images") or []
            cover_url = images[0].get("url") if images else None
            isrc = (item.get("external_ids") or {}).get("isrc")
            popularity = int(item.get("popularity") or 65)
            est_views = int(max(30_000, (10 ** (3.8 + (popularity / 100.0) * 3.4))))

            genre, subgenre, prod_credit = classify_genre_and_subgenre(
                title=title,
                artist_name=artist_name,
                release_year=rel_year,
            )
            if genre_override:
                genre, subgenre = genre_override

            auth_res = classify_track_authenticity(
                title=title,
                artist_name=artist_name,
                album_title=album_title,
                is_known_vocaloid_producer=bool(prod_credit),
            )
            is_official = auth_res["is_official_release"]
            is_verified = auth_res["is_verified_label"]
            results.append(
                NormalizedCandidateTrack(
                    title=title,
                    artist_name=artist_name,
                    album_title=album_title,
                    genre=genre,
                    subgenre=subgenre,
                    release_year=rel_year,
                    track_number=max(1, int(item.get("track_number") or 1)),
                    duration_seconds=dur_sec,
                    isrc=isrc,
                    spotify_id=item.get("id"),
                    preview_url=item.get("preview_url"),
                    cover_url=cover_url,
                    view_count=est_views if is_official else min(est_views, 45_000),
                    channel_name=f"{artist_name} - Topic" if is_verified else artist_name,
                    version_tag=auth_res["suggested_version_tag"],
                    is_official_release=is_official,
                    channel_verified=is_verified,
                    source_platform="spotify",
                    spotify_album_id=album_obj.get("id"),
                    producer_credit=prod_credit,
                )
            )
        return results

    @staticmethod
    def _infer_itunes_countries(search_text: str, genre_hint: str = "") -> List[str]:
        g_low = (genre_hint or "").lower()
        if "vocaloid" in g_low or "j-pop" in g_low or JP_KANA_RE.search(search_text):
            return ["jp"]
        if "k-pop" in g_low or KR_HANGUL_RE.search(search_text):
            return ["kr"]
        if "chinese" in g_low:
            return ["tw", "hk"]
        if CJK_HAN_RE.search(search_text):
            # Query JP store first so Kanji anime/J-Pop titles fetch official Japanese masters first
            return ["jp", "tw"]
        return ["us", "jp"]

    @classmethod
    async def _batch_fetch_itunes_album_copyrights(
        cls,
        client: httpx.AsyncClient,
        collection_ids: List[str],
        country: str,
    ) -> Dict[str, str]:
        """Batch-fetch `copyright` (`℗ ...`) metadata for iTunes albums in a single HTTP lookup."""
        unique_ids = [cid for cid in dict.fromkeys(collection_ids) if cid and cid.isdigit()][:20]
        if not unique_ids or not cls._consume_low_cost_budget(1):
            return {}
        try:
            resp = await client.get(
                ITUNES_LOOKUP_URL,
                params={"id": ",".join(unique_ids), "country": country},
                timeout=6.0,
            )
            if resp.status_code != 200:
                return {}
            out: Dict[str, str] = {}
            for row in resp.json().get("results") or []:
                cid = str(row.get("collectionId") or "").strip()
                copy_txt = str(row.get("copyright") or "").strip()
                if cid and copy_txt:
                    out[cid] = copy_txt
            return out
        except Exception:
            return {}

    @classmethod
    async def _fetch_itunes_candidates(
        cls,
        client: httpx.AsyncClient,
        search_text: str,
        countries: Optional[List[str]] = None,
        genre_override: Optional[Tuple[str, str]] = None,
        limit: int = 12,
    ) -> List[NormalizedCandidateTrack]:
        target_countries = countries or cls._infer_itunes_countries(
            search_text, genre_override[0] if genre_override else ""
        )
        results: List[NormalizedCandidateTrack] = []
        seen_track_ids: Set[str] = set()

        for country in target_countries:
            if not cls._consume_low_cost_budget(1):
                break
            try:
                resp = await client.get(
                    ITUNES_SEARCH_URL,
                    params={
                        "term": search_text,
                        "country": country,
                        "media": "music",
                        "entity": "song",
                        "limit": limit,
                    },
                    timeout=7.0,
                )
                if resp.status_code != 200:
                    continue
                items = resp.json().get("results") or []
            except Exception:
                continue

            col_ids_in_batch = [
                str(it.get("collectionId"))
                for it in items
                if it.get("collectionId")
            ]
            copyright_map = await cls._batch_fetch_itunes_album_copyrights(
                client, col_ids_in_batch, country
            )

            for item in items:
                tid = str(item.get("trackId") or "").strip()
                if not tid or tid in seen_track_ids:
                    continue
                seen_track_ids.add(tid)

                title = sanitize_user_text(item.get("trackName"), max_length=250, default="")
                dur_sec = int((item.get("trackTimeMillis") or 210_000) // 1000)
                if not is_valid_music_track(title, dur_sec):
                    continue

                artist_name = sanitize_user_text(
                    item.get("artistName"), max_length=250, default="Unknown Artist"
                )
                album_title = sanitize_user_text(
                    item.get("collectionName") or f"{title} - Single",
                    max_length=250,
                    default=f"{title} - Single",
                )
                rel_raw = str(item.get("releaseDate") or "2024")
                rel_year = int(rel_raw[:4]) if rel_raw[:4].isdigit() else 2024
                raw_art = str(item.get("artworkUrl100") or "")
                cover_url = (
                    raw_art.replace("100x100bb", "600x600bb") if raw_art else None
                )
                raw_genre = str(item.get("primaryGenreName") or "")

                genre, subgenre, prod_credit = classify_genre_and_subgenre(
                    title=title,
                    artist_name=artist_name,
                    raw_genre_hint=raw_genre,
                    country_hint=country,
                    release_year=rel_year,
                )
                if genre_override:
                    genre, subgenre = genre_override

                # Prevent post-2012 modern indie/meme uploads from entering `#中文老歌` (70–00年代經典金曲)
                if genre == "Chinese Classic" and rel_year > 2012 and not re.search(
                    r"(remaster|精選|經典|紀念|greatest\s*hits|collection)", album_title, re.IGNORECASE
                ):
                    continue

                collection_id = (
                    str(item.get("collectionId")) if item.get("collectionId") else None
                )
                copy_txt = copyright_map.get(collection_id or "", "")
                auth_res = classify_track_authenticity(
                    title=title,
                    artist_name=artist_name,
                    album_title=album_title,
                    copyright_text=copy_txt,
                    is_known_vocaloid_producer=bool(prod_credit),
                )
                is_official = auth_res["is_official_release"]
                is_verified = auth_res["is_verified_label"]
                est_views = (
                    850_000 if (is_official and is_verified) else 35_000 if is_official else 12_000
                )
                results.append(
                    NormalizedCandidateTrack(
                        title=title,
                        artist_name=artist_name,
                        album_title=album_title,
                        genre=genre,
                        subgenre=subgenre,
                        release_year=rel_year,
                        track_number=max(1, int(item.get("trackNumber") or 1)),
                        duration_seconds=dur_sec,
                        apple_music_id=tid,
                        preview_url=item.get("previewUrl"),
                        cover_url=cover_url,
                        view_count=est_views,
                        channel_name=(
                            copy_txt[:250]
                            if copy_txt
                            else (f"{artist_name} - Topic" if is_verified else artist_name)
                        ),
                        version_tag=auth_res["suggested_version_tag"],
                        is_official_release=is_official,
                        channel_verified=is_verified,
                        source_platform="itunes",
                        itunes_collection_id=collection_id,
                        itunes_country=country,
                        copyright_text=copy_txt,
                        producer_credit=prod_credit,
                    )
                )
        return results

    @classmethod
    async def _fetch_vocadb_candidates(
        cls,
        client: httpx.AsyncClient,
        search_text: str,
        sort_mode: str = "FavoritedTimes",
        limit: int = 12,
    ) -> List[NormalizedCandidateTrack]:
        if not cls._consume_low_cost_budget(1):
            return []

        params: Dict[str, Any] = {
            "start": 0,
            "maxResults": limit,
            "getTotalCount": "false",
            "sort": sort_mode,
            "songTypes": "Original",
            "onlyWithPVs": "true",
            "fields": "Albums,Artists,PVs,ThumbUrl",
            "lang": "Default",
        }
        if search_text.strip():
            params["query"] = search_text.strip()
            params["nameMatchMode"] = "Auto"

        try:
            resp = await client.get(
                VOCADB_SONGS_URL,
                params=params,
                headers={"User-Agent": "CrowdSonic-CatalogSync/1.0"},
                timeout=8.0,
            )
            if resp.status_code != 200:
                return []
            items = resp.json().get("items") or []
        except Exception:
            return []

        results: List[NormalizedCandidateTrack] = []
        for item in items:
            if str(item.get("songType") or "Original") != "Original":
                continue
            title = sanitize_user_text(item.get("defaultName") or item.get("name"), max_length=250, default="")
            dur_sec = int(item.get("lengthSeconds") or 210)
            if not is_valid_music_track(title, dur_sec):
                continue

            # Extract primary producer (P主) from VocaDB artists array
            producer_name = ""
            for art_entry in item.get("artists") or []:
                categories = str(art_entry.get("categories") or "")
                roles = str(art_entry.get("effectiveRoles") or "")
                if "Producer" in categories or "Composer" in roles:
                    producer_name = sanitize_user_text(
                        art_entry.get("name"), max_length=180, default=""
                    )
                    if producer_name:
                        break
            if not producer_name:
                raw_art_str = str(item.get("artistString") or "Miku")
                producer_name = sanitize_user_text(
                    raw_art_str.split(" feat.")[0].strip() or "Miku",
                    max_length=180,
                    default="Miku",
                )
            if producer_name.strip().lower() in ("初音ミク", "初音未来", "hatsune miku", "miku"):
                producer_name = "Miku"

            albums_arr = item.get("albums") or []
            album_title = sanitize_user_text(
                albums_arr[0].get("name") if albums_arr else f"{producer_name} Vocaloid Works",
                max_length=250,
                default=f"{producer_name} Vocaloid Works",
            )
            pub_date = str(item.get("publishDate") or "2024")
            rel_year = int(pub_date[:4]) if pub_date[:4].isdigit() else 2024

            yt_id: Optional[str] = None
            cover_url: Optional[str] = item.get("thumbUrl")
            for pv in item.get("pvs") or []:
                if str(pv.get("service") or "").lower() == "youtube" and pv.get("pvId"):
                    cand_id = str(pv.get("pvId")).strip()
                    if re.match(r"^[A-Za-z0-9_-]{11}$", cand_id):
                        yt_id = cand_id
                        if not cover_url:
                            cover_url = f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg"
                        break

            favs = int(item.get("favoritedTimes") or 0)
            rating = int(item.get("ratingScore") or 0)
            is_known_p = producer_name.strip().lower() in PRODUCER_CANONICAL_LOOKUP
            if search_text.strip() and not is_known_p and favs < 5 and rating < 20:
                # Skip obscure 0-favorite homonym uploads on free-text search
                continue

            est_views = max(4_000, favs * 1800 + rating * 400)
            subgenre = (
                "Vocaloid Hall of Legend"
                if est_views >= 2_500_000
                else "Vocaloid Electro / Pop"
            )

            auth_res = classify_track_authenticity(
                title=title,
                artist_name=producer_name,
                album_title=album_title,
                is_known_vocaloid_producer=is_known_p or favs >= 15 or rating >= 60,
            )
            is_official = auth_res["is_official_release"]
            is_verified = bool(is_official and (is_known_p or favs >= 15 or rating >= 60))

            prod_credit = {
                "producer": producer_name,
                "aliases": [producer_name],
                "search_blob": f"{producer_name} {item.get('artistString', '')} {title}",
            }

            results.append(
                NormalizedCandidateTrack(
                    title=title,
                    artist_name=producer_name,
                    album_title=album_title,
                    genre="Vocaloid",
                    subgenre=subgenre,
                    release_year=rel_year,
                    track_number=1,
                    duration_seconds=dur_sec if dur_sec > 0 else 210,
                    youtube_video_id=yt_id,
                    cover_url=cover_url,
                    view_count=est_views,
                    channel_name=f"{producer_name} Official" if is_verified else producer_name,
                    version_tag=(
                        f"Vocaloid Original · {producer_name}"
                        if is_official
                        else auth_res["suggested_version_tag"]
                    ),
                    is_official_release=is_official,
                    channel_verified=is_verified,
                    source_platform="vocadb",
                    producer_credit=prod_credit,
                )
            )
        return results

    @classmethod
    async def _fetch_youtube_fallback_candidates(
        cls,
        client: httpx.AsyncClient,
        search_text: str,
        is_scheduled: bool = False,
        genre_override: Optional[Tuple[str, str]] = None,
        limit: int = 5,
    ) -> List[NormalizedCandidateTrack]:
        """
        Optional high-cost fallback (101 quota units per call: 100 search.list + 1 videos.list).
        Strictly gated by YOUTUBE_API_KEY availability and daily quota budget.
        """
        if not _has_real_credential(settings.YOUTUBE_API_KEY):
            return []

        _QUOTA_STATE.ensure_today()
        unit_cost = 101
        if is_scheduled:
            if (
                _QUOTA_STATE.youtube_scheduled_units_used + unit_cost
                > settings.CATALOG_DAILY_YOUTUBE_QUOTA_BUDGET
            ):
                return []
            _QUOTA_STATE.youtube_scheduled_units_used += unit_cost
        else:
            if (
                _QUOTA_STATE.youtube_search_units_used + unit_cost
                > settings.CATALOG_SEARCH_YOUTUBE_QUOTA_BUDGET
            ):
                return []
            _QUOTA_STATE.youtube_search_units_used += unit_cost

        try:
            s_resp = await client.get(
                YOUTUBE_SEARCH_URL,
                params={
                    "part": "snippet",
                    "q": search_text,
                    "type": "video",
                    "videoCategoryId": "10",  # Music category
                    "maxResults": limit,
                    "key": settings.YOUTUBE_API_KEY,
                },
                timeout=7.0,
            )
            if s_resp.status_code != 200:
                return []
            s_items = s_resp.json().get("items") or []
            video_ids = [
                it.get("id", {}).get("videoId")
                for it in s_items
                if it.get("id", {}).get("videoId")
            ]
            if not video_ids:
                return []

            v_resp = await client.get(
                YOUTUBE_VIDEOS_URL,
                params={
                    "part": "snippet,contentDetails,statistics",
                    "id": ",".join(video_ids),
                    "key": settings.YOUTUBE_API_KEY,
                },
                timeout=7.0,
            )
            if v_resp.status_code != 200:
                return []
            v_items = v_resp.json().get("items") or []
        except Exception:
            return []

        results: List[NormalizedCandidateTrack] = []
        for v in v_items:
            vid = str(v.get("id") or "").strip()
            snippet = v.get("snippet") or {}
            raw_title = sanitize_user_text(snippet.get("title"), max_length=250, default="")
            channel_title = sanitize_user_text(
                snippet.get("channelTitle"), max_length=200, default="YouTube Music"
            )
            iso_dur = str((v.get("contentDetails") or {}).get("duration") or "PT3M30S")
            m_dur = ISO8601_DURATION_RE.match(iso_dur)
            if m_dur:
                h = int(m_dur.group(1) or 0)
                m = int(m_dur.group(2) or 0)
                s = int(m_dur.group(3) or 0)
                dur_sec = h * 3600 + m * 60 + s
            else:
                dur_sec = 210

            if not is_valid_music_track(raw_title, dur_sec):
                continue

            artist_clean = re.sub(r"\s*-\s*Topic$", "", channel_title, flags=re.IGNORECASE).strip()
            artist_clean = re.sub(r"\s*Official.*$", "", artist_clean, flags=re.IGNORECASE).strip() or channel_title
            pub_at = str(snippet.get("publishedAt") or "2024")
            rel_year = int(pub_at[:4]) if pub_at[:4].isdigit() else 2024
            views = int((v.get("statistics") or {}).get("viewCount") or 100_000)

            genre, subgenre, prod_credit = classify_genre_and_subgenre(
                title=raw_title,
                artist_name=artist_clean,
                release_year=rel_year,
            )
            if genre_override:
                genre, subgenre = genre_override

            auth_res = classify_track_authenticity(
                title=raw_title,
                artist_name=artist_clean,
                album_title=f"{artist_clean} Singles",
                channel_name=channel_title,
                is_known_vocaloid_producer=bool(prod_credit),
            )
            is_official = auth_res["is_official_release"]
            is_topic_or_official = bool(
                is_official
                and (
                    auth_res["is_verified_label"]
                    or channel_matches_artist(channel_title, artist_clean)
                    or " - topic" in channel_title.lower()
                    or "official" in channel_title.lower()
                    or "vevo" in channel_title.lower()
                )
            )

            results.append(
                NormalizedCandidateTrack(
                    title=raw_title,
                    artist_name=artist_clean,
                    album_title=f"{artist_clean} Singles",
                    genre=genre,
                    subgenre=subgenre,
                    release_year=rel_year,
                    track_number=1,
                    duration_seconds=dur_sec,
                    youtube_video_id=vid,
                    cover_url=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                    view_count=max(1000, views),
                    channel_name=channel_title,
                    version_tag=(
                        "Official MV / Topic"
                        if is_topic_or_official
                        else auth_res["suggested_version_tag"]
                        if not is_official
                        else "Official MV / YouTube"
                    ),
                    is_official_release=is_official,
                    channel_verified=is_topic_or_official,
                    source_platform="youtube",
                    producer_credit=prod_credit,
                )
            )
        return results

    @classmethod
    async def upsert_candidates_to_db(
        cls,
        db: AsyncSession,
        candidates: List[NormalizedCandidateTrack],
        max_new_tracks: int = 50,
    ) -> Tuple[int, int, List[uuid.UUID]]:
        """
        Idempotently persist or enrich `Artist`, `Album`, and `Track` entities using
        `dedup_fingerprint` so cross-platform canonical releases merge cleanly without duplicates.
        Returns `(added_count, enriched_count, new_track_ids)`.
        """
        added_count = 0
        enriched_count = 0
        new_track_ids: List[uuid.UUID] = []

        artist_cache: Dict[str, Artist] = {}
        album_cache: Dict[Tuple[uuid.UUID, str], Album] = {}

        for cand in candidates:
            if added_count >= max_new_tracks:
                break

            fingerprint = compute_track_dedup_fingerprint(
                isrc=cand.isrc,
                title=cand.title,
                artist_name=cand.artist_name,
                platform="canonical" if cand.is_official_release else cand.source_platform,
                publisher_id_or_name="official" if cand.is_official_release else cand.channel_name,
                is_official_canonical=cand.is_official_release,
            )

            # Also check meta fingerprint fallback so ISRC-equipped Spotify row merges with keyless iTunes row
            meta_fingerprint = compute_track_dedup_fingerprint(
                isrc=None,
                title=cand.title,
                artist_name=cand.artist_name,
                platform="canonical",
                publisher_id_or_name="official",
                is_official_canonical=True,
            )

            existing_stmt = select(Track).where(
                Track.dedup_fingerprint.in_(
                    list({fingerprint, meta_fingerprint})
                    if cand.is_official_release
                    else [fingerprint]
                )
            )
            existing_track = (await db.execute(existing_stmt)).scalars().first()

            if existing_track:
                changed = False
                if cand.spotify_id and not existing_track.spotify_id:
                    existing_track.spotify_id = cand.spotify_id
                    changed = True
                if cand.apple_music_id and not existing_track.apple_music_id:
                    existing_track.apple_music_id = cand.apple_music_id
                    changed = True
                if cand.youtube_video_id and not existing_track.youtube_video_id:
                    existing_track.youtube_video_id = cand.youtube_video_id
                    changed = True
                if cand.preview_url and not existing_track.preview_url:
                    existing_track.preview_url = cand.preview_url
                    changed = True
                if cand.cover_url and not existing_track.cover_url:
                    existing_track.cover_url = cand.cover_url
                    changed = True
                if cand.isrc and not existing_track.isrc:
                    existing_track.isrc = cand.isrc
                    changed = True

                pubs = dict(existing_track.platform_publishers or {})
                if cand.itunes_collection_id and "itunes_collection_id" not in pubs:
                    pubs["itunes_collection_id"] = cand.itunes_collection_id
                    pubs["itunes_country"] = cand.itunes_country
                    changed = True
                if cand.spotify_album_id and "spotify_album_id" not in pubs:
                    pubs["spotify_album_id"] = cand.spotify_album_id
                    changed = True
                if cand.producer_credit and "producer_credit" not in pubs:
                    pubs["producer_credit"] = cand.producer_credit
                    changed = True
                if changed:
                    existing_track.platform_publishers = pubs
                    enriched_count += 1
                continue

            # Resolve or create Artist
            art_key = cand.artist_name.strip().lower()
            artist_obj = artist_cache.get(art_key)
            if not artist_obj:
                art_res = await db.execute(
                    select(Artist).where(func.lower(Artist.name) == art_key)
                )
                artist_obj = art_res.scalars().first()
                if not artist_obj:
                    artist_obj = Artist(
                        name=cand.artist_name.strip(),
                        primary_genre=cand.genre,
                        verified=cand.channel_verified,
                        popularity_score=82.0,
                    )
                    db.add(artist_obj)
                    await db.flush()
                artist_cache[art_key] = artist_obj

            # Resolve or create Album
            alb_key = (artist_obj.id, cand.album_title.strip().lower())
            album_obj = album_cache.get(alb_key)
            if not album_obj:
                alb_res = await db.execute(
                    select(Album).where(
                        Album.artist_id == artist_obj.id,
                        func.lower(Album.title) == cand.album_title.strip().lower(),
                    )
                )
                album_obj = alb_res.scalars().first()
                if not album_obj:
                    album_obj = Album(
                        title=cand.album_title.strip(),
                        artist_id=artist_obj.id,
                        genre=cand.genre,
                        subgenre=cand.subgenre,
                        release_year=cand.release_year,
                        cover_url=cand.cover_url,
                    )
                    db.add(album_obj)
                    await db.flush()
                elif cand.cover_url and not album_obj.cover_url:
                    album_obj.cover_url = cand.cover_url
                album_cache[alb_key] = album_obj

            bpm, energy, valence, moods = _deterministic_acoustic_features(
                cand.title, cand.artist_name, cand.genre
            )
            publishers_payload: Dict[str, Any] = {
                cand.source_platform: {"publisher_name": cand.channel_name}
            }
            if cand.itunes_collection_id:
                publishers_payload["itunes_collection_id"] = cand.itunes_collection_id
                publishers_payload["itunes_country"] = cand.itunes_country
            if cand.spotify_album_id:
                publishers_payload["spotify_album_id"] = cand.spotify_album_id
            if cand.copyright_text:
                publishers_payload["copyright"] = cand.copyright_text
            if cand.producer_credit:
                publishers_payload["producer_credit"] = cand.producer_credit

            q_enc = urllib.parse.quote_plus(f"{cand.title} {cand.artist_name}")
            links_cache: Dict[str, str] = {
                "spotify": (
                    f"https://open.spotify.com/track/{cand.spotify_id}"
                    if cand.spotify_id
                    else f"https://open.spotify.com/search/{q_enc}"
                ),
                "youtube_music": (
                    f"https://music.youtube.com/watch?v={cand.youtube_video_id}"
                    if cand.youtube_video_id
                    else f"https://music.youtube.com/search?q={q_enc}"
                ),
                "youtube": (
                    f"https://www.youtube.com/watch?v={cand.youtube_video_id}"
                    if cand.youtube_video_id
                    else f"https://www.youtube.com/results?search_query={q_enc}"
                ),
            }

            new_track = Track(
                dedup_fingerprint=fingerprint,
                isrc=cand.isrc,
                title=cand.title,
                artist_id=artist_obj.id,
                album_id=album_obj.id,
                release_year=cand.release_year,
                track_number=cand.track_number,
                genre=cand.genre,
                subgenre=cand.subgenre,
                spotify_id=cand.spotify_id,
                youtube_video_id=cand.youtube_video_id,
                apple_music_id=cand.apple_music_id,
                preview_url=cand.preview_url,
                cover_url=cand.cover_url,
                platform_publishers=publishers_payload,
                platform_links_cache=links_cache,
                view_count=cand.view_count,
                channel_name=cand.channel_name,
                version_tag=cand.version_tag,
                is_official_release=cand.is_official_release,
                channel_verified=cand.channel_verified,
                crowd_upvotes=max(15, int(math.log10(max(10, cand.view_count)) * 18))
                if "math" in globals()
                else 85,
                crowd_downvotes=1,
                completion_rate=0.91,
                duration_seconds=cand.duration_seconds,
                chorus_start_sec=min(55, max(20, cand.duration_seconds // 4)),
                bpm=bpm,
                energy=energy,
                valence=valence,
                mood_tags=moods,
            )
            metrics = DisambiguationService.compute_disambiguation_metrics(new_track)
            new_track.crowd_trust_score = metrics["crowd_trust_score"]

            db.add(new_track)
            await db.flush()
            added_count += 1
            new_track_ids.append(new_track.id)

        if added_count > 0 or enriched_count > 0:
            await db.commit()
        return added_count, enriched_count, new_track_ids

    @classmethod
    async def expand_catalog_on_search(
        cls,
        db: AsyncSession,
        raw_query: str,
        client_identifier: str = "global",
    ) -> Dict[str, Any]:
        """
        Track 2 (Protected On-Demand Search Expansion):
        - Enforces per-client cooldown & 24h Negative/Query Cache.
        - Queries Spotify / iTunes / VocaDB in parallel first (0 YouTube quota),
          falling back to YouTube Data API ONLY if configured and < 2 candidates found.
        - Commits new deduplicated tracks immediately and returns `track_ids` ready for
          background full-album hydration.
        """
        _QUOTA_STATE.ensure_today()
        tag_tokens, free_text = parse_hashtags_and_text(raw_query)
        clean_text = sanitize_user_text(free_text or raw_query, max_length=120, default="").strip()
        clean_text = re.sub(r"^#+", "", clean_text).strip()

        if len(clean_text) < 2:
            return {
                "triggered": False,
                "reason": "搜尋關鍵字至少需 2 個字元才可啟動線上曲庫檢索",
                "added_count": 0,
                "enriched_count": 0,
                "new_track_ids": [],
            }

        now_m = time.monotonic()
        last_client_ts = _QUOTA_STATE.client_last_trigger.get(client_identifier, 0.0)
        if now_m - last_client_ts < settings.CATALOG_SEARCH_COOLDOWN_SECONDS:
            return {
                "triggered": False,
                "reason": "檢索冷卻中，請稍候數秒再試",
                "added_count": 0,
                "enriched_count": 0,
                "new_track_ids": [],
            }
        _QUOTA_STATE.client_last_trigger[client_identifier] = now_m

        norm_cache_key = normalize_music_text(f"{','.join(tag_tokens)}:{clean_text}")
        cached_entry = _QUOTA_STATE.query_cache.get(norm_cache_key)
        if cached_entry and cached_entry[0] > now_m:
            return {
                "triggered": False,
                "cached": True,
                "reason": "此關鍵字於 24 小時內已完成線上曲庫同步",
                "added_count": 0,
                "enriched_count": 0,
                "new_track_ids": [],
            }

        # Determine if user explicitly locked a #genre tag during search
        genre_override: Optional[Tuple[str, str]] = None
        joined_tags_low = " ".join(tag_tokens).lower()
        if "vocaloid" in joined_tags_low or "ボカロ" in joined_tags_low:
            genre_override = ("Vocaloid", "Vocaloid Electro / Pop")
        elif "k-pop" in joined_tags_low or "kpop" in joined_tags_low:
            genre_override = ("K-Pop", "K-Pop Idol / Dance")
        elif "j-pop" in joined_tags_low or "jpop" in joined_tags_low:
            genre_override = ("J-Pop", "J-Pop Mainstream")

        should_query_vocadb = bool(
            (genre_override and genre_override[0] == "Vocaloid")
            or JP_KANA_RE.search(clean_text)
            or VOCALOID_SYNTH_VOICE_RE.search(clean_text)
            or clean_text.lower() in PRODUCER_CANONICAL_LOOKUP
        )

        candidates: List[NormalizedCandidateTrack] = []
        async with httpx.AsyncClient(follow_redirects=True) as http_client:
            tasks = [
                cls._fetch_spotify_candidates(
                    http_client, clean_text, genre_override=genre_override, limit=10
                ),
                cls._fetch_itunes_candidates(
                    http_client, clean_text, genre_override=genre_override, limit=12
                ),
            ]
            if should_query_vocadb:
                tasks.append(
                    cls._fetch_vocadb_candidates(http_client, clean_text, limit=10)
                )

            batch_lists = await asyncio.gather(*tasks, return_exceptions=True)
            for res_list in batch_lists:
                if isinstance(res_list, list):
                    candidates.extend(res_list)

            # High-cost YouTube fallback ONLY when low-cost sources yielded < 2 tracks
            if len(candidates) < 2:
                yt_cands = await cls._fetch_youtube_fallback_candidates(
                    http_client,
                    clean_text,
                    is_scheduled=False,
                    genre_override=genre_override,
                    limit=5,
                )
                candidates.extend(yt_cands)

        added, enriched, new_ids = await cls.upsert_candidates_to_db(
            db=db,
            candidates=candidates,
            max_new_tracks=20,
        )
        _QUOTA_STATE.search_tracks_added_today += added
        # Cache query for 24 hours (Negative Cache if 0 found, preventing repeated external calls)
        _QUOTA_STATE.query_cache[norm_cache_key] = (now_m + 86400.0, added)

        return {
            "triggered": True,
            "cached": False,
            "added_count": added,
            "enriched_count": enriched,
            "new_track_ids": new_ids,
        }

    @classmethod
    async def hydrate_album_for_track_background(cls, track_id: uuid.UUID) -> int:
        """
        Guardrail C (Background Full-Album Hydration):
        Given a newly ingested or opened track whose album currently has <= 1 track in DB,
        fetches the complete album tracklist via iTunes `lookup?id={collectionId}&entity=song`
        or Spotify `/v1/albums/{id}/tracks` so "同張專輯推薦" and "一鍵加入整張專輯" are complete!
        """
        try:
            async with AsyncSessionLocal() as db:
                res = await db.execute(
                    select(Track)
                    .options(selectinload(Track.artist), selectinload(Track.album))
                    .where(Track.id == track_id)
                )
                seed = res.scalar_one_or_none()
                if not seed or not seed.album or not seed.is_official_release:
                    return 0

                alb_key = str(seed.album_id)
                if alb_key in _QUOTA_STATE.hydrating_albums:
                    return 0

                pubs = dict(seed.platform_publishers or {})
                if pubs.get("album_hydrated"):
                    return 0

                # Check current number of tracks in this album
                cnt_res = await db.execute(
                    select(func.count(Track.id)).where(Track.album_id == seed.album_id)
                )
                current_album_tracks = int(cnt_res.scalar() or 0)
                if current_album_tracks > 1:
                    return 0

                itunes_col_id = pubs.get("itunes_collection_id")
                itunes_country = str(pubs.get("itunes_country") or "us")
                spotify_alb_id = pubs.get("spotify_album_id")
                if not itunes_col_id and not spotify_alb_id:
                    return 0

                _QUOTA_STATE.hydrating_albums.add(alb_key)
                try:
                    sibling_candidates: List[NormalizedCandidateTrack] = []
                    async with httpx.AsyncClient(follow_redirects=True) as http_client:
                        if itunes_col_id and cls._consume_low_cost_budget(1):
                            l_resp = await http_client.get(
                                ITUNES_LOOKUP_URL,
                                params={
                                    "id": itunes_col_id,
                                    "entity": "song",
                                    "country": itunes_country,
                                    "limit": 40,
                                },
                                timeout=8.0,
                            )
                            if l_resp.status_code == 200:
                                raw_results = l_resp.json().get("results") or []
                                col_copy = str(pubs.get("copyright") or "")
                                for row in raw_results:
                                    if row.get("wrapperType") == "collection" and row.get("copyright"):
                                        col_copy = str(row.get("copyright")).strip()
                                        break

                                for item in raw_results:
                                    if item.get("wrapperType") != "track":
                                        continue
                                    t_title = sanitize_user_text(
                                        item.get("trackName"), max_length=250, default=""
                                    )
                                    dur_s = int((item.get("trackTimeMillis") or 210_000) // 1000)
                                    if not is_valid_music_track(t_title, dur_s):
                                        continue
                                    auth_res = classify_track_authenticity(
                                        title=t_title,
                                        artist_name=seed.artist.name,
                                        album_title=seed.album.title,
                                        copyright_text=col_copy,
                                        is_known_vocaloid_producer=bool(pubs.get("producer_credit")),
                                    )
                                    t_official = auth_res["is_official_release"]
                                    t_verified = bool(t_official and seed.channel_verified and auth_res["is_verified_label"])
                                    raw_art = str(item.get("artworkUrl100") or "")
                                    sibling_candidates.append(
                                        NormalizedCandidateTrack(
                                            title=t_title,
                                            artist_name=seed.artist.name,
                                            album_title=seed.album.title,
                                            genre=seed.genre,
                                            subgenre=seed.subgenre,
                                            release_year=seed.release_year,
                                            track_number=max(1, int(item.get("trackNumber") or 1)),
                                            duration_seconds=dur_s,
                                            apple_music_id=str(item.get("trackId") or "") or None,
                                            preview_url=item.get("previewUrl"),
                                            cover_url=(
                                                raw_art.replace("100x100bb", "600x600bb")
                                                if raw_art
                                                else seed.cover_url
                                            ),
                                            view_count=(
                                                max(120_000, seed.view_count // 2)
                                                if t_official
                                                else 15_000
                                            ),
                                            channel_name=col_copy[:250] if col_copy else seed.channel_name,
                                            version_tag=(
                                                "Official Studio Master"
                                                if t_official
                                                else auth_res["suggested_version_tag"]
                                            ),
                                            is_official_release=t_official,
                                            channel_verified=t_verified,
                                            source_platform="itunes",
                                            itunes_collection_id=str(itunes_col_id),
                                            itunes_country=itunes_country,
                                            copyright_text=col_copy,
                                            producer_credit=pubs.get("producer_credit"),
                                        )
                                    )
                        elif spotify_alb_id:
                            tok = await cls._get_spotify_client_token(http_client)
                            if tok and cls._consume_low_cost_budget(1):
                                s_resp = await http_client.get(
                                    f"{SPOTIFY_API_BASE}/albums/{spotify_alb_id}/tracks",
                                    headers={"Authorization": f"Bearer {tok}"},
                                    params={"limit": 40},
                                    timeout=8.0,
                                )
                                if s_resp.status_code == 200:
                                    for item in s_resp.json().get("items") or []:
                                        t_title = sanitize_user_text(
                                            item.get("name"), max_length=250, default=""
                                        )
                                        dur_s = int((item.get("duration_ms") or 210_000) // 1000)
                                        if not is_valid_music_track(t_title, dur_s):
                                            continue
                                        auth_res = classify_track_authenticity(
                                            title=t_title,
                                            artist_name=seed.artist.name,
                                            album_title=seed.album.title,
                                            is_known_vocaloid_producer=bool(pubs.get("producer_credit")),
                                        )
                                        t_official = auth_res["is_official_release"]
                                        t_verified = bool(t_official and seed.channel_verified)
                                        sibling_candidates.append(
                                            NormalizedCandidateTrack(
                                                title=t_title,
                                                artist_name=seed.artist.name,
                                                album_title=seed.album.title,
                                                genre=seed.genre,
                                                subgenre=seed.subgenre,
                                                release_year=seed.release_year,
                                                track_number=max(
                                                    1, int(item.get("track_number") or 1)
                                                ),
                                                duration_seconds=dur_s,
                                                spotify_id=item.get("id"),
                                                preview_url=item.get("preview_url"),
                                                cover_url=seed.cover_url,
                                                view_count=(
                                                    max(120_000, seed.view_count // 2)
                                                    if t_official
                                                    else 15_000
                                                ),
                                                channel_name=seed.channel_name,
                                                version_tag=(
                                                    "Official Studio Master"
                                                    if t_official
                                                    else auth_res["suggested_version_tag"]
                                                ),
                                                is_official_release=t_official,
                                                channel_verified=t_verified,
                                                source_platform="spotify",
                                                spotify_album_id=str(spotify_alb_id),
                                                producer_credit=pubs.get("producer_credit"),
                                            )
                                        )

                    added, _, _ = await cls.upsert_candidates_to_db(
                        db=db,
                        candidates=sibling_candidates,
                        max_new_tracks=35,
                    )
                    pubs["album_hydrated"] = True
                    seed.platform_publishers = pubs
                    await db.commit()
                    return added
                finally:
                    _QUOTA_STATE.hydrating_albums.discard(alb_key)
        except Exception as exc:
            logger.debug(f"Background album hydration skipped: {exc}")
            return 0

    @classmethod
    async def run_daily_scheduled_sync(cls) -> Dict[str, Any]:
        """
        Track 1 (Daily Quota-Aware Scheduled Sync):
        Fetches latest regional chart releases (JP / KR / US / TW) + newly published VocaDB PVs
        + recent releases by top-viewed artists in PostgreSQL, strictly bounded by
        `CATALOG_DAILY_BATCH_MAX_TRACKS`.
        """
        if _SYNC_LOCK.locked():
            return {"status": "already_running"}

        async with _SYNC_LOCK:
            _QUOTA_STATE.ensure_today()
            remaining_cap = max(
                0,
                settings.CATALOG_DAILY_BATCH_MAX_TRACKS
                - _QUOTA_STATE.scheduled_tracks_added_today,
            )
            if remaining_cap <= 0:
                return {
                    "status": "daily_cap_reached",
                    "added_today": _QUOTA_STATE.scheduled_tracks_added_today,
                }

            collected: List[NormalizedCandidateTrack] = []
            async with httpx.AsyncClient(follow_redirects=True) as http_client:
                # 1. Latest Vocaloid PVs from VocaDB (sorted by AdditionDate)
                voca_new = await cls._fetch_vocadb_candidates(
                    http_client,
                    search_text="",
                    sort_mode="AdditionDate",
                    limit=20,
                )
                collected.extend(voca_new)

                # 2. Regional Apple Music Most-Played RSS Feeds -> iTunes enrichment for preview_url
                for country_code, major_genre, feed_url in APPLE_RSS_FEEDS:
                    if not cls._consume_low_cost_budget(1):
                        break
                    try:
                        f_resp = await http_client.get(feed_url, timeout=8.0)
                        if f_resp.status_code != 200:
                            continue
                        feed_items = (
                            f_resp.json().get("feed", {}).get("results") or []
                        )[:10]
                        track_ids = [
                            str(it.get("id")).strip()
                            for it in feed_items
                            if str(it.get("id") or "").strip().isdigit()
                        ]
                        if track_ids and cls._consume_low_cost_budget(1):
                            l_resp = await http_client.get(
                                ITUNES_LOOKUP_URL,
                                params={
                                    "id": ",".join(track_ids),
                                    "country": country_code,
                                },
                                timeout=8.0,
                            )
                            if l_resp.status_code == 200:
                                l_items = l_resp.json().get("results") or []
                                col_ids_rss = [
                                    str(it.get("collectionId"))
                                    for it in l_items
                                    if it.get("collectionId")
                                ]
                                rss_copy_map = await cls._batch_fetch_itunes_album_copyrights(
                                    http_client, col_ids_rss, country_code
                                )
                                for item in l_items:
                                    if item.get("wrapperType") != "track":
                                        continue
                                    title = sanitize_user_text(
                                        item.get("trackName"), max_length=250, default=""
                                    )
                                    dur_s = int(
                                        (item.get("trackTimeMillis") or 210_000) // 1000
                                    )
                                    if not is_valid_music_track(title, dur_s):
                                        continue
                                    artist_name = sanitize_user_text(
                                        item.get("artistName"),
                                        max_length=250,
                                        default="Unknown Artist",
                                    )
                                    album_title = sanitize_user_text(
                                        item.get("collectionName") or f"{title} - Single",
                                        max_length=250,
                                        default=f"{title} - Single",
                                    )
                                    rel_raw = str(item.get("releaseDate") or "2024")
                                    rel_year = (
                                        int(rel_raw[:4]) if rel_raw[:4].isdigit() else 2024
                                    )
                                    raw_art = str(item.get("artworkUrl100") or "")
                                    g_name, sub_name, p_cred = classify_genre_and_subgenre(
                                        title=title,
                                        artist_name=artist_name,
                                        raw_genre_hint=str(
                                            item.get("primaryGenreName") or major_genre
                                        ),
                                        country_hint=country_code,
                                        release_year=rel_year,
                                    )
                                    if g_name == "Chinese Classic" and rel_year > 2012:
                                        continue
                                    col_id_str = (
                                        str(item.get("collectionId"))
                                        if item.get("collectionId")
                                        else None
                                    )
                                    copy_txt = rss_copy_map.get(col_id_str or "", "")
                                    auth_res = classify_track_authenticity(
                                        title=title,
                                        artist_name=artist_name,
                                        album_title=album_title,
                                        copyright_text=copy_txt,
                                        is_known_vocaloid_producer=bool(p_cred),
                                    )
                                    is_off = auth_res["is_official_release"]
                                    is_ver = auth_res["is_verified_label"]
                                    if not is_off:
                                        continue
                                    collected.append(
                                        NormalizedCandidateTrack(
                                            title=title,
                                            artist_name=artist_name,
                                            album_title=album_title,
                                            genre=g_name,
                                            subgenre=sub_name,
                                            release_year=rel_year,
                                            track_number=max(
                                                1, int(item.get("trackNumber") or 1)
                                            ),
                                            duration_seconds=dur_s,
                                            apple_music_id=str(item.get("trackId")),
                                            preview_url=item.get("previewUrl"),
                                            cover_url=(
                                                raw_art.replace("100x100bb", "600x600bb")
                                                if raw_art
                                                else None
                                            ),
                                            view_count=1_500_000 if is_ver else 65_000,
                                            channel_name=(
                                                copy_txt[:250]
                                                if copy_txt
                                                else (f"{artist_name} - Topic" if is_ver else artist_name)
                                            ),
                                            version_tag=auth_res["suggested_version_tag"],
                                            is_official_release=is_off,
                                            channel_verified=is_ver,
                                            source_platform="itunes",
                                            itunes_collection_id=col_id_str,
                                            itunes_country=country_code,
                                            copyright_text=copy_txt,
                                            producer_credit=p_cred,
                                        )
                                    )
                    except Exception:
                        continue

                # 3. Check top-viewed existing artists in PostgreSQL for recent releases
                async with AsyncSessionLocal() as db:
                    top_art_res = await db.execute(
                        select(Artist.name, Artist.primary_genre, func.sum(Track.view_count).label("tv"))
                        .join(Track, Track.artist_id == Artist.id)
                        .group_by(Artist.id)
                        .order_by(func.sum(Track.view_count).desc())
                        .limit(6)
                    )
                    top_artists = top_art_res.all()

                for art_name, art_genre, _ in top_artists:
                    if not art_name or art_name == "Miku":
                        continue
                    c_list = cls._infer_itunes_countries(art_name, art_genre or "")
                    art_cands = await cls._fetch_itunes_candidates(
                        http_client,
                        search_text=art_name,
                        countries=c_list[:1],
                        limit=5,
                    )
                    collected.extend(art_cands)

            async with AsyncSessionLocal() as db:
                added, enriched, _ = await cls.upsert_candidates_to_db(
                    db=db,
                    candidates=collected,
                    max_new_tracks=remaining_cap,
                )

            _QUOTA_STATE.scheduled_tracks_added_today += added
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            _QUOTA_STATE.last_scheduled_sync_at = now_iso
            _QUOTA_STATE.last_scheduled_summary = (
                f"排程同步完成：新增 {added} 首新曲、補齊 {enriched} 首既有曲目資訊"
            )
            logger.info(f"[CatalogScheduler] {_QUOTA_STATE.last_scheduled_summary}")
            return {
                "status": "completed",
                "added_count": added,
                "enriched_count": enriched,
                "synced_at": now_iso,
            }


async def _periodic_catalog_scheduler_loop() -> None:
    """
    Non-blocking background scheduler loop:
    Waits 45 seconds after server startup so initial boot & health checks are instant,
    then runs the quota-bounded daily sync every `CATALOG_DAILY_SYNC_INTERVAL_HOURS`.
    """
    interval_sec = max(3600, int(settings.CATALOG_DAILY_SYNC_INTERVAL_HOURS) * 3600)
    try:
        await asyncio.sleep(45)
        while True:
            try:
                await CatalogExpansionService.run_daily_scheduled_sync()
            except Exception as exc:
                logger.warning(f"[CatalogScheduler] Daily sync warning: {exc}")
            await asyncio.sleep(interval_sec)
    except asyncio.CancelledError:
        return


def start_catalog_scheduler_if_enabled() -> Optional[asyncio.Task]:
    global _SCHEDULER_TASK
    if (
        not settings.ENABLE_CATALOG_SCHEDULER
        or (settings.ENVIRONMENT or "").lower() == "testing"
    ):
        return None
    if _SCHEDULER_TASK is None or _SCHEDULER_TASK.done():
        _SCHEDULER_TASK = asyncio.create_task(_periodic_catalog_scheduler_loop())
    return _SCHEDULER_TASK


async def stop_catalog_scheduler() -> None:
    global _SCHEDULER_TASK
    if _SCHEDULER_TASK and not _SCHEDULER_TASK.done():
        _SCHEDULER_TASK.cancel()
        try:
            await _SCHEDULER_TASK
        except asyncio.CancelledError:
            pass
    _SCHEDULER_TASK = None
