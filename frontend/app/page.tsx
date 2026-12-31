"use client";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { useEngineState } from "@/lib/useEngineState";
import { Badge, Btn, Dot } from "@/components/ui";
import { HomeTab, PositionTab, SettingsTab, SignalsTab, StatsTab } from "@/components/tabs";
import { BacktestTab } from "@/components/BacktestTab";
import { SellersTab } from "@/components/SellersTab";
import { BreakoutTab } from "@/components/BreakoutTab";

const TABS = [
  { id: "home", label: "Home", icon: "◉" },
  { id: "position", label: "Position", icon: "⇅" },
  { id: "signals", label: "Signals", icon: "⚡" },
  { id: "sellers", label: "Sellers", icon: "⚖" },
  { id: "breakout", label: "Breakout", icon: "🚀" },
  { id: "test", label: "Backtest", icon: "↺" },
  { id: "stats", label: "Stats", icon: "▤" },
  { id: "settings", label: "Settings", icon: "⚙" },
] as const;
type TabId = (typeof TABS)[number]["id"];

function Login({ onDone }: { onDone: () => void }) {
  const [pw, setPw] = useState("");
  const [err, setErr] = useState("");
  const submit = async (e: React.FormEvent) => {
    e.preventDefault(); setErr("");
    try { await api("/api/auth/login", { password: pw }); onDone(); } catch (x) { setErr((x as Error).message); }
  };
  return (
    <form onSubmit={submit} className="mx-auto flex min-h-[100dvh] max-w-sm flex-col justify-center gap-3 p-6">
      <h1 className="text-2xl font-bold">NIFTY Options Scalper</h1>
      <p className="text-sm text-mute">Buy-side NIFTY weekly options. Trading runs on your server, not on this phone.</p>
      <input type="password" autoFocus value={pw} onChange={(e) => setPw(e.target.value)} placeholder="PIN or password" autoComplete="current-password"
        className="rounded-xl border border-line bg-panel p-4 text-base" />
      <p className="text-xs text-mute">This phone stays logged in for 30 days.</p>
      {err && <p className="text-sm text-down">{err}</p>}
      <Btn big>Unlock</Btn>
    </form>
  );
}

export default function Page() {
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [tab, setTab] = useState<TabId>("home");
  const [toast, setToast] = useState("");
  const { state: s, connected, lastUpdate } = useEngineState(!!authed);

  useEffect(() => { api<{ authenticated: boolean }>("/api/auth/me").then((r) => setAuthed(r.authenticated)).catch(() => setAuthed(false)); }, []);
  useEffect(() => { if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {}); }, []);

  const act = useCallback(async (path: string, body?: unknown) => {
    try {
      const r = await api<{ ok?: boolean; remaining?: object }>(path, body ?? {});
      setToast(r && r.ok === false ? `Not fully done: ${JSON.stringify(r.remaining ?? r)}` : "Done");
    } catch (e) {
      if ((e as { status?: number }).status === 401) setAuthed(false);
      setToast((e as Error).message);
    }
    setTimeout(() => setToast(""), 3500);
  }, []);

  if (authed === null) return null;
  if (!authed) return <Login onDone={() => setAuthed(true)} />;

  const stale = Date.now() - lastUpdate > 8000;
  const live = s?.mode === "live";
  return (
    <div className={`mx-auto min-h-[100dvh] max-w-xl ${live ? "ring-2 ring-inset ring-down/60" : ""}`}>
      <header className="sticky top-0 z-40 border-b border-line bg-bg/90 px-4 pb-2 pt-[calc(env(safe-area-inset-top)+8px)] backdrop-blur">
        <div className="mb-1 text-center text-[11px] tracking-wide text-mute">Developed by Rajesh Mullapudi</div>
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Badge tone={live ? "down" : "accent"}>{live ? "LIVE" : "PAPER"}</Badge>
            <span className="text-xs text-mute">{s?.market_status ?? "…"}</span>
          </div>
          <div className="flex items-center gap-3 text-[11px] text-mute">
            <span className="flex items-center gap-1"><Dot ok={!!s?.broker.connected} />broker</span>
            <span className="flex items-center gap-1"><Dot ok={!!s?.feed_connected && !stale} />data</span>
            <span className="flex items-center gap-1"><Dot ok={connected} />link</span>
            <span className="font-mono">{s?.clock.slice(11, 19)}</span>
          </div>
        </div>
        {s?.kite && ["expired", "not_logged_in", "disconnected"].includes(s.kite.state) && (
          <button onClick={async () => { try { const { url } = await api<{ url: string }>("/api/kite/login"); location.href = url; } catch { /* shown in Settings */ } }}
            className="mt-2 block w-full rounded-lg bg-down/20 px-3 py-2 text-left text-xs font-semibold text-down">
            {s.kite.state === "disconnected" ? "⚠ Zerodha live prices disconnected – tap to log in again"
              : s.kite.state === "expired" ? "⚠ Zerodha login expired (6 AM) – tap to log in"
              : "⚠ Zerodha not logged in today – tap to log in"}
          </button>
        )}
        {s?.simulated_data && (
          <div className="mt-2 rounded-lg bg-warn/15 px-3 py-1.5 text-[11px] text-warn">
            SIMULATED market data (fast clock) – for testing the app only. Log in to Kite for real data.
          </div>
        )}
        {stale && <div className="mt-2 rounded-lg bg-down/15 px-3 py-1.5 text-[11px] text-down">No updates from server – reconnecting…</div>}
      </header>

      <main className="space-y-3 p-3 pb-28">
        {!s ? <p className="p-10 text-center text-mute">Connecting…</p>
          : tab === "home" ? <HomeTab s={s} act={act} />
          : tab === "position" ? <PositionTab s={s} act={act} />
          : tab === "signals" ? <SignalsTab s={s} />
          : tab === "sellers" ? <SellersTab />
          : tab === "breakout" ? <BreakoutTab />
          : tab === "test" ? <BacktestTab />
          : tab === "stats" ? <StatsTab s={s} />
          : <SettingsTab s={s} act={act} logout={async () => { await api("/api/auth/logout", {}).catch(() => {}); setAuthed(false); }} />}
      </main>

      {toast && <div className="fixed inset-x-4 bottom-24 z-50 mx-auto max-w-md rounded-xl bg-panel p-3 text-center text-sm shadow-lg ring-1 ring-line">{toast}</div>}

      <nav className="fixed inset-x-0 bottom-0 z-40 border-t border-line bg-bg/95 pb-[env(safe-area-inset-bottom)] backdrop-blur">
        <div className="mx-auto grid max-w-xl grid-cols-8">
          {TABS.map((t) => (
            <button key={t.id} onClick={() => setTab(t.id)}
              className={`flex flex-col items-center gap-0.5 py-2.5 text-[10px] ${tab === t.id ? "text-accent" : "text-mute"}`}>
              <span className="text-lg leading-none">{t.icon}</span>
              {t.label}
              {t.id === "position" && s?.position && <span className="absolute mt-0.5 ml-6 h-1.5 w-1.5 rounded-full bg-up" />}
            </button>
          ))}
        </div>
      </nav>
    </div>
  );
}
