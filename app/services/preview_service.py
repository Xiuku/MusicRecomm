import asyncio
import shutil
import subprocess
from typing import Any, Dict, Optional, Tuple

import httpx
from fastapi import HTTPException, status

from app.core.config import settings
from app.models.track import Track, normalize_music_text

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"


class PreviewService:
    """
    15-Second Audio Chorus Preview Service (`GET /api/v1/tracks/{track_id}/preview`):
      1. If `track.preview_url` exists (e.g. Apple iTunes `.m4a` AAC or Spotify `.mp3` CDN),
         fetches the authentic audio stream without corrupting the MP4/M4A container atoms!
         (HTML5 AudioPreviewPlayer strictly bounds playback to 15.0 seconds at 30% volume.)
      2. If `track.preview_url` is missing, attempts on-demand lookup via Apple iTunes JP API
         to resolve and persist an official `preview_url` + `apple_music_id`.
      3. If still unavailable and FFmpeg + `yt-dlp` are installed, trims a 15-second chorus clip (`audio/mpeg`).
      4. If no authentic preview stream can be obtained, raises HTTP 404 (`無法取得此曲目的試聽音源`)
         instead of playing synthetic sine-wave tones, so the frontend displays a clear notice!
    """

    @classmethod
    def get_preview_metadata(cls, track: Track) -> Dict[str, Any]:
        chorus_start = track.chorus_start_sec or 45
        duration = settings.PREVIEW_DURATION_SECONDS
        return {
            "track_id": str(track.id),
            "title": track.title,
            "chorus_start_sec": chorus_start,
            "chorus_end_sec": chorus_start + duration,
            "duration_seconds": duration,
            "bpm": track.bpm,
            "has_preview_url": bool(track.preview_url),
            "source_engine": "official_cdn_preview" if track.preview_url else "on_demand_lookup",
            "stream_endpoint": f"{settings.API_V1_STR}/tracks/{track.id}/preview",
        }

    @staticmethod
    async def lookup_itunes_preview_url(
        title: str,
        artist_name: str,
        genre: str = "J-Pop",
    ) -> Tuple[Optional[str], Optional[str]]:
        """On-demand lookup of `(preview_url, apple_music_id)` from regional Apple iTunes public API."""
        query = f"{artist_name} {title}".strip()
        if not query:
            return None, None

        g_lower = (genre or "").lower()
        if "chinese" in g_lower or "mando" in g_lower or "canto" in g_lower:
            countries = ["TW", "HK"]
        elif "k-pop" in g_lower:
            countries = ["KR", "US"]
        elif "western" in g_lower or g_lower == "pop":
            countries = ["US"]
        else:
            countries = ["JP", "US"]

        try:
            async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
                for country_code in countries:
                    resp = await client.get(
                        ITUNES_SEARCH_URL,
                        params={
                            "term": query,
                            "country": country_code,
                            "media": "music",
                            "entity": "song",
                            "limit": 8,
                        },
                    )
                    if resp.status_code != 200:
                        continue
                    results = resp.json().get("results", [])
                    norm_target_title = normalize_music_text(title)
                    norm_target_artist = normalize_music_text(artist_name)

                    # Pass 1: exact/substring normalized title + artist match
                    for item in results:
                        p_url = item.get("previewUrl")
                        if not p_url:
                            continue
                        it_title = normalize_music_text(item.get("trackName") or "")
                        it_artist = normalize_music_text(item.get("artistName") or "")
                        if (norm_target_title and norm_target_title in it_title) or (
                            it_title and it_title in norm_target_title
                        ):
                            if not norm_target_artist or (
                                norm_target_artist in it_artist or it_artist in norm_target_artist
                            ):
                                aid = str(item["trackId"]) if item.get("trackId") else None
                                return p_url, aid

                    # Pass 2: first result matching artist if title is romanized vs native script
                    for item in results:
                        p_url = item.get("previewUrl")
                        it_artist = normalize_music_text(item.get("artistName") or "")
                        if p_url and norm_target_artist and (
                            norm_target_artist in it_artist or it_artist in norm_target_artist
                        ):
                            aid = str(item["trackId"]) if item.get("trackId") else None
                            return p_url, aid
        except Exception:
            pass
        return None, None

    @staticmethod
    def resolve_ytdlp_audio_url(youtube_video_id: str) -> Optional[str]:
        """Extract direct audio stream URL via `yt-dlp` without downloading the full file."""
        if not youtube_video_id:
            return None
        try:
            import yt_dlp  # type: ignore

            ydl_opts = {
                "format": "bestaudio/best",
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(
                    f"https://www.youtube.com/watch?v={youtube_video_id}",
                    download=False,
                )
                return info.get("url")
        except Exception:
            return None

    @staticmethod
    def trim_15s_chorus_via_ffmpeg_pipe(
        input_url: str,
        chorus_start_sec: int = 45,
        duration_seconds: int = 15,
    ) -> Optional[bytes]:
        """Trim a 15-second chorus segment using FFmpeg stdout pipe (`audio/mpeg`)."""
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin or not input_url:
            return None

        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(max(0, chorus_start_sec)),
            "-i",
            input_url,
            "-t",
            str(duration_seconds),
            "-f",
            "mp3",
            "-acodec",
            "libmp3lame",
            "-ab",
            "128k",
            "pipe:1",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=8)
            if proc.returncode == 0 and len(proc.stdout) > 1024:
                return proc.stdout
        except Exception:
            return None
        return None

    @staticmethod
    def _detect_audio_media_type(url: str, upstream_content_type: Optional[str]) -> str:
        ct = (upstream_content_type or "").split(";")[0].strip().lower()
        if ct in ("audio/mp4", "audio/x-m4a", "audio/aac", "audio/mpeg", "audio/wav", "audio/ogg", "audio/webm"):
            return "audio/mp4" if ct == "audio/x-m4a" else ct
        url_lower = url.lower()
        if ".m4a" in url_lower or ".mp4" in url_lower or ".aac" in url_lower:
            return "audio/mp4"
        return "audio/mpeg"

    @classmethod
    async def fetch_authentic_preview_stream(
        cls,
        track: Track,
        artist_name: str = "",
        duration_seconds: int = 15,
    ) -> Tuple[bytes, str, Optional[str], Optional[str]]:
        """
        Returns `(audio_bytes, media_type, resolved_preview_url, resolved_apple_id)`.
        Raises HTTPException(404) if no authentic preview audio is available for this track.
        """
        preview_url = track.preview_url
        resolved_new_preview: Optional[str] = None
        resolved_apple_id: Optional[str] = None

        if not preview_url and track.is_official_release:
            resolved_new_preview, resolved_apple_id = await cls.lookup_itunes_preview_url(
                title=track.title,
                artist_name=artist_name,
                genre=track.genre,
            )
            if resolved_new_preview:
                preview_url = resolved_new_preview

        if preview_url and preview_url.startswith("http"):
            # If FFmpeg is available, we can cleanly transcode/trim exact 15s;
            # otherwise serve the intact M4A/MP3 container (NEVER slice raw M4A bytes in half!)
            piped = await asyncio.to_thread(
                cls.trim_15s_chorus_via_ffmpeg_pipe,
                preview_url,
                0,
                duration_seconds,
            )
            if piped:
                return piped, "audio/mpeg", resolved_new_preview, resolved_apple_id

            try:
                async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                    resp = await client.get(preview_url)
                    if resp.status_code == 200 and len(resp.content) > 2048:
                        media_type = cls._detect_audio_media_type(
                            preview_url, resp.headers.get("content-type")
                        )
                        return resp.content, media_type, resolved_new_preview, resolved_apple_id
            except Exception:
                pass

        # Fallback to yt-dlp + FFmpeg pipe ONLY if FFmpeg is installed and YouTube ID is valid
        if track.youtube_video_id and shutil.which("ffmpeg") and len(track.youtube_video_id) == 11:
            stream_url = await asyncio.to_thread(cls.resolve_ytdlp_audio_url, track.youtube_video_id)
            if stream_url:
                piped = await asyncio.to_thread(
                    cls.trim_15s_chorus_via_ffmpeg_pipe,
                    stream_url,
                    track.chorus_start_sec or 45,
                    duration_seconds,
                )
                if piped:
                    return piped, "audio/mpeg", resolved_new_preview, resolved_apple_id

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="目前無法取得此曲目的官方試聽音源，請透過下方串流平台按鈕開啟完整歌曲收聽。",
        )
