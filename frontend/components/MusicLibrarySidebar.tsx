"use client";

import React, { useState } from "react";

export interface LibraryTrackItem {
  track_id: string;
  title: string;
  artist_name: string;
  album_title: string;
  genre: string;
  subgenre: string;
  duration_seconds: number;
  chorus_start_sec: number;
  cover_url?: string;
}

export interface MusicLibrarySidebarProps {
  isOpen: boolean;
  onClose: () => void;
  username?: string | null;
  activeTrackId?: string;
  viewHistory: LibraryTrackItem[];
  likedTracks: LibraryTrackItem[];
  onSelectTrack: (track: LibraryTrackItem) => void;
  onClearHistory?: () => void;
}

export const MusicLibrarySidebar: React.FC<MusicLibrarySidebarProps> = ({
  isOpen,
  onClose,
  username,
  activeTrackId,
  viewHistory,
  likedTracks,
  onSelectTrack,
  onClearHistory,
}) => {
  const [activeTab, setActiveTab] = useState<"history" | "liked">("history");

  const listItems = activeTab === "history" ? viewHistory : likedTracks;

  return (
    <>
      {isOpen && (
        <div
          onClick={onClose}
          className="fixed inset-0 z-40 bg-black/55 backdrop-blur-sm transition-opacity"
        />
      )}

      <aside
        className={`fixed inset-y-0 left-0 z-50 w-80 max-w-[86vw] border-r border-white/15 bg-slate-950/95 backdrop-blur-2xl shadow-2xl flex flex-col transition-transform duration-300 ease-out ${
          isOpen ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        {/* 頂部標題區（無小圖示） */}
        <div className="flex items-center justify-between px-5 py-4 border-b border-white/10">
          <div className="min-w-0">
            <h2 className="text-sm font-bold text-white tracking-wide">個人音樂櫃</h2>
            <p className="text-[11px] text-slate-400 truncate mt-0.5">
              {username ? `${username} · 已同步紀錄` : "訪客模式"}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg bg-white/5 hover:bg-white/15 px-2.5 py-1 text-xs text-slate-300 transition"
          >
            關閉
          </button>
        </div>

        {/* 雙分頁切換：歷史閱覽 / 喜歡的音樂（無小圖示） */}
        <div className="px-4 pt-3.5 pb-2">
          <div className="grid grid-cols-2 gap-1.5 rounded-xl bg-slate-900 p-1 border border-white/10">
            <button
              type="button"
              onClick={() => setActiveTab("history")}
              className={`rounded-lg py-2 px-2 text-xs transition ${
                activeTab === "history"
                  ? "bg-emerald-400 text-slate-950 font-bold shadow"
                  : "text-slate-300 hover:bg-white/5"
              }`}
            >
              歷史閱覽 ({viewHistory.length})
            </button>
            <button
              type="button"
              onClick={() => setActiveTab("liked")}
              className={`rounded-lg py-2 px-2 text-xs transition ${
                activeTab === "liked"
                  ? "bg-emerald-400 text-slate-950 font-bold shadow"
                  : "text-slate-300 hover:bg-white/5"
              }`}
            >
              喜歡的音樂 ({likedTracks.length})
            </button>
          </div>
        </div>

        {/* 條列式清單（歌名 — 歌手，無任何小圖示） */}
        <div className="flex-1 overflow-y-auto px-3 py-2">
          {listItems.length === 0 ? (
            <div className="py-12 px-4 text-center text-xs text-slate-500">
              {activeTab === "history"
                ? "尚無歷史閱覽紀錄，點擊任一曲目進入音樂卡片後將自動記錄。"
                : "尚無喜歡的音樂，點擊曲目的推薦按鈕即可加入收藏。"}
            </div>
          ) : (
            <ul className="divide-y divide-white/5">
              {listItems.map((item) => {
                const isActive = activeTrackId === item.track_id;
                return (
                  <li key={`${activeTab}-${item.track_id}`}>
                    <a
                      href={`/?track=${encodeURIComponent(item.track_id)}`}
                      onClick={(e) => {
                        if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
                        e.preventDefault();
                        onSelectTrack(item);
                        onClose();
                      }}
                      className={`w-full text-left px-3 py-2.5 rounded-lg transition flex items-baseline justify-between gap-2 ${
                        isActive
                          ? "bg-emerald-500/15 text-emerald-300"
                          : "hover:bg-white/5 text-slate-100"
                      }`}
                    >
                      <span
                        className={`text-xs font-semibold truncate ${
                          isActive ? "text-emerald-300" : "text-white"
                        }`}
                      >
                        {item.title}
                      </span>
                      <span className="shrink-0 max-w-[45%] text-[11px] text-slate-400 truncate">
                        — {item.artist_name}
                      </span>
                    </a>
                  </li>
                );
              })}
            </ul>
          )}
        </div>

        {/* 底部資訊與清除歷史按鈕 */}
        <div className="px-4 py-3 border-t border-white/10 flex items-center justify-between text-[11px] text-slate-400">
          <span>點選曲目立即切換至音樂卡片</span>
          {activeTab === "history" && viewHistory.length > 0 && onClearHistory && (
            <button
              type="button"
              onClick={onClearHistory}
              className="text-slate-300 hover:text-rose-400 underline underline-offset-2 transition"
            >
              清除紀錄
            </button>
          )}
        </div>
      </aside>
    </>
  );
};

export default MusicLibrarySidebar;
