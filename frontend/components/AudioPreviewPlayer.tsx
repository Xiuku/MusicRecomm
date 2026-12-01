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

const DEFAULT_PREVIEW_VOLUME = 0.3; // 預設降低試聽音量至 30%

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
  const [loadingAudio, setLoadingAudio] = useState(false);
  const [previewErrorModal, setPreviewErrorModal] = useState<string | null>(null);

  useEffect(() => {
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current.currentTime = 0;
      audioRef.current.volume = DEFAULT_PREVIEW_VOLUME;
    }
    setIsPlaying(false);
    setElapsedSec(0);
    setCompletedOnce(false);
    setLoadingAudio(false);
    setPreviewErrorModal(null);
  }, [trackId, previewStreamUrl]);

  const togglePlayback = async () => {
    const audio = audioRef.current;
    if (!audio) return;

    if (isPlaying) {
      audio.pause();
      setIsPlaying(false);
      return;
    }

    setPreviewErrorModal(null);
    setLoadingAudio(true);
    try {
      // 強制設定音量為 30%
      audio.volume = DEFAULT_PREVIEW_VOLUME;

      // 先驗證後端是否能取得合法試聽音源；若無試聽資源則顯示跳出訊息告知無法試聽
      if (!audio.src || audio.src !== previewStreamUrl) {
        audio.src = previewStreamUrl;
      }

      const checkResp = await fetch(previewStreamUrl, { method: "GET" });
      if (!checkResp.ok) {
        let errDetail = "目前無法取得此曲目的試聽音源，請點擊下方串流平台前往收聽。";
        try {
          const errJson = await checkResp.json();
          if (errJson?.detail) errDetail = errJson.detail;
        } catch {
          // keep default message
        }
        setPreviewErrorModal(errDetail);
        setIsPlaying(false);
        return;
      }

      if (audio.currentTime >= previewDurationSec) {
        audio.currentTime = 0;
        setElapsedSec(0);
      }

      await audio.play();
      audio.volume = DEFAULT_PREVIEW_VOLUME;
      setIsPlaying(true);
    } catch (err) {
      console.error("播放 15 秒副歌串流失敗:", err);
      setPreviewErrorModal("無法播放此曲目的試聽音源（音源未授權或格式不支援），請使用下方串流平台收聽。");
      setIsPlaying(false);
    } finally {
      setLoadingAudio(false);
    }
  };

  const handleTimeUpdate = () => {
    const audio = audioRef.current;
    if (!audio) return;

    if (audio.volume !== DEFAULT_PREVIEW_VOLUME) {
      audio.volume = DEFAULT_PREVIEW_VOLUME;
    }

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

  const handleAudioError = () => {
    if (isPlaying || loadingAudio) {
      setIsPlaying(false);
      setLoadingAudio(false);
      setPreviewErrorModal("目前無法試聽此曲目，請透過下方串流平台開啟完整歌曲。");
    }
  };

  const progressPct = Math.min(100, (elapsedSec / previewDurationSec) * 100);
  const formatMMSS = (totalSec: number) => {
    const mins = Math.floor(totalSec / 60);
    const secs = Math.floor(totalSec % 60);
    return `${mins}:${secs < 10 ? "0" : ""}${secs}`;
  };

  return (
    <div className="relative rounded-2xl bg-black/35 backdrop-blur-md border border-white/10 p-4 shadow-inner">
      <audio
        ref={audioRef}
        preload="none"
        onLoadedMetadata={(e) => {
          e.currentTarget.volume = DEFAULT_PREVIEW_VOLUME;
        }}
        onTimeUpdate={handleTimeUpdate}
        onEnded={handleEnded}
        onError={handleAudioError}
      />

      <div className="flex items-center justify-between gap-3 mb-2.5">
        <div className="flex items-center gap-3">
          <button
            type="button"
            disabled={loadingAudio}
            onClick={togglePlayback}
            aria-label={isPlaying ? `暫停 ${title} 15 秒副歌` : `播放 ${title} 15 秒副歌`}
            className="h-11 w-11 rounded-full bg-emerald-400 hover:bg-emerald-300 disabled:opacity-60 text-slate-950 font-bold flex items-center justify-center transition transform active:scale-95 shadow-lg shadow-emerald-500/25"
          >
            {loadingAudio ? (
              <span className="text-xs text-slate-950">...</span>
            ) : isPlaying ? (
              <svg
                viewBox="0 0 24 24"
                aria-hidden="true"
                className="h-5 w-5 fill-slate-950"
              >
                <rect x="6" y="5" width="4" height="14" rx="1" />
                <rect x="14" y="5" width="4" height="14" rx="1" />
              </svg>
            ) : (
              <svg
                viewBox="0 0 24 24"
                aria-hidden="true"
                className="h-5 w-5 fill-slate-950 ml-0.5"
              >
                <path d="M7 5.25a.75.75 0 0 1 1.14-.64l11.25 6.75a.75.75 0 0 1 0 1.28L8.14 19.39A.75.75 0 0 1 7 18.75V5.25Z" />
              </svg>
            )}
          </button>

          <div>
            <div className="flex items-center gap-2">
              <span className="text-xs font-semibold tracking-wide text-emerald-300">
                副歌試聽
              </span>
              <span className="text-[11px] px-2 py-0.5 rounded-full bg-white/10 text-slate-200">
                {Math.round(bpm)} BPM
              </span>
              <span className="text-[10px] px-1.5 py-0.5 rounded bg-white/5 text-slate-400">
                音量 30%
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

      {/* 無法試聽時跳出訊息提示視窗 (Popup Modal) */}
      {previewErrorModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 backdrop-blur-sm p-4">
          <div className="w-full max-w-sm rounded-2xl border border-rose-500/40 bg-slate-950 p-5 text-center shadow-2xl">
            <div className="mx-auto mb-2.5 flex h-10 w-10 items-center justify-center rounded-full bg-rose-500/20 text-rose-400 text-lg">
              !
            </div>
            <h3 className="text-base font-bold text-white mb-1.5">無法試聽此曲目</h3>
            <p className="text-xs text-slate-300 leading-relaxed mb-4">
              {previewErrorModal}
            </p>
            <button
              type="button"
              onClick={() => setPreviewErrorModal(null)}
              className="w-full rounded-xl bg-emerald-400 hover:bg-emerald-300 py-2 text-xs font-bold text-slate-950 transition"
            >
              我知道了
            </button>
          </div>
        </div>
      )}
    </div>
  );
};

export default AudioPreviewPlayer;
