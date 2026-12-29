"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import LinkfireCard, { LinkfireCardData } from "../components/LinkfireCard";
import MusicLibrarySidebar, { LibraryTrackItem } from "../components/MusicLibrarySidebar";
import PlatformConnectButton from "../components/PlatformConnectButton";

const resolveApiV1BaseUrl = (): string => {
  const raw = (
    process.env.NEXT_PUBLIC_API_V1_URL ||
    process.env.NEXT_PUBLIC_API_BASE_URL ||
    "/api/v1"
  )
    .trim()
    .replace(/\/+$/, "");
  if (!raw || raw === "/api/v1") return "/api/v1";
  return raw.endsWith("/api/v1") ? raw : `${raw}/api/v1`;
};

const API_BASE_URL = resolveApiV1BaseUrl();

const ACCOUNTS_STORAGE_KEY = "crowdsonic_known_accounts_v1";

interface StoredAccountSession {
  id: string;
  email: string;
  username: string;
  sessionExpired?: boolean;
}

type TrackSortOption = "newest" | "popular" | "oldest";

interface DisambiguatedTrack {
  track_id: string;
  title: string;
  artist_name: string;
  album_title: string;
  release_year?: number;
  genre: string;
  subgenre: string;
  version_tag: string;
  duration_seconds: number;
  chorus_start_sec: number;
  cover_url?: string;
  is_recommended_for_user?: boolean;
  trust_metrics: {
    is_official_release: boolean;
    trust_badge: string;
  };
}

interface RecommendedGenreOption {
  tag: string;
  subtitle: string;
  category: string;
  field: string;
  value: string;
  reason: string;
  affinity_score: number;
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

interface StyleTagItem {
  tag: string;
  subtitle: string;
  category: string;
  field: string;
  value: string;
  artist_role?: string;
  track_count: number;
  artist_count: number;
}

interface StyleArtistItem {
  artist_id: string;
  artist_name: string;
  top_album_id: string;
  top_album_title: string;
  top_album_cover_url?: string | null;
  total_views: number;
  track_count: number;
}

interface HistorySnapshot {
  __crowdsonic: true;
  view: "search" | "linkfire";
  q: string;
  isBrowseOpen: boolean;
  browseTag: StyleTagItem | null;
  artistId: string | null;
  trackId: string;
  sortBy?: TrackSortOption;
  searchScrollTop?: number;
}

const MAX_CARD_CACHE_ENTRIES = 150;

const buildHistoryUrl = (snap: HistorySnapshot): string => {
  const pathname = typeof window !== "undefined" ? window.location.pathname : "/";
  if (snap.view === "linkfire" && snap.trackId) {
    return `${pathname}?track=${encodeURIComponent(snap.trackId)}`;
  }
  if (snap.isBrowseOpen) {
    if (snap.browseTag) {
      const cleanTag = snap.browseTag.tag.replace(/^#/, "");
      return `${pathname}?browse=1&tag=${encodeURIComponent(cleanTag)}`;
    }
    return `${pathname}?browse=1`;
  }
  const params = new URLSearchParams();
  const trimmedQ = snap.q.trim();
  if (trimmedQ) {
    params.set("q", trimmedQ);
    if (snap.artistId) {
      params.set("artist", snap.artistId);
    }
  }
  if (snap.sortBy && snap.sortBy !== "popular") {
    params.set("sort", snap.sortBy);
  }
  const qs = params.toString();
  return qs ? `${pathname}?${qs}` : pathname;
};

const areSnapshotsEquivalent = (
  a?: HistorySnapshot | null,
  b?: HistorySnapshot | null
): boolean => {
  if (!a || !b) return false;
  return (
    a.view === b.view &&
    a.q.trim() === b.q.trim() &&
    a.isBrowseOpen === b.isBrowseOpen &&
    (a.browseTag?.tag || null) === (b.browseTag?.tag || null) &&
    (a.artistId || null) === (b.artistId || null) &&
    (a.sortBy || "popular") === (b.sortBy || "popular") &&
    (a.view === "linkfire" ? a.trackId : "") === (b.view === "linkfire" ? b.trackId : "")
  );
};

const translateBadge = (badge?: string) => {
  if (!badge) return "官方正版音源";
  if (badge === "Canonical Studio Master") return "官方正版母帶";
  if (badge === "Crowd Verified Variant") return "社群精選版本";
  if (badge === "Derivative / Cover Stream") return "二創 / 翻唱音源";
  if (badge === "Low-Trust / Unverified Stream") return "非官方音源";
  return badge;
};

export default function CrowdSonicSingleScreenApp() {
  // 單一畫面視圖切換：1. "search" (搜尋主畫面) | 2. "linkfire" (Linkfire 沉浸式卡片頁 + 右側常駐推薦資訊欄)
  const [currentView, setCurrentView] = useState<"search" | "linkfire">("search");
  // 左側個人音樂櫃 Sidebar 開關與狀態 (歷史閱覽 / 喜歡的音樂)
  const [isSidebarOpen, setIsSidebarOpen] = useState(false);
  const [viewHistory, setViewHistory] = useState<LibraryTrackItem[]>([]);
  const [likedTracks, setLikedTracks] = useState<LibraryTrackItem[]>([]);
  // 登入與串流平台綁定彈窗開關
  const [isAuthModalOpen, setIsAuthModalOpen] = useState(false);

  // 使用者登入與多帳號切換狀態（JWT 全面改由 HttpOnly Cookie 儲存與驗證，前端不落地保存任何 Token）
  const [isAuthenticated, setIsAuthenticated] = useState<boolean>(false);
  const [currentUser, setCurrentUser] = useState<{
    id: string;
    email: string;
    username: string;
  } | null>(null);
  const [knownAccounts, setKnownAccounts] = useState<StoredAccountSession[]>([]);
  const deletedAccountEmailsRef = useRef<Set<string>>(new Set());
  const [isAccountSwitcherOpen, setIsAccountSwitcherOpen] = useState(false);
  const [showAddAccountAuth, setShowAddAccountAuth] = useState(false);
  const [isAccountDeleteMode, setIsAccountDeleteMode] = useState(false);
  const [targetDeleteAccount, setTargetDeleteAccount] = useState<StoredAccountSession | null>(null);
  const [deleteUsernameInput, setDeleteUsernameInput] = useState("");
  const [deleteAccountLoading, setDeleteAccountLoading] = useState(false);
  const [deleteAccountError, setDeleteAccountError] = useState<string | null>(null);

  const [authTab, setAuthTab] = useState<"login" | "register">("login");
  const [authEmail, setAuthEmail] = useState("");
  const [authUsername, setAuthUsername] = useState("");
  const [authPassword, setAuthPassword] = useState("");
  const [authError, setAuthError] = useState<string | null>(null);
  const [authPromptNotice, setAuthPromptNotice] = useState<string | null>(null);
  const [authLoading, setAuthLoading] = useState(false);

  const EMPTY_PLATFORM_STATUS = {
    spotify: { connected: false, display_name: null as string | null, expired_message: null as string | null },
    google: { connected: false, display_name: null as string | null, expired_message: null as string | null },
  };

  const [platformStatus, setPlatformStatus] = useState<{
    spotify: { connected: boolean; display_name: string | null; expired_message?: string | null };
    google: { connected: boolean; display_name: string | null; expired_message?: string | null };
  }>(EMPTY_PLATFORM_STATUS);

  // 1. 搜尋畫面與 #標籤玻璃框瀏覽狀態
  const [searchQuery, setSearchQuery] = useState("");
  const [trackSortBy, setTrackSortBy] = useState<TrackSortOption>("popular");
  const [includeUnverified, setIncludeUnverified] = useState(false);
  const [disambiguatedList, setDisambiguatedList] = useState<DisambiguatedTrack[]>([]);
  const [isBrowseOpen, setIsBrowseOpen] = useState(false);
  const [styleTags, setStyleTags] = useState<StyleTagItem[]>([]);
  const [selectedBrowseTag, setSelectedBrowseTag] = useState<StyleTagItem | null>(null);
  const [selectedBrowseArtistId, setSelectedBrowseArtistId] = useState<string | null>(null);
  const [browseCreatorFilter, setBrowseCreatorFilter] = useState("");
  const [showAllBrowseCreators, setShowAllBrowseCreators] = useState(false);
  const [browseArtists, setBrowseArtists] = useState<StyleArtistItem[]>([]);
  const [browseLoading, setBrowseLoading] = useState(false);
  const [recommendedGenres, setRecommendedGenres] = useState<RecommendedGenreOption[]>([]);
  const [isPersonalizedHome, setIsPersonalizedHome] = useState(false);
  const [isQuerySubmitting, setIsQuerySubmitting] = useState(false);

  // 單邊互斥 Up / Down 投票紀錄
  const [userVotes, setUserVotes] = useState<Record<string, "upvote" | "downvote">>({});
  const [votingTrackId, setVotingTrackId] = useState<string | null>(null);

  // 2. Linkfire 卡片與 3. 抽屜推薦歌單狀態 (解耦獨立載入 + 前端記憶體快取，秒開卡片)
  const [selectedTrackId, setSelectedTrackId] = useState<string>("");
  const [linkfireCard, setLinkfireCard] = useState<LinkfireCardData | null>(null);
  const [cardLoading, setCardLoading] = useState(false);
  const [recLoading, setRecLoading] = useState(false);
  const [activeTier, setActiveTier] = useState<"same_album" | "same_artist" | "same_genre">(
    "same_album"
  );
  const [recommendations, setRecommendations] = useState<{
    seed_track?: any;
    tiers: Record<string, ProgressiveRecommendationItem[]>;
  }>({ tiers: { same_album: [], same_artist: [], same_genre: [] } });

  // 前端卡片快取與最新請求追蹤 (避免重複請求與快速切換競態條件，上限 150 筆確保低記憶體佔用)
  const cardCacheRef = useRef<Record<string, LinkfireCardData>>({});
  const latestTrackReqRef = useRef<string>("");
  const linkfireScrollRef = useRef<HTMLDivElement | null>(null);
  const searchScrollRef = useRef<HTMLElement | null>(null);
  const initialUrlTrackIdRef = useRef<string | null>(null);
  const recordedInitialUrlTrackRef = useRef<boolean>(false);

  // 方案 A：History API 同步旗標與防抖計時器（避免 popstate 還原時重複 pushState 與打字塞爆歷史堆疊）
  const isRestoringHistoryRef = useRef<boolean>(false);
  const searchHistoryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pendingTypedQueryRef = useRef<string | null>(null);
  const pendingUrlBrowseTagRef = useRef<string | null>(null);
  const pendingSearchScrollTopRef = useRef<number | null>(null);
  const selectedTrackIdRef = useRef<string>("");
  const loadedBrowseTagRef = useRef<string | null>(null);
  const browseArtistsCountRef = useRef<number>(0);
  const styleTagsRef = useRef<StyleTagItem[]>([]);
  const trackSortByRef = useRef<TrackSortOption>("popular");

  const saveCardToCache = useCallback((trackId: string, cardData: LinkfireCardData) => {
    const cache = cardCacheRef.current;
    if (!cache[trackId]) {
      const keys = Object.keys(cache);
      if (keys.length >= MAX_CARD_CACHE_ENTRIES) {
        delete cache[keys[0]];
      }
    }
    cache[trackId] = cardData;
  }, []);

  useEffect(() => {
    selectedTrackIdRef.current = selectedTrackId;
  }, [selectedTrackId]);

  useEffect(() => {
    trackSortByRef.current = trackSortBy;
  }, [trackSortBy]);

  const commitHistorySnapshot = useCallback(
    (rawSnap: HistorySnapshot, mode: "push" | "replace" = "push") => {
      if (typeof window === "undefined" || isRestoringHistoryRef.current) return;

      const nextSnap: HistorySnapshot = {
        ...rawSnap,
        sortBy: rawSnap.sortBy ?? trackSortByRef.current,
      };

      const prevState = (window.history.state?.__crowdsonic
        ? window.history.state
        : null) as HistorySnapshot | null;

      let effectiveMode = mode;
      if (effectiveMode === "push" && areSnapshotsEquivalent(prevState, nextSnap)) {
        effectiveMode = "replace";
      }

      if (effectiveMode === "push") {
        // 離開搜尋列表前，先將當前捲動高度寫回上一筆 history.state，讓瀏覽器按「上一頁」時能原地還原滾動位置
        if (prevState && prevState.view === "search" && searchScrollRef.current) {
          window.history.replaceState(
            {
              ...prevState,
              searchScrollTop: Math.round(searchScrollRef.current.scrollTop),
            },
            "",
            window.location.href
          );
        }
        window.history.pushState(nextSnap, "", buildHistoryUrl(nextSnap));
      } else {
        window.history.replaceState(nextSnap, "", buildHistoryUrl(nextSnap));
      }
    },
    []
  );

  const flushPendingSearchHistory = useCallback(() => {
    if (searchHistoryTimerRef.current) {
      clearTimeout(searchHistoryTimerRef.current);
      searchHistoryTimerRef.current = null;
    }
    if (pendingTypedQueryRef.current === null || typeof window === "undefined") return;
    const typedQ = pendingTypedQueryRef.current;
    pendingTypedQueryRef.current = null;

    const prevState = (window.history.state?.__crowdsonic
      ? window.history.state
      : null) as HistorySnapshot | null;
    const shouldPushNewSearchEntry =
      !prevState ||
      prevState.view !== "search" ||
      prevState.isBrowseOpen ||
      Boolean(prevState.artistId) ||
      (!prevState.q.trim() && Boolean(typedQ.trim()));

    commitHistorySnapshot(
      {
        __crowdsonic: true,
        view: "search",
        q: typedQ,
        isBrowseOpen: false,
        browseTag: null,
        artistId: null,
        trackId: "",
      },
      shouldPushNewSearchEntry ? "push" : "replace"
    );
  }, [commitHistorySnapshot]);

  // 判斷目前是否為「已登入且憑證有效之會員帳號」（未登入時即為訪客模式）
  const isRealLoggedInMember = Boolean(currentUser && isAuthenticated);
  // 會員登入與註冊新帳號區塊顯示條件：訪客模式或憑證過期時直接顯示；已登入會員後隱藏，直到點選「切換帳號 -> 新增帳號」才顯示
  const shouldShowAuthForms = !isRealLoggedInMember || showAddAccountAuth;

  const openGuestAuthPrompt = useCallback((noticeMessage?: string) => {
    setAuthPromptNotice(
      noticeMessage || "請登入或註冊帳號。"
    );
    setAuthError(null);
    setShowAddAccountAuth(true);
    setIsAuthModalOpen(true);
  }, []);

  // 儲存或更新已授權帳號清單（僅保存帳號顯示名稱與信箱，嚴禁將任何 JWT / Token 寫入 localStorage）
  const upsertKnownAccount = useCallback((account: StoredAccountSession) => {
    const normalizedEmail = (account.email || "").trim().toLowerCase();
    if (!normalizedEmail || deletedAccountEmailsRef.current.has(normalizedEmail)) {
      return;
    }
    const cleanAccount: StoredAccountSession = {
      id: account.id,
      email: account.email.trim(),
      username: account.username,
      sessionExpired: Boolean(account.sessionExpired),
    };
    setKnownAccounts((prev) => {
      const filtered = prev.filter(
        (a) => a.email.trim().toLowerCase() !== normalizedEmail
      );
      const next = [cleanAccount, ...filtered];
      try {
        localStorage.setItem(ACCOUNTS_STORAGE_KEY, JSON.stringify(next));
      } catch {
        // ignore storage quota errors
      }
      return next;
    });
  }, []);

  const removeKnownAccountFromFrontend = useCallback(
    (emailToRemove: string, idToRemove?: string) => {
      const normalizedTarget = (emailToRemove || "").trim().toLowerCase();
      if (normalizedTarget) {
        deletedAccountEmailsRef.current.add(normalizedTarget);
      }
      setKnownAccounts((prev) => {
        const next = prev.filter((acc) => {
          const sameEmail =
            normalizedTarget && acc.email.trim().toLowerCase() === normalizedTarget;
          const sameId = Boolean(idToRemove && acc.id && acc.id === idToRemove);
          return !sameEmail && !sameId;
        });
        try {
          if (next.length === 0) {
            localStorage.removeItem(ACCOUNTS_STORAGE_KEY);
          } else {
            localStorage.setItem(ACCOUNTS_STORAGE_KEY, JSON.stringify(next));
          }
        } catch {
          // ignore storage errors
        }
        if (next.length === 0) {
          setIsAccountDeleteMode(false);
          setIsAccountSwitcherOpen(false);
        }
        return next;
      });
    },
    []
  );

  const promptReloginForExpiredAccount = useCallback(
    (email?: string, username?: string) => {
      setIsAuthenticated(false);
      setCurrentUser(null);
      setPlatformStatus({
        spotify: { connected: false, display_name: null, expired_message: null },
        google: { connected: false, display_name: null, expired_message: null },
      });
      if (email) {
        setKnownAccounts((prev) => {
          const next = prev.map((a) =>
            a.email === email ? { ...a, sessionExpired: true } : a
          );
          try {
            localStorage.setItem(ACCOUNTS_STORAGE_KEY, JSON.stringify(next));
          } catch {
            // ignore
          }
          return next;
        });
        setAuthEmail(email);
      }
      setAuthTab("login");
      setShowAddAccountAuth(true);
      setIsAuthModalOpen(true);
      setAuthError(
        `帳號${username ? `「${username}」` : ""}的登入已過期，請重新輸入密碼登入。`
      );
    },
    []
  );

  const handleLogoutToGuestMode = useCallback(async () => {
    try {
      await fetch(`${API_BASE_URL}/auth/logout`, {
        method: "POST",
        credentials: "include",
      });
    } catch {
      // ignore network error while clearing client state
    }
    setIsAuthenticated(false);
    setCurrentUser(null);
    setPlatformStatus({
      spotify: { connected: false, display_name: null, expired_message: null },
      google: { connected: false, display_name: null, expired_message: null },
    });
    setViewHistory([]);
    setLikedTracks([]);
    setUserVotes({});
    setRecommendedGenres([]);
    setIsPersonalizedHome(false);
    setIsAccountSwitcherOpen(false);
    setIsAccountDeleteMode(false);
    setTargetDeleteAccount(null);
    setDeleteUsernameInput("");
    setDeleteAccountError(null);
    setShowAddAccountAuth(false);
    setAuthPromptNotice(null);
    setAuthError(null);
  }, []);

  const resetDeleteModeState = useCallback(() => {
    setIsAccountDeleteMode(false);
    setTargetDeleteAccount(null);
    setDeleteUsernameInput("");
    setDeleteAccountError(null);
  }, []);

  const handleDeleteTargetAccount = useCallback(async () => {
    if (!targetDeleteAccount || deleteAccountLoading) return;
    if (deleteUsernameInput !== targetDeleteAccount.username) {
      setDeleteAccountError(`請輸入 ${targetDeleteAccount.username} 刪除帳號`);
      return;
    }

    setDeleteAccountLoading(true);
    setDeleteAccountError(null);
    const targetEmail = targetDeleteAccount.email;
    const targetEmailLower = targetEmail.trim().toLowerCase();
    const targetId = targetDeleteAccount.id;
    const targetName = targetDeleteAccount.username;
    const isDeletingCurrentActive = Boolean(
      isAuthenticated &&
        currentUser &&
        (currentUser.email.trim().toLowerCase() === targetEmailLower ||
          (targetId && currentUser.id === targetId))
    );

    try {
      const resp = await fetch(`${API_BASE_URL}/auth/account`, {
        method: "DELETE",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: targetEmail,
          confirm_username: deleteUsernameInput,
        }),
      });
      const data = await resp.json().catch(() => ({}));

      // 若為輸入驗證錯誤 (400) 或伺服器異常 (5xx)，保留表單並顯示錯誤；
      // 若為 200 (資料庫與 Cookie 已永久刪除) 或 401/403/404 (過期憑證或本機舊殘留紀錄)，皆同步從前端「切換帳號」顯示清單徹底移除
      if (!resp.ok && resp.status !== 401 && resp.status !== 403 && resp.status !== 404) {
        throw new Error(data.detail || "刪除帳號失敗，請稍後再試");
      }

      removeKnownAccountFromFrontend(targetEmail, targetId);
      setTargetDeleteAccount(null);
      setDeleteUsernameInput("");
      setDeleteAccountError(null);

      if (isDeletingCurrentActive || data.cleared_active_session) {
        if (!resp.ok) {
          fetch(`${API_BASE_URL}/auth/logout`, {
            method: "POST",
            credentials: "include",
          }).catch(() => {});
        }
        setIsAuthenticated(false);
        setCurrentUser(null);
        setPlatformStatus({
          spotify: { connected: false, display_name: null, expired_message: null },
          google: { connected: false, display_name: null, expired_message: null },
        });
        setViewHistory([]);
        setLikedTracks([]);
        setUserVotes({});
        setRecommendedGenres([]);
        setIsPersonalizedHome(false);
        setIsAccountSwitcherOpen(false);
        setIsAccountDeleteMode(false);
        setShowAddAccountAuth(false);
        setAuthError(null);
        setAuthPromptNotice(`帳號「${targetName}」已刪除，目前已切換回訪客模式。`);
      }
    } catch (err: any) {
      setDeleteAccountError(err.message || "刪除帳號失敗，請稍後再試");
    } finally {
      setDeleteAccountLoading(false);
    }
  }, [
    targetDeleteAccount,
    deleteAccountLoading,
    deleteUsernameInput,
    isAuthenticated,
    currentUser,
    removeKnownAccountFromFrontend,
  ]);

  // 讀取本機曾登入過的正式帳號顯示清單（自動清除舊版殘留欄位），若無有效 HttpOnly Cookie 則預設進入「訪客模式」
  useEffect(() => {
    let savedList: StoredAccountSession[] = [];
    try {
      const raw = localStorage.getItem(ACCOUNTS_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) {
          savedList = parsed
            .filter(
              (item) =>
                item &&
                typeof item.email === "string"
            )
            .map((item) => ({
              id: String(item.id || ""),
              email: String(item.email),
              username: String(item.username || "音樂探索者"),
              sessionExpired: Boolean(item.sessionExpired),
            }));
          localStorage.setItem(ACCOUNTS_STORAGE_KEY, JSON.stringify(savedList));
        }
      }
    } catch {
      savedList = [];
    }
    setKnownAccounts(savedList);

    const restoreMemberSessionOrEnterGuestMode = async () => {
      try {
        const meResp = await fetch(`${API_BASE_URL}/auth/me`, {
          credentials: "include",
        });
        if (meResp.ok) {
          const meData = await meResp.json();
          if (meData.user) {
            upsertKnownAccount({
              id: meData.user.id,
              email: meData.user.email,
              username: meData.user.username,
              sessionExpired: false,
            });
            setCurrentUser(meData.user);
            setIsAuthenticated(true);
            setPlatformStatus({
              spotify: {
                connected: Boolean(meData.platforms?.spotify?.connected),
                display_name: meData.platforms?.spotify?.display_name || null,
                expired_message: meData.platforms?.spotify?.expired_message || null,
              },
              google: {
                connected: Boolean(meData.platforms?.google?.connected),
                display_name: meData.platforms?.google?.display_name || null,
                expired_message: meData.platforms?.google?.expired_message || null,
              },
            });
            return;
          }
        }
        // 無有效登入 Cookie 時維持預設「訪客模式」（不自動建立任何帳號）
        setIsAuthenticated(false);
        setCurrentUser(null);
      } catch (err) {
        console.error("後端連線準備中:", err);
      }
    };

    restoreMemberSessionOrEnterGuestMode();

    if (typeof window !== "undefined") {
      const params = new URLSearchParams(window.location.search);
      if (params.has("oauth_connected")) {
        params.delete("oauth_connected");
      }
      const urlTrackId = params.get("track")?.trim() || "";
      const urlQuery = params.get("q") || "";
      const urlArtistId = params.get("artist")?.trim() || null;
      const urlBrowse = params.get("browse") === "1";
      const urlTag = params.get("tag")?.trim() || null;
      const rawSort = params.get("sort")?.trim();
      const urlSort: TrackSortOption =
        rawSort === "newest" || rawSort === "oldest" || rawSort === "popular"
          ? rawSort
          : "popular";

      setTrackSortBy(urlSort);
      if (urlTrackId) {
        initialUrlTrackIdRef.current = urlTrackId;
        setSelectedTrackId(urlTrackId);
        setCurrentView("linkfire");
      } else {
        if (urlQuery) setSearchQuery(urlQuery);
        if (urlArtistId) setSelectedBrowseArtistId(urlArtistId);
        if (urlBrowse) {
          setIsBrowseOpen(true);
          if (urlTag) {
            pendingUrlBrowseTagRef.current = urlTag;
          }
        }
      }

      const existingState = window.history.state?.__crowdsonic
        ? (window.history.state as HistorySnapshot)
        : null;
      const initialSnap: HistorySnapshot = existingState || {
        __crowdsonic: true,
        view: urlTrackId ? "linkfire" : "search",
        q: urlQuery,
        isBrowseOpen: !urlTrackId && urlBrowse,
        browseTag: null,
        artistId: urlArtistId,
        trackId: urlTrackId,
        sortBy: urlSort,
        searchScrollTop: 0,
      };
      window.history.replaceState(initialSnap, "", buildHistoryUrl(initialSnap));
    }
  }, [upsertKnownAccount]);

  const handleSwitchToAccount = async (acc: StoredAccountSession) => {
    // 切換帳號時先清空前一個帳號的串流綁定與個人紀錄狀態，杜絕舊狀態殘留
    setPlatformStatus({
      spotify: { connected: false, display_name: null, expired_message: null },
      google: { connected: false, display_name: null, expired_message: null },
    });
    setViewHistory([]);
    setLikedTracks([]);
    setUserVotes({});
    setIsAccountSwitcherOpen(false);
    resetDeleteModeState();
    setAuthError(null);
    setAuthPromptNotice(null);

    if (acc.sessionExpired) {
      promptReloginForExpiredAccount(acc.email, acc.username);
      return;
    }

    try {
      const resp = await fetch(`${API_BASE_URL}/auth/switch-account`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: acc.email }),
      });
      if (!resp.ok) {
        promptReloginForExpiredAccount(acc.email, acc.username);
        return;
      }
      const data = await resp.json();
      setShowAddAccountAuth(false);
      upsertKnownAccount({
        id: data.user.id,
        email: data.user.email,
        username: data.user.username,
        sessionExpired: false,
      });
      setIsAuthenticated(true);
      setCurrentUser(data.user);
    } catch {
      promptReloginForExpiredAccount(acc.email, acc.username);
    }
  };

  const refreshProfileConnections = useCallback(async () => {
    if (!isAuthenticated) return;
    try {
      const resp = await fetch(`${API_BASE_URL}/auth/me`, {
        credentials: "include",
      });
      if (resp.status === 401 || resp.status === 403) {
        promptReloginForExpiredAccount(currentUser?.email, currentUser?.username);
        return;
      }
      if (!resp.ok) return;
      const data = await resp.json();
      if (data.user) {
        setCurrentUser(data.user);
        upsertKnownAccount({
          id: data.user.id,
          email: data.user.email,
          username: data.user.username,
          sessionExpired: false,
        });
      }
      setPlatformStatus({
        spotify: {
          connected: Boolean(data.platforms?.spotify?.connected),
          display_name: data.platforms?.spotify?.display_name || null,
          expired_message: data.platforms?.spotify?.expired_message || null,
        },
        google: {
          connected: Boolean(data.platforms?.google?.connected),
          display_name: data.platforms?.google?.display_name || null,
          expired_message: data.platforms?.google?.expired_message || null,
        },
      });
    } catch (err) {
      console.error("無法取得平台綁定狀態:", err);
    }
  }, [isAuthenticated, currentUser?.email, currentUser?.username, promptReloginForExpiredAccount, upsertKnownAccount]);

  const fetchUserLibrary = useCallback(async () => {
    if (!isAuthenticated) return;
    try {
      const resp = await fetch(`${API_BASE_URL}/auth/library`, {
        credentials: "include",
      });
      if (!resp.ok) return;
      const data = await resp.json();
      setViewHistory(data.view_history || []);
      setLikedTracks(data.liked_tracks || []);
      if (data.votes_map) {
        setUserVotes(data.votes_map);
      }
    } catch (err) {
      console.error("無法取得音樂櫃紀錄:", err);
    }
  }, [isAuthenticated]);

  const recordTrackViewToLibrary = useCallback(
    async (
      trackId: string,
      meta?: DisambiguatedTrack | ProgressiveRecommendationItem | LibraryTrackItem
    ) => {
      if (!isAuthenticated) return;

      if (meta) {
        const optimisticItem: LibraryTrackItem = {
          track_id: trackId,
          title: meta.title,
          artist_name: meta.artist_name,
          album_title: meta.album_title,
          genre: meta.genre,
          subgenre: meta.subgenre,
          duration_seconds: meta.duration_seconds,
          chorus_start_sec: meta.chorus_start_sec,
          cover_url: meta.cover_url,
        };
        setViewHistory((prev) => [
          optimisticItem,
          ...prev.filter((item) => item.track_id !== trackId),
        ]);
      }

      try {
        await fetch(`${API_BASE_URL}/auth/library/view`, {
          method: "POST",
          credentials: "include",
          headers: {
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ track_id: trackId }),
        });
        if (!meta) {
          fetchUserLibrary();
        }
      } catch {
        // ignore telemetry errors
      }
    },
    [isAuthenticated, fetchUserLibrary]
  );

  const handleClearViewHistory = async () => {
    setViewHistory([]);
    if (!isAuthenticated) return;
    try {
      await fetch(`${API_BASE_URL}/auth/library/view`, {
        method: "DELETE",
        credentials: "include",
      });
    } catch {
      // ignore
    }
  };

  const loadBrowseArtistsForTag = useCallback(async (tagItem: StyleTagItem, force = false) => {
    if (!force && loadedBrowseTagRef.current === tagItem.tag && browseArtistsCountRef.current > 0) {
      return;
    }
    setBrowseLoading(true);
    setBrowseArtists([]);
    browseArtistsCountRef.current = 0;
    try {
      const params = new URLSearchParams({ tag: tagItem.tag, limit: "2500" });
      const resp = await fetch(`${API_BASE_URL}/search/tags/artists?${params.toString()}`);
      if (!resp.ok) return;
      const data = await resp.json();
      const list: StyleArtistItem[] = data.artists || [];
      loadedBrowseTagRef.current = tagItem.tag;
      browseArtistsCountRef.current = list.length;
      setBrowseArtists(list);
    } catch (err) {
      console.error("無法載入該曲風歌手列表:", err);
    } finally {
      setBrowseLoading(false);
    }
  }, []);

  const fetchStyleTags = useCallback(async () => {
    try {
      const resp = await fetch(`${API_BASE_URL}/search/tags`);
      if (!resp.ok) return;
      const data = await resp.json();
      const tags: StyleTagItem[] = data.tags || [];
      styleTagsRef.current = tags;
      setStyleTags(tags);

      if (pendingUrlBrowseTagRef.current) {
        const rawTarget = pendingUrlBrowseTagRef.current.replace(/^#/, "").toLowerCase();
        pendingUrlBrowseTagRef.current = null;
        const matched = tags.find(
          (t) =>
            t.tag.replace(/^#/, "").toLowerCase() === rawTarget ||
            t.value.toLowerCase() === rawTarget
        );
        if (matched) {
          setSelectedBrowseTag(matched);
          loadBrowseArtistsForTag(matched);
        }
      }
    } catch (err) {
      console.error("無法載入風格標籤清單:", err);
    }
  }, [loadBrowseArtistsForTag]);

  const handleToggleBrowse = () => {
    flushPendingSearchHistory();
    const next = !isBrowseOpen;
    if (next && styleTags.length === 0) {
      fetchStyleTags();
    }
    setIsBrowseOpen(next);
    commitHistorySnapshot(
      {
        __crowdsonic: true,
        view: "search",
        q: searchQuery,
        isBrowseOpen: next,
        browseTag: selectedBrowseTag,
        artistId: selectedBrowseArtistId,
        trackId: "",
        searchScrollTop: 0,
      },
      "push"
    );
  };

  const handleSelectStyleTag = async (tagItem: StyleTagItem) => {
    flushPendingSearchHistory();
    setSelectedBrowseTag(tagItem);
    setBrowseCreatorFilter("");
    setShowAllBrowseCreators(false);
    commitHistorySnapshot(
      {
        __crowdsonic: true,
        view: "search",
        q: searchQuery,
        isBrowseOpen: true,
        browseTag: tagItem,
        artistId: selectedBrowseArtistId,
        trackId: "",
        searchScrollTop: 0,
      },
      "push"
    );
    await loadBrowseArtistsForTag(tagItem);
  };

  const handleSelectStyleArtist = (artist: StyleArtistItem) => {
    flushPendingSearchHistory();
    const tagPrefix = selectedBrowseTag ? `${selectedBrowseTag.tag} ` : "";
    const nextQuery = `${tagPrefix}${artist.artist_name}`;
    setSelectedBrowseArtistId(artist.artist_id);
    setSearchQuery(nextQuery);
    setIsBrowseOpen(false);
    pendingSearchScrollTopRef.current = 0;
    commitHistorySnapshot(
      {
        __crowdsonic: true,
        view: "search",
        q: nextQuery,
        isBrowseOpen: false,
        browseTag: selectedBrowseTag,
        artistId: artist.artist_id,
        trackId: "",
        searchScrollTop: 0,
      },
      "push"
    );
  };

  const handleSearchInputChange = (nextVal: string) => {
    setSelectedBrowseArtistId(null);
    setSearchQuery(nextVal);
    if (isBrowseOpen) {
      setIsBrowseOpen(false);
    }
    pendingTypedQueryRef.current = nextVal;
    if (searchHistoryTimerRef.current) {
      clearTimeout(searchHistoryTimerRef.current);
    }
    // 450ms 防抖：首次由空白首頁或標籤鎖定切入文字搜尋時 push 1 筆，後續打字修改皆使用 replaceState 不佔用歷史步數
    searchHistoryTimerRef.current = setTimeout(() => {
      flushPendingSearchHistory();
    }, 450);
  };

  const handleClearSearchInput = () => {
    if (searchHistoryTimerRef.current) {
      clearTimeout(searchHistoryTimerRef.current);
      searchHistoryTimerRef.current = null;
    }
    pendingTypedQueryRef.current = null;
    setSelectedBrowseArtistId(null);
    setSearchQuery("");
    pendingSearchScrollTopRef.current = 0;
    commitHistorySnapshot(
      {
        __crowdsonic: true,
        view: "search",
        q: "",
        isBrowseOpen: false,
        browseTag: null,
        artistId: null,
        trackId: "",
        searchScrollTop: 0,
      },
      "push"
    );
  };

  const handleSelectTrackSort = (nextSort: TrackSortOption) => {
    if (nextSort === trackSortBy) return;
    flushPendingSearchHistory();
    setTrackSortBy(nextSort);
    pendingSearchScrollTopRef.current = 0;
    commitHistorySnapshot(
      {
        __crowdsonic: true,
        view: "search",
        q: searchQuery,
        isBrowseOpen: false,
        browseTag: selectedBrowseTag,
        artistId: selectedBrowseArtistId,
        trackId: "",
        sortBy: nextSort,
        searchScrollTop: 0,
      },
      "push"
    );
  };

  const handleResetToHome = useCallback(() => {
    if (searchHistoryTimerRef.current) {
      clearTimeout(searchHistoryTimerRef.current);
      searchHistoryTimerRef.current = null;
    }
    pendingTypedQueryRef.current = null;
    initialUrlTrackIdRef.current = null;
    setCurrentView("search");
    setSearchQuery("");
    setTrackSortBy("popular");
    setSelectedBrowseArtistId(null);
    setSelectedBrowseTag(null);
    setBrowseCreatorFilter("");
    setShowAllBrowseCreators(false);
    setIsBrowseOpen(false);
    setIsSidebarOpen(false);
    pendingSearchScrollTopRef.current = 0;
    commitHistorySnapshot(
      {
        __crowdsonic: true,
        view: "search",
        q: "",
        isBrowseOpen: false,
        browseTag: null,
        artistId: null,
        trackId: "",
        sortBy: "popular",
        searchScrollTop: 0,
      },
      "push"
    );
  }, [commitHistorySnapshot]);

  const openTrackInNewTab = useCallback((trackId: string) => {
    if (typeof window === "undefined") return;
    window.open(`/?track=${encodeURIComponent(trackId)}`, "_blank", "noopener,noreferrer");
  }, []);

  const fetchDisambiguation = useCallback(
    async (opts?: { enterSubmit?: boolean; recordSearch?: boolean }) => {
      const isEnter = Boolean(opts?.enterSubmit);
      if (isEnter) {
        setIsQuerySubmitting(true);
      }
      try {
        const isProducerRole = selectedBrowseTag?.artist_role === "P主";
        const params = new URLSearchParams({
          q: searchQuery,
          include_unverified: String(includeUnverified),
          sort_by: trackSortBy,
          limit: selectedBrowseArtistId ? "350" : "120",
        });
        if (selectedBrowseArtistId) {
          params.set("artist_id", selectedBrowseArtistId);
          if (isProducerRole) {
            params.set("include_producer_works", "true");
          }
        }
        if (isEnter) {
          params.set("enter", "true");
        } else if (opts?.recordSearch) {
          params.set("record_search", "true");
        }
        const resp = await fetch(
          `${API_BASE_URL}/search/disambiguate?${params.toString()}`,
          { credentials: "include" }
        );
        if (!resp.ok) return;
        const data = await resp.json();
        const ranked: DisambiguatedTrack[] = data.all_ranked || [];
        setDisambiguatedList(ranked);
        if (Array.isArray(data.recommended_genres)) {
          setRecommendedGenres(data.recommended_genres);
        }
        setIsPersonalizedHome(Boolean(data.personalized));
        if (isEnter && ranked.length > 0) {
          fetchStyleTags();
        }
        if (!selectedTrackId && !initialUrlTrackIdRef.current && ranked.length > 0) {
          setSelectedTrackId(ranked[0].track_id);
        }
      } catch (err) {
        console.error("搜尋曲目失敗:", err);
      } finally {
        if (isEnter) {
          setIsQuerySubmitting(false);
        }
      }
    },
    [
      searchQuery,
      selectedBrowseArtistId,
      selectedBrowseTag,
      includeUnverified,
      trackSortBy,
      selectedTrackId,
      fetchStyleTags,
    ]
  );

  const handleSelectRecommendedGenreOption = useCallback(
    (tagStr: string) => {
      flushPendingSearchHistory();
      const isTogglingOff = searchQuery.trim().toLowerCase() === tagStr.trim().toLowerCase();
      const nextQ = isTogglingOff ? "" : tagStr;
      setSelectedBrowseArtistId(null);
      setSelectedBrowseTag(null);
      setIsBrowseOpen(false);
      setSearchQuery(nextQ);
      pendingSearchScrollTopRef.current = 0;
      commitHistorySnapshot(
        {
          __crowdsonic: true,
          view: "search",
          q: nextQ,
          isBrowseOpen: false,
          browseTag: null,
          artistId: null,
          trackId: "",
          searchScrollTop: 0,
        },
        "push"
      );
    },
    [searchQuery, flushPendingSearchHistory, commitHistorySnapshot]
  );

  // 關鍵效能修正：將「音樂 Card 載入」與「背景推薦清單計算」徹底解耦！
  // 音樂 Card 命中快取時 0ms 瞬開，未命中時僅需單一輕量 API (<30ms) 即可立刻渲染，絕不被推薦引擎或 LLM 拖慢！
  const fetchTrackCardAndRecommendations = useCallback(
    async (trackId: string, forceRefresh = false) => {
      latestTrackReqRef.current = trackId;

      // 1. 優先顯示快取或樂觀建立的卡片，完全不阻塞畫面
      if (!forceRefresh && cardCacheRef.current[trackId]) {
        setLinkfireCard(cardCacheRef.current[trackId]);
        setCardLoading(false);
      } else {
        // 若尚無該曲目的任何預覽資料才顯示載入態
        setCardLoading((prev) => (!linkfireCard ? true : prev));
        fetch(`${API_BASE_URL}/tracks/${trackId}/links`)
          .then(async (cardResp) => {
            if (!cardResp.ok) return;
            const cardData: LinkfireCardData = await cardResp.json();
            saveCardToCache(trackId, cardData);
            if (latestTrackReqRef.current === trackId) {
              setLinkfireCard(cardData);
            }
          })
          .catch((err) => console.error("載入音樂卡片失敗:", err))
          .finally(() => {
            if (latestTrackReqRef.current === trackId) {
              setCardLoading(false);
            }
          });
      }

      // 2. 背景非同步載入底部抽屜的相似推薦曲目，不阻擋主卡片互動與試聽
      setRecLoading(true);

      fetch(`${API_BASE_URL}/recommendations/progressive/${trackId}?limit_per_tier=10`, {
        credentials: "include",
      })
        .then(async (recResp) => {
          if (!recResp.ok) return;
          const recData = await recResp.json();
          if (latestTrackReqRef.current === trackId) {
            setRecommendations({
              seed_track: recData.seed_track,
              tiers: recData.tiers || { same_album: [], same_artist: [], same_genre: [] },
            });
          }
        })
        .catch((err) => console.error("載入推薦清單失敗:", err))
        .finally(() => {
          if (latestTrackReqRef.current === trackId) {
            setRecLoading(false);
          }
        });
    },
    [linkfireCard, saveCardToCache]
  );

  useEffect(() => {
    if (!isAuthenticated) return;
    refreshProfileConnections();
    fetchUserLibrary();
    if (
      initialUrlTrackIdRef.current &&
      !recordedInitialUrlTrackRef.current
    ) {
      recordedInitialUrlTrackRef.current = true;
      recordTrackViewToLibrary(initialUrlTrackIdRef.current);
    }
  }, [
    isAuthenticated,
    currentUser?.id,
    refreshProfileConnections,
    fetchUserLibrary,
    recordTrackViewToLibrary,
  ]);

  useEffect(() => {
    fetchStyleTags();
  }, [fetchStyleTags]);

  useEffect(() => {
    if (currentView !== "search") return;
    fetchDisambiguation();
  }, [fetchDisambiguation, isAuthenticated, currentUser?.id, currentView]);

  // 使用者輸入關鍵字或點選 #標籤停留滿 1.2 秒後，靜默寫入近期搜尋訊號以供主頁面相似曲風推薦排序使用
  useEffect(() => {
    const trimmed = searchQuery.trim();
    if (!isAuthenticated || trimmed.length < 2 || currentView !== "search" || isBrowseOpen) {
      return;
    }
    const timer = setTimeout(() => {
      fetchDisambiguation({ recordSearch: true });
    }, 1200);
    return () => clearTimeout(timer);
  }, [searchQuery, isAuthenticated, currentView, isBrowseOpen, fetchDisambiguation]);

  useEffect(() => {
    if (!selectedTrackId) return;
    fetchTrackCardAndRecommendations(selectedTrackId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedTrackId]);

  // 搜尋視圖掛載或由上一頁返回時，自動還原先前儲存的列表捲動位置
  useEffect(() => {
    if (currentView !== "search" || pendingSearchScrollTopRef.current === null) return;
    const targetTop = pendingSearchScrollTopRef.current;
    pendingSearchScrollTopRef.current = null;
    requestAnimationFrame(() => {
      if (searchScrollRef.current) {
        searchScrollRef.current.scrollTop = targetTop;
      }
    });
  }, [currentView, isBrowseOpen, disambiguatedList.length]);

  useEffect(() => {
    if (typeof window === "undefined") return;

    const handlePopState = (e: PopStateEvent) => {
      if (searchHistoryTimerRef.current) {
        clearTimeout(searchHistoryTimerRef.current);
        searchHistoryTimerRef.current = null;
      }
      pendingTypedQueryRef.current = null;
      isRestoringHistoryRef.current = true;

      let snap: HistorySnapshot;
      if (e.state && e.state.__crowdsonic) {
        snap = e.state as HistorySnapshot;
      } else {
        const params = new URLSearchParams(window.location.search);
        const uTrack = params.get("track")?.trim() || "";
        const uQ = params.get("q") || "";
        const uArtist = params.get("artist")?.trim() || null;
        const uBrowse = params.get("browse") === "1";
        const uTagRaw = params.get("tag")?.trim() || null;
        const uSortRaw = params.get("sort")?.trim();
        const uSort: TrackSortOption =
          uSortRaw === "newest" || uSortRaw === "oldest" || uSortRaw === "popular"
            ? uSortRaw
            : "popular";
        const matchedTag = uTagRaw
          ? styleTagsRef.current.find(
            (t) =>
              t.tag.replace(/^#/, "").toLowerCase() === uTagRaw.replace(/^#/, "").toLowerCase()
          ) || null
          : null;
        snap = {
          __crowdsonic: true,
          view: uTrack ? "linkfire" : "search",
          q: uQ,
          isBrowseOpen: !uTrack && uBrowse,
          browseTag: matchedTag,
          artistId: uArtist,
          trackId: uTrack,
          sortBy: uSort,
          searchScrollTop: 0,
        };
      }

      setIsSidebarOpen(false);
      setCurrentView(snap.view);
      setSearchQuery(snap.q);
      setTrackSortBy(snap.sortBy || "popular");
      setIsBrowseOpen(snap.isBrowseOpen);
      setSelectedBrowseTag(snap.browseTag);
      setSelectedBrowseArtistId(snap.artistId);
      setBrowseCreatorFilter("");
      setShowAllBrowseCreators(false);

      if (snap.isBrowseOpen && snap.browseTag) {
        loadBrowseArtistsForTag(snap.browseTag);
      }

      if (snap.view === "linkfire" && snap.trackId) {
        if (cardCacheRef.current[snap.trackId]) {
          setLinkfireCard(cardCacheRef.current[snap.trackId]);
          setCardLoading(false);
        }
        if (snap.trackId === selectedTrackIdRef.current) {
          fetchTrackCardAndRecommendations(snap.trackId);
        } else {
          setSelectedTrackId(snap.trackId);
        }
        linkfireScrollRef.current?.scrollTo({ top: 0 });
      } else if (snap.view === "search") {
        pendingSearchScrollTopRef.current = snap.searchScrollTop ?? 0;
      }

      queueMicrotask(() => {
        isRestoringHistoryRef.current = false;
      });
    };

    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, [loadBrowseArtistsForTag, fetchTrackCardAndRecommendations]);

  // 利用搜尋或推薦清單現有資料建立即時樂觀卡片 (0ms 切換零等待)，同時背景補齊完整串流連結
  const buildOptimisticCard = (
    item: DisambiguatedTrack | ProgressiveRecommendationItem | LibraryTrackItem
  ): LinkfireCardData => {
    const q = encodeURIComponent(`${item.title} ${item.artist_name}`);
    return {
      track_id: item.track_id,
      title: item.title,
      artist_name: item.artist_name,
      album_title: item.album_title,
      genre: item.genre,
      subgenre: item.subgenre,
      release_year: 2024,
      duration_seconds: item.duration_seconds,
      chorus_start_sec: item.chorus_start_sec,
      preview_duration_sec: 15,
      preview_stream_url: `/api/v1/tracks/${item.track_id}/preview`,
      cover_url: item.cover_url || null,
      version_tag: "version_tag" in item ? item.version_tag : "官方正版母帶",
      crowd_trust_score: 170,
      crowd_upvotes: 100,
      platforms: {
        spotify: {
          platform: "spotify",
          display_name: "Spotify",
          url: `https://open.spotify.com/search/${q}`,
          supports_one_click_add: true,
          badge_color: "#1DB954",
        },
        youtube_music: {
          platform: "youtube_music",
          display_name: "YouTube Music",
          url: `https://music.youtube.com/search?q=${q}`,
          supports_one_click_add: true,
          badge_color: "#FF0033",
        },
        apple_music: {
          platform: "apple_music",
          display_name: "Apple Music",
          url: `https://music.apple.com/us/search?term=${q}`,
          supports_one_click_add: false,
          badge_color: "#FA243C",
        },
      },
    };
  };

  // 無論從「主畫面搜尋」、「下方推薦抽屜」或「左側音樂櫃 Sidebar」點選曲目：
  // 立即以 0ms 樂觀/快取資料顯示中央音樂 Card、記錄歷史閱覽，並自動收合抽屜
  const handleSelectTrackToLinkfire = (
    trackId: string,
    previewMeta?: DisambiguatedTrack | ProgressiveRecommendationItem | LibraryTrackItem
  ) => {
    flushPendingSearchHistory();
    commitHistorySnapshot(
      {
        __crowdsonic: true,
        view: "linkfire",
        q: searchQuery,
        isBrowseOpen: false,
        browseTag: selectedBrowseTag,
        artistId: selectedBrowseArtistId,
        trackId,
      },
      "push"
    );

    setCurrentView("linkfire");
    setActiveTier("same_album");
    linkfireScrollRef.current?.scrollTo({ top: 0, behavior: "smooth" });

    recordTrackViewToLibrary(trackId, previewMeta);

    if (cardCacheRef.current[trackId]) {
      setLinkfireCard(cardCacheRef.current[trackId]);
      setCardLoading(false);
    } else if (previewMeta) {
      setLinkfireCard(buildOptimisticCard(previewMeta));
      setCardLoading(false);
    }

    if (trackId === selectedTrackId) {
      fetchTrackCardAndRecommendations(trackId, true);
    } else {
      setSelectedTrackId(trackId);
    }

    if (linkfireScrollRef.current) {
      linkfireScrollRef.current.scrollTo({ top: 0, behavior: "smooth" });
    }
  };

  // 滑鼠移過曲目卡片時預先抓取 (Prefetch) Linkfire 卡片資料
  const prefetchTrackCard = (trackId: string) => {
    if (cardCacheRef.current[trackId]) return;
    fetch(`${API_BASE_URL}/tracks/${trackId}/links`)
      .then(async (r) => {
        if (r.ok) {
          saveCardToCache(trackId, await r.json());
        }
      })
      .catch(() => { });
  };

  // 單邊互斥 + 可取消（再次點擊已選按鈕即恢復「不推薦也不討厭」中立狀態）
  // 且點擊後僅在本地與背景音樂櫃更新狀態，絕不重新重排或重刷當前瀏覽畫面！
  const handleCrowdVote = async (trackId: string, voteType: "upvote" | "downvote") => {
    if (!isAuthenticated) {
      openGuestAuthPrompt("請先登入或註冊帳號，即可收藏喜歡的音樂並參與音源評價。");
      return;
    }
    if (votingTrackId === trackId) return;

    const previousVote = userVotes[trackId] || null;
    const isCanceling = previousVote === voteType;
    const apiVoteType = isCanceling ? "cancel" : voteType;

    // 樂觀即時更新按鈕狀態，畫面位置與曲目排序保持 100% 穩定不跳動
    setUserVotes((prev) => {
      const next = { ...prev };
      if (isCanceling) {
        delete next[trackId];
      } else {
        next[trackId] = voteType;
      }
      return next;
    });

    setVotingTrackId(trackId);
    try {
      const resp = await fetch(`${API_BASE_URL}/search/vote`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          track_id: trackId,
          vote_type: apiVoteType,
          previous_vote: previousVote,
        }),
      });

      if (resp.ok) {
        // 僅在背景靜默同步左側音樂櫃「喜歡的音樂」清單，不呼叫 fetchDisambiguation() 避免畫面列表重整跳動
        fetchUserLibrary();
      } else {
        // 若請求失敗則復原按鈕狀態
        setUserVotes((prev) => {
          const reverted = { ...prev };
          if (previousVote) {
            reverted[trackId] = previousVote;
          } else {
            delete reverted[trackId];
          }
          return reverted;
        });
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
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(bodyPayload),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || "驗證失敗，請檢查輸入資訊");
      }

      const loggedInAccount: StoredAccountSession = {
        id: data.user.id,
        email: data.user.email,
        username: data.user.username,
        sessionExpired: false,
      };
      deletedAccountEmailsRef.current.delete((data.user.email || "").trim().toLowerCase());
      upsertKnownAccount(loggedInAccount);

      setIsAuthenticated(true);
      setCurrentUser(data.user);
      setAuthEmail("");
      setAuthUsername("");
      setAuthPassword("");
      setAuthPromptNotice(null);
      setIsAccountSwitcherOpen(false);
      resetDeleteModeState();
      setShowAddAccountAuth(false);
    } catch (err: any) {
      setAuthError(err.message || "登入失敗");
    } finally {
      setAuthLoading(false);
    }
  };

  const currentTierItems = recommendations.tiers[activeTier] || [];
  const activeCoverUrl =
    linkfireCard?.cover_url ||
    "https://images.unsplash.com/photo-1511671782779-c97d3d27a1d4?w=600&auto=format&fit=crop&q=80";

  return (
    <div className="relative h-screen w-screen overflow-hidden bg-[#07090E] text-slate-100 select-none">
      {/* 背景層：當進入 Linkfire 卡片時，將當前專輯封面放大並高強度虛化 */}
      {currentView === "linkfire" && (
        <div className="pointer-events-none fixed inset-0 z-0 overflow-hidden transition-opacity duration-500">
          <img
            src={activeCoverUrl}
            alt="背景虛化封面"
            className="h-full w-full object-cover scale-125 blur-3xl opacity-45 transition-all duration-500"
          />
          <div className="absolute inset-0 bg-gradient-to-b from-slate-950/60 via-slate-950/75 to-slate-950/95" />
        </div>
      )}

      {/* 左側收合式個人音樂櫃 Sidebar（歷史閱覽 / 喜歡的音樂，無小圖示純文字條列） */}
      <MusicLibrarySidebar
        isOpen={isSidebarOpen}
        onClose={() => setIsSidebarOpen(false)}
        isAuthenticated={isAuthenticated}
        username={currentUser?.username || null}
        activeTrackId={currentView === "linkfire" ? selectedTrackId : undefined}
        viewHistory={viewHistory}
        likedTracks={likedTracks}
        onSelectTrack={(item) => handleSelectTrackToLinkfire(item.track_id, item)}
        onClearHistory={handleClearViewHistory}
        onRequestAuth={() =>
          openGuestAuthPrompt("請先登入或註冊帳號，即可啟用個人音樂櫃與歌單收藏功能。")
        }
      />

      {/* 頂部懸浮導覽列 */}
      <header className="relative z-30 flex items-center justify-between px-5 py-3.5 border-b border-white/10 bg-slate-950/60 backdrop-blur-xl">
        <div className="flex items-center gap-2.5">
          <button
            type="button"
            onClick={() => setIsSidebarOpen(true)}
            className="rounded-full bg-white/10 hover:bg-white/20 border border-white/15 px-3.5 py-1.5 text-xs font-semibold text-white transition"
          >
            音樂櫃
          </button>

          <button
            type="button"
            onClick={handleResetToHome}
            title="回到主頁面並清空搜尋欄"
            className="ml-1 flex items-center gap-1.5 bg-transparent border-0 p-0 focus:outline-none transition cursor-pointer group"
          >
            <span className="text-base font-bold tracking-tight text-white group-hover:text-emerald-200 transition">
              CrowdSonic <span className="text-emerald-400 font-normal text-xs">音樂探索</span>
            </span>
          </button>
        </div>

        <button
          type="button"
          onClick={() => {
            setAuthPromptNotice(null);
            setIsAuthModalOpen(true);
          }}
          className="flex items-center gap-2 rounded-full border border-white/15 bg-white/5 hover:bg-white/15 px-3.5 py-1.5 text-xs font-medium text-slate-100 transition"
        >
          <span
            className={`h-2 w-2 rounded-full ${!isAuthenticated
                ? "bg-slate-400"
                : platformStatus.spotify.connected || platformStatus.google.connected
                  ? "bg-emerald-400"
                  : "bg-amber-400"
              }`}
          />
          <span>{isAuthenticated && currentUser ? currentUser.username : "訪客模式"}</span>
          <span className="text-[11px] text-emerald-300">
            {isAuthenticated && currentUser ? "· 平台綁定" : "· 登入 / 註冊"}
          </span>
        </button>
      </header>

      {/* 畫面 1：搜尋主畫面 */}
      {currentView === "search" && (
        <main
          ref={searchScrollRef}
          className="relative z-10 h-[calc(100vh-61px)] overflow-y-auto px-4 py-8"
        >
          <div className="mx-auto max-w-4xl">
            <div className="text-center mb-7">
              <span className="inline-block rounded-full bg-emerald-500/15 border border-emerald-500/30 px-3.5 py-1 text-xs font-medium text-emerald-300 mb-3">
                跨平台音源聚合
              </span>
              <h1 className="text-2xl sm:text-4xl font-bold text-white tracking-tight">
                搜尋你想聽的音樂
              </h1>
              <p className="text-xs sm:text-sm text-slate-400 mt-2">
                幫助您找到最適合的音樂、最優質的音源、最喜愛的風格
              </p>
            </div>

            <div className="mx-auto max-w-2xl mb-6">
              <div className="relative flex items-center">
                <input
                  type="text"
                  value={searchQuery}
                  onChange={(e) => handleSearchInputChange(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !isBrowseOpen) {
                      e.preventDefault();
                      flushPendingSearchHistory();
                      fetchDisambiguation({ enterSubmit: true });
                    }
                  }}
                  placeholder="輸入歌曲名稱、藝人、專輯或 #標籤（按 Enter 搜尋）..."
                  className="w-full rounded-2xl border border-white/15 bg-slate-900/90 px-5 py-4 pr-36 text-sm text-white placeholder-slate-500 shadow-2xl focus:border-emerald-400 focus:outline-none"
                />

                <div className="absolute right-2.5 flex items-center gap-1.5">
                  {searchQuery && (
                    <button
                      type="button"
                      onClick={handleClearSearchInput}
                      className="rounded-xl bg-white/10 hover:bg-white/20 px-2.5 py-2 text-xs text-slate-200 transition"
                    >
                      清除
                    </button>
                  )}

                  <button
                    type="button"
                    onClick={handleToggleBrowse}
                    className={`rounded-xl px-3.5 py-2 text-xs font-bold border backdrop-blur-md transition ${isBrowseOpen
                      ? "bg-emerald-400 text-slate-950 border-emerald-300 shadow-lg shadow-emerald-500/25"
                      : "bg-white/10 hover:bg-emerald-500/25 text-emerald-300 border-white/20 hover:border-emerald-400/50"
                      }`}
                  >
                    瀏覽
                  </button>
                </div>
              </div>

              {!isBrowseOpen && (
                <div className="mt-3 flex flex-wrap items-center justify-between gap-2.5 px-1 text-xs text-slate-400">
                  <div className="flex flex-wrap items-center gap-3">
                    <div
                      className="inline-flex items-center rounded-xl border border-white/15 bg-white/[0.05] p-0.5 backdrop-blur-md"
                      role="group"
                      aria-label="樂曲排序方式"
                    >
                      {(
                        [
                          { key: "newest", label: "最新" },
                          { key: "popular", label: "熱門" },
                          { key: "oldest", label: "最早" },
                        ] as { key: TrackSortOption; label: string }[]
                      ).map((opt) => {
                        const active = trackSortBy === opt.key;
                        return (
                          <button
                            key={opt.key}
                            type="button"
                            onClick={() => handleSelectTrackSort(opt.key)}
                            className={`rounded-lg px-2.5 py-1 text-[11px] font-semibold transition ${active
                              ? "bg-emerald-400 text-slate-950 shadow"
                              : "text-slate-300 hover:text-white hover:bg-white/10"
                              }`}
                          >
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>

                    <label className="flex items-center gap-2 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={includeUnverified}
                        onChange={(e) => setIncludeUnverified(e.target.checked)}
                        className="rounded border-white/20 bg-slate-900 text-emerald-500"
                      />
                      <span>同時顯示翻唱 / 倍速 / 伴奏等其他版本</span>
                    </label>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    {selectedBrowseTag && searchQuery.includes(selectedBrowseTag.tag) && (
                      <button
                        type="button"
                        onClick={() => {
                          flushPendingSearchHistory();
                          setIsBrowseOpen(true);
                          loadBrowseArtistsForTag(selectedBrowseTag);
                          commitHistorySnapshot(
                            {
                              __crowdsonic: true,
                              view: "search",
                              q: searchQuery,
                              isBrowseOpen: true,
                              browseTag: selectedBrowseTag,
                              artistId: selectedBrowseArtistId,
                              trackId: "",
                              searchScrollTop: 0,
                            },
                            "push"
                          );
                        }}
                        className="rounded-full border border-white/20 bg-white/[0.08] hover:bg-white/[0.15] backdrop-blur-md px-3 py-1 text-[11px] font-semibold text-emerald-300 transition"
                      >
                        ← 返回「{selectedBrowseTag.tag}」
                        {selectedBrowseTag.artist_role === "P主" ? "P主列表" : "歌手列表"}
                      </button>
                    )}
                    <span>
                      {isQuerySubmitting
                        ? "搜尋中..."
                        : `共找到 ${disambiguatedList.length} 首音源`}
                    </span>
                  </div>
                </div>
              )}

              {/* 依據使用者喜愛歌曲 / 近期搜尋與瀏覽自動推算之「相似曲風」主頁推薦選項 */}
              {!isBrowseOpen && recommendedGenres.length > 0 && (
                <div className="mt-3.5 rounded-2xl border border-white/10 bg-white/[0.04] backdrop-blur-xl px-3.5 py-2.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="mr-1 text-[11px] font-semibold text-emerald-300/90">
                      為您推薦曲風：
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        if (searchQuery.trim() !== "" || selectedBrowseArtistId) {
                          handleResetToHome();
                        }
                      }}
                      className={`rounded-full px-2.5 py-1 text-[11px] font-semibold border transition ${searchQuery.trim() === "" && !selectedBrowseArtistId
                        ? "bg-emerald-400 text-slate-950 border-emerald-300 shadow"
                        : "bg-white/5 hover:bg-white/15 text-slate-200 border-white/15"
                        }`}
                    >
                      專屬優先推薦
                    </button>
                    {recommendedGenres.map((recOpt) => {
                      const isTagActive =
                        searchQuery.trim().toLowerCase() === recOpt.tag.toLowerCase();
                      return (
                        <button
                          key={recOpt.tag}
                          type="button"
                          onClick={() => handleSelectRecommendedGenreOption(recOpt.tag)}
                          title={`${recOpt.reason} · ${recOpt.subtitle}`}
                          className={`rounded-full px-2.5 py-1 text-[11px] font-semibold border transition ${isTagActive
                            ? "bg-emerald-400 text-slate-950 border-emerald-300 shadow"
                            : "bg-white/[0.06] hover:bg-emerald-500/20 hover:border-emerald-400/40 text-slate-200 hover:text-emerald-200 border-white/15"
                            }`}
                        >
                          {recOpt.tag}
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>

            {/* 玻璃框 #標籤與曲風歌手瀏覽區 */}
            {isBrowseOpen ? (
              <div className="pb-12">
                {!selectedBrowseTag ? (
                  <div className="rounded-3xl border border-white/15 bg-white/[0.04] backdrop-blur-2xl p-5 sm:p-6 shadow-[0_20px_60px_rgba(0,0,0,0.5)]">
                    <div className="flex items-center justify-between gap-3 mb-4">
                      <div>
                        <h2 className="text-base sm:text-lg font-bold text-white tracking-tight">
                          挑選想聽的 #音樂風格標籤
                        </h2>
                        <p className="text-xs text-slate-400 mt-0.5">
                          點選任一 #標籤 ，即可探索該風格的代表歌手與最高瀏覽量專輯
                        </p>
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          setIsBrowseOpen(false);
                          commitHistorySnapshot(
                            {
                              __crowdsonic: true,
                              view: "search",
                              q: searchQuery,
                              isBrowseOpen: false,
                              browseTag: selectedBrowseTag,
                              artistId: selectedBrowseArtistId,
                              trackId: "",
                            },
                            "push"
                          );
                        }}
                        className="shrink-0 rounded-xl border border-white/15 bg-white/5 hover:bg-white/15 px-3 py-1.5 text-xs text-slate-300 transition"
                      >
                        返回音源列表
                      </button>
                    </div>

                    <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-3.5">
                      {styleTags.map((tagItem) => (
                        <button
                          key={tagItem.tag}
                          type="button"
                          onClick={() => handleSelectStyleTag(tagItem)}
                          className="group text-left rounded-2xl border border-white/20 bg-white/[0.07] hover:bg-white/[0.14] hover:border-emerald-300/60 backdrop-blur-xl p-4 shadow-[0_8px_30px_rgba(0,0,0,0.35)] transition duration-200 flex flex-col justify-between"
                        >
                          <div>
                            <span
                              className={`inline-block rounded-full px-2 py-0.5 text-[10px] font-semibold border mb-2 ${tagItem.category === "主曲風"
                                ? "bg-emerald-500/20 text-emerald-200 border-emerald-400/35"
                                : "bg-white/10 text-slate-200 border-white/15"
                                }`}
                            >
                              {tagItem.category}
                            </span>
                            <div className="text-base font-bold text-white group-hover:text-emerald-300 transition truncate">
                              {tagItem.tag}
                            </div>
                            <div className="text-[11px] text-slate-300/80 truncate mt-0.5">
                              {tagItem.subtitle}
                            </div>
                          </div>

                          <div className="mt-3 pt-2 border-t border-white/10 flex items-center justify-between text-[11px] text-slate-400">
                            <span>
                              {tagItem.artist_count} 位{tagItem.artist_role === "P主" ? " P主" : "歌手"}
                            </span>
                            <span>{tagItem.track_count} 首</span>
                          </div>
                        </button>
                      ))}
                    </div>
                  </div>
                ) : (
                  <div className="rounded-3xl border border-white/15 bg-white/[0.04] backdrop-blur-2xl p-5 sm:p-6 shadow-[0_20px_60px_rgba(0,0,0,0.5)]">
                    <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
                      <div className="flex items-center gap-3">
                        <button
                          type="button"
                          onClick={() => {
                            loadedBrowseTagRef.current = null;
                            browseArtistsCountRef.current = 0;
                            setSelectedBrowseTag(null);
                            setBrowseCreatorFilter("");
                            setShowAllBrowseCreators(false);
                            setBrowseArtists([]);
                            commitHistorySnapshot(
                              {
                                __crowdsonic: true,
                                view: "search",
                                q: searchQuery,
                                isBrowseOpen: true,
                                browseTag: null,
                                artistId: null,
                                trackId: "",
                              },
                              "push"
                            );
                          }}
                          className="rounded-xl border border-white/20 bg-white/10 hover:bg-white/20 backdrop-blur-md px-3 py-1.5 text-xs font-semibold text-white transition"
                        >
                          ← 返回 #標籤列表
                        </button>
                        <div>
                          <div className="flex items-center gap-2">
                            <h2 className="text-base sm:text-lg font-bold text-emerald-300">
                              {selectedBrowseTag.tag}
                            </h2>
                            <span className="text-xs text-slate-400">
                              {selectedBrowseTag.subtitle}
                            </span>
                          </div>
                          <p className="text-[11px] text-slate-400 mt-0.5">
                            {selectedBrowseTag.artist_role === "P主"
                              ? `共分類出 ${browseArtists.length} 位 P主 / 官方歌手 · 點選任一 P主即可一併檢視其 Vocaloid 原創與個人名義合作曲`
                              : `點選歌手玻璃框即可檢視該歌手於此風格的所有收錄曲目（封面為該歌手最高瀏覽量代表專輯）`}
                          </p>
                        </div>
                      </div>

                      <div className="flex items-center gap-2">
                        {browseArtists.length > 8 && (
                          <input
                            type="text"
                            value={browseCreatorFilter}
                            onChange={(e) => setBrowseCreatorFilter(e.target.value)}
                            placeholder={
                              selectedBrowseTag.artist_role === "P主"
                                ? "篩選 P主名稱..."
                                : "篩選歌手名稱..."
                            }
                            className="w-40 sm:w-48 rounded-xl border border-white/15 bg-white/[0.06] px-3 py-1.5 text-xs text-white placeholder-slate-400 backdrop-blur-md focus:border-emerald-400 focus:outline-none"
                          />
                        )}
                        <button
                          type="button"
                          onClick={() => {
                            const tagQ = selectedBrowseTag.tag;
                            setSelectedBrowseArtistId(null);
                            setSearchQuery(tagQ);
                            setIsBrowseOpen(false);
                            pendingSearchScrollTopRef.current = 0;
                            commitHistorySnapshot(
                              {
                                __crowdsonic: true,
                                view: "search",
                                q: tagQ,
                                isBrowseOpen: false,
                                browseTag: selectedBrowseTag,
                                artistId: null,
                                trackId: "",
                                searchScrollTop: 0,
                              },
                              "push"
                            );
                          }}
                          className="rounded-xl border border-emerald-400/40 bg-emerald-500/15 hover:bg-emerald-500/25 px-3.5 py-1.5 text-xs font-semibold text-emerald-300 transition"
                        >
                          查看此風格全部曲目 →
                        </button>
                      </div>
                    </div>

                    {browseLoading ? (
                      <div className="rounded-2xl border border-white/15 bg-white/[0.05] backdrop-blur-xl p-10 text-center text-xs text-slate-300">
                        正在載入「{selectedBrowseTag.tag}」{selectedBrowseTag.artist_role === "P主" ? "P主（歌曲作者 / 發行者）" : "歌手"}與代表專輯封面...
                      </div>
                    ) : (
                      <>
                        <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-4">
                          {browseArtists
                            .filter((art) =>
                              !browseCreatorFilter.trim()
                                ? true
                                : art.artist_name
                                  .toLowerCase()
                                  .includes(browseCreatorFilter.trim().toLowerCase())
                            )
                            .slice(
                              0,
                              browseCreatorFilter.trim() || showAllBrowseCreators
                                ? browseArtists.length
                                : 200
                            )
                            .map((art) => (
                              <div
                                key={art.artist_id}
                                onClick={() => handleSelectStyleArtist(art)}
                                className="group cursor-pointer rounded-2xl border border-white/20 bg-white/[0.07] hover:bg-white/[0.14] hover:border-emerald-300/60 backdrop-blur-2xl p-3.5 shadow-[0_12px_36px_rgba(0,0,0,0.45)] transition duration-200 flex flex-col justify-between"
                              >
                                <div>
                                  <div className="relative aspect-square w-full overflow-hidden rounded-xl border border-white/15 bg-slate-900/80 mb-3 shadow-lg">
                                    {art.top_album_cover_url ? (
                                      <img
                                        src={art.top_album_cover_url}
                                        loading="lazy"
                                        alt={`${art.artist_name} - ${art.top_album_title}`}
                                        className="h-full w-full object-cover group-hover:scale-105 transition duration-500"
                                      />
                                    ) : (
                                      <div className="flex h-full w-full items-center justify-center text-3xl text-slate-500">
                                        🎵
                                      </div>
                                    )}
                                    {selectedBrowseTag.artist_role === "P主" && (
                                      <span className="absolute top-2 left-2 rounded-full bg-black/70 border border-white/15 backdrop-blur-md px-2 py-0.5 text-[10px] font-semibold text-emerald-300">
                                        {art.artist_name === "Miku" ? "歌手 · 官方 Miku" : "作曲者 · P主"}
                                      </span>
                                    )}
                                    <div className="absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/80 via-black/30 to-transparent px-2.5 pt-6 pb-2">
                                      <div className="text-[10px] text-emerald-300 font-medium truncate">
                                        最高瀏覽代表專輯
                                      </div>
                                      <div className="text-[11px] text-white font-semibold truncate">
                                        {art.top_album_title}
                                      </div>
                                    </div>
                                  </div>

                                  <h3 className="text-sm font-bold text-white group-hover:text-emerald-300 transition truncate">
                                    {art.artist_name}
                                  </h3>
                                </div>

                                <div className="mt-2.5 pt-2 border-t border-white/10 flex items-center justify-between text-[11px] text-slate-300/80">
                                  <span>收錄 {art.track_count} 首</span>
                                  <span className="text-emerald-300 font-semibold group-hover:translate-x-0.5 transition">
                                    探索作品 →
                                  </span>
                                </div>
                              </div>
                            ))}
                        </div>
                        {!browseCreatorFilter.trim() &&
                          !showAllBrowseCreators &&
                          browseArtists.length > 200 && (
                            <div className="mt-5 text-center">
                              <button
                                type="button"
                                onClick={() => setShowAllBrowseCreators(true)}
                                className="rounded-2xl border border-white/20 bg-white/[0.08] hover:bg-white/[0.16] backdrop-blur-xl px-5 py-2 text-xs font-semibold text-emerald-300 transition"
                              >
                                展開顯示全部 {browseArtists.length} 位{selectedBrowseTag.artist_role === "P主" ? " P主" : "歌手"}
                              </button>
                            </div>
                          )}
                      </>
                    )}
                  </div>
                )}
              </div>
            ) : disambiguatedList.length === 0 ? (
              <div className="mx-auto max-w-xl rounded-3xl border border-white/15 bg-white/[0.04] backdrop-blur-2xl p-8 text-center shadow-[0_20px_60px_rgba(0,0,0,0.45)]">
                <div className="text-base font-bold text-white">
                  {isQuerySubmitting
                    ? `正在搜尋「${searchQuery.trim()}」...`
                    : `找不到符合「${searchQuery.trim() || "條件"}」的音樂`}
                </div>
                <p className="text-xs text-slate-400 mt-2 leading-relaxed">
                  {isQuerySubmitting
                    ? "請稍候..."
                    : "請確認拼寫，或按下 Enter 重新查詢。"}
                </p>
              </div>
            ) : (
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4 pb-12">
                {disambiguatedList.map((item, idx) => {
                  const currentVote = userVotes[item.track_id] || null;
                  const isUpvoted = currentVote === "upvote";
                  const isDownvoted = currentVote === "downvote";

                  return (
                    <div
                      key={item.track_id}
                      onMouseEnter={() => prefetchTrackCard(item.track_id)}
                      onMouseDown={(e) => {
                        if (e.button === 1 && !(e.target as HTMLElement).closest("a, button")) {
                          e.preventDefault();
                        }
                      }}
                      onAuxClick={(e) => {
                        if (e.button === 1 && !(e.target as HTMLElement).closest("a, button")) {
                          e.preventDefault();
                          openTrackInNewTab(item.track_id);
                        }
                      }}
                      onClick={(e) => {
                        if ((e.target as HTMLElement).closest("a, button")) return;
                        if (e.ctrlKey || e.metaKey) {
                          openTrackInNewTab(item.track_id);
                          return;
                        }
                        handleSelectTrackToLinkfire(item.track_id, item);
                      }}
                      className="group cursor-pointer rounded-2xl border border-white/10 bg-slate-900/60 hover:bg-slate-900/95 hover:border-emerald-400/50 p-3.5 transition duration-200 shadow-lg flex flex-col justify-between"
                    >
                      <a
                        href={`/?track=${encodeURIComponent(item.track_id)}`}
                        onClick={(e) => {
                          if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
                          e.preventDefault();
                          handleSelectTrackToLinkfire(item.track_id, item);
                        }}
                        className="block focus:outline-none"
                      >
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
                            className={`absolute top-2.5 left-2.5 rounded-full px-2.5 py-0.5 text-[10px] font-semibold backdrop-blur-md ${item.trust_metrics.is_official_release
                              ? "bg-emerald-500/25 text-emerald-200 border border-emerald-400/30"
                              : "bg-amber-500/25 text-amber-200 border border-amber-400/30"
                              }`}
                          >
                            {idx === 0 && searchQuery.trim() !== "" && trackSortBy === "popular"
                              ? "★ 首選正版音源"
                              : isPersonalizedHome &&
                                searchQuery.trim() === "" &&
                                trackSortBy === "popular" &&
                                item.is_recommended_for_user
                                ? "★ 相似曲風推薦"
                                : translateBadge(item.trust_metrics.trust_badge)}
                          </span>
                        </div>

                        <h3 className="text-sm font-bold text-white group-hover:text-emerald-300 transition line-clamp-1">
                          {item.title}
                        </h3>
                        <p className="text-xs text-slate-400 mt-0.5 line-clamp-1">
                          {item.release_year ? `${item.release_year} · ` : ""}
                          {item.artist_name} · {item.album_title}
                        </p>
                        {item.version_tag && item.version_tag !== "Official Studio Master" && (
                          <p className="text-[11px] text-emerald-300/80 mt-0.5 line-clamp-1">
                            {item.version_tag}
                          </p>
                        )}
                      </a>

                      <div className="mt-3 pt-2.5 border-t border-white/5 flex items-center justify-between gap-2">
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            flushPendingSearchHistory();
                            const nextTagQ = `#${item.subgenre || item.genre}`;
                            setSelectedBrowseArtistId(null);
                            setSelectedBrowseTag(null);
                            setSearchQuery(nextTagQ);
                            pendingSearchScrollTopRef.current = 0;
                            commitHistorySnapshot(
                              {
                                __crowdsonic: true,
                                view: "search",
                                q: nextTagQ,
                                isBrowseOpen: false,
                                browseTag: null,
                                artistId: null,
                                trackId: "",
                                searchScrollTop: 0,
                              },
                              "push"
                            );
                          }}
                          title="點擊依此 #標籤篩選"
                          className="truncate rounded-md bg-white/5 hover:bg-emerald-500/20 hover:text-emerald-300 px-2 py-0.5 text-[11px] text-slate-300 transition"
                        >
                          #{item.subgenre || item.genre}
                        </button>

                        {isAuthenticated && (
                          <div
                            className="shrink-0 flex items-center gap-1"
                            onClick={(e) => e.stopPropagation()}
                          >
                            <button
                              type="button"
                              disabled={votingTrackId === item.track_id}
                              onClick={() => handleCrowdVote(item.track_id, "upvote")}
                              title={isUpvoted ? "再次點擊可取消推薦" : "推薦此音源"}
                              className={`rounded-lg px-2 py-1 text-[11px] font-semibold border transition ${isUpvoted
                                ? "bg-emerald-400 text-slate-950 border-emerald-300 hover:bg-emerald-300"
                                : "bg-white/5 hover:bg-emerald-500/20 text-slate-300 border-white/10"
                                }`}
                            >
                              ▲
                            </button>
                            <button
                              type="button"
                              disabled={votingTrackId === item.track_id}
                              onClick={() => handleCrowdVote(item.track_id, "downvote")}
                              title={isDownvoted ? "再次點擊可取消不喜歡" : "回報非官方或錯誤音源"}
                              className={`rounded-lg px-2 py-1 text-[11px] font-semibold border transition ${isDownvoted
                                ? "bg-rose-500 text-white border-rose-400 hover:bg-rose-400"
                                : "bg-white/5 hover:bg-rose-500/20 text-slate-400 border-white/10"
                                }`}
                            >
                              ▼
                            </button>
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </main>
      )}

      {/* 畫面 2：Linkfire 沉浸式卡片頁 + 右側保持敞開相似音樂推薦資訊欄 */}
      {currentView === "linkfire" && (
        <main className="relative z-10 h-[calc(100vh-61px)] flex flex-col lg:flex-row overflow-y-auto lg:overflow-hidden">
          {/* 左／中主視覺區：音樂卡片（含一鍵加入單曲與後台資料庫檢索一鍵加入整張專輯） */}
          <div
            ref={linkfireScrollRef}
            className="flex-1 lg:overflow-y-auto px-4 py-6 flex flex-col items-center"
          >
            {linkfireCard && !cardLoading ? (
              <LinkfireCard
                key={linkfireCard.track_id}
                card={linkfireCard}
                apiBaseUrl={API_BASE_URL}
                isAuthenticated={isAuthenticated}
                connectedPlatforms={{
                  spotify: platformStatus.spotify.connected,
                  google: platformStatus.google.connected,
                }}
                currentVote={userVotes[linkfireCard.track_id] || null}
                onCrowdVote={isAuthenticated ? handleCrowdVote : undefined}
                onVoteSubmitted={() => {
                  fetchUserLibrary();
                }}
                onRequireAuth={(msg) => {
                  openGuestAuthPrompt(msg);
                }}
                onRequestConnectPlatform={() => {
                  setAuthPromptNotice(null);
                  setIsAuthModalOpen(true);
                  refreshProfileConnections();
                }}
              />
            ) : (
              <div className="my-auto rounded-3xl border border-white/10 bg-slate-900/60 p-10 text-center text-sm text-slate-300">
                正在載入所選音樂 Card...
              </div>
            )}
          </div>

          {/* 右側常駐敞開資訊欄：相似音樂推薦（同張專輯 / 同一藝人 / 同風格精選） */}
          <aside className="w-full lg:w-[400px] xl:w-[440px] shrink-0 border-t lg:border-t-0 lg:border-l border-white/15 bg-slate-950/80 backdrop-blur-2xl flex flex-col lg:h-full">
            <div className="flex items-center justify-between px-5 py-4 border-b border-white/10">
              <h2 className="text-sm font-bold text-white tracking-wide">相似音樂推薦</h2>
              <span className="truncate rounded-full bg-emerald-500/15 border border-emerald-500/30 px-2.5 py-0.5 text-[11px] text-emerald-300">
                {recommendations.seed_track?.subgenre || linkfireCard?.subgenre || "風格鎖定"}
              </span>
            </div>

            <div className="px-4 pt-3.5 pb-2 border-b border-white/5">
              <div className="grid grid-cols-3 gap-1.5 rounded-xl bg-slate-900 p-1 border border-white/10">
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
                      className={`rounded-lg py-2 px-2 text-center transition ${active
                        ? "bg-emerald-400 text-slate-950 font-bold shadow"
                        : "text-slate-300 hover:bg-white/5"
                        }`}
                    >
                      <div className="text-xs">{t.label}</div>
                      <div className="text-[10px] opacity-75">
                        {recLoading ? "計算中..." : `${count} 首推薦`}
                      </div>
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="flex-1 lg:overflow-y-auto px-4 py-3 space-y-3">
              {recLoading && currentTierItems.length === 0 ? (
                <div className="rounded-2xl border border-white/10 bg-slate-900/50 p-6 text-center text-xs text-slate-400">
                  正在為您載入相似推薦曲目...
                </div>
              ) : currentTierItems.length === 0 ? (
                <div className="rounded-2xl border border-white/10 bg-slate-900/50 p-6 text-center text-xs text-slate-400">
                  此分類目前沒有更多未聽曲目，請切換至上方其他推薦分類！
                </div>
              ) : (
                currentTierItems.map((rec) => (
                  <a
                    key={rec.track_id}
                    href={`/?track=${encodeURIComponent(rec.track_id)}`}
                    onMouseEnter={() => prefetchTrackCard(rec.track_id)}
                    onClick={(e) => {
                      if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
                      e.preventDefault();
                      handleSelectTrackToLinkfire(rec.track_id, rec);
                    }}
                    className="cursor-pointer rounded-2xl border border-white/10 bg-slate-900/75 hover:bg-slate-900 hover:border-emerald-400/50 p-3.5 transition flex flex-col justify-between group shadow-lg focus:outline-none"
                  >
                    <div className="flex items-start gap-3">
                      <div className="relative h-14 w-14 shrink-0 overflow-hidden rounded-xl bg-slate-800 border border-white/10 shadow">
                        {rec.cover_url ? (
                          <img
                            src={rec.cover_url}
                            alt={rec.title}
                            className="h-full w-full object-cover group-hover:scale-105 transition duration-300"
                          />
                        ) : (
                          <div className="flex h-full w-full items-center justify-center text-lg">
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
                  </a>
                ))
              )}
            </div>
          </aside>
        </main>
      )}

      {/* =====================================================================
          會員登入 / 註冊與串流平台綁定介面 (Modal)
          - 未登入時預設為「訪客模式」（僅提供查詢、選擇歌曲、於串流平台開啟歌曲等基本功能）
          - 點擊加入播放清單等會員功能時，明確提示需先登入或註冊帳號
          - 登入會員後支援切換本機已登入帳號、綁定串流平台，或登出返回訪客模式
      ===================================================================== */}
      {isAuthModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 backdrop-blur-md p-4">
          <div className="w-full max-w-md max-h-[90vh] overflow-y-auto rounded-3xl border border-white/15 bg-slate-950 p-6 shadow-2xl">
            <div className="flex items-center justify-between mb-4">
              <div>
                <h2 className="text-lg font-bold text-white">
                  {isAuthenticated ? "帳號管理與串流平台連結" : "登入或註冊會員帳號"}
                </h2>
                <p className="text-xs text-slate-400">
                  {isAuthenticated
                    ? "連結 Spotify 或 YouTube Music 後即可一鍵將歌曲收藏至個人歌單"
                    : "登入或註冊後即可綁定串流平台，並將喜愛歌曲一鍵加入播放清單"}
                </p>
              </div>
              <button
                type="button"
                onClick={() => {
                  setIsAuthModalOpen(false);
                  setIsAccountSwitcherOpen(false);
                  resetDeleteModeState();
                  setAuthPromptNotice(null);
                }}
                className="h-8 w-8 rounded-full bg-white/10 hover:bg-white/20 text-slate-300 flex items-center justify-center text-sm"
              >
                ✕
              </button>
            </div>

            {authPromptNotice && !isAuthenticated && (
              <div className="mb-4 rounded-2xl border border-amber-400/40 bg-amber-950/50 px-3.5 py-2.5 text-xs text-amber-200 leading-relaxed">
                {authPromptNotice}
              </div>
            )}

            {/* 目前使用身分 + 切換帳號 / 登出返回訪客模式 */}
            <div className="rounded-2xl border border-emerald-500/25 bg-emerald-950/20 p-3.5 mb-4">
              <div className="flex items-center justify-between gap-2">
                <div className="min-w-0">
                  <div className="text-[11px] text-emerald-300 font-medium">目前使用身分</div>
                  <div className="text-sm font-bold text-white truncate">
                    {isAuthenticated && currentUser ? currentUser.username : "訪客模式"}
                  </div>
                  <div className="text-[11px] text-slate-400 truncate">
                    {isAuthenticated && currentUser
                      ? currentUser.email
                      : "僅使用基本功能：查詢、選擇歌曲、於串流平台開啟歌曲"}
                  </div>
                </div>
                {(isAuthenticated || knownAccounts.length > 0) && (
                  <button
                    type="button"
                    onClick={() => {
                      resetDeleteModeState();
                      setIsAccountSwitcherOpen((prev) => !prev);
                    }}
                    className="shrink-0 rounded-xl bg-white/10 hover:bg-white/15 px-3 py-1.5 text-xs font-medium text-slate-200 transition"
                  >
                    切換帳號 {isAccountSwitcherOpen ? "▲" : "▼"}
                  </button>
                )}
              </div>

              {isAccountSwitcherOpen && (
                <div className="mt-3 pt-3 border-t border-white/10 space-y-1.5">
                  {knownAccounts.map((acc) => {
                    const isCurrent = isAuthenticated && currentUser?.email === acc.email;
                    const isSelectedForDelete =
                      isAccountDeleteMode && targetDeleteAccount?.email === acc.email;
                    return (
                      <button
                        key={acc.email}
                        type="button"
                        onClick={() => {
                          if (isAccountDeleteMode) {
                            setTargetDeleteAccount(acc);
                            setDeleteUsernameInput("");
                            setDeleteAccountError(null);
                          } else {
                            handleSwitchToAccount(acc);
                          }
                        }}
                        className={`w-full flex items-center justify-between rounded-xl px-3 py-2 text-left text-xs transition ${
                          isAccountDeleteMode
                            ? isSelectedForDelete
                              ? "bg-rose-500/20 border border-rose-400/50 text-white"
                              : "bg-white/5 hover:bg-rose-500/10 border border-rose-500/25 text-slate-200"
                            : isCurrent
                              ? "bg-emerald-500/20 border border-emerald-400/40 text-white"
                              : "bg-white/5 hover:bg-white/10 border border-transparent text-slate-300"
                        }`}
                      >
                        <div className="min-w-0 pr-2">
                          <div className="font-semibold truncate">{acc.username}</div>
                          <div className="text-[11px] text-slate-400 truncate">{acc.email}</div>
                        </div>
                        {isAccountDeleteMode ? (
                          <span
                            title={`刪除帳號 ${acc.username}`}
                            className="shrink-0 flex h-6 w-6 items-center justify-center rounded-full border border-rose-400/50 bg-rose-500/20 text-sm font-bold leading-none text-rose-300"
                          >
                            -
                          </span>
                        ) : (
                          <span
                            className={`shrink-0 text-[11px] font-semibold ${
                              acc.sessionExpired ? "text-amber-300" : "text-emerald-300"
                            }`}
                          >
                            {acc.sessionExpired
                              ? "需重新登入"
                              : isCurrent
                                ? "使用中"
                                : "切換"}
                          </span>
                        )}
                      </button>
                    );
                  })}

                  {isAccountDeleteMode && targetDeleteAccount && (
                    <form
                      onSubmit={(e) => {
                        e.preventDefault();
                        handleDeleteTargetAccount();
                      }}
                      className="rounded-xl border border-rose-500/40 bg-rose-950/40 p-3 space-y-2"
                    >
                      <div className="text-xs font-medium text-rose-200 leading-relaxed">
                        請輸入{" "}
                        <span className="font-bold text-white select-all">
                          {targetDeleteAccount.username}
                        </span>{" "}
                        刪除帳號
                      </div>
                      <input
                        type="text"
                        value={deleteUsernameInput}
                        onChange={(e) => {
                          setDeleteUsernameInput(e.target.value);
                          if (deleteAccountError) setDeleteAccountError(null);
                        }}
                        placeholder={targetDeleteAccount.username}
                        autoComplete="off"
                        className="w-full rounded-lg border border-rose-400/35 bg-slate-950/80 px-3 py-1.5 text-xs text-white placeholder:text-slate-500 focus:border-rose-400 focus:outline-none"
                      />
                      {deleteAccountError && (
                        <div className="rounded-lg border border-rose-400/40 bg-rose-950/70 px-2.5 py-1.5 text-[11px] text-rose-200">
                          {deleteAccountError}
                        </div>
                      )}
                      <div className="flex gap-2">
                        <button
                          type="submit"
                          disabled={
                            deleteAccountLoading ||
                            deleteUsernameInput !== targetDeleteAccount.username
                          }
                          className="flex-1 rounded-lg bg-rose-600 hover:bg-rose-500 disabled:opacity-40 disabled:cursor-not-allowed px-3 py-1.5 text-xs font-bold text-white transition"
                        >
                          {deleteAccountLoading ? "刪除中..." : "確認刪除"}
                        </button>
                        <button
                          type="button"
                          disabled={deleteAccountLoading}
                          onClick={() => {
                            setTargetDeleteAccount(null);
                            setDeleteUsernameInput("");
                            setDeleteAccountError(null);
                          }}
                          className="flex-1 rounded-lg border border-white/15 bg-white/10 hover:bg-white/15 disabled:opacity-50 px-3 py-1.5 text-xs font-medium text-slate-200 transition"
                        >
                          取消
                        </button>
                      </div>
                    </form>
                  )}

                  <button
                    type="button"
                    onClick={() => {
                      setShowAddAccountAuth(true);
                      setIsAccountSwitcherOpen(false);
                      resetDeleteModeState();
                      setAuthError(null);
                    }}
                    className="w-full flex items-center justify-center gap-1.5 rounded-xl border border-dashed border-white/20 bg-white/5 hover:bg-white/10 px-3 py-2 text-xs font-semibold text-emerald-300 transition"
                  >
                    <span>+ 新增帳號</span>
                  </button>

                  {knownAccounts.length > 0 && (
                    <button
                      type="button"
                      onClick={() => {
                        if (isAccountDeleteMode) {
                          resetDeleteModeState();
                        } else {
                          setIsAccountDeleteMode(true);
                          setTargetDeleteAccount(null);
                          setDeleteUsernameInput("");
                          setDeleteAccountError(null);
                        }
                      }}
                      className={`w-full flex items-center justify-center gap-1.5 rounded-xl border px-3 py-2 text-xs font-semibold transition ${
                        isAccountDeleteMode
                          ? "border-rose-400/50 bg-rose-500/20 text-rose-200 hover:bg-rose-500/25"
                          : "border-rose-500/30 bg-rose-500/10 hover:bg-rose-500/20 text-rose-300"
                      }`}
                    >
                      <span>{isAccountDeleteMode ? "取消刪除模式" : "刪除帳號"}</span>
                    </button>
                  )}

                  {isAuthenticated && (
                    <button
                      type="button"
                      onClick={handleLogoutToGuestMode}
                      className="w-full flex items-center justify-center rounded-xl border border-white/10 bg-white/[0.03] hover:bg-white/10 px-3 py-2 text-xs font-medium text-slate-300 transition"
                    >
                      登出並返回訪客模式
                    </button>
                  )}
                </div>
              )}
            </div>

            {/* 已登入會員時顯示串流平台 OAuth 綁定按鈕 */}
            {isAuthenticated && (
              <div className="space-y-2.5 mb-4">
                <div className="text-xs font-semibold text-slate-300">
                  串流平台授權綁定（免填寫 API 金鑰）
                </div>
                <PlatformConnectButton
                  platform="spotify"
                  apiBaseUrl={API_BASE_URL}
                  isAuthenticated={isAuthenticated}
                  connected={platformStatus.spotify.connected}
                  displayName={platformStatus.spotify.display_name}
                  expiredMessage={platformStatus.spotify.expired_message}
                  onConnectionChange={refreshProfileConnections}
                  onAuthExpired={() =>
                    promptReloginForExpiredAccount(currentUser?.email, currentUser?.username)
                  }
                />
                <PlatformConnectButton
                  platform="google"
                  apiBaseUrl={API_BASE_URL}
                  isAuthenticated={isAuthenticated}
                  connected={platformStatus.google.connected}
                  displayName={platformStatus.google.display_name}
                  expiredMessage={platformStatus.google.expired_message}
                  onConnectionChange={refreshProfileConnections}
                  onAuthExpired={() =>
                    promptReloginForExpiredAccount(currentUser?.email, currentUser?.username)
                  }
                />
              </div>
            )}

            {/* 會員登入 / 註冊新帳號功能（訪客模式下直接顯示；會員登入後自動隱藏，點選「+ 新增帳號」時展開） */}
            {shouldShowAuthForms && (
              <div className={isAuthenticated ? "border-t border-white/10 pt-4" : ""}>
                <div className="flex gap-2 mb-3">
                  <button
                    type="button"
                    onClick={() => {
                      setAuthTab("login");
                      setAuthError(null);
                    }}
                    className={`flex-1 rounded-xl py-2 text-xs font-semibold transition ${authTab === "login"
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
                    className={`flex-1 rounded-xl py-2 text-xs font-semibold transition ${authTab === "register"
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

                {!isAuthenticated && (
                  <p className="mt-3 text-[11px] text-center text-slate-400 leading-relaxed">
                    登入或註冊成功後，即可立即連結 Spotify / YouTube Music 並一鍵收藏歌曲至播放清單。
                  </p>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
