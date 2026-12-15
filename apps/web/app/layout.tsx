import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "TradeDesk Agent · 外贸销售工作台",
  description: "企业内测版：OIDC 登录、人审报价、受控投递与可解释证据",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
