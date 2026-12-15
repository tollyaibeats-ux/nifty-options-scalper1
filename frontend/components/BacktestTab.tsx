"use client";
import { useCallback, useEffect, useState } from "react";
import { api, inr, Metrics, pct, pnlColor } from "@/lib/api";
import { Badge, Btn, Card, Stat } from "./ui";

type Status = {
  status: "idle" | "running" | "done" | "error" | "cancelled"; phase: string; progress: number; error: string;
  started: string | null; finished: string | null; kite_ready: boolean; has_saved_data: boolean;
};
type Eq = { date: string; equity: number }[];
type StratRes = {
  name: string; group: string; full: Metrics; rejections: Record<string, number>; equity_oos: Eq;
  walk_forward: { oos_metrics: Metrics; eligible_for_forward_test: boolean; gate_failures: string[]; folds: unknown[] };
};
type CompareRow = {
  key: string; name: string; trades: number; win_rate?: number; profit_factor?: number | null; net_total?: number;
  per_month: number; avg_win?: number; avg_loss?: number; max_drawdown?: number; max_consecutive_losses?: number;
  losing_months: number; exit_reasons?: Record<string, number>; monthly?: Record<string, number>;
};
type Report = {
  available: boolean; generated?: string; synthetic?: boolean; mode?: string; compare?: CompareRow[];
  data?: { source: string; underlying: string; from: string; to: string; trading_days: number; iv: string };
  settings?: { strategies?: string[]; lots?: number; trades_per_day?: number; target_mode: string; target_rr: number; target_amount?: number; regime_filter: boolean; max_loss_per_trade: number; train_days: number; test_days: number };
  premium_model?: string;
  combined?: { metrics: Metrics; equity: Eq; rejections: Record<string, number> };
  strategies?: Record<string, StratRes>;
};

function Chips<T extends string | number>({ value, set, options }: { value: T; set: (v: T) => void; options: [T, string][] }) {
  return (
    <div className="flex flex-wrap gap-2">
      {options.map(([v, label]) => (
        <button key={String(v)} onClick={() => set(v)}
          className={`rounded-full px-3 py-1.5 text-sm ${value === v ? "bg-accent text-white" : "bg-line text-mute"}`}>{label}</button>
      ))}
    </div>
  );
}

export function EquityChart({ data, height = 120 }: { data: Eq; height?: number }) {
  if (!data || data.length < 2) return <p className="text-xs text-mute">Not enough trades for a curve.</p>;
  const ys = data.map((d) => d.equity);
  const min = Math.min(0, ...ys), max = Math.max(0, ...ys);
  const w = 320, h = height, pad = 4;
  const x = (i: number) => pad + (i / (data.length - 1)) * (w - 2 * pad);
  const y = (v: number) => pad + (1 - (v - min) / (max - min || 1)) * (h - 2 * pad);
  const pts = data.map((d, i) => `${x(i)},${y(d.equity)}`).join(" ");
  const last = ys[ys.length - 1];
  return (
    <div>
      <svg viewBox={`0 0 ${w} ${h}`} className="w-full" style={{ height }} preserveAspectRatio="none">
        <line x1={0} x2={w} y1={y(0)} y2={y(0)} className="stroke-line" strokeDasharray="4 4" />
        <polyline points={pts} fill="none" strokeWidth="2" className={last >= 0 ? "stroke-up" : "stroke-down"} />
      </svg>
      <div className="mt-1 flex justify-between font-mono text-[10px] text-mute">
        <span>{data[0].date}</span><span>max {inr(max, 0)} · min {inr(min, 0)}</span><span>{data[data.length - 1].date}</span>
      </div>
    </div>
  );
}

function MetricsGrid({ m }: { m: Metrics }) {
  if (!m || !m.trades) return <p className="text-sm text-mute">No trades.</p>;
  return (
    <div className="grid grid-cols-3 gap-3">
      <Stat label="Trades" value={m.trades} />
      <Stat label="Win rate" value={pct(m.win_rate)} />
      <Stat label="Net" value={inr(m.net_total, 0)} className={pnlColor(m.net_total)} />
      <Stat label="Avg win" value={inr(m.avg_win, 0)} className="text-up" />
      <Stat label="Avg loss" value={inr(m.avg_loss, 0)} className="text-down" />
      <Stat label="Per trade" value={inr(m.expectancy, 0)} className={pnlColor(m.expectancy)} />
      <Stat label="Profit factor" value={m.profit_factor ?? "—"} />
      <Stat label="Max drop" value={inr(m.max_drawdown, 0)} />
      <Stat label="Charges" value={inr(m.total_charges, 0)} />
    </div>
  );
}

function StrategyRow({ k, r }: { k: string; r: StratRes }) {
  const [open, setOpen] = useState(false);
  const o = r.walk_forward.oos_metrics;
  const ok = r.walk_forward.eligible_for_forward_test;
  return (
    <div className="border-b border-line py-3 last:border-0">
      <button className="w-full text-left" onClick={() => setOpen(!open)}>
        <div className="flex items-center justify-between">
          <span className="font-semibold">{k} · {r.name} <span className="text-xs text-mute">({r.group})</span></span>
          <Badge tone={ok ? "up" : o.trades ? "warn" : "mute"}>{ok ? "PASSED" : o.trades ? "not proven" : "no trades"}</Badge>
        </div>
        <div className="mt-1 font-mono text-xs text-mute">
          {o.trades} unseen-data trades · win {pct(o.win_rate)} · per trade <span className={pnlColor(o.expectancy)}>{inr(o.expectancy, 0)}</span> · PF {o.profit_factor ?? "—"}
        </div>
      </button>
      {open && (
        <div className="mt-3 space-y-3">
          {r.walk_forward.gate_failures.length > 0 && (
            <p className="text-xs text-warn">Why not passed: {r.walk_forward.gate_failures.join(" · ")}</p>
          )}
          <EquityChart data={r.equity_oos} height={90} />
          <div className="text-[11px] text-mute">Whole period, fixed settings:</div>
          <MetricsGrid m={r.full} />
          {Object.keys(r.rejections).length > 0 && (
            <p className="text-[11px] text-mute">Most common skips: {Object.entries(r.rejections).slice(0, 4).map(([a, n]) => `${a} (${n})`).join(" · ")}</p>
          )}
        </div>
      )}
    </div>
  );
}

function CompareCard({ rep }: { rep: Report }) {
  const rows = rep.compare ?? [];
  const best = rows.filter((r) => r.trades >= 20).sort((a, b) => b.per_month - a.per_month)[0];
  const [open, setOpen] = useState<string | null>(null);
  return (
    <Card title="Which fix helps · same data, same signals">
      {rep.synthetic && <p className="mb-3 rounded-lg bg-warn/15 p-2 text-xs text-warn">Simulated prices – pipeline check only.</p>}
      <p className="mb-3 text-xs text-mute">
        {rep.data?.from} → {rep.data?.to} · {rep.data?.trading_days} trading days · strategies {rep.settings?.strategies?.join(", ")} ·
        {" "}{rep.settings?.lots} lots · up to {rep.settings?.trades_per_day ?? 1} trade(s) a day. Each “+” row is the fixed 10/20-point setup plus that one fix.
      </p>
      <div className="divide-y divide-line">
        {rows.map((r) => (
          <div key={r.key} className="py-2">
            <button className="flex w-full items-center justify-between text-left" onClick={() => setOpen(open === r.key ? null : r.key)}>
              <div className="pr-2">
                <div className="text-sm">{r.name} {best?.key === r.key && <Badge tone="up">BEST</Badge>}</div>
                <div className="text-[11px] text-mute">
                  {r.trades} trades · win {pct(r.win_rate ?? 0)} · PF {r.profit_factor ?? "–"} · losing months {r.losing_months}
                </div>
              </div>
              <div className="text-right">
                <div className={`text-sm font-semibold ${pnlColor(r.per_month)}`}>{inr(r.per_month, 0)}/mo</div>
                <div className="text-[11px] text-mute">total {inr(r.net_total ?? 0, 0)}</div>
              </div>
            </button>
            {open === r.key && (
              <div className="mt-2 space-y-1 text-[11px] text-mute">
                <div>Avg win {inr(r.avg_win ?? 0, 0)} · avg loss {inr(r.avg_loss ?? 0, 0)} · max drawdown {inr(r.max_drawdown ?? 0, 0)} ·
                  worst losing streak {r.max_consecutive_losses}</div>
                <div>Exits: {Object.entries(r.exit_reasons ?? {}).map(([k, v]) => `${k} ${v}`).join(" · ")}</div>
                <div>Months: {Object.entries(r.monthly ?? {}).map(([k, v]) => `${k.slice(2)} ${inr(v, 0)}`).join(" · ")}</div>
              </div>
            )}
          </div>
        ))}
      </div>
      <a href="/api/backtest/trades.csv" className="mt-4 block text-center text-sm text-accent">Download all trades (CSV)</a>
      <p className="mt-2 text-[11px] text-mute">Tap a row for details. Fewer than 20 trades is too few to judge.</p>
    </Card>
  );
}

export function BacktestTab() {
  const [st, setSt] = useState<Status | null>(null);
  const [rep, setRep] = useState<Report | null>(null);
  const [source, setSource] = useState<"kite" | "saved" | "simulated">("kite");
  const [days, setDays] = useState<number>(365);
  const [rr, setRr] = useState<number>(0);   // 0 = use the server's own target settings
  const [regime, setRegime] = useState<"on" | "off">("on");
  const [strats, setStrats] = useState<"active" | "pa" | "all">("active");
  const [kind, setKind] = useState<"normal" | "compare">("normal");
  const [tpd, setTpd] = useState<number>(1);
  const STRAT_SETS: Record<string, string[] | undefined> = {
    active: undefined,                       // the server's ENABLED_STRATEGIES
    pa: ["K", "L"],                          // price action only
    all: ["A", "B", "C", "D", "E", "F", "G", "H", "I", "K", "L"],
  };
  const [err, setErr] = useState("");

  const loadReport = useCallback(() => api<Report>("/api/backtest/latest").then(setRep).catch(() => {}), []);
  const loadStatus = useCallback(() => api<Status>("/api/backtest/status").then((s) => { setSt(s); return s; }), []);

  useEffect(() => { loadStatus().catch(() => {}); loadReport(); }, [loadStatus, loadReport]);
  useEffect(() => {
    if (st?.status !== "running") return;
    const t = setInterval(async () => {
      const s = await loadStatus().catch(() => null);
      if (s && s.status !== "running") loadReport();
    }, 2000);
    return () => clearInterval(t);
  }, [st?.status, loadStatus, loadReport]);
  useEffect(() => {
    if (st && source === "kite" && !st.kite_ready) setSource(st.has_saved_data ? "saved" : "simulated");
  }, [st, source]);

  const run = async () => {
    setErr("");
    try {
      const st = STRAT_SETS[strats];
      await api("/api/backtest/run", { source, days, ...(rr > 0 ? { target_rr: rr } : {}), regime_filter: regime === "on",
                                       ...(st ? { strategies: st } : {}),
                                       ...(kind === "compare" ? { compare: true, lots: 2, trades_per_day: tpd } : {}) });
      await loadStatus();
    } catch (e) { setErr((e as Error).message); }
  };
  const running = st?.status === "running";
  const c = rep?.combined;

  return (
    <div className="space-y-3">
      <Card title="Run a backtest" right={running ? <Badge tone="accent">RUNNING</Badge> : null}>
        <div className="space-y-4">
          <div>
            <div className="mb-2 text-xs text-mute">Test</div>
            <Chips value={kind} set={setKind} options={[["normal", "Normal"], ["compare", "Compare stop fixes (2 lots)"]]} />
          </div>
          {kind === "compare" && <div>
            <div className="mb-2 text-xs text-mute">Trades per day</div>
            <Chips value={tpd} set={setTpd} options={[[1, "1"], [2, "2"], [3, "3"]]} />
          </div>}
          <div>
            <div className="mb-2 text-xs text-mute">Data</div>
            <Chips value={source} set={setSource} options={[
              ["kite", st?.kite_ready ? "Download from Kite" : "Kite (log in first)"],
              ["saved", "Last download"], ["simulated", "Simulated demo"]]} />
            {source === "kite" && !st?.kite_ready && (
              <p className="mt-2 text-xs text-warn">Log in to Kite in Settings first (paid Kite Connect plan needed for history).</p>
            )}
            {source === "saved" && !st?.has_saved_data && <p className="mt-2 text-xs text-warn">Nothing downloaded yet.</p>}
            {source === "simulated" && <p className="mt-2 text-xs text-warn">Fake prices – checks the app, says nothing about profit.</p>}
          </div>
          <div>
            <div className="mb-2 text-xs text-mute">Period</div>
            <Chips value={days} set={setDays} options={[[90, "3 months"], [180, "6 months"], [365, "1 year"], [730, "2 years"]]} />
          </div>
          {kind === "normal" && <div>
            <div className="mb-2 text-xs text-mute">Profit target (after charges)</div>
            <Chips value={rr} set={setRr} options={[[0, "My settings"], [1, "1.0× risk"], [1.5, "1.5× risk"], [2, "2.0× risk"]]} />
          </div>}
          <div>
            <div className="mb-2 text-xs text-mute">Strategies</div>
            <Chips value={strats} set={setStrats} options={[["active", "My active set"], ["pa", "Price action only (K, L)"], ["all", "All (A–L)"]]} />
          </div>
          <div>
            <div className="mb-2 text-xs text-mute">Market-type switching</div>
            <Chips value={regime} set={setRegime} options={[["on", "On (recommended)"], ["off", "Off"]]} />
          </div>
          {running ? (
            <div>
              <div className="mb-1 flex justify-between text-xs text-mute"><span>{st?.phase}</span><span>{Math.round((st?.progress ?? 0) * 100)}%</span></div>
              <div className="h-2 overflow-hidden rounded-full bg-line"><div className="h-full bg-accent transition-all" style={{ width: `${(st?.progress ?? 0) * 100}%` }} /></div>
              <p className="mt-2 text-[11px] text-mute">Runs on your server. You can close the app and come back. A year takes a few minutes.</p>
              <div className="mt-4 text-center">
                <button className="text-xs text-mute underline"
                  onClick={() => { if (window.confirm("Stop this backtest? Progress so far will be lost.")) api("/api/backtest/cancel", {}).then(loadStatus); }}>
                  Stop backtest
                </button>
              </div>
            </div>
          ) : (
            <Btn big onClick={run} disabled={(source === "kite" && !st?.kite_ready) || (source === "saved" && !st?.has_saved_data)}>
              ▶ Run backtest
            </Btn>
          )}
          {st?.status === "error" && <p className="text-xs text-down">Failed: {st.error}</p>}
          {err && <p className="text-xs text-down">{err}</p>}
        </div>
      </Card>

      {rep?.available && rep.mode === "compare" && <CompareCard rep={rep} />}

      {rep?.available && rep.mode !== "compare" && c && (
        <>
          <Card title="Result · all strategies together">
            {rep.synthetic && <p className="mb-3 rounded-lg bg-warn/15 p-2 text-xs text-warn">Simulated prices – pipeline check only.</p>}
            <p className="mb-3 text-xs text-mute">
              {rep.data?.from} → {rep.data?.to} · {rep.data?.trading_days} trading days · {rep.data?.underlying} · IV {rep.data?.iv} ·
              target {rep.settings?.target_mode === "risk_multiple" ? `${rep.settings?.target_rr}× risk`
                : `${inr(rep.settings?.target_amount ?? 0, 0)}${rep.settings?.target_mode === "per_share" ? "/unit" : "/trade"}`} · switching {rep.settings?.regime_filter ? "on" : "off"}
            </p>
            <EquityChart data={c.equity} />
            <div className="mt-4"><MetricsGrid m={c.metrics} /></div>
            <a href="/api/backtest/trades.csv" className="mt-4 block text-center text-sm text-accent">Download all trades (CSV)</a>
          </Card>

          <Card title="Each strategy · tested on unseen data">
            <p className="mb-2 text-[11px] text-mute">
              Walk-forward: settings are picked on {rep.settings?.train_days} days, then traded on the next {rep.settings?.test_days} days it hasn’t seen,
              repeated across the period. “PASSED” needs ≥200 such trades, profit factor ≥1.2 and a positive result that isn’t luck.
            </p>
            {Object.entries(rep.strategies ?? {}).map(([k, r]) => <StrategyRow key={k} k={k} r={r} />)}
            <p className="mt-2 text-[11px] text-mute">J · Option-Chain OI Levels can’t be backtested (no past open-interest data) – judge it in paper trading.</p>
          </Card>
          <p className="px-1 text-[11px] text-mute">{rep.premium_model}. Passing here only earns a strategy a paper-trading trial.</p>
        </>
      )}
    </div>
  );
}
