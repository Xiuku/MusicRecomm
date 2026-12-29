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
  isAuthenticated: boolean;
  connectedPlatforms: {
    spotify: boolean;
    google: boolean;
  };
  currentVote?: "upvote" | "downvote" | null;
  onCrowdVote?: (trackId: string, voteType: "upvote" | "downvote") => void;
  onVoteSubmitted?: () => void;
  onRequestConnectPlatform?: (platform: "spotify" | "google") => void;
  onRequireAuth?: (reasonMessage: string) => void;
}

const translateBadge = (badge?: string) => {
  if (!badge) return "官方正版音源";
  if (badge === "Canonical Studio Master") return "官方正版母帶";
  if (badge === "Crowd Verified Variant") return "社群精選版本";
  if (badge === "Derivative / Cover Stream") return "二創 / 翻唱音源";
  if (badge === "Low-Trust / Unverified Stream") return "非官方音源";
  return badge;
};

export const LinkfireCard: React.FC<LinkfireCardProps> = ({
  card,
  apiBaseUrl,
  isAuthenticated,
  connectedPlatforms,
  currentVote = null,
  onCrowdVote,
  onVoteSubmitted,
  onRequestConnectPlatform,
  onRequireAuth,
}) => {
  const [playlistToast, setPlaylistToast] = useState<string | null>(null);
  const [requiresLoginNotice, setRequiresLoginNotice] = useState<boolean>(false);
  const [addingPlatform, setAddingPlatform] = useState<string | null>(null);
  const [addingAlbumPlatform, setAddingAlbumPlatform] = useState<string | null>(null);

  const backendOrigin = apiBaseUrl.replace(/\/api\/v1$/, "");
  const fullPreviewUrl = card.preview_stream_url.startsWith("http")
    ? card.preview_stream_url
    : `${backendOrigin}${card.preview_stream_url}`;

  const handleOneClickAdd = async (platformKey: "spotify" | "google") => {
    if (!isAuthenticated) {
      const msg = "請先登入或註冊帳號。";
      setRequiresLoginNotice(true);
      setPlaylistToast(msg);
      onRequireAuth?.(msg);
      return;
    }
    setRequiresLoginNotice(false);

    const isBound =
      platformKey === "spotify" ? connectedPlatforms.spotify : connectedPlatforms.google;

    if (!isBound) {
      onRequestConnectPlatform?.(platformKey);
      setPlaylistToast(
        `請在彈出的帳號視窗中連結 ${platformKey === "spotify" ? "Spotify" : "YouTube Music"
        }，即可一鍵收藏至歌單。`
      );
      return;
    }

    setAddingPlatform(platformKey);
    setPlaylistToast(null);
    try {
      const resp = await fetch(`${apiBaseUrl}/playlists/add`, {
        method: "POST",
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          platform: platformKey,
          track_id: card.track_id,
          playlist_name: "AI Recommendation",
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        if (resp.status === 401 || resp.status === 403) {
          onRequestConnectPlatform?.(platformKey);
        }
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

  const handleOneClickAddAlbum = async (platformKey: "spotify" | "google") => {
    if (!isAuthenticated) {
      const msg = "請先登入或註冊帳號。";
      setRequiresLoginNotice(true);
      setPlaylistToast(msg);
      onRequireAuth?.(msg);
      return;
    }
    setRequiresLoginNotice(false);

    const isBound =
      platformKey === "spotify" ? connectedPlatforms.spotify : connectedPlatforms.google;

    if (!isBound) {
      onRequestConnectPlatform?.(platformKey);
      setPlaylistToast(
        `請先連結 ${
          platformKey === "spotify" ? "Spotify" : "YouTube Music"
        }，即可一鍵收藏整張專輯至歌單。`
      );
      return;
    }

    setAddingAlbumPlatform(platformKey);
    setPlaylistToast(null);
    try {
      const resp = await fetch(`${apiBaseUrl}/playlists/add-album`, {
        method: "POST",
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          platform: platformKey,
          track_id: card.track_id,
          playlist_name: "AI Recommendation",
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        if (resp.status === 401 || resp.status === 403) {
          onRequestConnectPlatform?.(platformKey);
        }
        throw new Error(data.detail || "整張專輯加入播放清單失敗");
      }
      setPlaylistToast(data.message);
      onVoteSubmitted?.();
    } catch (err: any) {
      setPlaylistToast(err.message || "整張專輯加入播放清單時發生錯誤");
    } finally {
      setAddingAlbumPlatform(null);
    }
  };

  const handlePreviewComplete = async (completedTrackId: string) => {
    if (!isAuthenticated) return;
    try {
      await fetch(`${apiBaseUrl}/search/vote`, {
        method: "POST",
        credentials: "include",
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

  const isUpvoted = currentVote === "upvote";
  const isDownvoted = currentVote === "downvote";

  return (
    <div className="w-full max-w-md mx-auto rounded-3xl border border-white/15 bg-slate-950/65 backdrop-blur-2xl p-6 shadow-[0_25px_70px_rgba(0,0,0,0.65)]">
      {/* 置中大封面與歌曲資訊 (Linkfire 視覺風格) */}
      <div className="flex flex-col items-center text-center mb-5">
        <div className="relative h-48 w-48 sm:h-56 sm:w-56 overflow-hidden rounded-2xl border border-white/15 bg-slate-900 shadow-2xl mb-4">
          {card.cover_url ? (
            <img
              src={card.cover_url}
              alt={`${card.title} 專輯封面`}
              className="h-full w-full object-cover"
            />
          ) : (
            <div className="flex h-full w-full items-center justify-center text-5xl">🎵</div>
          )}
          <span className="absolute top-2.5 left-2.5 rounded-full bg-black/70 backdrop-blur-md border border-white/15 px-3 py-1 text-[11px] font-medium text-emerald-300">
            ✓ {translateBadge(card.trust_metrics?.trust_badge || card.version_tag)}
          </span>
        </div>

        <h1 className="text-2xl font-bold text-white tracking-tight leading-snug">
          {card.title}
        </h1>
        <p className="text-sm text-slate-300 font-medium mt-1">
          {card.artist_name} · <span className="text-slate-400">{card.album_title}</span>
        </p>

        {/* 曲風標籤與單邊互斥音質回饋按鈕 */}
        <div className="mt-3 flex flex-wrap items-center justify-center gap-2">
          <span className="rounded-full bg-white/10 px-3 py-1 text-xs text-slate-200 border border-white/10">
            {card.subgenre || card.genre}
          </span>
          <span className="rounded-full bg-white/5 px-3 py-1 text-xs text-slate-400 border border-white/10">
            {card.release_year}
          </span>

          {onCrowdVote && (
            <div className="inline-flex items-center gap-1 rounded-full bg-black/40 p-1 border border-white/10">
              <button
                type="button"
                onClick={() => onCrowdVote(card.track_id, "upvote")}
                title={isUpvoted ? "再次點擊可取消推薦" : "推薦此音源"}
                className={`rounded-full px-2.5 py-0.5 text-xs font-medium transition ${
                  isUpvoted
                    ? "bg-emerald-400 text-slate-950 font-bold hover:bg-emerald-300"
                    : "text-slate-300 hover:text-emerald-300"
                }`}
              >
                ▲ Like
              </button>
              <button
                type="button"
                onClick={() => onCrowdVote(card.track_id, "downvote")}
                title={isDownvoted ? "再次點擊可取消不喜歡" : "標記不喜歡"}
                className={`rounded-full px-2.5 py-0.5 text-xs font-medium transition ${
                  isDownvoted
                    ? "bg-rose-500 text-white font-bold hover:bg-rose-400"
                    : "text-slate-400 hover:text-rose-300"
                }`}
              >
                ▼ Dislike
              </button>
            </div>
          )}
        </div>
      </div>

      {/* 15 秒副歌試聽播放器 */}
      <div className="mb-5">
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

      {/* 一鍵加入歌單（單首曲目 / 資料庫完整整張專輯） */}
      <div className="mb-5">
        <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400 mb-2 text-center">
          一鍵收藏至個人串流歌單
        </div>
        <div className="grid grid-cols-2 gap-2.5">
          <button
            type="button"
            onClick={() => handleOneClickAdd("spotify")}
            disabled={addingPlatform !== null || addingAlbumPlatform !== null}
            className="flex items-center justify-center gap-1.5 rounded-2xl bg-emerald-400 hover:bg-emerald-300 disabled:opacity-60 px-3 py-3 text-xs font-bold text-slate-950 transition transform active:scale-95 shadow-lg shadow-emerald-500/20"
          >
            <span>{addingPlatform === "spotify" ? "加入中..." : "+ 加入 Spotify"}</span>
          </button>

          <button
            type="button"
            onClick={() => handleOneClickAdd("google")}
            disabled={addingPlatform !== null || addingAlbumPlatform !== null}
            className="flex items-center justify-center gap-1.5 rounded-2xl bg-rose-600 hover:bg-rose-500 disabled:opacity-60 px-3 py-3 text-xs font-bold text-white transition transform active:scale-95 shadow-lg shadow-rose-600/20"
          >
            <span>{addingPlatform === "google" ? "加入中..." : "+ 加入 YouTube"}</span>
          </button>
        </div>

        <div className="mt-2 grid grid-cols-2 gap-2.5">
          <button
            type="button"
            onClick={() => handleOneClickAddAlbum("spotify")}
            disabled={addingPlatform !== null || addingAlbumPlatform !== null}
            title="由後端資料庫檢索本專輯全部曲目並一次加入歌單"
            className="flex items-center justify-center rounded-2xl border border-emerald-400/40 bg-emerald-500/15 hover:bg-emerald-500/25 disabled:opacity-60 px-2.5 py-2.5 text-[11px] font-bold text-emerald-300 transition transform active:scale-95"
          >
            <span>
              {addingAlbumPlatform === "spotify"
                ? "檢索全專輯加入中..."
                : "+ 整張專輯加入 Spotify"}
            </span>
          </button>

          <button
            type="button"
            onClick={() => handleOneClickAddAlbum("google")}
            disabled={addingPlatform !== null || addingAlbumPlatform !== null}
            title="由後端資料庫檢索本專輯全部曲目並一次加入歌單"
            className="flex items-center justify-center rounded-2xl border border-rose-500/40 bg-rose-500/15 hover:bg-rose-500/25 disabled:opacity-60 px-2.5 py-2.5 text-[11px] font-bold text-rose-200 transition transform active:scale-95"
          >
            <span>
              {addingAlbumPlatform === "google"
                ? "檢索全專輯加入中..."
                : "+ 整張專輯加入 YouTube"}
            </span>
          </button>
        </div>

        {playlistToast && (
          <div
            className={`mt-2.5 rounded-xl border px-3 py-2.5 text-xs text-center ${
              requiresLoginNotice && !isAuthenticated
                ? "border-amber-400/40 bg-amber-950/60 text-amber-200"
                : "border-emerald-500/30 bg-emerald-950/60 text-emerald-300"
            }`}
          >
            <div>{playlistToast}</div>
            {requiresLoginNotice && !isAuthenticated && onRequireAuth && (
              <button
                type="button"
                onClick={() => onRequireAuth(playlistToast)}
                className="mt-2 inline-flex items-center justify-center rounded-lg bg-emerald-400 hover:bg-emerald-300 px-3 py-1 text-[11px] font-bold text-slate-950 transition"
              >
                前往登入 / 註冊帳號 →
              </button>
            )}
          </div>
        )}
      </div>

      {/* 各大串流平台收聽入口 */}
      <div>
        <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400 mb-2 text-center">
          選擇串流平台開啟完整歌曲
        </div>
        <div className="space-y-2">
          {Object.values(card.platforms).map((pf) => {
            const safeHref = /^https?:\/\//i.test(pf.url) ? pf.url : "#";
            return (
              <a
                key={pf.platform}
                href={safeHref}
                target="_blank"
                rel="noopener noreferrer"
                className="flex items-center justify-between rounded-2xl border border-white/10 bg-white/5 hover:bg-white/10 px-4 py-3 transition group"
              >
                <div className="flex items-center gap-3">
                  <span
                    className="h-3 w-3 rounded-full shadow-sm"
                    style={{ backgroundColor: pf.badge_color }}
                  />
                  <span className="text-sm font-semibold text-slate-100">{pf.display_name}</span>
                </div>
                <span className="rounded-xl bg-white/10 group-hover:bg-white/20 px-3 py-1 text-xs font-medium text-white transition">
                  前往播放 ↗
                </span>
              </a>
            );
          })}
        </div>
      </div>
    </div>
  );
};

export default LinkfireCard;
