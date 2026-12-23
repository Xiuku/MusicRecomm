"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";

export interface PlatformConnectButtonProps {
  platform: "spotify" | "google";
  apiBaseUrl: string;
  isAuthenticated: boolean;
  connected: boolean;
  displayName?: string | null;
  expiredMessage?: string | null;
  onConnectionChange: () => void;
  onAuthExpired?: () => void;
}

export const PlatformConnectButton: React.FC<PlatformConnectButtonProps> = ({
  platform,
  apiBaseUrl,
  isAuthenticated,
  connected,
  displayName,
  expiredMessage,
  onConnectionChange,
  onAuthExpired,
}) => {
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const trustedCallbackOriginRef = useRef<string>("");
  const isSpotify = platform === "spotify";
  const label = isSpotify ? "Spotify" : "YouTube Music (Google)";

  const getTrustedOrigins = useCallback((): Set<string> => {
    const origins = new Set<string>();
    if (typeof window !== "undefined" && window.location?.origin) {
      origins.add(window.location.origin);
    }
    try {
      const baseOrigin =
        typeof window !== "undefined"
          ? new URL(apiBaseUrl, window.location.origin).origin
          : new URL(apiBaseUrl).origin;
      if (baseOrigin) origins.add(baseOrigin);
    } catch {
      // ignore relative URL when window is unavailable during SSR
    }
    const envBackend = (process.env.NEXT_PUBLIC_BACKEND_ORIGIN || "").trim();
    if (envBackend) {
      try {
        origins.add(new URL(envBackend).origin);
      } catch {
        // ignore malformed optional env var
      }
    }
    if (trustedCallbackOriginRef.current) {
      origins.add(trustedCallbackOriginRef.current);
    }
    return origins;
  }, [apiBaseUrl]);

  useEffect(() => {
    setErrorMsg(null);
  }, [isAuthenticated, connected]);

  useEffect(() => {
    const handlePopupMessage = (event: MessageEvent) => {
      const trustedOrigins = getTrustedOrigins();
      if (!trustedOrigins.has(event.origin)) return;
      if (!event.data || event.data.platform !== platform) return;

      if (event.data.type === "CROWDSONIC_OAUTH_SUCCESS") {
        setLoading(false);
        setErrorMsg(null);
        onConnectionChange();
      } else if (event.data.type === "CROWDSONIC_OAUTH_ERROR") {
        setLoading(false);
        setErrorMsg(event.data.message || "串流平台授權未完成");
        onConnectionChange();
      }
    };
    window.addEventListener("message", handlePopupMessage);
    return () => window.removeEventListener("message", handlePopupMessage);
  }, [getTrustedOrigins, platform, onConnectionChange]);

  const handleConnect = async () => {
    setErrorMsg(null);
    if (!isAuthenticated) {
      setErrorMsg("此帳號登入時效已過期或尚未登入，請先於下方輸入密碼登入後再連結授權。");
      onAuthExpired?.();
      return;
    }

    // 必須在使用者點擊事件的同步堆疊內立即開啟視窗，避免非同步 fetch 後遭瀏覽器攔截彈出視窗
    const width = 520;
    const height = 640;
    const left = window.screenX + (window.outerWidth - width) / 2;
    const top = window.screenY + (window.outerHeight - height) / 2;
    const popup = window.open(
      "about:blank",
      `crowdsonic_oauth_${platform}`,
      `width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=yes`
    );
    if (popup) {
      try {
        popup.document.write(
          "<!DOCTYPE html><html><head><meta charset='utf-8'/><title>正在開啟授權頁面...</title></head><body style='background:#090A0F;color:#E2E8F0;font-family:-apple-system,BlinkMacSystemFont,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;font-size:14px;'>正在連線至串流平台授權頁面，請稍候...</body></html>"
        );
      } catch {
        // ignore cross-origin document write edge cases
      }
    }

    setLoading(true);
    try {
      const resp = await fetch(`${apiBaseUrl}/auth/${platform}/connect`, {
        credentials: "include",
      });

      if (resp.status === 401 || resp.status === 403) {
        popup?.close();
        setLoading(false);
        setErrorMsg("此帳號的登入憑證已過期，請於下方重新輸入密碼登入後即可連結平台。");
        onAuthExpired?.();
        return;
      }

      const data = await resp.json().catch(() => ({}));
      const authUrl = typeof data.authorization_url === "string" ? data.authorization_url : "";
      if (typeof data.callback_origin === "string" && data.callback_origin.startsWith("http")) {
        try {
          trustedCallbackOriginRef.current = new URL(data.callback_origin).origin;
        } catch {
          // ignore malformed origin
        }
      }
      const trustedOrigins = getTrustedOrigins();
      const isSafeAuthUrl =
        authUrl.startsWith("https://") ||
        authUrl.startsWith("/") ||
        Array.from(trustedOrigins).some((orig) => Boolean(orig) && authUrl.startsWith(orig));

      if (!resp.ok || !isSafeAuthUrl) {
        popup?.close();
        throw new Error(data.detail || "無法初始化 OAuth 授權流程");
      }

      if (popup && !popup.closed) {
        popup.location.href = authUrl;
        const timer = setInterval(() => {
          if (popup.closed) {
            clearInterval(timer);
            setLoading(false);
            onConnectionChange();
          }
        }, 800);
      } else {
        // 若瀏覽器強制封鎖所有彈出視窗，自動改為當前視窗導向授權（回呼後會自動導回前端）
        window.location.href = authUrl;
      }
    } catch (err: any) {
      popup?.close();
      console.error(`OAuth 綁定錯誤 (${platform}):`, err);
      setErrorMsg(err.message || "無法連線至授權伺服器，請確認後端服務運行中");
      setLoading(false);
    }
  };

  const handleDisconnect = async () => {
    if (!isAuthenticated) return;
    setLoading(true);
    try {
      await fetch(`${apiBaseUrl}/auth/${platform}/disconnect`, {
        method: "DELETE",
        credentials: "include",
      });
      onConnectionChange();
    } finally {
      setLoading(false);
    }
  };

  const activeNotice = errorMsg || (!connected ? expiredMessage : null);

  return (
    <div className="space-y-1.5">
      <div
        className={`flex items-center justify-between gap-3 rounded-xl border px-3.5 py-2.5 transition ${
          connected
            ? isSpotify
              ? "border-emerald-500/40 bg-emerald-950/25"
              : "border-rose-500/40 bg-rose-950/25"
            : "border-white/10 bg-slate-900/70"
        }`}
      >
        <div className="flex items-center gap-2.5 min-w-0">
          <span
            className={`shrink-0 h-2.5 w-2.5 rounded-full ${
              connected
                ? isSpotify
                  ? "bg-emerald-400 shadow-[0_0_8px_#34d399]"
                  : "bg-rose-500 shadow-[0_0_8px_#f43f5e]"
                : "bg-slate-600"
            }`}
          />
          <div className="min-w-0">
            <div className="text-xs font-semibold text-slate-100">{label}</div>
            <div className="text-[11px] text-slate-400 truncate">
              {connected
                ? `已綁定：${displayName || "已驗證帳號"}`
                : "免開發者金鑰 · App 內直接授權"}
            </div>
          </div>
        </div>

        {connected ? (
          <button
            type="button"
            onClick={handleDisconnect}
            disabled={loading}
            className="shrink-0 rounded-lg border border-white/15 bg-white/5 px-2.5 py-1 text-xs font-medium text-slate-300 hover:bg-white/10 transition"
          >
            {loading ? "處理中..." : "解除綁定"}
          </button>
        ) : (
          <button
            type="button"
            onClick={handleConnect}
            disabled={loading}
            className={`shrink-0 rounded-lg px-3 py-1.5 text-xs font-semibold text-slate-950 transition shadow ${
              isSpotify
                ? "bg-emerald-400 hover:bg-emerald-300"
                : "bg-rose-500 text-white hover:bg-rose-400"
            }`}
          >
            {loading ? "授權連結中..." : `連結 ${isSpotify ? "Spotify" : "YouTube"}`}
          </button>
        )}
      </div>

      {activeNotice && (
        <div className="rounded-lg border border-amber-500/35 bg-amber-950/40 px-3 py-1.5 text-[11px] text-amber-200 leading-relaxed">
          {activeNotice}
        </div>
      )}
    </div>
  );
};

export default PlatformConnectButton;
