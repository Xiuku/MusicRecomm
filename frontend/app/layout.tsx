import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "CrowdSonic · 群眾智慧 + LLM 音樂推薦與跨平台串流聚合系統",
  description:
    "階層式封閉漸進推薦、音訊串流消歧義、App 內無感綁定與 15 秒副歌試聽卡片。",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="zh-Hant">
      <body className="min-h-screen bg-[#07090E] text-slate-100 antialiased">
        {children}
      </body>
    </html>
  );
}
