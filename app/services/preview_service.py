import io
import math
import shutil
import struct
import subprocess
import wave
from typing import Any, Dict, Optional, Tuple

import httpx

from app.core.config import settings
from app.models.track import Track


class PreviewService:
    """
    15-Second Audio Chorus Preview Service (`GET /api/v1/tracks/{track_id}/preview`):
      1. If Spotify `preview_url` exists, stream 15 seconds.
      2. If not, use `yt-dlp` to extract the audio stream URL and trim a 15-second high-energy
         chorus segment starting at `chorus_start_sec` using an FFmpeg pipe (`audio/mpeg`).
      3. If running in an offline/sandboxed environment without external YouTube/FFmpeg access,
         gracefully falls back to a deterministic BPM-locked polyphonic WAV chorus synthesizer
         so the frontend player is always 100% playable.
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
            "source_engine": "spotify_preview" if track.preview_url else "ytdlp_ffmpeg_chorus",
            "stream_endpoint": f"{settings.API_V1_STR}/tracks/{track.id}/preview",
        }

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
        """
        Trim a 15-second high-energy chorus segment from `input_url` starting at `chorus_start_sec`
        using an FFmpeg stdout pipe (`audio/mpeg`).
        """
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

    @classmethod
    async def fetch_or_synthesize_15s_chorus(
        cls,
        track: Track,
        duration_seconds: int = 15,
    ) -> Tuple[bytes, str]:
        """
        1. If `track.preview_url` exists, stream/trim 15 seconds.
        2. Otherwise, if `yt-dlp` + `ffmpeg` are available and network-reachable, extract and pipe 15s `audio/mpeg`.
        3. Otherwise, return deterministic BPM-locked polyphonic 15s WAV chorus stream.
        """
        if track.preview_url and track.preview_url.startswith("http"):
            # Try FFmpeg 15s slice first, then direct HTTP range fetch
            piped = cls.trim_15s_chorus_via_ffmpeg_pipe(
                input_url=track.preview_url,
                chorus_start_sec=0,
                duration_seconds=duration_seconds,
            )
            if piped:
                return piped, "audio/mpeg"
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    resp = await client.get(track.preview_url)
                    if resp.status_code == 200 and len(resp.content) > 1024:
                        # Slice approximately 15s of MP3 payload
                        half_len = max(1024, len(resp.content) // 2)
                        return resp.content[:half_len], "audio/mpeg"
            except Exception:
                pass

        # Attempt yt-dlp + FFmpeg pipe if FFmpeg is installed and YouTube ID looks live
        if track.youtube_video_id and shutil.which("ffmpeg") and len(track.youtube_video_id) == 11:
            stream_url = cls.resolve_ytdlp_audio_url(track.youtube_video_id)
            if stream_url:
                piped = cls.trim_15s_chorus_via_ffmpeg_pipe(
                    input_url=stream_url,
                    chorus_start_sec=track.chorus_start_sec or 45,
                    duration_seconds=duration_seconds,
                )
                if piped:
                    return piped, "audio/mpeg"

        wav_bytes = cls.synthesize_chorus_wav(
            track_seed=track.id.int if hasattr(track.id, "int") else hash(str(track.id)),
            bpm=track.bpm or 120.0,
            energy=track.energy or 0.75,
            valence=track.valence or 0.65,
            duration_seconds=duration_seconds,
        )
        return wav_bytes, "audio/wav"

    @staticmethod
    def synthesize_chorus_wav(
        track_seed: int,
        bpm: float = 120.0,
        energy: float = 0.75,
        valence: float = 0.65,
        duration_seconds: int = 15,
        sample_rate: int = 22050,
    ) -> bytes:
        """Generate a 15-second polyphonic chorus chord progression WAV synced to the track's BPM."""
        total_samples = int(sample_rate * duration_seconds)
        beat_period = 60.0 / max(60.0, min(200.0, bpm))

        root_frequencies = [220.0, 246.94, 261.63, 293.66, 329.63, 349.23, 392.00]
        root = root_frequencies[abs(track_seed) % len(root_frequencies)]

        if valence >= 0.55:
            chords = [
                (1.0, 1.25, 1.5),
                (0.75, 0.9375, 1.125),
                (0.833, 1.0, 1.25),
                (0.667, 0.833, 1.0),
            ]
        else:
            chords = [
                (1.0, 1.2, 1.5),
                (0.8, 1.0, 1.2),
                (1.2, 1.5, 1.8),
                (0.9, 1.125, 1.35),
            ]

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)

            frames = bytearray()
            pack_short = struct.Struct("<h").pack
            two_pi = 2.0 * math.pi
            amp = 8500.0 * max(0.35, min(1.0, energy))

            for i in range(total_samples):
                t = i / sample_rate
                beat_idx = int(t / (beat_period * 2.0))
                c1, c2, c3 = chords[beat_idx % len(chords)]

                fade = 1.0
                if t < 0.35:
                    fade = t / 0.35
                elif t > duration_seconds - 0.6:
                    fade = max(0.0, (duration_seconds - t) / 0.6)

                beat_phase = (t % beat_period) / beat_period
                pulse = 0.72 + 0.28 * math.exp(-3.5 * beat_phase)

                sample_val = (
                    0.45 * math.sin(two_pi * (root * c1) * t)
                    + 0.32 * math.sin(two_pi * (root * c2) * t)
                    + 0.23 * math.sin(two_pi * (root * c3) * t)
                )
                pcm = int(max(-32767, min(32767, amp * fade * pulse * sample_val)))
                frames.extend(pack_short(pcm))

            wav_file.writeframes(bytes(frames))

        return buf.getvalue()
