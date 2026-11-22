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
  trust_metrics: {
    is_official_release: boolean;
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
  llm_crowd_rationale: string;
}

const translateBadge = (badge?: string) => {
  if (!badge) return "官方正版音源";
  if (badge === "Canonical Studio Master") return "官方正版母帶";
  if (badge === "Crowd Verified Variant") return "社群精選版本";
  if (badge === "Low-Trust / Unverified Stream") return "非官方變體音源";
  return badge;
};

export default function CrowdSonicSingleScreenApp() {
  // 單一畫面視圖切換：1. "search" (搜尋主畫面) | 2. "linkfire" (Linkfire 沉浸式卡片頁)
  const [currentView, setCurrentView] = useState<"search" | "linkfire">("search");
  // 抽屜式推薦歌單開關 (於 Linkfire 畫面下滑或點擊底部抽屜開啟)
  const [isDrawerOpen, setIsDrawerOpen] = useState(false);
  // 登入與串流平台綁定彈窗開關
  const [isAuthModalOpen, setIsAuthModalOpen] = useState(false);

  // 使用者登入與認證狀態
  const [jwtToken, setJwtToken] = useState<string | null>(null);
  const [currentUser, setCurrentUser] = useState<{
    id: string;
    email: string;
    username: string;
  } | null>(null);
  const [authTab, setAuthTab] = useState<"login" | "register">("login");
  const [authEmail, setAuthEmail] = useState("");
  const [authUsername, setAuthUsername] = useState("");
  const [authPassword, setAuthPassword] = useState("");
  const [authError, setAuthError] = useState<string | null>(null);
  const [authLoading, setAuthLoading] = useState(false);

  const [platformStatus, setPlatformStatus] = useState<{
    spotify: { connected: boolean; display_name: string | null };
    google: { connected: boolean; display_name: string | null };
  }>({
    spotify: { connected: false, display_name: null },
    google: { connected: false, display_name: null },
  });

  // 1. 搜尋畫面狀態
  const [searchQuery, setSearchQuery] = useState("");
  const [includeUnverified, setIncludeUnverified] = useState(false);
  const [disambiguatedList, setDisambiguatedList] = useState<DisambiguatedTrack[]>([]);

  // 單邊互斥 Up / Down 投票紀錄
  const [userVotes, setUserVotes] = useState<Record<string, "upvote" | "downvote">>({});
  const [votingTrackId, setVotingTrackId] = useState<string | null>(null);

  // 2. Linkfire 卡片與 3. 抽屜推薦歌單狀態
  const [selectedTrackId, setSelectedTrackId] = useState<string>(DEFAULT_SEED_UUID);
  const [linkfireCard, setLinkfireCard] = useState<LinkfireCardData | null>(null);
  const [cardLoading, setCardLoading] = useState(false);
  const [activeTier, setActiveTier] = useState<"same_album" | "same_artist" | "same_genre">(
    "same_album"
  );
  const [recommendations, setRecommendations] = useState<{
    seed_track?: any;
    tiers: Record<string, ProgressiveRecommendationItem[]>;
  }>({ tiers: { same_album: [], same_artist: [], same_genre: [] } });

  // 主畫面滾動容器 ref (切換目標卡片時自動平滑捲回頂部)
  const linkfireScrollRef = React.useRef<HTMLElement | null>(null);

  // 觸控滑動偵測 (下滑/上滑開啟抽屜)
  const [touchStartY, setTouchStartY] = useState<number | null>(null);

  // 初始化體驗帳號
  const initDemoSession = useCallback(async () => {
    try {
      const resp = await fetch(`${API_BASE_URL}/auth/demo-session`, {
        method: "POST",
      });
      if (!resp.ok) return;
      const data = await resp.json();
      setJwtToken(data.access_token);
      setCurrentUser(data.user);
    } catch (err) {
      console.error("後端連線準備中:", err);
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
      if (data.user) setCurrentUser(data.user);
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
      console.error("搜尋曲目失敗:", err);
    }
  }, [searchQuery, includeUnverified]);

  const fetchTrackAndRecommendations = useCallback(async (trackId: string) => {
    setCardLoading(true);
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
      console.error("載入曲目資料失敗:", err);
    } finally {
      setCardLoading(false);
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

  // 無論從「主畫面搜尋」或「下方推薦抽屜」點選曲目：
  // 一律自動收合抽屜、返回中央音樂 Card 視圖，並將 Card 與背景切換為該點選曲目的詳細資料
  const handleSelectTrackToLinkfire = (trackId: string) => {
    setIsDrawerOpen(false);
    setCurrentView("linkfire");
    setActiveTier("same_album");
    if (trackId === selectedTrackId) {
      fetchTrackAndRecommendations(trackId);
    } else {
      setSelectedTrackId(trackId);
    }
    if (linkfireScrollRef.current) {
      linkfireScrollRef.current.scrollTo({ top: 0, behavior: "smooth" });
    }
  };

  // 單邊互斥 Up / Down 投票
  const handleCrowdVote = async (trackId: string, voteType: "upvote" | "downvote") => {
    const previousVote = userVotes[trackId] || null;
    if (previousVote === voteType || votingTrackId === trackId) return;

    setVotingTrackId(trackId);
    try {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (jwtToken) headers["Authorization"] = `Bearer ${jwtToken}`;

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

  // 帳號登入 / 註冊表單送出
  const handleAuthSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthError(null);
    setAuthLoading(true);
    try {
      const endpoint = authTab === "login" ? "/auth/login" : "/auth/register";
      const bodyPayload =
        authTab === "login"
          ? { email: authEmail, password: authPassword }
          : { email: authEmail, username: authUsername || "音樂探索者", password: authPassword };

      const resp = await fetch(`${API_BASE_URL}${endpoint}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(bodyPayload),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || "驗證失敗，請檢查輸入資訊");
      }
      setJwtToken(data.access_token);
      setCurrentUser(data.user);
      setAuthEmail("");
      setAuthPassword("");
    } catch (err: any) {
      setAuthError(err.message || "登入失敗");
    } finally {
      setAuthLoading(false);
    }
  };

  // 在 Linkfire 頁面往下滾動到底或手勢滑動時，自動拉出推薦歌單抽屜
  const handleLinkfireWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    if (currentView !== "linkfire") return;
    const el = e.currentTarget;
    const isNearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
    if (e.deltaY > 35 && isNearBottom && !isDrawerOpen) {
      setIsDrawerOpen(true);
    }
  };

  const handleTouchStart = (e: React.TouchEvent) => {
    setTouchStartY(e.touches[0].clientY);
  };

  const handleTouchEnd = (e: React.TouchEvent) => {
    if (touchStartY === null) return;
    const deltaY = touchStartY - e.changedTouches[0].clientY;
    if (deltaY > 55 && !isDrawerOpen) {
      setIsDrawerOpen(true);
    } else if (deltaY < -55 && isDrawerOpen) {
      setIsDrawerOpen(false);
    }
    setTouchStartY(null);
  };

  const currentTierItems = recommendations.tiers[activeTier] || [];
  const activeCoverUrl =
    linkfireCard?.cover_url ||
    "https://images.unsplash.com/photo-1511671782779-c97d3d27a1d4?w=600&auto=format&fit=crop&q=80";

  return (
    <div className="relative h-screen w-screen overflow-hidden bg-[#07090E] text-slate-100 select-none">
      {/* =====================================================================
          背景層：當進入第 2 頁 Linkfire 卡片時，將當前專輯封面放大並高強度虛化
      ===================================================================== */}
      {currentView === "linkfire" && (
        <div className="pointer-events-none fixed inset-0 z-0 overflow-hidden transition-opacity duration-700">
          <img
            src={activeCoverUrl}
            alt="背景虛化封面"
            className="h-full w-full object-cover scale-125 blur-3xl opacity-45 transition-all duration-700"
          />
          <div className="absolute inset-0 bg-gradient-to-b from-slate-950/60 via-slate-950/75 to-slate-950/95" />
        </div>
      )}

      {/* =====================================================================
          頂部懸浮導覽列：返回搜尋 / 品牌標誌 / 登入與平台綁定入口 (已隱藏上方畫面流程指示器)
      ===================================================================== */}
      <header className="relative z-30 flex items-center justify-between px-5 py-3.5 border-b border-white/10 bg-slate-950/60 backdrop-blur-xl">
        <div className="flex items-center gap-3">
          {currentView === "linkfire" ? (
            <button
              type="button"
              onClick={() => {
                setIsDrawerOpen(false);
                setCurrentView("search");
              }}
              className="flex items-center gap-1.5 rounded-full bg-white/10 hover:bg-white/20 border border-white/15 px-3.5 py-1.5 text-xs font-semibold text-white transition"
            >
              <span>← 返回搜尋</span>
            </button>
          ) : (
            <div className="flex items-center gap-2.5">
              <span className="h-3 w-3 rounded-full bg-emerald-400 shadow-[0_0_12px_#34d399]" />
              <span className="text-base font-bold tracking-tight text-white">
                CrowdSonic <span className="text-emerald-400 font-normal text-xs">音樂探索</span>
              </span>
            </div>
          )}
        </div>

        {/* 右側：登入 / 帳號與串流平台綁定按鈕 */}
        <button
          type="button"
          onClick={() => setIsAuthModalOpen(true)}
          className="flex items-center gap-2 rounded-full border border-white/15 bg-white/5 hover:bg-white/15 px-3.5 py-1.5 text-xs font-medium text-slate-100 transition"
        >
          <span
            className={`h-2 w-2 rounded-full ${
              platformStatus.spotify.connected || platformStatus.google.connected
                ? "bg-emerald-400"
                : "bg-amber-400"
            }`}
          />
          <span>{currentUser ? currentUser.username : "帳號登入"}</span>
          <span className="text-[11px] text-emerald-300">· 平台綁定</span>
        </button>
      </header>

      {/* =====================================================================
          畫面 1：搜尋主畫面 (點擊任一首歌曲即刻切換至畫面 2 Linkfire 卡片)
      ===================================================================== */}
      {currentView === "search" && (
        <main className="relative z-10 h-[calc(100vh-61px)] overflow-y-auto px-4 py-8">
          <div className="mx-auto max-w-4xl">
            <div className="text-center mb-7">
              <span className="inline-block rounded-full bg-emerald-500/15 border border-emerald-500/30 px-3.5 py-1 text-xs font-medium text-emerald-300 mb-3">
                跨平台正版音源聚合 · 15 秒副歌試聽
              </span>
              <h1 className="text-2xl sm:text-4xl font-bold text-white tracking-tight">
                搜尋你想聽的音樂
              </h1>
              <p className="text-xs sm:text-sm text-slate-400 mt-2">
                自動為您過濾翻唱、混音與倍速雜訊，點擊曲目即可進入沉浸式 Linkfire 試聽卡片
              </p>
            </div>

            {/* 搜尋輸入框 */}
            <div className="mx-auto max-w-2xl mb-6">
              <div className="relative flex items-center">
                <input
                  type="text"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder="輸入歌曲名稱、藝人或專輯（例如：Instant Crush、Nightcall、Tame Impala）..."
                  className="w-full rounded-2xl border border-white/15 bg-slate-900/90 px-5 py-4 pr-24 text-sm text-white placeholder-slate-500 shadow-2xl focus:border-emerald-400 focus:outline-none"
                />
                {searchQuery && (
                  <button
                    type="button"
                    onClick={() => setSearchQuery("")}
                    className="absolute right-3 rounded-xl bg-white/10 hover:bg-white/20 px-3 py-1.5 text-xs text-slate-200 transition"
                  >
                    清除
                  </button>
                )}
              </div>

              <div className="mt-3 flex items-center justify-between px-1 text-xs text-slate-400">
                <label className="flex items-center gap-2 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={includeUnverified}
                    onChange={(e) => setIncludeUnverified(e.target.checked)}
                    className="rounded border-white/20 bg-slate-900 text-emerald-500"
                  />
                  <span>同時顯示翻唱 / 倍速 / 伴奏等其他版本</span>
                </label>
                <span>共找到 {disambiguatedList.length} 首音源</span>
              </div>
            </div>

            {/* 搜尋結果卡片網格 */}
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4 pb-12">
              {disambiguatedList.map((item, idx) => {
                const currentVote = userVotes[item.track_id] || null;
                const isUpvoted = currentVote === "upvote";
                const isDownvoted = currentVote === "downvote";

                return (
                  <div
                    key={item.track_id}
                    onClick={() => handleSelectTrackToLinkfire(item.track_id)}
                    className="group cursor-pointer rounded-2xl border border-white/10 bg-slate-900/60 hover:bg-slate-900/95 hover:border-emerald-400/50 p-3.5 transition duration-200 shadow-lg flex flex-col justify-between"
                  >
                    <div>
                      <div className="relative h-40 w-full overflow-hidden rounded-xl bg-slate-800 mb-3">
                        {item.cover_url ? (
                          <img
                            src={item.cover_url}
                            alt={item.title}
                            className="h-full w-full object-cover group-hover:scale-105 transition duration-500"
                          />
                        ) : (
                          <div className="flex h-full w-full items-center justify-center text-3xl">
                            🎵
                          </div>
                        )}
                        <div className="absolute inset-0 bg-gradient-to-t from-black/70 via-transparent to-transparent" />
                        <span
                          className={`absolute top-2.5 left-2.5 rounded-full px-2.5 py-0.5 text-[10px] font-semibold backdrop-blur-md ${
                            item.trust_metrics.is_official_release
                              ? "bg-emerald-500/25 text-emerald-200 border border-emerald-400/30"
                              : "bg-amber-500/25 text-amber-200 border border-amber-400/30"
                          }`}
                        >
                          {idx === 0 && searchQuery.trim() !== ""
                            ? "★ 首選正版音源"
                            : translateBadge(item.trust_metrics.trust_badge)}
                        </span>
                        <span className="absolute bottom-2.5 right-2.5 rounded-full bg-emerald-400 text-slate-950 px-3 py-1 text-[11px] font-bold opacity-0 group-hover:opacity-100 transition shadow-lg">
                          進入試聽卡片 →
                        </span>
                      </div>

                      <h3 className="text-sm font-bold text-white group-hover:text-emerald-300 transition line-clamp-1">
                        {item.title}
                      </h3>
                      <p className="text-xs text-slate-400 mt-0.5 line-clamp-1">
                        {item.artist_name} · {item.album_title}
                      </p>
                    </div>

                    {/* 底部曲風與單邊互斥 Up / Down 按鈕 */}
                    <div className="mt-3 pt-2.5 border-t border-white/5 flex items-center justify-between">
                      <span className="rounded-md bg-white/5 px-2 py-0.5 text-[11px] text-slate-300">
                        {item.subgenre || item.genre}
                      </span>

                      <div
                        className="flex items-center gap-1"
                        onClick={(e) => e.stopPropagation()}
                      >
                        <button
                          type="button"
                          disabled={isUpvoted || votingTrackId === item.track_id}
                          onClick={() => handleCrowdVote(item.track_id, "upvote")}
                          title="推薦此音源"
                          className={`rounded-lg px-2 py-1 text-[11px] font-semibold border transition ${
                            isUpvoted
                              ? "bg-emerald-400 text-slate-950 border-emerald-300 cursor-default"
                              : "bg-white/5 hover:bg-emerald-500/20 text-slate-300 border-white/10"
                          }`}
                        >
                          ▲ 推薦
                        </button>
                        <button
                          type="button"
                          disabled={isDownvoted || votingTrackId === item.track_id}
                          onClick={() => handleCrowdVote(item.track_id, "downvote")}
                          title="回報非官方或錯誤音源"
                          className={`rounded-lg px-2 py-1 text-[11px] font-semibold border transition ${
                            isDownvoted
                              ? "bg-rose-500 text-white border-rose-400 cursor-default"
                              : "bg-white/5 hover:bg-rose-500/20 text-slate-400 border-white/10"
                          }`}
                        >
                          ▼
                        </button>
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        </main>
      )}

      {/* =====================================================================
          畫面 2：Linkfire 沉浸式卡片頁 (背景為放大虛化封面 + 下滑抽屜式開啟推薦歌單)
      ===================================================================== */}
      {currentView === "linkfire" && (
        <main
          ref={linkfireScrollRef}
          onWheel={handleLinkfireWheel}
          onTouchStart={handleTouchStart}
          onTouchEnd={handleTouchEnd}
          className="relative z-10 h-[calc(100vh-61px)] overflow-y-auto px-4 pt-6 pb-28 flex flex-col items-center"
        >
          {linkfireCard && !cardLoading ? (
            <LinkfireCard
              key={linkfireCard.track_id}
              card={linkfireCard}
              apiBaseUrl={API_BASE_URL}
              jwtToken={jwtToken}
              connectedPlatforms={{
                spotify: platformStatus.spotify.connected,
                google: platformStatus.google.connected,
              }}
              currentVote={userVotes[linkfireCard.track_id] || null}
              onCrowdVote={handleCrowdVote}
              onVoteSubmitted={() => {
                fetchDisambiguation();
                fetchTrackAndRecommendations(selectedTrackId);
              }}
              onRequestConnectPlatform={() => setIsAuthModalOpen(true)}
            />
          ) : (
            <div className="my-auto rounded-3xl border border-white/10 bg-slate-900/60 p-10 text-center text-sm text-slate-300">
              正在切換至所選音樂 Card...
            </div>
          )}

          {/* 引導下滑或點擊開啟推薦歌單抽屜的提示列 */}
          <div className="mt-6 text-center">
            <button
              type="button"
              onClick={() => setIsDrawerOpen(true)}
              className="inline-flex flex-col items-center gap-1 rounded-2xl bg-white/10 hover:bg-white/15 backdrop-blur-md border border-white/15 px-6 py-2.5 text-xs font-semibold text-emerald-300 transition shadow-lg"
            >
              <span>↑ 下滑或點擊展開「相似音樂推薦」抽屜</span>
              <span className="text-[11px] font-normal text-slate-300">
                同張專輯 · 同一藝人 · {recommendations.seed_track?.subgenre} 精選
              </span>
            </button>
          </div>

          {/* =================================================================
              抽屜式相似音樂推薦 (Bottom Sheet Drawer)
              點選抽屜內任一推薦卡片後，自動收合抽屜、返回上方主音樂 Card 並切換為該點選曲目資料
          ================================================================= */}
          {isDrawerOpen && (
            <div
              onClick={() => setIsDrawerOpen(false)}
              className="fixed inset-0 z-30 bg-black/60 backdrop-blur-sm transition-opacity"
            />
          )}

          <section
            className={`fixed inset-x-0 bottom-0 z-40 mx-auto max-w-3xl rounded-t-3xl border-t border-x border-white/15 bg-slate-950/95 backdrop-blur-2xl shadow-[0_-20px_60px_rgba(0,0,0,0.85)] transition-transform duration-300 ease-out ${
              isDrawerOpen ? "translate-y-0" : "translate-y-[calc(100%-56px)]"
            }`}
          >
            {/* 抽屜頂部把手列 (點擊可收合/展開) */}
            <div
              onClick={() => setIsDrawerOpen(!isDrawerOpen)}
              className="cursor-pointer px-6 pt-3 pb-3.5 border-b border-white/10 flex flex-col items-center"
            >
              <div className="h-1.5 w-12 rounded-full bg-white/25 mb-2" />
              <div className="w-full flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-bold text-white">
                    相似音樂推薦
                  </span>
                  <span className="rounded-full bg-emerald-500/15 border border-emerald-500/30 px-2.5 py-0.5 text-[11px] text-emerald-300">
                    {recommendations.seed_track?.subgenre || "風格鎖定"}
                  </span>
                </div>
                <span className="text-xs text-slate-400 hover:text-white">
                  {isDrawerOpen ? "點擊收合 ↓" : "點擊展開 ↑"}
                </span>
              </div>
            </div>

            {/* 抽屜內容區 */}
            <div className="p-5 max-h-[65vh] overflow-y-auto">
              {/* 三階段漸進切換 Tabs */}
              <div className="grid grid-cols-3 gap-2 rounded-2xl bg-slate-900 p-1.5 border border-white/10 mb-4">
                {(
                  [
                    { key: "same_album", label: "同張專輯" },
                    { key: "same_artist", label: "同一藝人" },
                    { key: "same_genre", label: "同風格精選" },
                  ] as const
                ).map((t) => {
                  const active = activeTier === t.key;
                  const count = (recommendations.tiers[t.key] || []).length;
                  return (
                    <button
                      key={t.key}
                      type="button"
                      onClick={() => setActiveTier(t.key)}
                      className={`rounded-xl py-2.5 px-3 text-center transition ${
                        active
                          ? "bg-emerald-400 text-slate-950 font-bold shadow"
                          : "text-slate-300 hover:bg-white/5"
                      }`}
                    >
                      <div className="text-xs">{t.label}</div>
                      <div className="text-[10px] opacity-75">{count} 首推薦</div>
                    </button>
                  );
                })}
              </div>

              {currentTierItems.length === 0 ? (
                <div className="rounded-2xl border border-white/10 bg-slate-900/50 p-6 text-center text-xs text-slate-400">
                  此分類目前沒有更多未聽曲目，請切換至上方其他推薦分類！
                </div>
              ) : (
                /* 相似推薦音樂卡片網格 (點選後自動收合抽屜、返回主畫面音樂 Card 並切換為該曲目詳細資料) */
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
                  {currentTierItems.map((rec) => (
                    <div
                      key={rec.track_id}
                      onClick={() => handleSelectTrackToLinkfire(rec.track_id)}
                      className="cursor-pointer rounded-2xl border border-white/10 bg-slate-900/75 hover:bg-slate-900 hover:border-emerald-400/50 p-3.5 transition flex flex-col justify-between group shadow-lg"
                    >
                      <div className="flex items-start gap-3.5">
                        <div className="relative h-16 w-16 shrink-0 overflow-hidden rounded-xl bg-slate-800 border border-white/10 shadow">
                          {rec.cover_url ? (
                            <img
                              src={rec.cover_url}
                              alt={rec.title}
                              className="h-full w-full object-cover group-hover:scale-105 transition duration-300"
                            />
                          ) : (
                            <div className="flex h-full w-full items-center justify-center text-xl">
                              🎵
                            </div>
                          )}
                        </div>

                        <div className="flex-1 min-w-0">
                          <div className="flex items-center justify-between gap-2">
                            <h4 className="text-sm font-bold text-white group-hover:text-emerald-300 transition truncate">
                              {rec.title}
                            </h4>
                            <span className="shrink-0 rounded-full bg-white/5 px-2 py-0.5 text-[10px] text-slate-300">
                              {Math.round(rec.bpm)} BPM
                            </span>
                          </div>
                          <p className="text-xs text-slate-400 truncate mt-0.5">
                            {rec.artist_name} · {rec.album_title}
                          </p>
                          <p className="text-[11px] text-slate-300 mt-1.5 line-clamp-2 leading-relaxed">
                            {rec.llm_crowd_rationale}
                          </p>
                        </div>
                      </div>

                      <div className="mt-3 pt-2.5 border-t border-white/5 flex items-center justify-between">
                        <span className="text-[11px] text-slate-400">
                          {rec.subgenre || rec.genre}
                        </span>
                        <span className="rounded-xl bg-emerald-400/15 group-hover:bg-emerald-400 text-emerald-300 group-hover:text-slate-950 px-3 py-1 text-xs font-bold transition">
                          切換至此音樂 Card →
                        </span>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </section>
        </main>
      )}

      {/* =====================================================================
          登入與串流平台綁定介面 (Modal)
      ===================================================================== */}
      {isAuthModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 backdrop-blur-md p-4">
          <div className="w-full max-w-md rounded-3xl border border-white/15 bg-slate-950 p-6 shadow-2xl">
            <div className="flex items-center justify-between mb-4">
              <div>
                <h2 className="text-lg font-bold text-white">帳號登入與串流平台連結</h2>
                <p className="text-xs text-slate-400">
                  連結 Spotify 或 YouTube Music 後即可一鍵將歌曲收藏至個人歌單
                </p>
              </div>
              <button
                type="button"
                onClick={() => setIsAuthModalOpen(false)}
                className="h-8 w-8 rounded-full bg-white/10 hover:bg-white/20 text-slate-300 flex items-center justify-center text-sm"
              >
                ✕
              </button>
            </div>

            {/* 目前登入身分 */}
            <div className="rounded-2xl border border-emerald-500/25 bg-emerald-950/20 p-3.5 mb-4 flex items-center justify-between">
              <div>
                <div className="text-[11px] text-emerald-300 font-medium">目前使用身分</div>
                <div className="text-sm font-bold text-white">
                  {currentUser ? currentUser.username : "訪客模式"}
                </div>
                {currentUser && (
                  <div className="text-[11px] text-slate-400">{currentUser.email}</div>
                )}
              </div>
              <button
                type="button"
                onClick={initDemoSession}
                className="rounded-xl bg-white/10 hover:bg-white/15 px-3 py-1.5 text-xs text-slate-200 transition"
              >
                切換體驗帳號
              </button>
            </div>

            {/* 串流平台 OAuth 綁定按鈕 */}
            <div className="space-y-2.5 mb-5">
              <div className="text-xs font-semibold text-slate-300">
                串流平台授權綁定（免填寫 API 金鑰）
              </div>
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

            {/* 會員登入 / 註冊切換表單 */}
            <div className="border-t border-white/10 pt-4">
              <div className="flex gap-2 mb-3">
                <button
                  type="button"
                  onClick={() => {
                    setAuthTab("login");
                    setAuthError(null);
                  }}
                  className={`flex-1 rounded-xl py-2 text-xs font-semibold transition ${
                    authTab === "login"
                      ? "bg-white/15 text-white"
                      : "bg-white/5 text-slate-400 hover:text-white"
                  }`}
                >
                  會員登入
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setAuthTab("register");
                    setAuthError(null);
                  }}
                  className={`flex-1 rounded-xl py-2 text-xs font-semibold transition ${
                    authTab === "register"
                      ? "bg-white/15 text-white"
                      : "bg-white/5 text-slate-400 hover:text-white"
                  }`}
                >
                  註冊新帳號
                </button>
              </div>

              <form onSubmit={handleAuthSubmit} className="space-y-2.5">
                {authTab === "register" && (
                  <input
                    type="text"
                    required
                    value={authUsername}
                    onChange={(e) => setAuthUsername(e.target.value)}
                    placeholder="您的暱稱"
                    className="w-full rounded-xl border border-white/15 bg-slate-900 px-3.5 py-2.5 text-xs text-white placeholder-slate-500 focus:border-emerald-400 focus:outline-none"
                  />
                )}
                <input
                  type="email"
                  required
                  value={authEmail}
                  onChange={(e) => setAuthEmail(e.target.value)}
                  placeholder="電子信箱 Email"
                  className="w-full rounded-xl border border-white/15 bg-slate-900 px-3.5 py-2.5 text-xs text-white placeholder-slate-500 focus:border-emerald-400 focus:outline-none"
                />
                <input
                  type="password"
                  required
                  value={authPassword}
                  onChange={(e) => setAuthPassword(e.target.value)}
                  placeholder="密碼"
                  className="w-full rounded-xl border border-white/15 bg-slate-900 px-3.5 py-2.5 text-xs text-white placeholder-slate-500 focus:border-emerald-400 focus:outline-none"
                />

                {authError && (
                  <div className="rounded-xl bg-rose-950/60 border border-rose-500/40 px-3 py-2 text-xs text-rose-300">
                    {authError}
                  </div>
                )}

                <button
                  type="submit"
                  disabled={authLoading}
                  className="w-full rounded-xl bg-emerald-400 hover:bg-emerald-300 py-2.5 text-xs font-bold text-slate-950 transition"
                >
                  {authLoading
                    ? "處理中..."
                    : authTab === "login"
                    ? "登入帳號"
                    : "建立新帳號"}
                </button>
              </form>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
