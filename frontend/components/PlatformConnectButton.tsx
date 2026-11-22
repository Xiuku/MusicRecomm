"use client";

import React, { useEffect, useState } from "react";

export interface PlatformConnectButtonProps {
  platform: "spotify" | "google";
  apiBaseUrl: string;
  jwtToken: string | null;
  connected: boolean;
  displayName?: string | null;
  onConnectionChange: () => void;
}

export const PlatformConnectButton: React.FC<PlatformConnectButtonProps> = ({
  platform,
  apiBaseUrl,
  jwtToken,
  connected,
  displayName,
  onConnectionChange,
}) => {
  const [loading, setLoading] = useState(false);
  const isSpotify = platform === "spotify";
  const label = isSpotify ? "Spotify" : "YouTube Music (Google)";

  useEffect(() => {
    const handlePopupMessage = (event: MessageEvent) => {
      if (
        event.data &&
        event.data.type === "CROWDSONIC_OAUTH_SUCCESS" &&
        event.data.platform === platform
      ) {
        setLoading(false);
        onConnectionChange();
      }
    };
    window.addEventListener("message", handlePopupMessage);
    return () => window.removeEventListener("message", handlePopupMessage);
  }, [platform, onConnectionChange]);

  const handleConnect = async () => {
    if (!jwtToken) return;
    setLoading(true);
    try {
      const resp = await fetch(
        `${apiBaseUrl}/auth/${platform}/connect?token=${encodeURIComponent(jwtToken)}`,
        {
          headers: { Authorization: `Bearer ${jwtToken}` },
        }
      );
      if (!resp.ok) throw new Error("無法初始化 OAuth 授權流程");
      const data = await resp.json();

      const width = 520;
      const height = 640;
      const left = window.screenX + (window.outerWidth - width) / 2;
      const top = window.screenY + (window.outerHeight - height) / 2;

      const popup = window.open(
        data.authorization_url,
        `crowdsonic_oauth_${platform}`,
        `width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=yes`
      );

      const timer = setInterval(() => {
        if (!popup || popup.closed) {
          clearInterval(timer);
          setLoading(false);
          onConnectionChange();
        }
      }, 800);
    } catch (err) {
      console.error(`OAuth 綁定錯誤 (${platform}):`, err);
      setLoading(false);
    }
  };

  const handleDisconnect = async () => {
    if (!jwtToken) return;
    setLoading(true);
    try {
      await fetch(`${apiBaseUrl}/auth/${platform}/disconnect`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${jwtToken}` },
      });
      onConnectionChange();
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      className={`flex items-center justify-between gap-3 rounded-xl border px-3.5 py-2.5 transition ${
        connected
          ? isSpotify
            ? "border-emerald-500/40 bg-emerald-950/25"
            : "border-rose-500/40 bg-rose-950/25"
          : "border-white/10 bg-slate-900/70"
      }`}
    >
      <div className="flex items-center gap-2.5">
        <span
          className={`h-2.5 w-2.5 rounded-full ${
            connected
              ? isSpotify
                ? "bg-emerald-400 shadow-[0_0_8px_#34d399]"
                : "bg-rose-500 shadow-[0_0_8px_#f43f5e]"
              : "bg-slate-600"
          }`}
        />
        <div>
          <div className="text-xs font-semibold text-slate-100">{label}</div>
          <div className="text-[11px] text-slate-400">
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
          className="rounded-lg border border-white/15 bg-white/5 px-2.5 py-1 text-xs font-medium text-slate-300 hover:bg-white/10 transition"
        >
          {loading ? "處理中..." : "解除綁定"}
        </button>
      ) : (
        <button
          type="button"
          onClick={handleConnect}
          disabled={loading || !jwtToken}
          className={`rounded-lg px-3 py-1.5 text-xs font-semibold text-slate-950 transition shadow ${
            isSpotify
              ? "bg-emerald-400 hover:bg-emerald-300"
              : "bg-rose-500 text-white hover:bg-rose-400"
          }`}
        >
          {loading ? "授權連結中..." : `連結 ${isSpotify ? "Spotify" : "YouTube"}`}
        </button>
      )}
    </div>
  );
};

export default PlatformConnectButton;
