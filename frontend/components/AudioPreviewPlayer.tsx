"use client";

import React, { useEffect, useRef, useState } from "react";

export interface AudioPreviewPlayerProps {
  trackId: string;
  title: string;
  artistName: string;
  previewStreamUrl: string;
  chorusStartSec: number;
  previewDurationSec?: number;
  bpm?: number;
  onPreviewComplete?: (trackId: string) => void;
}

export const AudioPreviewPlayer: React.FC<AudioPreviewPlayerProps> = ({
  trackId,
  title,
  previewStreamUrl,
  chorusStartSec,
  previewDurationSec = 15,
  bpm = 120,
  onPreviewComplete,
}) => {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [isPlaying, setIsPlaying] = useState(false);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [completedOnce, setCompletedOnce] = useState(false);

  useEffect(() => {
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current.currentTime = 0;
    }
    setIsPlaying(false);
    setElapsedSec(0);
    setCompletedOnce(false);
  }, [trackId, previewStreamUrl]);

  const togglePlayback = async () => {
    const audio = audioRef.current;
    if (!audio) return;

    if (isPlaying) {
      audio.pause();
      setIsPlaying(false);
    } else {
      try {
        if (audio.currentTime >= previewDurationSec) {
          audio.currentTime = 0;
          setElapsedSec(0);
        }
        await audio.play();
        setIsPlaying(true);
      } catch (err) {
        console.error("播放 15 秒副歌串流失敗:", err);
      }
    }
  };

  const handleTimeUpdate = () => {
    const audio = audioRef.current;
    if (!audio) return;

    const current = Math.min(previewDurationSec, audio.currentTime);
    setElapsedSec(current);

    if (current >= previewDurationSec - 0.15) {
      audio.pause();
      setIsPlaying(false);
      if (!completedOnce) {
        setCompletedOnce(true);
        onPreviewComplete?.(trackId);
      }
    }
  };

  const handleEnded = () => {
    setIsPlaying(false);
    setElapsedSec(previewDurationSec);
    if (!completedOnce) {
      setCompletedOnce(true);
      onPreviewComplete?.(trackId);
    }
  };

  const progressPct = Math.min(100, (elapsedSec / previewDurationSec) * 100);
  const formatMMSS = (totalSec: number) => {
    const mins = Math.floor(totalSec / 60);
    const secs = Math.floor(totalSec % 60);
    return `${mins}:${secs < 10 ? "0" : ""}${secs}`;
  };

  return (
    <div className="rounded-2xl bg-black/35 backdrop-blur-md border border-white/10 p-4 shadow-inner">
      <audio
        ref={audioRef}
        src={previewStreamUrl}
        preload="none"
        onTimeUpdate={handleTimeUpdate}
        onEnded={handleEnded}
      />

      <div className="flex items-center justify-between gap-3 mb-2.5">
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={togglePlayback}
            aria-label={isPlaying ? `暫停 ${title} 15 秒副歌` : `播放 ${title} 15 秒副歌`}
            className="h-11 w-11 rounded-full bg-emerald-400 hover:bg-emerald-300 text-slate-950 font-bold flex items-center justify-center transition transform active:scale-95 shadow-lg shadow-emerald-500/25"
          >
            {isPlaying ? (
              <span className="text-sm tracking-tighter">❚❚</span>
            ) : (
              <span className="text-base ml-0.5">▶</span>
            )}
          </button>

          <div>
            <div className="flex items-center gap-2">
              <span className="text-xs font-semibold tracking-wide text-emerald-300">
                15 秒精華副歌試聽
              </span>
              <span className="text-[11px] px-2 py-0.5 rounded-full bg-white/10 text-slate-200">
                {Math.round(bpm)} BPM
              </span>
            </div>
            <p className="text-xs text-slate-400 mt-0.5">
              副歌段落 {formatMMSS(chorusStartSec)} – {formatMMSS(chorusStartSec + previewDurationSec)}
            </p>
          </div>
        </div>

        <div className="text-right">
          <span className="text-xs font-mono text-slate-200">
            {elapsedSec.toFixed(1)}s / {previewDurationSec}.0s
          </span>
          {completedOnce && (
            <div className="text-[10px] text-emerald-400 font-medium mt-0.5">
              ✓ 已完播精華段落
            </div>
          )}
        </div>
      </div>

      <div className="relative h-1.5 w-full rounded-full bg-white/10 overflow-hidden">
        <div
          className="h-full bg-gradient-to-r from-emerald-400 via-teal-300 to-cyan-400 transition-all duration-150"
          style={{ width: `${progressPct}%` }}
        />
      </div>
    </div>
  );
};

export default AudioPreviewPlayer;
