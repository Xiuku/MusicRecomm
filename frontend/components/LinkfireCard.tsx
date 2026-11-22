"use client";

import React, { useState } from "react";
import AudioPreviewPlayer from "./AudioPreviewPlayer";

export interface PlatformLinkInfo {
  platform: string;
  display_name: string;
  url: string;
  supports_one_click_add: boolean;
  badge_color: string;
}

export interface LinkfireCardData {
  track_id: string;
  title: string;
  artist_name: string;
  album_title: string;
  genre: string;
  subgenre?: string;
  release_year: number;
  duration_seconds: number;
  chorus_start_sec: number;
  preview_duration_sec: number;
  preview_stream_url: string;
  cover_url?: string | null;
  version_tag: string;
  crowd_trust_score: number;
  crowd_upvotes: number;
  isrc?: string | null;
  odesli_page_url?: string | null;
  platforms: Record<string, PlatformLinkInfo>;
  trust_metrics?: {
    crowd_trust_score: number;
    composite_trust_score: number;
    wilson_lower_bound: number;
    completion_rate: number;
    trust_badge: string;
  };
}

export interface LinkfireCardProps {
  card: LinkfireCardData;
  apiBaseUrl: string;
  jwtToken: string | null;
  connectedPlatforms: {
    spotify: boolean;
    google: boolean;
  };
  onVoteSubmitted?: () => void;
  onRequestConnectPlatform?: (platform: "spotify" | "google") => void;
}

const translateBadge = (badge?: string) => {
  if (!badge) return "官方錄音室母帶";
  if (badge === "Canonical Studio Master") return "官方標準母帶 (Canonical)";
  if (badge === "Crowd Verified Variant") return "群眾驗證版本";
  if (badge === "Low-Trust / Unverified Stream") return "低信任度 / 非官方音源";
  return badge;
};

export const LinkfireCard: React.FC<LinkfireCardProps> = ({
  card,
  apiBaseUrl,
  jwtToken,
  connectedPlatforms,
  onVoteSubmitted,
  onRequestConnectPlatform,
}) => {
  const [playlistToast, setPlaylistToast] = useState<string | null>(null);
  const [addingPlatform, setAddingPlatform] = useState<string | null>(null);

  const backendOrigin = apiBaseUrl.replace(/\/api\/v1$/, "");
  const fullPreviewUrl = card.preview_stream_url.startsWith("http")
    ? card.preview_stream_url
    : `${backendOrigin}${card.preview_stream_url}`;

  const handleOneClickAdd = async (platformKey: "spotify" | "google") => {
    if (!jwtToken) {
      setPlaylistToast("請先初始化使用者連線狀態。");
      return;
    }

    const isBound =
      platformKey === "spotify" ? connectedPlatforms.spotify : connectedPlatforms.google;

    if (!isBound) {
      onRequestConnectPlatform?.(platformKey);
      setPlaylistToast(
        `請先點擊右上方「連結 ${
          platformKey === "spotify" ? "Spotify" : "YouTube"
        }」完成授權後，即可一鍵加入歌單。`
      );
      return;
    }

    setAddingPlatform(platformKey);
    setPlaylistToast(null);
    try {
      const resp = await fetch(`${apiBaseUrl}/playlists/add`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${jwtToken}`,
        },
        body: JSON.stringify({
          platform: platformKey,
          track_id: card.track_id,
          playlist_name: "AI Recommendation",
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || "加入播放清單失敗");
      }
      setPlaylistToast(data.message);
      onVoteSubmitted?.();
    } catch (err: any) {
      setPlaylistToast(err.message || "加入播放清單時發生錯誤");
    } finally {
      setAddingPlatform(null);
    }
  };

  const handlePreviewComplete = async (completedTrackId: string) => {
    try {
      await fetch(`${apiBaseUrl}/search/vote`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          track_id: completedTrackId,
          vote_type: "complete_15s",
        }),
      });
      onVoteSubmitted?.();
    } catch {
      // ignore non-critical telemetry error
    }
  };

  const trustPct = Math.round((card.trust_metrics?.composite_trust_score ?? 0.95) * 100);

  return (
    <div className="rounded-2xl border border-white/15 bg-gradient-to-b from-slate-900/95 to-slate-950 p-5 shadow-2xl">
      <div className="flex flex-col sm:flex-row gap-4 items-center sm:items-start mb-4">
        <div className="relative h-28 w-28 shrink-0 overflow-hidden rounded-xl border border-white/10 bg-slate-800 shadow-lg">
          {card.cover_url ? (
            <img
              src={card.cover_url}
              alt={`${card.title} 專輯封面`}
              className="h-full w-full object-cover"
            />
          ) : (
            <div className="flex h-full w-full items-center justify-center text-2xl">🎵</div>
          )}
          <span className="absolute bottom-1.5 right-1.5 rounded bg-black/80 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-400">
            {trustPct}% 信任度
          </span>
        </div>

        <div className="flex-1 text-center sm:text-left">
          <div className="inline-flex items-center gap-1.5 rounded-full bg-emerald-500/15 border border-emerald-500/30 px-2.5 py-0.5 text-[11px] font-medium text-emerald-300 mb-1.5">
            <span>✓ {translateBadge(card.trust_metrics?.trust_badge || card.version_tag)}</span>
          </div>
          <h2 className="text-xl font-bold text-white leading-tight">{card.title}</h2>
          <p className="text-sm text-slate-300 font-medium">
            {card.artist_name} · <span className="text-slate-400">{card.album_title}</span>
          </p>
          <div className="mt-2 flex flex-wrap items-center justify-center sm:justify-start gap-2 text-xs text-slate-400">
            <span className="rounded-md bg-white/5 px-2 py-0.5 border border-white/10">
              {card.subgenre || card.genre}
            </span>
            {card.isrc && (
              <span className="rounded-md bg-white/5 px-2 py-0.5 font-mono text-[11px] border border-white/10">
                ISRC: {card.isrc}
              </span>
            )}
            <span className="rounded-md bg-white/5 px-2 py-0.5 border border-white/10">
              信任積分：{Math.round(card.crowd_trust_score)}
            </span>
          </div>
        </div>
      </div>

      <div className="mb-4">
        <AudioPreviewPlayer
          trackId={card.track_id}
          title={card.title}
          artistName={card.artist_name}
          previewStreamUrl={fullPreviewUrl}
          chorusStartSec={card.chorus_start_sec}
          previewDurationSec={card.preview_duration_sec}
          onPreviewComplete={handlePreviewComplete}
        />
      </div>

      <div className="mb-4">
        <div className="text-xs font-semibold uppercase tracking-wider text-slate-400 mb-2">
          一鍵加入您的「AI Recommendation」播放清單
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
          <button
            type="button"
            onClick={() => handleOneClickAdd("spotify")}
            disabled={addingPlatform === "spotify"}
            className="flex items-center justify-center gap-2 rounded-xl bg-emerald-500 hover:bg-emerald-400 px-3.5 py-2.5 text-xs font-bold text-slate-950 transition shadow-lg shadow-emerald-500/20"
          >
            <span>+ 加入 Spotify 播放清單</span>
          </button>

          <button
            type="button"
            onClick={() => handleOneClickAdd("google")}
            disabled={addingPlatform === "google"}
            className="flex items-center justify-center gap-2 rounded-xl bg-rose-600 hover:bg-rose-500 px-3.5 py-2.5 text-xs font-bold text-white transition shadow-lg shadow-rose-600/20"
          >
            <span>+ 加入 YouTube Music 清單</span>
          </button>
        </div>

        {playlistToast && (
          <div className="mt-2.5 rounded-lg border border-emerald-500/30 bg-emerald-950/40 px-3 py-2 text-xs text-emerald-300">
            {playlistToast}
          </div>
        )}
      </div>

      <div>
        <div className="flex items-center justify-between text-xs font-semibold uppercase tracking-wider text-slate-400 mb-2">
          <span>跨平台串流傳送門 (Linkfire Hub)</span>
          {card.odesli_page_url && (
            <a
              href={card.odesli_page_url}
              target="_blank"
              rel="noreferrer"
              className="text-[11px] text-cyan-400 hover:underline font-normal normal-case"
            >
              Odesli 通用聚合連結 ↗
            </a>
          )}
        </div>

        <div className="space-y-2">
          {Object.values(card.platforms).map((pf) => (
            <div
              key={pf.platform}
              className="flex items-center justify-between rounded-xl border border-white/10 bg-slate-900/60 px-3.5 py-2 hover:border-white/20 transition"
            >
              <div className="flex items-center gap-2.5">
                <span
                  className="h-2.5 w-2.5 rounded-full"
                  style={{ backgroundColor: pf.badge_color }}
                />
                <span className="text-xs font-semibold text-slate-200">{pf.display_name}</span>
              </div>
              <a
                href={pf.url}
                target="_blank"
                rel="noreferrer"
                className="rounded-lg bg-white/10 hover:bg-white/20 px-3 py-1 text-xs font-medium text-white transition"
              >
                前往收聽 ↗
              </a>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
};

export default LinkfireCard;
