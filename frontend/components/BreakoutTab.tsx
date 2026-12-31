"use client";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { Btn, Card, Stat } from "@/components/ui";

type Conds = { vwap: boolean; breakout: boolean; volume: boolean; candle: boolean };
type Checks = {
  time_ok?: boolean; alerts_today?: number; ltp?: number; spot?: number | null; note?: string;
  vwap?: number | null; box_high?: number; box_low?: number; box_range?: number; or_high?: number; or_low?: number;
  vol_x?: number; candle_pos?: number; compressed?: boolean; cooldown?: boolean; ce?: Conds; pe?: Conds;
};
type Alert = {
  ts: string; side: "CE" | "PE"; strike: number; spot: number; vol_x: number; text: string; symbol?: string | null;
  entry_px?: number | null; result?: string | null; result_pts?: number | null; result_at?: string | null;
  est?: boolean; best?: number; worst?: number; test?: boolean;
};
type Br = { checks: Checks; cfg: Record<string, number>; alerts: Alert[]; history: Alert[]; simulated: boolean };

const hhmm = (t: string) => t.slice(11, 19);
const Tick = ({ ok }: { ok?: boolean }) => <span className={ok ? "text-up" : "text-mute"}>{ok ? "✓" : "✗"}</span>;

function Result({ a }: { a: Alert }) {
  if (a.test) return <span className="text-mute">test</span>;
  if (!a.result) return <span className="text-warn">following…</span>;
  const tone = a.result === "target" ? "text-up" : a.result === "stop" ? "text-down" : (a.result_pts ?? 0) >= 0 ? "text-up" : "text-down";
  return <span className={tone}>{a.result} {(a.result_pts ?? 0) > 0 ? "+" : ""}{a.result_pts?.toFixed(1)}{a.est ? "*" : ""}</span>;
}

export function BreakoutTab() {
  const [d, setD] = useState<Br | null>(null);
  const [err, setErr] = useState("");
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  const load = useCallback(() => {
    api<Br>("/api/breakout").then((r) => { setD(r); setErr(""); }).catch((e) => setErr((e as Error).message));
  }, []);
  useEffect(() => { load(); const t = setInterval(load, 1000); return () => clearInterval(t); }, [load]);

  const buy = async (a: Alert) => {
    setBusy(true); setMsg("");
    try { await api("/api/breakout/buy", { side: a.side, strike: a.strike }); setMsg(`Paper bought ${a.strike} ${a.side}`); }
    catch (e) { setMsg((e as Error).message); }
    setBusy(false);
  };

  const test = async (side: "CE" | "PE") => {
    setMsg("");
    try {
      const r = await api<{ pushed_to: number }>(`/api/breakout/test/${side}`, {});
      setMsg(`Test ${side} signal sent – ${r.pushed_to} phone(s) alerted`); load();
    } catch (e) { setMsg((e as Error).message); }
  };

  if (!d) return <p className="p-10 text-center text-mute">{err || "Loading…"}</p>;
  const c = d.checks;
  const latest = d.alerts[0];
  const fresh = latest && Date.now() - new Date(latest.ts).getTime() < 3 * 60_000;
  const today = new Date().toLocaleDateString("en-CA");
  const past = d.history.filter((h) => h.ts.slice(0, 10) !== today);
  const settled = [...d.alerts.filter((a) => a.result && !a.test), ...past];
  const tot = settled.reduce((s, a) => s + (a.result_pts ?? 0), 0);
  const wins = settled.filter((a) => (a.result_pts ?? 0) > 0).length;

  return (
    <>
      {fresh && (
        <Card title="⚡ Signal" right={<span className="text-xs text-mute">{hhmm(latest.ts)}</span>}>
          <p className={`font-mono text-sm font-semibold ${latest.side === "CE" ? "text-up" : "text-down"}`}>{latest.text}</p>
          <div className="mt-2 flex justify-between text-xs text-mute">
            <span>{latest.symbol ?? "contract not found"}{latest.entry_px ? ` @ ${latest.entry_px}` : ""}</span>
            <Result a={latest} />
          </div>
          {!latest.result && !latest.test && (
            <div className="mt-3"><Btn onClick={() => buy(latest)} disabled={busy}>{busy ? "Buying…" : `Paper BUY ${latest.strike} ${latest.side}`}</Btn></div>
          )}
          {msg && <p className="mt-2 text-xs text-mute">{msg}</p>}
        </Card>
      )}

      <Card title="Breakout scanner" right={<span className="text-xs text-mute">NIFTY futures · 1-min</span>}>
        <div className="grid grid-cols-3 gap-3">
          <Stat label="Window" value={c.time_ok ? "open" : "closed"} className={c.time_ok ? "text-up" : "text-mute"} />
          <Stat label="Alerts today" value={`${c.alerts_today ?? 0} / ${d.cfg.max_per_day}`} />
          <Stat label="Lock (3 min)" value={c.cooldown ? "on" : "off"} className={c.cooldown ? "text-warn" : ""} />
        </div>
        <p className="mt-2 text-xs text-mute">Signals only 9:20–10:45 and 1:45–3:10. Alerts come to your phone too.</p>
        {d.simulated && <p className="mt-1 text-xs text-warn">Practice prices – log in to Kite for real signals.</p>}
        {c.note && <p className="mt-1 text-xs text-mute">{c.note}</p>}
        <div className="mt-3 grid grid-cols-2 gap-2">
          <button onClick={() => test("CE")} className="rounded-lg border border-line py-2 text-xs">Send test CE signal</button>
          <button onClick={() => test("PE")} className="rounded-lg border border-line py-2 text-xs">Send test PE signal</button>
        </div>
        {msg && !fresh && <p className="mt-2 text-xs text-mute">{msg}</p>}
      </Card>

      {c.ce && c.pe && (
        <Card title="Live conditions">
          <div className="grid grid-cols-[1fr_auto_auto] gap-x-6 gap-y-1.5 text-sm">
            <span className="text-xs uppercase text-mute">Rule</span><span className="text-xs text-up">CE</span><span className="text-xs text-down">PE</span>
            <span>Price vs VWAP {c.vwap?.toFixed(1)}</span><Tick ok={c.ce.vwap} /><Tick ok={c.pe.vwap} />
            <span>Break 5-candle {c.box_high?.toFixed(0)}/{c.box_low?.toFixed(0)} + 9:20 range</span><Tick ok={c.ce.breakout} /><Tick ok={c.pe.breakout} />
            <span>Volume {c.vol_x?.toFixed(1)}× (need {d.cfg.vol_mult}×)</span><Tick ok={c.ce.volume} /><Tick ok={c.pe.volume} />
            <span>Candle strength ({Math.round((c.candle_pos ?? 0) * 100)}% of range)</span><Tick ok={c.ce.candle} /><Tick ok={c.pe.candle} />
            <span>Compression {c.box_range?.toFixed(0)} pts (≤ {d.cfg.max_box})</span><Tick ok={c.compressed} /><Tick ok={c.compressed} />
          </div>
          <div className="mt-3 grid grid-cols-3 gap-3">
            <Stat label="Futures" value={c.ltp?.toFixed(1) ?? "—"} />
            <Stat label="9:20 high" value={c.or_high?.toFixed(1) ?? "—"} />
            <Stat label="9:20 low" value={c.or_low?.toFixed(1) ?? "—"} />
          </div>
        </Card>
      )}

      <Card title="Today's alerts">
        {d.alerts.length === 0 ? <p className="text-sm text-mute">None yet.</p> : d.alerts.map((a) => (
          <div key={a.ts} className="flex items-center justify-between border-b border-line py-2 text-sm last:border-0">
            <span className="font-mono text-xs text-mute">{hhmm(a.ts)}</span>
            <span className={`font-mono ${a.side === "CE" ? "text-up" : "text-down"}`}>{a.strike} {a.side}</span>
            <span className="font-mono text-xs text-mute">{a.vol_x.toFixed(1)}×</span>
            <span className="font-mono text-xs"><Result a={a} /></span>
          </div>
        ))}
      </Card>

      <Card title="How the alerts did (30 days)">
        {settled.length === 0 ? <p className="text-sm text-mute">Results appear here 2 minutes after each alert.</p> : (
          <>
            <div className="grid grid-cols-3 gap-3">
              <Stat label="Alerts" value={String(settled.length)} />
              <Stat label="Won" value={`${Math.round((100 * wins) / settled.length)}%`} />
              <Stat label="Total option pts" value={`${tot > 0 ? "+" : ""}${tot.toFixed(1)}`} className={tot >= 0 ? "text-up" : "text-down"} />
            </div>
            {past.slice(0, 20).map((a) => (
              <div key={a.ts} className="flex justify-between border-b border-line py-1.5 text-xs last:border-0">
                <span className="font-mono text-mute">{a.ts.slice(5, 10)} {a.ts.slice(11, 16)}</span>
                <span className="font-mono">{a.strike} {a.side}</span>
                <span className="font-mono"><Result a={a} /></span>
              </div>
            ))}
          </>
        )}
        <p className="mt-2 text-xs text-mute">Each alert is followed for 2 minutes: +14 or −8 on the option, whichever comes first. * = estimated from futures (no option price).</p>
      </Card>
    </>
  );
}
