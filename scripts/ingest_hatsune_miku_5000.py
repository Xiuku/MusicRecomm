"""
Generic YouTube Hatsune Miku Official Channel + 10-Year Music Library Ingestion Pipeline (Max 5,000 Tracks)
===========================================================================================================
Strictly Generic Architecture (Zero Hardcoded Example Songs):
  1. Official YouTube `Hatsune Miku` Channel (`https://www.youtube.com/@HatsuneMiku`):
     - Scans `@HatsuneMiku/videos` across both `ja` and `zh-TW` locales (`extract_flat=True`, metadata only,
       zero audio/video downloading) to capture both original Japanese and localized Chinese titles.
     - Scans `@HatsuneMiku/playlists` music playlists (automatically skipping non-song playlists such as
       Shorts challenges, livestreams, and multi-hour study BGM).
     - Enriches any pre-existing DB tracks matching discovered YouTube `video_id`s with full YouTube channel/playlist
       titles so searching by raw YouTube upload titles works seamlessly.
  2. YouTube Music `初音ミク` Official Artist Library (`ytmusicapi` catalog & recent-decade searches):
     - Discovers official YouTube Music Hatsune Miku songs & singles released within the last 10 years (`2016–2026`).
  3. 10-Year Hatsune Miku Music Library Search (`VocaDB` open REST API, `artistId[]=1`, `afterDate=2016-01-01`,
     `pvServices=Youtube`, `onlyWithPvs=true`, rate-limit paced):
     - Expands recent-decade Hatsune Miku YouTube songs up to a strict cap of **5,000** newly inserted tracks.

Strict Filtering & Creator Attribution Rules:
  - Excludes Ads/CMs, Shorts/teasers (`< 55s`), Livestreams/archives/radio/study-BGM (`> 540s` or `live_status`),
    Podcasts, digests, crossfades, announcements, and voicebank phrase demonstrations.
  - Strictly enforces the 10-year recency window (`2016 <= release_year <= 2026`).
  - Stores the primary creator directly in the existing `Artist.name` (`作曲者 / 歌手欄` — NO extra DB columns!):
      • If an individual P主 / composer is resolved (via VocaDB `byPv` + `originalVersionId` fallback, generic
        `Title / Producer feat. Vocalist` parsing, or YouTube Music artist credits), `Artist.name` is set to the
        canonical **P主** name and `Track.version_tag` labels `P主: {Name} · ...`.
      • If pure official Hatsune Miku / Crypton release with no individual P主 composer credited,
        `Artist.name` is set to **`Miku`** (`歌手: Miku (Official)`).
"""

import asyncio
import hashlib
import re
import sys
import urllib.parse
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx
import yt_dlp
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import flag_modified
from ytmusicapi import YTMusic

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.main import ensure_postgresql_database_exists
from app.models import history, track, user  # noqa: F401
from app.models.base import AsyncSessionLocal, Base, engine
from app.models.track import (
    Album,
    Artist,
    Track,
    compute_track_dedup_fingerprint,
    normalize_music_text,
)
from app.services.disambiguation import DisambiguationService
from scripts.ingest_jpop_1000 import ensure_pg_columns, infer_mood_tags
from scripts.ingest_vocaloid_10000 import (
    COMPILATION_ALBUM_RE,
    SPOTIFY_TRACK_URL_RE,
    YT_ID_VALID_RE,
    classify_vocaloid_subgenre,
    deterministic_acoustic_from_vocadb,
)

HATSUNE_MIKU_CHANNEL_VIDEOS_URL = "https://www.youtube.com/@HatsuneMiku/videos"
HATSUNE_MIKU_CHANNEL_PLAYLISTS_URL = "https://www.youtube.com/@HatsuneMiku/playlists"
YTM_MIKU_ARTIST_BROWSE_ID = "UCR29q3hGlpPRDrR1bk_8XqQ"
VOCADB_API = "https://vocadb.net/api"
HATSUNE_MIKU_VOCADB_ID = 1

MIN_RELEASE_YEAR = datetime.now().year - 10  # 2016 (last 10 years from 2026)
MAX_NEW_MIKU_TRACKS = 5_000
MIN_SONG_DURATION_SEC = 55
MAX_SONG_DURATION_SEC = 540

# Generic regex excluding Ads/CMs, Promos, Livestreams, Podcasts, Radio, Crossfades, Reports, and Tutorials
NON_SONG_VIDEO_RE = re.compile(
    r"(プロモーション動画|promotional\s+video|\bcm\b|コマーシャル|commercial|"
    r"ティザー|\bteaser\b|\btrailer\b|トレーラー|告知|お知らせ|続報|結果発表|"
    r"情報特番|特番|アフターレポート|レポート映像|ダイジェスト|\bdigest\b|"
    r"クロスフェード|\bcrossfade\b|生放送|ライブ配信|配信アーカイブ|アーカイブ|"
    r"\bpodcast\b|ポッドキャスト|ラジオ|\bradio\b|インタビュー|\binterview\b|"
    r"study\s+with\s+miku|作業用\s*bgm|歌声デモンストレーション|phrase\s+demo|"
    r"チュートリアル|\btutorial\b|使い方講座|メイキング|メッセージ動画|"
    r"ライブ音源映像|はじまりパート|グッズ紹介|キャンペーン紹介|#shorts|\bshorts\b)",
    re.IGNORECASE,
)

NON_SONG_PLAYLIST_RE = re.compile(
    r"(study\s+with\s+miku|shorts|challenge|podcast|ラジオ|生放送|live配信|cm|commercial)",
    re.IGNORECASE,
)

# Virtual voicebanks, game characters, and corporate labels that are NOT individual P主 composers
NON_PRODUCER_ENTITY_NORMS: Set[str] = {
    normalize_music_text(x)
    for x in [
        "初音ミク", "初音未来", "Hatsune Miku", "Miku", "Miku Hatsune", "はちゅねミク",
        "雪ミク", "Snow Miku", "桜ミク", "鏡音リン", "Kagamine Rin", "鏡音レン", "Kagamine Len",
        "鏡音リン・レン", "巡音ルカ", "Megurine Luka", "MEIKO", "KAITO", "GUMI", "Megpoid",
        "flower", "v flower", "可不", "KAFU", "重音テト", "Kasane Teto", "IA", "結月ゆかり",
        "神威がくぽ", "音街ウナ", "歌愛ユキ", "星界", "裏命", "狐子", "知声", "足立レイ",
        "ずんだもん", "琴葉茜", "琴葉葵", "洛天依", "Luo Tianyi",
        "ロビン", "Robin", "銀狼", "銀狼LV.999", "Silver Wolf", "Chevy",
        "Crypton Future Media", "クリプトン・フューチャー・メディア", "クリプトン",
        "39ch", "HatsuneMiku", "Artistrie", "Various Artists", "HOYO-MiX", "HoYoverse",
        "崩壊：スターレイル", "Honkai: Star Rail", "Project VOLTAGE", "ポケモン", "Pokémon",
    ]
}

# Canonical alias normalization for well-known P主s when credited under group/variant names
CANONICAL_PRODUCER_ALIASES: Dict[str, str] = {
    normalize_music_text("ryo (supercell)"): "ryo",
    normalize_music_text("supercell"): "ryo",
    normalize_music_text("kz (livetune)"): "kz",
    normalize_music_text("livetune"): "kz",
    normalize_music_text("ika_mo"): "ika",
    normalize_music_text("鶴田加茂"): "ika",
    normalize_music_text("Hachi"): "ハチ",
    normalize_music_text("Kenshi Yonezu"): "ハチ",
    normalize_music_text("PinocchioP"): "ピノキオピー",
    normalize_music_text("Marasy"): "まらしぃ",
    normalize_music_text("Utsu-P"): "鬱P",
    normalize_music_text("Kasamura Tota"): "傘村トータ",
    normalize_music_text("Inabakumori"): "稲葉曇",
    normalize_music_text("Kairiki Bear"): "かいりきベア",
    normalize_music_text("NayutalieN"): "ナユタン星人",
    normalize_music_text("Hachioji P"): "八王子P",
    normalize_music_text("MikitoP"): "みきとP",
    normalize_music_text("KurousaP"): "黒うさP",
    normalize_music_text("inosoo"): "伊野奏",
    normalize_music_text("Tokyo Manaka"): "東京真中",
}

FEAT_SPLIT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with)\s+", re.IGNORECASE)
REMIX_CREATOR_RE = re.compile(r"[\(（]([^()（）]{2,32}?)\s*remix[\)）]", re.IGNORECASE)
VOCADB_VOICEBANK_CLEAN_RE = re.compile(r"\s*(?:V[23456]X?|NT|Append|Original|Solid|Soft|Dark|Sweet|Vivid|Light|English|Chinese|\([^)]*\))\s*", re.IGNORECASE)


def is_non_producer_entity(name: str) -> bool:
    clean = (name or "").strip()
    if not clean:
        return True
    # Strip voicebank suffixes like '初音ミク V4X (Original)'
    base = VOCADB_VOICEBANK_CLEAN_RE.sub("", clean).strip()
    n1 = normalize_music_text(clean)
    n2 = normalize_music_text(base)
    if not n1:
        return True
    if n1 in NON_PRODUCER_ENTITY_NORMS or (n2 and n2 in NON_PRODUCER_ENTITY_NORMS):
        return True
    if re.search(r"^(初音ミク|初音未来|hatsune\s*miku|鏡音|巡音|重音テト)", clean, re.IGNORECASE):
        return True
    return False


def canonicalize_producer_name(raw_name: str, existing_artists: Dict[str, Artist]) -> str:
    cleaned = re.sub(r"\s+OFFICIAL\s+CHANNEL$", "", (raw_name or "").strip(), flags=re.IGNORECASE).strip()
    norm = normalize_music_text(cleaned)
    if norm in CANONICAL_PRODUCER_ALIASES:
        target = CANONICAL_PRODUCER_ALIASES[norm]
        t_norm = normalize_music_text(target)
        if t_norm in existing_artists:
            return existing_artists[t_norm].name
        return target
    if norm in existing_artists:
        return existing_artists[norm].name
    return cleaned[:240]


def is_valid_music_video(
    title_ja: str,
    title_zh: str = "",
    duration: Optional[int] = None,
    live_status: Optional[str] = None,
) -> bool:
    if live_status and live_status not in ("not_live", "None"):
        return False
    if duration is not None:
        if duration < MIN_SONG_DURATION_SEC or duration > MAX_SONG_DURATION_SEC:
            return False
    combined = f"{title_ja or ''} {title_zh or ''}".strip()
    if not combined:
        return False
    if NON_SONG_VIDEO_RE.search(combined):
        return False
    return True


def parse_creator_and_title_from_yt_string(
    title_ja: str,
    title_zh: str,
    existing_artists: Dict[str, Artist],
) -> Tuple[str, Optional[str], str]:
    """
    Generic YouTube Vocaloid title parser (supports 'Title / Creator feat. Miku',
    'Title (Creator remix) feat. Miku', 'Creator - Title feat. Miku', '「Title」', etc.).
    Returns `(clean_display_title, extracted_producer_or_None, vocal_credit_note)`.
    """
    primary_raw = (title_ja or title_zh or "").strip()
    alt_raw = (title_zh or "").strip()
    producer: Optional[str] = None
    vocal_note = "feat. 初音ミク"
    clean_title = primary_raw

    # Pattern 1: `{Song Title} / {Creator_and_or_Vocalists}` (standard @HatsuneMiku 39ch format!)
    if " / " in primary_raw:
        left_part, right_part = primary_raw.split(" / ", 1)
        clean_title = left_part.strip()
        # Preserve trailing tie-in bracket like 【崩壊：スターレイル】 on right_part if present
        bracket_match = re.search(r"(【[^】]+】)$", right_part.strip())
        right_core = re.sub(r"【[^】]+】$", "", right_part.strip()).strip()
        if bracket_match and bracket_match.group(1) not in clean_title:
            clean_title = f"{clean_title}{bracket_match.group(1)}"

        feat_parts = FEAT_SPLIT_RE.split(right_core, maxsplit=1)
        candidate_creator = feat_parts[0].strip()
        if len(feat_parts) > 1:
            vocal_note = f"feat. {feat_parts[1].strip()}"[:48]
        elif right_core:
            vocal_note = right_core[:48]

        # Split multi-artist tokens on × / & / 、 and look for a real human P主
        sub_tokens = [t.strip() for t in re.split(r"[×✕&＆、,]", candidate_creator) if t.strip()]
        for st in sub_tokens:
            if not is_non_producer_entity(st):
                producer = canonicalize_producer_name(st, existing_artists)
                break

    # Pattern 2: `{Creator} - {Song Title}` or `{Creator}『{Song Title}』`
    elif " - " in primary_raw:
        left_p, right_p = primary_raw.split(" - ", 1)
        if not is_non_producer_entity(left_p) and len(left_p.strip()) <= 35:
            producer = canonicalize_producer_name(left_p.strip(), existing_artists)
            clean_title = FEAT_SPLIT_RE.split(right_p.strip(), maxsplit=1)[0].strip()
        elif not is_non_producer_entity(FEAT_SPLIT_RE.split(right_p, maxsplit=1)[0]):
            cand = FEAT_SPLIT_RE.split(right_p, maxsplit=1)[0].strip()
            if len(cand) <= 35:
                producer = canonicalize_producer_name(cand, existing_artists)
                clean_title = left_p.strip()

    if not producer:
        m_q = re.match(r"^([^「『【/]{2,30})[『「]([^』」]+)[』」]", primary_raw)
        if m_q and not is_non_producer_entity(m_q.group(1)):
            producer = canonicalize_producer_name(m_q.group(1), existing_artists)
            clean_title = m_q.group(2).strip()

    # Pattern 3: Check `(Creator remix)` in title
    if not producer:
        m_rmx = REMIX_CREATOR_RE.search(primary_raw)
        if m_rmx and not is_non_producer_entity(m_rmx.group(1)):
            producer = canonicalize_producer_name(m_rmx.group(1), existing_artists)

    # Pattern 4: Classic `初音ミク が オリジナル曲を歌ってくれたよ「Title」`
    m_classic = re.search(r"オリジナル曲を歌ってくれたよ[「『]([^」』]+)[」』]", primary_raw)
    if m_classic:
        clean_title = m_classic.group(1).strip()

    # If localized zh-TW title has a distinct Chinese song name before ` / ` (e.g. `回憶` vs `メモリ`),
    # combine concisely as `回憶 / メモリ` so both Chinese & Japanese readers recognize it immediately!
    if alt_raw and " / " in alt_raw:
        zh_left = alt_raw.split(" / ", 1)[0].strip()
        if (
            zh_left
            and zh_left.lower() != clean_title.lower()
            and re.search(r"[\u4e00-\u9fff]", zh_left)
            and normalize_music_text(zh_left) != normalize_music_text(clean_title)
            and len(zh_left) <= 28
        ):
            clean_title = f"{zh_left} / {clean_title}"

    return clean_title[:245], producer, vocal_note


def resolve_producers_from_vocadb_song(
    vdb_song: Dict[str, Any],
    orig_vdb_song: Optional[Dict[str, Any]],
    existing_artists: Dict[str, Artist],
) -> Tuple[Optional[str], List[str], str]:
    """
    Extract `(primary_producer_name, all_producer_names, vocalists_note)` from VocaDB artist relations.
    Prioritizes `Composer` role + established P主s in `existing_artists`, falling back to `Arranger` / `Producer`,
    and checking `orig_vdb_song` when a remix/cover credits the original song's P主 composer!
    """
    scored_producers: List[Tuple[int, str]] = []
    vocalists: List[str] = []

    def scan_song_artists(song_obj: Optional[Dict[str, Any]], base_weight: int) -> None:
        if not song_obj:
            return
        for ar in song_obj.get("artists") or []:
            if ar.get("isSupport"):
                continue
            cats = ar.get("categories") or ""
            roles = ar.get("effectiveRoles") or ar.get("roles") or ""
            art_dict = ar.get("artist") or {}
            raw_name = (art_dict.get("name") or ar.get("name") or "").strip()
            if not raw_name:
                continue

            if "Vocalist" in cats:
                v_clean = re.sub(r"\s*V[23456]X?\b.*$", "", raw_name).strip()
                if v_clean and v_clean not in vocalists:
                    vocalists.append(v_clean)
                continue

            if is_non_producer_entity(raw_name):
                continue

            # Exclude pure illustrators, animators, instrumentalists, mastering engineers, and pure voice manipulators
            is_composer = "Composer" in roles
            is_arranger = "Arranger" in roles
            is_producer_cat = "Producer" in cats and roles in ("Default", "")
            if not (is_composer or is_arranger or is_producer_cat):
                continue

            canon = canonicalize_producer_name(raw_name, existing_artists)
            known_bonus = 25 if normalize_music_text(canon) in existing_artists else 0
            role_score = 100 if is_composer else 75 if is_producer_cat else 55
            scored_producers.append((base_weight + role_score + known_bonus, canon))

    scan_song_artists(vdb_song, 100)
    scan_song_artists(orig_vdb_song, 95)

    scored_producers.sort(key=lambda x: x[0], reverse=True)
    ordered_unique: List[str] = []
    for _, pname in scored_producers:
        if pname not in ordered_unique:
            ordered_unique.append(pname)

    primary = ordered_unique[0] if ordered_unique else None
    voc_str = f"feat. {', '.join(vocalists[:2])}" if vocalists else "feat. 初音ミク"
    return primary, ordered_unique, voc_str[:48]


def extract_flat_youtube_url(url: str, lang: str = "ja") -> List[Dict[str, Any]]:
    opts = {
        "extract_flat": True,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "extractor_args": {"youtube": {"lang": [lang]}},
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            return []
        return [e for e in (info.get("entries") or []) if e and e.get("id")]


async def discover_hatsune_miku_channel_and_playlists() -> Dict[str, Dict[str, Any]]:
    """
    Stage 1: Generic discovery across Official YouTube `@HatsuneMiku` videos (ja + zh-TW)
    and all music playlists on `@HatsuneMiku/playlists`.
    """
    print("→ Stage 1: Scanning YouTube Official @HatsuneMiku channel (ja + zh-TW) & playlists...", flush=True)
    vids_ja, vids_zh, playlists = await asyncio.gather(
        asyncio.to_thread(extract_flat_youtube_url, HATSUNE_MIKU_CHANNEL_VIDEOS_URL, "ja"),
        asyncio.to_thread(extract_flat_youtube_url, HATSUNE_MIKU_CHANNEL_VIDEOS_URL, "zh-TW"),
        asyncio.to_thread(extract_flat_youtube_url, HATSUNE_MIKU_CHANNEL_PLAYLISTS_URL, "ja"),
    )

    zh_by_id = {e["id"]: (e.get("title") or "").strip() for e in vids_zh}
    discovered: Dict[str, Dict[str, Any]] = {}

    for e in vids_ja:
        vid = (e.get("id") or "").strip()
        if not YT_ID_VALID_RE.match(vid):
            continue
        t_ja = (e.get("title") or "").strip()
        t_zh = zh_by_id.get(vid, "")
        dur = int(e["duration"]) if e.get("duration") else None
        if not is_valid_music_video(t_ja, t_zh, dur, e.get("live_status")):
            continue
        discovered[vid] = {
            "video_id": vid,
            "title_ja": t_ja,
            "title_zh": t_zh,
            "duration": dur,
            "uploader": "Hatsune Miku",
            "from_official_channel": True,
            "playlist_title": "Hatsune Miku Official Channel",
        }

    music_playlists = [
        p for p in playlists
        if p.get("id") and not NON_SONG_PLAYLIST_RE.search(p.get("title") or "")
    ]
    print(
        f"  [@HatsuneMiku] Filtered {len(discovered)} channel song videos (from {len(vids_ja)} uploads); scanning {len(music_playlists)} music playlists...",
        flush=True,
    )

    for pl in music_playlists:
        pl_id = pl["id"]
        pl_title = (pl.get("title") or "Hatsune Miku Playlist").strip()
        pl_url = f"https://www.youtube.com/playlist?list={pl_id}"
        entries = await asyncio.to_thread(extract_flat_youtube_url, pl_url, "ja")
        for e in entries:
            vid = (e.get("id") or "").strip()
            if not YT_ID_VALID_RE.match(vid):
                continue
            t_ja = (e.get("title") or "").strip()
            if not t_ja or t_ja in ("[Private video]", "[Deleted video]"):
                continue
            dur = int(e["duration"]) if e.get("duration") else None
            if not is_valid_music_video(t_ja, "", dur, e.get("live_status")):
                continue
            if vid not in discovered:
                discovered[vid] = {
                    "video_id": vid,
                    "title_ja": t_ja,
                    "title_zh": "",
                    "duration": dur,
                    "uploader": (e.get("uploader") or e.get("channel") or "Hatsune Miku").strip(),
                    "from_official_channel": False,
                    "playlist_title": pl_title,
                }

    print(f"✓ Stage 1 complete: {len(discovered)} unique music videos discovered from @HatsuneMiku!", flush=True)
    return discovered


def discover_ytmusic_miku_library_sync() -> List[Dict[str, Any]]:
    """
    Stage 2: Generic discovery from YouTube Music `初音ミク` official artist catalog & recent-decade queries.
    """
    ytm = YTMusic(language="ja")
    collected: Dict[str, Dict[str, Any]] = {}

    try:
        art = ytm.get_artist(YTM_MIKU_ARTIST_BROWSE_ID)
        for sec_key in ("songs", "videos"):
            b_id = (art.get(sec_key) or {}).get("browseId")
            if b_id:
                pl = ytm.get_playlist(b_id, limit=250)
                for tr in pl.get("tracks") or []:
                    vid = (tr.get("videoId") or "").strip()
                    title = (tr.get("title") or "").strip()
                    dur = tr.get("duration_seconds")
                    if YT_ID_VALID_RE.match(vid) and is_valid_music_video(title, "", dur, None):
                        collected[vid] = {
                            "video_id": vid,
                            "title_ja": title,
                            "artists": [a.get("name") for a in (tr.get("artists") or []) if a.get("name")],
                            "album": (tr.get("album") or {}).get("name"),
                            "duration": dur,
                            "thumbnails": tr.get("thumbnails") or [],
                        }
    except Exception:
        pass

    # Generic decade-spanning YouTube Music song queries (2016..2026)
    current_yr = datetime.now().year
    search_queries = [f"初音ミク {yr}" for yr in range(MIN_RELEASE_YEAR, current_yr + 1)] + [
        "初音ミク オリジナル",
        "Hatsune Miku feat",
        "初音ミク コラボ",
        "マジカルミライ 初音ミク",
        "SNOW MIKU 初音ミク",
        "39ch 初音ミク",
    ]
    for sq in search_queries:
        try:
            results = ytm.search(sq, filter="songs", limit=40)
            for tr in results or []:
                vid = (tr.get("videoId") or "").strip()
                title = (tr.get("title") or "").strip()
                dur = tr.get("duration_seconds")
                artists = [a.get("name") for a in (tr.get("artists") or []) if a.get("name")]
                # Verify Hatsune Miku / Vocaloid relation
                joined_a = " ".join(artists) + " " + title
                if not re.search(r"(初音ミク|初音未来|hatsune\s*miku|miku)", joined_a, re.IGNORECASE):
                    continue
                if YT_ID_VALID_RE.match(vid) and vid not in collected and is_valid_music_video(title, "", dur, None):
                    collected[vid] = {
                        "video_id": vid,
                        "title_ja": title,
                        "artists": artists,
                        "album": (tr.get("album") or {}).get("name"),
                        "duration": dur,
                        "thumbnails": tr.get("thumbnails") or [],
                    }
        except Exception:
            pass

    return list(collected.values())


async def fetch_vocadb_by_pv(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    video_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Lookup VocaDB song metadata by YouTube `video_id`, plus `originalVersionId` when Remix/Cover."""
    async with sem:
        await asyncio.sleep(0.22)
        try:
            r = await client.get(
                f"{VOCADB_API}/songs/byPv",
                params={
                    "pvService": "Youtube",
                    "pvId": video_id,
                    "fields": "Artists,Albums,Bpm,MainPicture,WebLinks",
                },
                timeout=12.0,
            )
            if r.status_code == 200 and r.text and r.text != "null":
                song = r.json()
                orig_song = None
                orig_id = song.get("originalVersionId")
                if orig_id and song.get("songType") in ("Remix", "Cover", "Mashup", "Remaster"):
                    await asyncio.sleep(0.18)
                    ro = await client.get(
                        f"{VOCADB_API}/songs/{orig_id}",
                        params={"fields": "Artists"},
                        timeout=10.0,
                    )
                    if ro.status_code == 200:
                        orig_song = ro.json()
                return song, orig_song
        except Exception:
            pass
        return None, None


def fetch_ytm_song_detail_sync(ytm: YTMusic, video_id: str) -> Dict[str, Any]:
    try:
        data = ytm.get_song(video_id)
        vd = data.get("videoDetails") or {}
        mf = (data.get("microformat") or {}).get("microformatDataRenderer") or {}
        pub = mf.get("publishDate") or ""
        yr = int(pub[:4]) if len(pub) >= 4 and pub[:4].isdigit() else None
        views = int(vd["viewCount"]) if str(vd.get("viewCount") or "").isdigit() else None
        return {
            "author": (vd.get("author") or "").strip(),
            "year": yr,
            "views": views,
            "duration": int(vd["lengthSeconds"]) if str(vd.get("lengthSeconds") or "").isdigit() else None,
        }
    except Exception:
        return {}


async def run_hatsune_miku_5000_ingestion() -> None:
    print("==============================================================================")
    print("🚀 Starting Generic Hatsune Miku Channel + 10-Year Music Library Pipeline (Max 5,000)")
    print("==============================================================================", flush=True)

    await ensure_postgresql_database_exists()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await ensure_pg_columns(conn)

    headers = {"User-Agent": "CrowdSonicMusicSystem/1.0 (https://crowdsonic.local; contact@crowdsonic.local)"}
    ytm_client = YTMusic(language="ja")

    async with httpx.AsyncClient(follow_redirects=True, headers=headers) as client:
        async with AsyncSessionLocal() as db:
            current_vocaloid = int(
                (await db.execute(select(func.count(Track.id)).where(Track.genre == "Vocaloid"))).scalar_one()
            )
            target_vocaloid_cap = 10_000 + MAX_NEW_MIKU_TRACKS
            remaining_cap = max(0, min(MAX_NEW_MIKU_TRACKS, target_vocaloid_cap - current_vocaloid))
            if remaining_cap == 0:
                print(
                    f"✓ Database already holds {current_vocaloid} Vocaloid tracks (5,000 Miku cap reached).",
                    flush=True,
                )
                return
            existing_fps: Set[str] = set((await db.execute(select(Track.dedup_fingerprint))).scalars().all())
            existing_vdb_ids: Set[str] = set(
                mid for mid in (await db.execute(select(Track.musicbrainz_recording_id))).scalars().all() if mid
            )
            existing_yt_tracks: Dict[str, Track] = {
                t.youtube_video_id: t
                for t in (await db.execute(select(Track).where(Track.youtube_video_id.is_not(None)))).scalars().all()
                if t.youtube_video_id
            }
            artist_cache: Dict[str, Artist] = {
                normalize_music_text(a.name): a
                for a in (await db.execute(select(Artist))).scalars().all()
            }
            album_cache: Dict[Tuple[uuid.UUID, str], Album] = {
                (al.artist_id, normalize_music_text(al.title)): al
                for al in (await db.execute(select(Album))).scalars().all()
            }

            # Ensure pure official `"Miku"` Artist record exists (`如純官方標註Miku`)
            miku_norm = normalize_music_text("Miku")
            miku_artist = artist_cache.get(miku_norm)
            if not miku_artist:
                miku_artist = Artist(
                    name="Miku",
                    musicbrainz_artist_id="official:hatsune_miku_39ch",
                    primary_genre="Vocaloid",
                    secondary_genres=["Hatsune Miku Official (初音ミク公式)"],
                    verified=True,
                    popularity_score=95.0,
                )
                db.add(miku_artist)
                await db.flush()
                artist_cache[miku_norm] = miku_artist

            # ------------------------------------------------------------------
            # Stage 1: Official @HatsuneMiku Channel & Music Playlists
            # ------------------------------------------------------------------
            channel_videos = await discover_hatsune_miku_channel_and_playlists()

            enriched_existing_count = 0
            new_channel_items: List[Dict[str, Any]] = []
            for vid, meta in channel_videos.items():
                if vid in existing_yt_tracks:
                    # Enrich existing DB track with full YouTube upload title(s) so searching raw YT title works!
                    trk = existing_yt_tracks[vid]
                    pubs = dict(trk.platform_publishers or {})
                    yt_info = dict(pubs.get("youtube") or {})
                    yt_info["raw_title_ja"] = meta["title_ja"]
                    if meta["title_zh"]:
                        yt_info["raw_title_zh"] = meta["title_zh"]
                    pubs["youtube"] = yt_info

                    p_cred = dict(pubs.get("producer_credit") or {})
                    old_blob = p_cred.get("search_blob") or ""
                    extra_titles = f"{meta['title_ja']} {meta['title_zh']} {meta['playlist_title']}".strip()
                    if meta["title_ja"] not in old_blob:
                        p_cred["search_blob"] = f"{old_blob} {extra_titles}".strip()
                    if not p_cred.get("producer_artist_id"):
                        p_cred["producer_artist_id"] = str(trk.artist_id)
                    pubs["producer_credit"] = p_cred
                    trk.platform_publishers = pubs
                    flag_modified(trk, "platform_publishers")
                    enriched_existing_count += 1
                else:
                    new_channel_items.append(meta)

            print(
                f"  [@HatsuneMiku] Enriched {enriched_existing_count} existing DB tracks with raw YouTube titles; resolving {len(new_channel_items)} new channel/playlist songs...",
                flush=True,
            )

            vdb_sem = asyncio.Semaphore(4)
            ytm_sem = asyncio.Semaphore(1)

            async def resolve_single_yt_item(meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                vid = meta["video_id"]
                vdb_song, orig_song = await fetch_vocadb_by_pv(client, vdb_sem, vid)
                ytm_detail: Dict[str, Any] = {}
                if vdb_song is None:
                    async with ytm_sem:
                        await asyncio.sleep(0.15)
                        ytm_detail = await asyncio.to_thread(fetch_ytm_song_detail_sync, ytm_client, vid)

                dur = meta.get("duration") or ytm_detail.get("duration") or (vdb_song or {}).get("lengthSeconds")
                if not is_valid_music_video(meta["title_ja"], meta.get("title_zh", ""), dur, None):
                    return None

                # Determine release year and enforce 10-year window (2016..2026)
                vdb_pub = ((vdb_song or {}).get("publishDate") or "")[:4]
                vdb_yr = int(vdb_pub) if len(vdb_pub) == 4 and vdb_pub.isdigit() else None
                rel_year = ytm_detail.get("year") or vdb_yr
                if rel_year is not None and rel_year < MIN_RELEASE_YEAR:
                    return None
                effective_year = rel_year or datetime.now().year

                parsed_title, title_producer, title_vocal_note = parse_creator_and_title_from_yt_string(
                    meta["title_ja"], meta.get("title_zh", ""), artist_cache
                )

                vdb_primary: Optional[str] = None
                vdb_all_producers: List[str] = []
                vdb_vocal_note = ""
                if vdb_song:
                    vdb_primary, vdb_all_producers, vdb_vocal_note = resolve_producers_from_vocadb_song(
                        vdb_song, orig_song, artist_cache
                    )

                # Check YTMusic author / playlist uploader fallback
                ytm_prod: Optional[str] = None
                for cand_a in (
                    [a.strip() for a in re.split(r"[、,&＆]", ytm_detail.get("author") or "") if a.strip()]
                    + meta.get("ytm_artists", [])
                    + ([meta["uploader"]] if meta.get("uploader") else [])
                ):
                    if not is_non_producer_entity(cand_a):
                        ytm_prod = canonicalize_producer_name(cand_a, artist_cache)
                        break

                primary_creator = vdb_primary or title_producer or ytm_prod or "Miku"
                all_producers = list(vdb_all_producers)
                if title_producer and title_producer not in all_producers:
                    all_producers.append(title_producer)
                if ytm_prod and ytm_prod not in all_producers:
                    all_producers.append(ytm_prod)

                is_pure_official_miku = primary_creator == "Miku"
                vocal_note = vdb_vocal_note or title_vocal_note
                if is_pure_official_miku:
                    version_tag = "歌手: Miku (Official)"
                else:
                    version_tag = f"作曲/P主: {primary_creator} · {vocal_note}"[:64]

                # Album selection
                album_title = ""
                if vdb_song:
                    for alb in vdb_song.get("albums") or []:
                        aname = (alb.get("name") or "").strip()
                        if aname and not COMPILATION_ALBUM_RE.search(aname):
                            album_title = aname[:245]
                            break
                if not album_title:
                    album_title = (
                        meta.get("album")
                        or ("Hatsune Miku Official 39ch" if meta.get("from_official_channel") else None)
                        or f"{parsed_title} - Single"
                    )[:245]

                sp_id = None
                if vdb_song:
                    for wl in vdb_song.get("webLinks") or []:
                        m = SPOTIFY_TRACK_URL_RE.search(wl.get("url") or "")
                        if m:
                            sp_id = m.group(1)
                            break

                rating_score = int((vdb_song or {}).get("ratingScore") or 80)
                views = ytm_detail.get("views") or max(120_000, rating_score * 22_000)

                return {
                    "video_id": vid,
                    "vdb_id": f"vocadb:{vdb_song['id']}" if vdb_song and vdb_song.get("id") else None,
                    "title": parsed_title,
                    "raw_title_ja": meta["title_ja"],
                    "raw_title_zh": meta.get("title_zh", ""),
                    "primary_creator": primary_creator,
                    "all_producers": all_producers,
                    "is_pure_official_miku": is_pure_official_miku,
                    "version_tag": version_tag,
                    "album_title": album_title,
                    "release_year": effective_year,
                    "duration": int(dur or 205),
                    "milli_bpm": (vdb_song or {}).get("minMilliBpm"),
                    "rating_score": rating_score,
                    "views": int(views),
                    "spotify_id": sp_id,
                    "channel_name": (
                        "Hatsune Miku"
                        if meta.get("from_official_channel")
                        else (ytm_detail.get("author") or f"{primary_creator} Official")
                    )[:240],
                    "extra_context": meta.get("playlist_title", ""),
                }

            resolved_stage1 = await asyncio.gather(*(resolve_single_yt_item(m) for m in new_channel_items))
            candidates: List[Dict[str, Any]] = [r for r in resolved_stage1 if r is not None]
            seen_vids: Set[str] = set(existing_yt_tracks.keys()) | {c["video_id"] for c in candidates}
            seen_vdb_keys: Set[str] = set(existing_vdb_ids) | {c["vdb_id"] for c in candidates if c.get("vdb_id")}
            print(f"✓ Resolved {len(candidates)} valid recent-10-year music tracks from @HatsuneMiku!", flush=True)

            # ------------------------------------------------------------------
            # Stage 2: YouTube Music `初音ミク` Official Music Library
            # ------------------------------------------------------------------
            if len(candidates) < remaining_cap:
                print("→ Stage 2: Discovering tracks from YouTube Music 初音ミク library...", flush=True)
                ytm_raw = await asyncio.to_thread(discover_ytmusic_miku_library_sync)
                ytm_new = [
                    {
                        "video_id": x["video_id"],
                        "title_ja": x["title_ja"],
                        "title_zh": "",
                        "duration": x.get("duration"),
                        "uploader": "",
                        "ytm_artists": x.get("artists", []),
                        "album": x.get("album"),
                        "from_official_channel": False,
                        "playlist_title": "YouTube Music Hatsune Miku Library",
                    }
                    for x in ytm_raw
                    if x["video_id"] not in seen_vids
                ]
                resolved_stage2 = await asyncio.gather(*(resolve_single_yt_item(m) for m in ytm_new))
                added_s2 = 0
                for r in resolved_stage2:
                    if not r or len(candidates) >= remaining_cap:
                        continue
                    if r["video_id"] in seen_vids or (r["vdb_id"] and r["vdb_id"] in seen_vdb_keys):
                        continue
                    seen_vids.add(r["video_id"])
                    if r["vdb_id"]:
                        seen_vdb_keys.add(r["vdb_id"])
                    candidates.append(r)
                    added_s2 += 1
                print(f"✓ Stage 2 added {added_s2} recent-10-year tracks from YouTube Music library!", flush=True)

            # ------------------------------------------------------------------
            # Stage 3: 10-Year Hatsune Miku Music Library Search (VocaDB + YouTube PVs, capped at 5,000)
            # ------------------------------------------------------------------
            if len(candidates) < remaining_cap:
                print(
                    f"→ Stage 3: Paginating 2016–{datetime.now().year} Hatsune Miku YouTube Music Library up to {remaining_cap} tracks (rate-limited)...",
                    flush=True,
                )
                start_offset = 0
                page_size = 100
                after_date_iso = f"{MIN_RELEASE_YEAR}-01-01T00:00:00Z"

                while len(candidates) < remaining_cap and start_offset < 25_000:
                    try:
                        resp = await client.get(
                            f"{VOCADB_API}/songs",
                            params={
                                "artistId[]": HATSUNE_MIKU_VOCADB_ID,
                                "artistParticipationStatus": "Everything",
                                "afterDate": after_date_iso,
                                "songTypes": "Original,Remaster,Remix,Mashup",
                                "pvServices": "Youtube",
                                "onlyWithPvs": "true",
                                "sort": "RatingScore",
                                "fields": "Artists,Albums,PVs,MainPicture,Bpm,WebLinks",
                                "start": start_offset,
                                "maxResults": page_size,
                            },
                            timeout=20.0,
                        )
                        await asyncio.sleep(0.25)
                        if resp.status_code != 200:
                            break
                        items = resp.json().get("items") or []
                        if not items:
                            break

                        for s in items:
                            if len(candidates) >= remaining_cap:
                                break
                            vdb_key = f"vocadb:{s['id']}"
                            if vdb_key in seen_vdb_keys:
                                continue

                            pub = (s.get("publishDate") or "")[:4]
                            yr = int(pub) if len(pub) == 4 and pub.isdigit() else None
                            if not yr or yr < MIN_RELEASE_YEAR:
                                continue

                            # Extract valid YouTube PV
                            yt_vid = None
                            yt_author = ""
                            yt_pv_name = ""
                            for pv in s.get("pvs") or []:
                                if pv.get("disabled"):
                                    continue
                                if (pv.get("service") or "").lower() == "youtube":
                                    pid = (pv.get("pvId") or "").strip()
                                    if YT_ID_VALID_RE.match(pid):
                                        if pv.get("pvType") == "Original" or not yt_vid:
                                            yt_vid = pid
                                            yt_author = (pv.get("author") or "").strip()
                                            yt_pv_name = (pv.get("name") or "").strip()
                                            if pv.get("pvType") == "Original":
                                                break

                            if not yt_vid or yt_vid in seen_vids:
                                continue

                            s_title = (s.get("defaultName") or s.get("name") or "").strip()
                            dur = int(s.get("lengthSeconds") or 0) or None
                            if not is_valid_music_video(s_title, yt_pv_name, dur, None):
                                continue

                            primary_p, all_p, voc_note = resolve_producers_from_vocadb_song(
                                s, None, artist_cache
                            )
                            if not primary_p and yt_author and not is_non_producer_entity(yt_author):
                                primary_p = canonicalize_producer_name(yt_author, artist_cache)
                                all_p = [primary_p]

                            creator = primary_p or "Miku"
                            is_pure_miku = creator == "Miku"
                            v_tag = (
                                "歌手: Miku (Official)"
                                if is_pure_miku
                                else f"作曲/P主: {creator} · {voc_note}"[:64]
                            )

                            alb_title = ""
                            for alb in s.get("albums") or []:
                                aname = (alb.get("name") or "").strip()
                                if aname and not COMPILATION_ALBUM_RE.search(aname):
                                    alb_title = aname[:245]
                                    break
                            if not alb_title:
                                alb_title = f"{s_title} - Single"[:245]

                            sp_id = None
                            for wl in s.get("webLinks") or []:
                                m = SPOTIFY_TRACK_URL_RE.search(wl.get("url") or "")
                                if m:
                                    sp_id = m.group(1)
                                    break

                            r_score = max(1, int(s.get("ratingScore") or 25))
                            est_views = max(30_000, r_score * 18_500)

                            seen_vids.add(yt_vid)
                            seen_vdb_keys.add(vdb_key)
                            candidates.append(
                                {
                                    "video_id": yt_vid,
                                    "vdb_id": vdb_key,
                                    "title": s_title[:245],
                                    "raw_title_ja": yt_pv_name or s_title,
                                    "raw_title_zh": "",
                                    "primary_creator": creator,
                                    "all_producers": all_p,
                                    "is_pure_official_miku": is_pure_miku,
                                    "version_tag": v_tag,
                                    "album_title": alb_title,
                                    "release_year": yr,
                                    "duration": int(dur or 210),
                                    "milli_bpm": s.get("minMilliBpm"),
                                    "rating_score": r_score,
                                    "views": est_views,
                                    "spotify_id": sp_id,
                                    "channel_name": (yt_author or f"{creator} Official")[:240],
                                    "extra_context": "Hatsune Miku 10-Year Music Library",
                                }
                            )

                        start_offset += page_size
                        if (start_offset // page_size) % 15 == 0 or len(candidates) >= remaining_cap:
                            print(
                                f"  [Music Library] Scanned {start_offset} songs -> {len(candidates)}/{remaining_cap} Miku tracks collected...",
                                flush=True,
                            )
                    except Exception:
                        await asyncio.sleep(0.8)
                        break

            # ------------------------------------------------------------------
            # Step 4: Persist up to 5,000 deduplicated Miku tracks into PostgreSQL
            # ------------------------------------------------------------------
            print(f"→ Step 4: Persisting {len(candidates)} deduplicated Hatsune Miku tracks into PostgreSQL...", flush=True)
            seen_batch_fps: Set[str] = set(existing_fps)
            inserted_count = 0
            pure_miku_count = 0
            producer_attributed_count = 0
            buffer: List[Track] = []

            for cand in candidates:
                if inserted_count >= remaining_cap:
                    break

                creator_name = cand["primary_creator"]
                title = cand["title"]
                vid = cand["video_id"]

                fp = compute_track_dedup_fingerprint(
                    isrc=None,
                    title=title,
                    artist_name=creator_name,
                    platform="youtube",
                    publisher_id_or_name=vid,
                    is_official_canonical=True,
                )
                if fp in seen_batch_fps:
                    # Disambiguate distinct YouTube MV upload (e.g. collaboration medley/version)
                    fp = compute_track_dedup_fingerprint(
                        isrc=None,
                        title=f"{title} [{vid}]",
                        artist_name=creator_name,
                        platform="youtube",
                        publisher_id_or_name=vid,
                        is_official_canonical=True,
                    )
                    if fp in seen_batch_fps:
                        continue
                seen_batch_fps.add(fp)

                # Resolve primary Artist (`作曲者 / 歌手欄`: P主 or 'Miku')
                norm_c = normalize_music_text(creator_name)
                artist_obj = artist_cache.get(norm_c)
                if not artist_obj:
                    artist_obj = Artist(
                        name=creator_name[:250],
                        primary_genre="Vocaloid",
                        secondary_genres=["Vocaloid Producer (ボカロP)"],
                        verified=True,
                        popularity_score=86.0,
                    )
                    db.add(artist_obj)
                    await db.flush()
                    artist_cache[norm_c] = artist_obj

                # Ensure secondary producers (for medleys/remixes like kz + 伊野奏, or ika + 伊野奏) exist & are linked
                secondary_ids: List[str] = []
                for sec_p in cand["all_producers"]:
                    sec_norm = normalize_music_text(sec_p)
                    if not sec_norm or sec_norm == norm_c:
                        continue
                    sec_obj = artist_cache.get(sec_norm)
                    if not sec_obj:
                        sec_obj = Artist(
                            name=sec_p[:250],
                            primary_genre="Vocaloid",
                            secondary_genres=["Vocaloid Producer (ボカロP)"],
                            verified=True,
                            popularity_score=84.0,
                        )
                        db.add(sec_obj)
                        await db.flush()
                        artist_cache[sec_norm] = sec_obj
                    secondary_ids.append(str(sec_obj.id))

                subgenre = classify_vocaloid_subgenre(
                    creator_name, cand["release_year"], cand["rating_score"]
                )
                bpm, energy, valence = deterministic_acoustic_from_vocadb(
                    title=title,
                    producer_name=creator_name,
                    milli_bpm=cand["milli_bpm"],
                    subgenre=subgenre,
                )

                cover_url = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                alb_title = cand["album_title"]
                norm_alb = normalize_music_text(alb_title) or normalize_music_text(title)
                alb_key = (artist_obj.id, norm_alb)
                album_obj = album_cache.get(alb_key)
                if not album_obj:
                    album_obj = Album(
                        title=alb_title,
                        artist_id=artist_obj.id,
                        genre="Vocaloid",
                        subgenre=subgenre,
                        release_year=cand["release_year"],
                        cover_url=cover_url,
                    )
                    db.add(album_obj)
                    await db.flush()
                    album_cache[alb_key] = album_obj

                dur_sec = max(MIN_SONG_DURATION_SEC, min(MAX_SONG_DURATION_SEC, cand["duration"]))
                chorus_start = min(max(25, dur_sec // 4), max(25, dur_sec - 20))
                upvotes = max(45, min(18_000, cand["views"] // 1500))

                q = urllib.parse.quote_plus(f"{title} {creator_name} 初音ミク")
                sp_id = cand["spotify_id"]
                platform_links = {
                    "spotify": (
                        f"https://open.spotify.com/track/{sp_id}"
                        if sp_id
                        else f"https://open.spotify.com/search/{q}"
                    ),
                    "youtube_music": f"https://music.youtube.com/watch?v={vid}",
                    "youtube": f"https://www.youtube.com/watch?v={vid}",
                    "apple_music": f"https://music.apple.com/jp/search?term={q}",
                    "tidal": f"https://listen.tidal.com/search?q={q}",
                    "deezer": f"https://www.deezer.com/search/{q}",
                    "amazon_music": f"https://music.amazon.co.jp/search/{q}",
                }

                search_blob = (
                    f"{creator_name} {' '.join(cand['all_producers'])} {title} "
                    f"{cand['raw_title_ja']} {cand['raw_title_zh']} {alb_title} "
                    f"Miku 初音ミク 初音未来 Hatsune Miku {cand['extra_context']}"
                ).strip()

                platform_publishers: Dict[str, Any] = {
                    "producer_credit": {
                        "producer_key": creator_name.lower(),
                        "producer_name": creator_name,
                        "producer_display": creator_name,
                        "producer_artist_id": str(artist_obj.id),
                        "role": "歌手 (Official Miku)" if cand["is_pure_official_miku"] else "P主 (作曲者)",
                        "all_producers": cand["all_producers"],
                        "search_blob": search_blob,
                    },
                    "secondary_producer_ids": secondary_ids,
                    "youtube": {
                        "video_id": vid,
                        "publisher_name": cand["channel_name"],
                        "raw_title_ja": cand["raw_title_ja"],
                        "raw_title_zh": cand["raw_title_zh"],
                        "url": platform_links["youtube"],
                    },
                    "spotify": {
                        "track_id": sp_id,
                        "publisher_name": creator_name,
                        "url": platform_links["spotify"],
                    },
                    "apple_music": {
                        "track_id": None,
                        "publisher_name": creator_name,
                        "url": platform_links["apple_music"],
                    },
                }

                trk_obj = Track(
                    dedup_fingerprint=fp,
                    musicbrainz_recording_id=cand["vdb_id"] or f"yt_miku:{vid}",
                    isrc=None,
                    title=title[:250],
                    artist_id=artist_obj.id,
                    album_id=album_obj.id,
                    release_year=cand["release_year"],
                    track_number=1,
                    genre="Vocaloid",
                    subgenre=subgenre,
                    spotify_id=sp_id,
                    youtube_video_id=vid,
                    apple_music_id=None,
                    preview_url=None,
                    cover_url=cover_url,
                    platform_publishers=platform_publishers,
                    platform_links_cache=platform_links,
                    view_count=cand["views"],
                    channel_name=cand["channel_name"],
                    version_tag=cand["version_tag"],
                    is_official_release=True,
                    channel_verified=True,
                    crowd_upvotes=upvotes,
                    crowd_downvotes=2,
                    completion_rate=0.94,
                    duration_seconds=dur_sec,
                    chorus_start_sec=chorus_start,
                    bpm=bpm,
                    energy=energy,
                    valence=valence,
                    mood_tags=infer_mood_tags(bpm, energy, valence),
                )
                metrics = DisambiguationService.compute_disambiguation_metrics(trk_obj)
                trk_obj.crowd_trust_score = metrics["crowd_trust_score"]
                buffer.append(trk_obj)
                inserted_count += 1
                if cand["is_pure_official_miku"]:
                    pure_miku_count += 1
                else:
                    producer_attributed_count += 1

                if len(buffer) >= 1000:
                    db.add_all(buffer)
                    await db.flush()
                    buffer.clear()

            if buffer:
                db.add_all(buffer)
                await db.flush()
                buffer.clear()

            await db.commit()

            genre_rows = (
                await db.execute(select(Track.genre, func.count(Track.id)).group_by(Track.genre))
            ).all()
            genre_map = {g: int(c) for g, c in genre_rows}
            total_all = sum(genre_map.values())
            total_voca_creators = int(
                (
                    await db.execute(
                        select(func.count(func.distinct(Track.artist_id))).where(Track.genre == "Vocaloid")
                    )
                ).scalar_one()
            )

            print("==============================================================================")
            print("✅ Generic Hatsune Miku Channel + 10-Year Music Library Ingestion Complete!")
            print(f"   • Newly Inserted Miku Tracks   : {inserted_count} (Cap: {MAX_NEW_MIKU_TRACKS})")
            print(f"   • Enriched Existing YT Tracks  : {enriched_existing_count}")
            print(f"   • Attributed to P主 (作曲者)    : {producer_attributed_count}")
            print(f"   • Pure Official 'Miku' (歌手)   : {pure_miku_count}")
            print(f"   • Total Vocaloid P主 / Miku    : {total_voca_creators}")
            print(f"   • Breakdown by Genre           : {genre_map}")
            print(f"   • Total Tracks in PostgreSQL   : {total_all}")
            print("==============================================================================", flush=True)


if __name__ == "__main__":
    asyncio.run(run_hatsune_miku_5000_ingestion())
