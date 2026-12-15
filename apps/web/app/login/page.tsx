"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";

type Identity = { alias: string; name: string; role: string; tenant: string };

export default function LoginPage() {
  const router = useRouter();
  const [identities, setIdentities] = useState<Identity[]>([]);
  const [demoAvailable, setDemoAvailable] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    fetch("/api/v1/demo/identities", { credentials: "include" })
      .then(async (r) => {
        if (!r.ok) return;
        const data = await r.json();
        if (Array.isArray(data.items) && data.items.length > 0) {
          setIdentities(data.items);
          setDemoAvailable(true);
        }
      })
      .catch(() => undefined);
  }, []);

  async function demoLogin(alias: string) {
    setBusy(true);
    setError("");
    try {
      const r = await fetch("/api/v1/demo/session", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ alias }),
      });
      if (!r.ok) {
        const data = await r.json().catch(() => ({}));
        setError(data.message || "登录失败");
        return;
      }
      router.replace("/workbench");
    } catch {
      setError("网络错误，请确认 API 已启动");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="login-wrap">
      <section className="login-card">
        <div className="brand">TradeDesk <span>Agent</span></div>
        <h1>登录销售工作台</h1>
        <p className="muted">
          生产/预发布环境使用企业单点登录（OIDC 授权码 + PKCE，HttpOnly 会话 Cookie）；演示环境提供本地测试身份。
        </p>
        {error && <div className="banner error">{error}</div>}
        <a className="btn primary block" href="/auth/login?next=/workbench">
          使用企业账号登录（OIDC）
        </a>
        {demoAvailable && (
          <div className="demo-box">
            <div className="demo-title">本地演示身份（仅隔离演示环境可用）</div>
            <div className="identity-grid">
              {identities.map((it) => (
                <button key={it.alias} className="btn ghost identity" disabled={busy} onClick={() => demoLogin(it.alias)}>
                  <strong>{it.alias}</strong>
                  <span>{it.name} · {it.role} · {it.tenant}</span>
                </button>
              ))}
            </div>
          </div>
        )}
        <p className="footnote">前端不接触邮箱、ERP 或模型密钥；所有金额与权限校验在 FastAPI 完成。</p>
      </section>
    </main>
  );
}
