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
  artistName,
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
    <div className="rounded-xl bg-slate-900/90 border border-white/10 p-3.5 shadow-inner">
      <audio
        ref={audioRef}
        src={previewStreamUrl}
        preload="none"
        onTimeUpdate={handleTimeUpdate}
        onEnded={handleEnded}
      />

      <div className="flex items-center justify-between gap-3 mb-2">
        <div className="flex items-center gap-2.5">
          <button
            type="button"
            onClick={togglePlayback}
            aria-label={isPlaying ? `暫停 ${title} 15 秒副歌` : `播放 ${title} 15 秒副歌`}
            className="h-10 w-10 rounded-full bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-bold flex items-center justify-center transition shadow-lg shadow-emerald-500/20"
          >
            {isPlaying ? (
              <span className="text-sm tracking-tighter">❚❚</span>
            ) : (
              <span className="text-base ml-0.5">▶</span>
            )}
          </button>

          <div>
            <div className="flex items-center gap-2">
              <span className="text-xs font-semibold uppercase tracking-wider text-emerald-400">
                15 秒副歌高潮試聽
              </span>
              <span className="text-[11px] px-1.5 py-0.5 rounded bg-white/5 text-slate-300 border border-white/10">
                {Math.round(bpm)} BPM
              </span>
            </div>
            <p className="text-xs text-slate-400 truncate max-w-[220px]">
              副歌區間：{formatMMSS(chorusStartSec)} – {formatMMSS(chorusStartSec + previewDurationSec)}
            </p>
          </div>
        </div>

        <div className="text-right">
          <span className="text-xs font-mono text-slate-200">
            {elapsedSec.toFixed(1)}秒 / {previewDurationSec}.0秒
          </span>
          {completedOnce && (
            <div className="text-[10px] text-emerald-400 font-medium">
              ✓ +1 群眾完播信任訊號
            </div>
          )}
        </div>
      </div>

      <div className="relative h-2 w-full rounded-full bg-slate-800 overflow-hidden">
        <div
          className="h-full bg-gradient-to-r from-emerald-400 via-teal-400 to-cyan-400 transition-all duration-150"
          style={{ width: `${progressPct}%` }}
        />
      </div>
    </div>
  );
};

export default AudioPreviewPlayer;
