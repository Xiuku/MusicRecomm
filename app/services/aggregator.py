import json
import time
import urllib.parse
from typing import Any, Dict, Optional

import httpx

from app.core.config import settings
from app.models.track import Track

ODESLI_API_ENDPOINT = "https://api.song.link/v1-alpha.1/links"

# In-memory fallback cache + Redis availability circuit breaker to prevent 2-3s TCP connect hangs
# on every card click when local Redis daemon is not running.
_MEMORY_LINKS_CACHE: Dict[str, Dict[str, Any]] = {}
_REDIS_BACKOFF_UNTIL: float = 0.0


class AggregatorService:
    """
    Odesli (Songlink) Multi-Streaming Platform Aggregation Service with Fast Redis Caching
    and zero-latency circuit-breaker fallback when Redis is offline.
    """

    @staticmethod
    async def _get_cached_links(cache_key: str) -> Optional[Dict[str, Any]]:
        global _REDIS_BACKOFF_UNTIL
        if cache_key in _MEMORY_LINKS_CACHE:
            return _MEMORY_LINKS_CACHE[cache_key]

        if time.monotonic() < _REDIS_BACKOFF_UNTIL:
            return None

        try:
            import redis.asyncio as aioredis  # type: ignore

            client = aioredis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=0.15,
                socket_timeout=0.15,
            )
            raw = await client.get(cache_key)
            await client.aclose()
            if raw:
                parsed = json.loads(raw)
                _MEMORY_LINKS_CACHE[cache_key] = parsed
                return parsed
        except Exception:
            # Back off Redis connection attempts for 60s so card loads remain <5ms
            _REDIS_BACKOFF_UNTIL = time.monotonic() + 60.0
        return _MEMORY_LINKS_CACHE.get(cache_key)

    @staticmethod
    async def _set_cached_links(cache_key: str, payload: Dict[str, Any], ttl_seconds: int = 86400) -> None:
        global _REDIS_BACKOFF_UNTIL
        _MEMORY_LINKS_CACHE[cache_key] = payload

        if time.monotonic() < _REDIS_BACKOFF_UNTIL:
            return

        try:
            import redis.asyncio as aioredis  # type: ignore

            client = aioredis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=0.15,
                socket_timeout=0.15,
            )
            await client.set(cache_key, json.dumps(payload), ex=ttl_seconds)
            await client.aclose()
        except Exception:
            _REDIS_BACKOFF_UNTIL = time.monotonic() + 60.0

    @classmethod
    async def resolve_linkfire_card(
        cls,
        track: Track,
        fetch_live_odesli: bool = False,
    ) -> Dict[str, Any]:
        """
        Build a Linkfire-style multi-platform payload for a track (`GET /api/v1/tracks/{track_id}/links`).
        Uses L1 Memory / L2 Redis cache -> Odesli API -> deterministic multi-platform deep links.
        """
        cache_key = f"odesli:links:{track.id}"
        cached = await cls._get_cached_links(cache_key)
        if cached and not fetch_live_odesli:
            return cached

        artist_name = track.artist.name if track.artist else "Unknown Artist"
        album_title = track.album.title if track.album else "Single"
        search_q = urllib.parse.quote_plus(f"{track.title} {artist_name}")

        cached_db_links = track.platform_links_cache or {}
        publishers = track.platform_publishers or {}

        spotify_url = (
            cached_db_links.get("spotify")
            or (f"https://open.spotify.com/track/{track.spotify_id}" if track.spotify_id else None)
            or f"https://open.spotify.com/search/{search_q}"
        )
        youtube_music_url = (
            cached_db_links.get("youtube_music")
            or (f"https://music.youtube.com/watch?v={track.youtube_video_id}" if track.youtube_video_id else None)
            or f"https://music.youtube.com/search?q={search_q}"
        )
        youtube_url = (
            cached_db_links.get("youtube")
            or (f"https://www.youtube.com/watch?v={track.youtube_video_id}" if track.youtube_video_id else None)
            or f"https://www.youtube.com/results?search_query={search_q}"
        )
        g_low = (track.genre or "").lower()
        apple_region = (
            "tw" if "chinese" in g_low else "kr" if "k-pop" in g_low else "us" if "western" in g_low else "jp"
        )
        amazon_domain = "music.amazon.co.jp" if apple_region == "jp" else "music.amazon.com"

        apple_music_url = (
            cached_db_links.get("apple_music")
            or (f"https://music.apple.com/{apple_region}/song/{track.apple_music_id}" if track.apple_music_id else None)
            or f"https://music.apple.com/{apple_region}/search?term={search_q}"
        )
        tidal_url = cached_db_links.get("tidal") or f"https://listen.tidal.com/search?q={search_q}"
        deezer_url = cached_db_links.get("deezer") or f"https://www.deezer.com/search/{search_q}"
        amazon_music_url = (
            cached_db_links.get("amazon_music")
            or f"https://{amazon_domain}/search/{search_q}"
        )

        platforms: Dict[str, Dict[str, Any]] = {
            "spotify": {
                "platform": "spotify",
                "display_name": "Spotify",
                "url": spotify_url,
                "native_uri": f"spotify:track:{track.spotify_id}" if track.spotify_id else None,
                "publisher": publishers.get("spotify"),
                "supports_one_click_add": True,
                "badge_color": "#1DB954",
            },
            "youtube_music": {
                "platform": "youtube_music",
                "display_name": "YouTube Music",
                "url": youtube_music_url,
                "video_id": track.youtube_video_id,
                "publisher": publishers.get("youtube"),
                "supports_one_click_add": True,
                "badge_color": "#FF0033",
            },
            "apple_music": {
                "platform": "apple_music",
                "display_name": "Apple Music",
                "url": apple_music_url,
                "publisher": publishers.get("apple_music"),
                "supports_one_click_add": False,
                "badge_color": "#FA243C",
            },
            "youtube": {
                "platform": "youtube",
                "display_name": "YouTube",
                "url": youtube_url,
                "publisher": publishers.get("youtube"),
                "supports_one_click_add": False,
                "badge_color": "#FF0000",
            },
            "tidal": {
                "platform": "tidal",
                "display_name": "TIDAL",
                "url": tidal_url,
                "publisher": publishers.get("tidal"),
                "supports_one_click_add": False,
                "badge_color": "#00FFFF",
            },
            "deezer": {
                "platform": "deezer",
                "display_name": "Deezer",
                "url": deezer_url,
                "publisher": publishers.get("deezer"),
                "supports_one_click_add": False,
                "badge_color": "#A238FF",
            },
            "amazon_music": {
                "platform": "amazon_music",
                "display_name": "Amazon Music",
                "url": amazon_music_url,
                "publisher": publishers.get("amazon_music"),
                "supports_one_click_add": False,
                "badge_color": "#00A8E1",
            },
        }

        odesli_page_url = f"https://song.link/s/{track.spotify_id}" if track.spotify_id else None

        if fetch_live_odesli and track.spotify_id:
            live_data = await cls._query_odesli(spotify_url)
            if live_data:
                odesli_page_url = live_data.get("pageUrl", odesli_page_url)
                links_by_platform = live_data.get("linksByPlatform", {})
                if "spotify" in links_by_platform:
                    platforms["spotify"]["url"] = links_by_platform["spotify"].get("url", spotify_url)
                if "youtubeMusic" in links_by_platform:
                    platforms["youtube_music"]["url"] = links_by_platform["youtubeMusic"].get(
                        "url", youtube_music_url
                    )
                if "appleMusic" in links_by_platform:
                    platforms["apple_music"]["url"] = links_by_platform["appleMusic"].get(
                        "url", apple_music_url
                    )

        payload = {
            "track_id": str(track.id),
            "title": track.title,
            "artist_name": artist_name,
            "album_title": album_title,
            "genre": track.genre,
            "subgenre": track.subgenre,
            "release_year": track.release_year or (track.album.release_year if track.album else 2024),
            "track_number": track.track_number,
            "musicbrainz_recording_id": track.musicbrainz_recording_id,
            "platform_publishers": track.platform_publishers or {},
            "duration_seconds": track.duration_seconds,
            "chorus_start_sec": track.chorus_start_sec,
            "preview_duration_sec": settings.PREVIEW_DURATION_SECONDS,
            "preview_stream_url": f"{settings.API_V1_STR}/tracks/{track.id}/preview",
            "cover_url": track.cover_url or (track.album.cover_url if track.album else None),
            "version_tag": track.version_tag,
            "crowd_trust_score": track.crowd_trust_score,
            "crowd_upvotes": track.crowd_upvotes,
            "isrc": track.isrc,
            "odesli_page_url": odesli_page_url,
            "platforms": platforms,
        }
        await cls._set_cached_links(cache_key, payload)
        return payload

    @staticmethod
    async def _query_odesli(source_url: str) -> Dict[str, Any]:
        params = {"url": source_url, "userCountry": "US"}
        if settings.ODESLI_API_KEY:
            params["key"] = settings.ODESLI_API_KEY
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.get(ODESLI_API_ENDPOINT, params=params)
                if resp.status_code == 200:
                    return resp.json()
        except Exception:
            pass
        return {}
