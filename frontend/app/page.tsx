"use client";

import React, { useCallback, useEffect, useState } from "react";
import LinkfireCard, { LinkfireCardData } from "../components/LinkfireCard";
import PlatformConnectButton from "../components/PlatformConnectButton";

const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_V1_URL || "http://localhost:8000/api/v1";

const DEFAULT_SEED_UUID = "00000000-0000-0000-0000-000000000001";

interface DisambiguatedTrack {
  track_id: string;
  title: string;
  artist_name: string;
  album_title: string;
  genre: string;
  subgenre: string;
  version_tag: string;
  duration_seconds: number;
  chorus_start_sec: number;
  cover_url?: string;
  crowd_trust_score: number;
  trust_metrics: {
    crowd_trust_score: number;
    composite_trust_score: number;
    wilson_lower_bound: number;
    completion_rate: number;
    duration_fidelity: number;
    is_official_release: boolean;
    crowd_upvotes: number;
    crowd_downvotes: number;
    penalties_applied: string[];
    trust_badge: string;
  };
}

interface ProgressiveRecommendationItem {
  track_id: string;
  title: string;
  artist_id: string;
  artist_name: string;
  album_id: string;
  album_title: string;
  genre: string;
  subgenre: string;
  duration_seconds: number;
  chorus_start_sec: number;
  bpm: number;
  mood_tags: string[];
  cover_url?: string;
  hierarchy_tier: "same_album" | "same_artist" | "same_genre";
  scoring: {
    final_score: number;
    crowd_trust_score: number;
    acoustic_similarity: number;
    cohesion_score: number;
    trust_badge: string;
  };
  llm_crowd_rationale: string;
}

export default function CrowdSonicDashboard() {
  const [jwtToken, setJwtToken] = useState<string | null>(null);
  const [platformStatus, setPlatformStatus] = useState<{
    spotify: { connected: boolean; display_name: string | null };
    google: { connected: boolean; display_name: string | null };
  }>({
    spotify: { connected: false, display_name: null },
    google: { connected: false, display_name: null },
  });

  const [searchQuery, setSearchQuery] = useState("Instant Crush");
  const [includeUnverified, setIncludeUnverified] = useState(true);
  const [disambiguatedList, setDisambiguatedList] = useState<DisambiguatedTrack[]>([]);

  // 紀錄每首曲目的單邊互斥投票狀態：只能選 "upvote" 或 "downvote" 其中一邊
  const [userVotes, setUserVotes] = useState<Record<string, "upvote" | "downvote">>({});
  const [votingTrackId, setVotingTrackId] = useState<string | null>(null);

  const [selectedTrackId, setSelectedTrackId] = useState<string>(DEFAULT_SEED_UUID);
  const [linkfireCard, setLinkfireCard] = useState<LinkfireCardData | null>(null);
  const [activeTier, setActiveTier] = useState<"same_album" | "same_artist" | "same_genre">(
    "same_album"
  );
  const [recommendations, setRecommendations] = useState<{
    seed_track?: any;
    tiers: Record<string, ProgressiveRecommendationItem[]>;
  }>({ tiers: { same_album: [], same_artist: [], same_genre: [] } });

  const initDemoSession = useCallback(async () => {
    try {
      const resp = await fetch(`${API_BASE_URL}/auth/demo-session`, {
        method: "POST",
      });
      if (!resp.ok) return;
      const data = await resp.json();
      setJwtToken(data.access_token);
    } catch (err) {
      console.error("後端伺服器連線準備中:", err);
    }
  }, []);

  const refreshProfileConnections = useCallback(async () => {
    if (!jwtToken) return;
    try {
      const resp = await fetch(`${API_BASE_URL}/auth/me`, {
        headers: { Authorization: `Bearer ${jwtToken}` },
      });
      if (!resp.ok) return;
      const data = await resp.json();
      setPlatformStatus({
        spotify: {
          connected: Boolean(data.platforms?.spotify?.connected),
          display_name: data.platforms?.spotify?.display_name || null,
        },
        google: {
          connected: Boolean(data.platforms?.google?.connected),
          display_name: data.platforms?.google?.display_name || null,
        },
      });
    } catch (err) {
      console.error("無法取得平台綁定狀態:", err);
    }
  }, [jwtToken]);

  const fetchDisambiguation = useCallback(async () => {
    try {
      const params = new URLSearchParams({
        q: searchQuery,
        include_unverified: String(includeUnverified),
      });
      const resp = await fetch(`${API_BASE_URL}/search/disambiguate?${params.toString()}`);
      if (!resp.ok) return;
      const data = await resp.json();
      setDisambiguatedList(data.all_ranked || []);
    } catch (err) {
      console.error("執行音訊消歧義搜尋失敗:", err);
    }
  }, [searchQuery, includeUnverified]);

  const fetchTrackAndRecommendations = useCallback(async (trackId: string) => {
    try {
      const [cardResp, recResp] = await Promise.all([
        fetch(`${API_BASE_URL}/tracks/${trackId}/links`),
        fetch(`${API_BASE_URL}/recommendations/progressive/${trackId}`),
      ]);
      if (cardResp.ok) {
        setLinkfireCard(await cardResp.json());
      }
      if (recResp.ok) {
        const recData = await recResp.json();
        setRecommendations({
          seed_track: recData.seed_track,
          tiers: recData.tiers || { same_album: [], same_artist: [], same_genre: [] },
        });
      }
    } catch (err) {
      console.error("載入曲目推薦資料失敗:", err);
    }
  }, []);

  useEffect(() => {
    initDemoSession();
  }, [initDemoSession]);

  useEffect(() => {
    refreshProfileConnections();
  }, [refreshProfileConnections]);

  useEffect(() => {
    fetchDisambiguation();
  }, [fetchDisambiguation]);

  useEffect(() => {
    fetchTrackAndRecommendations(selectedTrackId);
  }, [selectedTrackId, fetchTrackAndRecommendations]);

  // 互斥投票處理：同一首歌的 Up / Down 按鈕只能選擇一邊
  const handleCrowdVote = async (trackId: string, voteType: "upvote" | "downvote") => {
    const previousVote = userVotes[trackId] || null;
    // 若已經選了同一邊，或是正在請求中，則不重複累加
    if (previousVote === voteType || votingTrackId === trackId) {
      return;
    }

    setVotingTrackId(trackId);
    try {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (jwtToken) {
        headers["Authorization"] = `Bearer ${jwtToken}`;
      }

      const resp = await fetch(`${API_BASE_URL}/search/vote`, {
        method: "POST",
        headers,
        body: JSON.stringify({
          track_id: trackId,
          vote_type: voteType,
          previous_vote: previousVote,
        }),
      });

      if (resp.ok) {
        setUserVotes((prev) => ({ ...prev, [trackId]: voteType }));
        await fetchDisambiguation();
        if (trackId === selectedTrackId) {
          await fetchTrackAndRecommendations(selectedTrackId);
        }
      }
    } finally {
      setVotingTrackId(null);
    }
  };

  const currentTierItems = recommendations.tiers[activeTier] || [];

  return (
    <div className="min-h-screen bg-[#07090E] text-slate-100">
      {/* 頂部導覽列：品牌標題 + Plan B App 內平台無感 OAuth 授權 */}
      <header className="border-b border-white/10 bg-slate-950/80 backdrop-blur sticky top-0 z-30">
        <div className="mx-auto max-w-7xl px-4 py-3.5 flex flex-col lg:flex-row lg:items-center lg:justify-between gap-3">
          <div>
            <div className="flex items-center gap-2.5">
              <span className="h-3 w-3 rounded-full bg-emerald-400 shadow-[0_0_12px_#34d399]" />
              <h1 className="text-lg font-bold tracking-tight text-white">
                CrowdSonic <span className="text-emerald-400 font-normal">音訊智慧聚合系統</span>
              </h1>
              <span className="rounded-full bg-white/5 border border-white/10 px-2.5 py-0.5 text-[11px] text-slate-300">
                群眾智慧 + LLM 護欄架構
              </span>
            </div>
            <p className="text-xs text-slate-400 mt-0.5">
              階層式封閉漸進推薦（同專輯 → 同藝人 → 同子曲風）· 音源消歧義信任評分 · 15 秒副歌試聽與跨平台歌單同步
            </p>
          </div>

          <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2.5">
            <PlatformConnectButton
              platform="spotify"
              apiBaseUrl={API_BASE_URL}
              jwtToken={jwtToken}
              connected={platformStatus.spotify.connected}
              displayName={platformStatus.spotify.display_name}
              onConnectionChange={refreshProfileConnections}
            />
            <PlatformConnectButton
              platform="google"
              apiBaseUrl={API_BASE_URL}
              jwtToken={jwtToken}
              connected={platformStatus.google.connected}
              displayName={platformStatus.google.display_name}
              onConnectionChange={refreshProfileConnections}
            />
          </div>
        </div>
      </header>

      {/* 三欄主介面 */}
      <main className="mx-auto max-w-7xl px-4 py-6 grid grid-cols-1 lg:grid-cols-12 gap-6">
        {/* 左欄：音訊串流消歧義與群眾信任評分 */}
        <section className="lg:col-span-4 space-y-4">
          <div className="rounded-2xl border border-white/10 bg-slate-900/60 p-4">
            <div className="flex items-center justify-between mb-2">
              <h2 className="text-sm font-bold uppercase tracking-wider text-slate-200">
                1. 音源消歧義與信任排序
              </h2>
              <span className="text-[11px] text-emerald-400 font-medium">
                +50 官方頻道 · +20·log10(觀看) · -40 雜訊
              </span>
            </div>
            <p className="text-xs text-slate-400 mb-3">
              同步檢索 Spotify 與 YouTube Music，自動過濾翻唱 (Cover)、混音 (Remix)、伴奏 (Karaoke) 與倍速變調版本。每首曲目的推薦（▲）與倒讚（▼）僅能擇一投票。
            </p>

            <div className="flex gap-2 mb-2.5">
              <input
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="搜尋歌曲名稱、藝人或版本..."
                className="w-full rounded-xl border border-white/15 bg-slate-950 px-3 py-2 text-xs text-white placeholder-slate-500 focus:border-emerald-400 focus:outline-none"
              />
              <button
                type="button"
                onClick={() => setSearchQuery("")}
                className="rounded-xl border border-white/10 bg-white/5 px-3 py-2 text-xs text-slate-300 hover:bg-white/10 shrink-0"
              >
                全部曲庫
              </button>
            </div>

            <label className="flex items-center gap-2 text-xs text-slate-300 cursor-pointer select-none mb-3">
              <input
                type="checkbox"
                checked={includeUnverified}
                onChange={(e) => setIncludeUnverified(e.target.checked)}
                className="rounded border-white/20 bg-slate-950 text-emerald-500"
              />
              <span>顯示翻唱 / 倍速 / 伴奏等非官方變體以對比信任分數</span>
            </label>

            <div className="space-y-2.5 max-h-[540px] overflow-y-auto pr-1">
              {disambiguatedList.map((item, idx) => {
                const isSelected = item.track_id === selectedTrackId;
                const rawScore = Math.round(item.trust_metrics.crowd_trust_score);
                const isHighTrust = rawScore >= 130;
                const currentVote = userVotes[item.track_id] || null;
                const isUpvoted = currentVote === "upvote";
                const isDownvoted = currentVote === "downvote";

                return (
                  <div
                    key={item.track_id}
                    onClick={() => setSelectedTrackId(item.track_id)}
                    className={`cursor-pointer rounded-xl border p-3 transition ${
                      isSelected
                        ? "border-emerald-400 bg-emerald-950/25"
                        : "border-white/10 bg-slate-950/70 hover:border-white/25"
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <div className="flex items-center gap-1.5">
                          {idx === 0 && (
                            <span className="rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-bold text-emerald-300">
                              #1 官方首選音源
                            </span>
                          )}
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                              isHighTrust
                                ? "bg-emerald-500/15 text-emerald-300"
                                : "bg-amber-500/20 text-amber-300"
                            }`}
                          >
                            信任積分：{rawScore}
                          </span>
                        </div>
                        <h3 className="text-xs font-bold text-white mt-1">{item.title}</h3>
                        <p className="text-[11px] text-slate-400">
                          {item.artist_name} · {item.album_title}
                        </p>
                      </div>

                      {/* 單邊互斥 Up / Down 投票按鈕組 */}
                      <div
                        className="flex items-center gap-1 shrink-0"
                        onClick={(e) => e.stopPropagation()}
                      >
                        <button
                          type="button"
                          disabled={isUpvoted || votingTrackId === item.track_id}
                          onClick={() => handleCrowdVote(item.track_id, "upvote")}
                          title={
                            isUpvoted
                              ? "您已推薦此音源（僅能選擇一邊）"
                              : "推薦為正版高品質音源"
                          }
                          className={`rounded px-2 py-1 text-[11px] font-semibold border transition ${
                            isUpvoted
                              ? "bg-emerald-500 text-slate-950 border-emerald-400 shadow-sm shadow-emerald-500/30 cursor-default"
                              : "bg-white/5 hover:bg-emerald-500/20 text-emerald-300 border-white/10"
                          }`}
                        >
                          ▲ {item.trust_metrics.crowd_upvotes}
                        </button>
                        <button
                          type="button"
                          disabled={isDownvoted || votingTrackId === item.track_id}
                          onClick={() => handleCrowdVote(item.track_id, "downvote")}
                          title={
                            isDownvoted
                              ? "您已標記此音源為雜訊（僅能選擇一邊）"
                              : "標記為非官方或錯誤音源"
                          }
                          className={`rounded px-2 py-1 text-[11px] font-semibold border transition ${
                            isDownvoted
                              ? "bg-rose-600 text-white border-rose-400 shadow-sm shadow-rose-500/30 cursor-default"
                              : "bg-white/5 hover:bg-rose-500/20 text-rose-300 border-white/10"
                          }`}
                        >
                          ▼ {item.trust_metrics.crowd_downvotes}
                        </button>
                      </div>
                    </div>

                    <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-400">
                      <span>威爾遜下界：{item.trust_metrics.wilson_lower_bound}</span>
                      {currentVote && (
                        <span className="text-cyan-400 font-medium">
                          · 已選：{isUpvoted ? "▲ 推薦" : "▼ 雜訊"}
                        </span>
                      )}
                      {item.trust_metrics.penalties_applied.length > 0 && (
                        <span className="text-rose-400 font-medium">
                          · -40 雜訊扣分 ({item.trust_metrics.penalties_applied.join(", ")})
                        </span>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        </section>

        {/* 中欄：Linkfire 跨平台聚合卡片 & 15 秒副歌試聽 */}
        <section className="lg:col-span-4 space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-bold uppercase tracking-wider text-slate-200">
              2. Linkfire 跨平台卡片與 15 秒副歌
            </h2>
            <span className="text-[11px] text-cyan-400">Odesli + Redis 快取加速</span>
          </div>

          {linkfireCard ? (
            <LinkfireCard
              card={linkfireCard}
              apiBaseUrl={API_BASE_URL}
              jwtToken={jwtToken}
              connectedPlatforms={{
                spotify: platformStatus.spotify.connected,
                google: platformStatus.google.connected,
              }}
              onVoteSubmitted={() => {
                fetchDisambiguation();
                fetchTrackAndRecommendations(selectedTrackId);
              }}
            />
          ) : (
            <div className="rounded-2xl border border-white/10 bg-slate-900/50 p-8 text-center text-xs text-slate-400">
              正在載入 Linkfire 跨平台聚合卡片...
            </div>
          )}
        </section>

        {/* 右欄：階層式封閉漸進推薦引擎 */}
        <section className="lg:col-span-4 space-y-4">
          <div className="rounded-2xl border border-white/10 bg-slate-900/60 p-4">
            <div className="flex items-center justify-between mb-1">
              <h2 className="text-sm font-bold uppercase tracking-wider text-slate-200">
                3. 階層式封閉漸進推薦
              </h2>
              <span className="rounded-full bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-[10px] font-semibold text-emerald-300">
                LLM 曲風護欄啟用中
              </span>
            </div>
            <p className="text-xs text-slate-400 mb-3">
              當前種子曲目：{" "}
              <strong className="text-white">
                {recommendations.seed_track?.title || "載入中..."}
              </strong>{" "}
              （{recommendations.seed_track?.subgenre}）。嚴格限制於相同子曲風邊界內，防止風格漂移。
            </p>

            <div className="grid grid-cols-3 gap-1.5 rounded-xl bg-slate-950 p-1.5 border border-white/10 mb-4">
              {(
                [
                  { key: "same_album", step: "第一階", label: "同張專輯" },
                  { key: "same_artist", step: "第二階", label: "同一藝人" },
                  { key: "same_genre", step: "第三階", label: "同子曲風" },
                ] as const
              ).map((t) => {
                const active = activeTier === t.key;
                const count = (recommendations.tiers[t.key] || []).length;
                return (
                  <button
                    key={t.key}
                    type="button"
                    onClick={() => setActiveTier(t.key)}
                    className={`rounded-lg py-2 px-2 text-center transition ${
                      active
                        ? "bg-emerald-500 text-slate-950 font-bold shadow"
                        : "text-slate-300 hover:bg-white/5"
                    }`}
                  >
                    <div className="text-[10px] uppercase opacity-80">{t.step}</div>
                    <div className="text-xs">{t.label}</div>
                    <div className="text-[10px] opacity-75">({count} 首曲目)</div>
                  </button>
                );
              })}
            </div>

            <div className="space-y-3">
              {currentTierItems.length === 0 ? (
                <div className="rounded-xl border border-white/10 bg-slate-950/60 p-4 text-center text-xs text-slate-400">
                  此封閉階層已無其他未聽曲目，請點擊上方按鈕推進至下一階層！
                </div>
              ) : (
                currentTierItems.map((rec) => (
                  <div
                    key={rec.track_id}
                    onClick={() => setSelectedTrackId(rec.track_id)}
                    className="cursor-pointer rounded-xl border border-white/10 bg-slate-950/80 p-3.5 hover:border-emerald-400/50 transition"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <h3 className="text-xs font-bold text-white">{rec.title}</h3>
                        <p className="text-[11px] text-slate-300">
                          {rec.artist_name} ·{" "}
                          <span className="text-slate-400">{rec.album_title}</span>
                        </p>
                      </div>
                      <span className="rounded-md bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-[11px] font-bold text-emerald-300 shrink-0">
                        {Math.round(rec.scoring.final_score * 100)}% 契合度
                      </span>
                    </div>

                    <p className="mt-2 rounded-lg bg-slate-900/90 border border-white/5 p-2 text-[11px] text-slate-300 leading-relaxed">
                      {rec.llm_crowd_rationale}
                    </p>

                    <div className="mt-2 flex items-center justify-between text-[10px] text-slate-400">
                      <span>
                        子曲風：{rec.subgenre} · {Math.round(rec.bpm)} BPM
                      </span>
                      <span className="text-emerald-400 font-semibold">
                        載入至試聽卡片 →
                      </span>
                    </div>
                  </div>
                ))
              )}
            </div>

            {activeTier !== "same_genre" && (
              <button
                type="button"
                onClick={() =>
                  setActiveTier(activeTier === "same_album" ? "same_artist" : "same_genre")
                }
                className="mt-4 w-full rounded-xl border border-emerald-500/30 bg-emerald-500/10 hover:bg-emerald-500/20 py-2.5 text-xs font-semibold text-emerald-300 transition"
              >
                擴展推薦範圍至下一封閉階層（
                {activeTier === "same_album" ? "第二階：同一藝人" : "第三階：同子曲風"}）→
              </button>
            )}
          </div>
        </section>
      </main>
    </div>
  );
}
