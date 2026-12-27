"use client";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { Btn, Card, Stat } from "@/components/ui";

type Row = Record<string, string>;
type Sent = {
  latest: Row | null; today: Row[]; breadth: boolean; last_error: string; kite: boolean; next_run: string;
  weights: Record<string, number>; stocks?: number | null; missing?: string[];
};

const NAMES: Record<string, string> = {
  oi_flow: "OI added (puts vs calls)", option_buildup: "Option build-up", fut_buildup: "Futures build-up",
  pcr: "Put-call ratio", orderbook: "Futures order book", breadth: "NIFTY 50 breadth", maxpain: "Max pain vs spot",
};

const num = (v?: string) => (v === undefined || v === "" ? null : Number(v));
const tone = (n: number | null) => (n === null ? "text-mute" : n >= 15 ? "text-up" : n <= -15 ? "text-down" : "text-white");
const hhmm = (t?: string) => (t ? t.slice(11, 16) : "—");

function Bar({ v }: { v: number }) {
  // −1 … +1, centred
  const w = Math.min(50, Math.abs(v) * 50);
  return (
    <div className="relative h-2 w-full rounded-full bg-line">
      <div className="absolute top-0 h-2 w-px bg-mute" style={{ left: "50%" }} />
      <div className={`absolute top-0 h-2 rounded-full ${v >= 0 ? "bg-up" : "bg-down"}`}
        style={v >= 0 ? { left: "50%", width: `${w}%` } : { right: "50%", width: `${w}%` }} />
    </div>
  );
}

type StC = { t: string; o: number; h: number; l: number; c: number; st: number; d: number };
type StSum = { tf: number; ready: boolean; dir?: string; level?: number; distance?: number; since?: string | null };
type StView = StSum & { candles: StC[]; close?: number; candle_time?: string; note?: string; all: StSum[]; simulated: boolean };

function StChart({ cs }: { cs: StC[] }) {
  const W = 340, H = 170, P = 4;
  const lo = Math.min(...cs.map((c) => Math.min(c.l, c.st)));
  const hi = Math.max(...cs.map((c) => Math.max(c.h, c.st)));
  const y = (v: number) => P + (H - 2 * P) * (1 - (v - lo) / (hi - lo || 1));
  const step = (W - 2 * P) / cs.length;
  const x = (i: number) => P + step * (i + 0.5);
  const bw = Math.max(1, step * 0.6);
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="h-44 w-full">
      {cs.map((c, i) => (
        <g key={c.t}>
          <line x1={x(i)} x2={x(i)} y1={y(c.h)} y2={y(c.l)} stroke="#8593a3" strokeWidth={0.6} />
          <rect x={x(i) - bw / 2} width={bw} y={y(Math.max(c.o, c.c))} height={Math.max(0.8, Math.abs(y(c.o) - y(c.c)))}
            fill={c.c >= c.o ? "#22c55e" : "#ef4444"} opacity={0.8} />
        </g>
      ))}
      {cs.map((c, i) => i > 0 && cs[i - 1].d === c.d ? (
        <line key={"s" + c.t} x1={x(i - 1)} x2={x(i)} y1={y(cs[i - 1].st)} y2={y(c.st)}
          stroke={c.d === 1 ? "#22c55e" : "#ef4444"} strokeWidth={2} />
      ) : null)}
    </svg>
  );
}

function SupertrendCard() {
  const [tf, setTf] = useState(5);
  const [v, setV] = useState<StView | null>(null);
  const [err, setErr] = useState("");
  const load = useCallback(() => {
    api<StView>(`/api/supertrend?tf=${tf}`).then((r) => { setV(r); setErr(""); }).catch((e) => setErr((e as Error).message));
  }, [tf]);
  useEffect(() => { load(); const t = setInterval(load, 30_000); return () => clearInterval(t); }, [load]);
  const up = v?.dir === "UP";
  return (
    <Card title="Supertrend (10, 3)" right={<span className="text-xs text-mute">NIFTY · closed candles</span>}>
      <div className="mb-3 grid grid-cols-4 gap-1.5">
        {[1, 3, 5, 15].map((t) => {
          const sm = v?.all?.find((a) => a.tf === t);
          return (
            <button key={t} onClick={() => setTf(t)}
              className={`rounded-lg border py-1.5 text-xs ${tf === t ? "border-accent" : "border-line"}`}>
              <div className="font-semibold">{t} min</div>
              <div className={!sm?.ready ? "text-mute" : sm.dir === "UP" ? "text-up" : "text-down"}>
                {!sm?.ready ? "—" : sm.dir === "UP" ? "▲ Up" : "▼ Down"}
              </div>
            </button>
          );
        })}
      </div>
      {!v ? <p className="text-sm text-mute">{err || "Loading…"}</p>
        : !v.ready ? <p className="text-sm text-mute">Not enough {tf}-minute candles yet.</p>
        : (
          <>
            <div className="flex items-end justify-between">
              <div>
                <div className={`text-2xl font-bold ${up ? "text-up" : "text-down"}`}>{up ? "▲ UPTREND" : "▼ DOWNTREND"}</div>
                <div className="text-xs text-mute">since {v.since ? v.since.slice(11, 16) + (v.since.slice(0, 10) !== v.candle_time?.slice(0, 10) ? ` (${v.since.slice(5, 10)})` : "") : "—"}</div>
              </div>
              <div className="text-right">
                <div className="font-mono text-lg">{v.level}</div>
                <div className="text-xs text-mute">{up ? "support" : "resistance"} · {v.distance! > 0 ? "+" : ""}{v.distance} pts away</div>
              </div>
            </div>
            <StChart cs={v.candles} />
            <p className="text-xs text-mute">
              Last {v.candles.length} candles of {tf} min. The line flips when a candle closes past it – {up ? "a close below" : "a close above"} {v.level} turns it {up ? "down" : "up"}.
              {v.simulated && " Practice prices – log in to Kite for real candles."}
            </p>
          </>
        )}
      {err && v && <p className="mt-1 text-xs text-down">{err}</p>}
    </Card>
  );
}

type OpenDay = { date: string; open: number; high: number; low: number; close: number; range: number; move: number; gap: number | null };
type Opening = { days: OpenDay[]; count: number; avg_range?: number; median_range?: number; max_range?: number;
  min_range?: number; avg_move?: number; up?: number; down?: number;
  break_high_first?: number; break_low_first?: number; break_with_colour_pct?: number | null;
  both_sides_first_hour_pct?: number | null; avg_follow_points?: number | null; follow_20_plus_pct?: number | null;
  hour_same_dir_pct?: number | null; day_same_dir_pct?: number | null };

function OpeningCard() {
  const [o, setO] = useState<Opening | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => { api<Opening>("/api/opening?days=30").then(setO).catch((e) => setErr((e as Error).message)); }, []);
  const sg = (n: number) => `${n > 0 ? "+" : ""}${n.toFixed(1)}`;
  const day = (d: string) => new Date(d + "T00:00:00").toLocaleDateString("en-IN", { weekday: "short", day: "numeric", month: "short" });
  return (
    <Card title="First 5-min candle (9:15–9:20)" right={<a className="text-xs text-accent" href="/api/opening?days=30&csv=true">CSV</a>}>
      {!o ? <p className="text-sm text-mute">{err || "Loading 30 days from Zerodha…"}</p>
        : o.count === 0 ? <p className="text-sm text-mute">No candles returned.</p>
        : (
          <>
            <div className="grid grid-cols-3 gap-3">
              <Stat label="Avg range (high−low)" value={`${o.avg_range} pts`} />
              <Stat label="Median range" value={`${o.median_range} pts`} />
              <Stat label="Avg move (open→close)" value={`${o.avg_move} pts`} />
              <Stat label="Biggest range" value={`${o.max_range} pts`} />
              <Stat label="Smallest range" value={`${o.min_range} pts`} />
              <Stat label="Green / red" value={`${o.up} / ${o.down}`} />
              <Stat label="Broke high / low first" value={`${o.break_high_first} / ${o.break_low_first}`} />
              <Stat label="Break follows colour" value={`${o.break_with_colour_pct ?? "—"}%`} />
              <Stat label="Both sides hit by 10:15" value={`${o.both_sides_first_hour_pct ?? "—"}%`} />
              <Stat label="Avg run after break (1 hr)" value={`${o.avg_follow_points ?? "—"} pts`} />
              <Stat label="Run ≥ 20 pts" value={`${o.follow_20_plus_pct ?? "—"}%`} />
              <Stat label="Same dir at 10:15 / close" value={`${o.hour_same_dir_pct ?? "—"}% / ${o.day_same_dir_pct ?? "—"}%`} />
            </div>
            <div className="mt-3 flex justify-between border-b border-line pb-1 text-[10px] uppercase text-mute">
              <span className="w-24">Day</span><span className="w-14 text-right">Range</span>
              <span className="w-14 text-right">Move</span><span className="w-14 text-right">Gap</span>
            </div>
            {o.days.map((d) => (
              <div key={d.date} className="border-b border-line py-1.5 last:border-0">
                <div className="flex justify-between font-mono text-sm">
                  <span className="w-24 font-sans text-xs text-mute">{day(d.date)}</span>
                  <span className="w-14 text-right">{d.range.toFixed(1)}</span>
                  <span className={`w-14 text-right ${d.move > 0 ? "text-up" : d.move < 0 ? "text-down" : ""}`}>{sg(d.move)}</span>
                  <span className="w-14 text-right text-mute">{d.gap === null ? "—" : sg(d.gap)}</span>
                </div>
                <div className="mt-0.5 grid grid-cols-4 font-mono text-[11px] text-mute">
                  <span>O {d.open.toFixed(1)}</span><span>H {d.high.toFixed(1)}</span>
                  <span>L {d.low.toFixed(1)}</span><span className="text-right">C {d.close.toFixed(1)}</span>
                </div>
              </div>
            ))}
            <p className="mt-2 text-xs text-mute">O/H/L/C = open, high, low, close of the 9:15 candle. Range = high − low. Move = close − open. Gap = open − previous day's close.</p>
          </>
        )}
    </Card>
  );
}

export function SellersTab() {
  const [d, setD] = useState<Sent | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => {
    api<Sent>("/api/sentiment").then((r) => { setD(r); setErr(""); }).catch((e) => setErr((e as Error).message));
  }, []);
  useEffect(() => { load(); const t = setInterval(load, 60_000); return () => clearInterval(t); }, [load]);

  const runNow = async () => {
    setBusy(true); setErr("");
    try { await api("/api/sentiment/run", {}); load(); } catch (e) { setErr((e as Error).message); }
    setBusy(false);
  };

  if (!d) return <p className="p-10 text-center text-mute">{err || "Loading…"}</p>;
  const L = d.latest;
  const score = num(L?.score);
  const comfort = num(L?.seller_comfort);
  const lbl = L?.label?.split(" - ") ?? [];

  return (
    <>
      <Card title="Seller sentiment" right={<span className="text-xs text-mute">updated {hhmm(L?.time)}</span>}>
        {!L ? (
          <p className="text-sm text-mute">
            {d.kite ? "No reading yet today. It runs every 15 minutes from 9:15 to 3:30 – tap Update now for one."
              : "Log in to Kite in Settings – this reads the live option chain."}
          </p>
        ) : (
          <>
            <div className="flex items-end justify-between">
              <div className={`font-mono text-5xl font-bold tabular-nums ${tone(score)}`}>{score! > 0 ? "+" : ""}{score}</div>
              <div className="text-right text-xs text-mute">−100 bearish · +100 bullish<br />NIFTY {L.spot}</div>
            </div>
            <div className="mt-3"><Bar v={(score ?? 0) / 100} /></div>
            <p className={`mt-3 text-base font-semibold ${tone(score)}`}>{lbl[0]}</p>
            {lbl[1] && <p className="text-sm text-mute">{lbl[1]}</p>}
            {L.note && <p className="mt-2 rounded-lg bg-line/50 px-3 py-2 text-xs text-mute">First reading of the day is the baseline – the flow metrics start from the next one.</p>}
          </>
        )}
        <div className="mt-4">
          <Btn onClick={runNow} disabled={busy || !d.kite}>{busy ? "Reading…" : "Update now"}</Btn>
          <p className="mt-1.5 text-center text-xs text-mute">Auto every 15 min, 9:15–3:30 · next {d.next_run.slice(11, 16)}</p>
        </div>
        {(err || d.last_error) && <p className="mt-2 text-xs text-down">{err || d.last_error}</p>}
      </Card>

      <SupertrendCard />

      {L && (
        <Card title="Key levels">
          <div className="grid grid-cols-3 gap-3">
            <Stat label="Support (put OI)" value={L.support || "—"} className="text-up" />
            <Stat label="Resistance (call OI)" value={L.resistance || "—"} className="text-down" />
            <Stat label="Max pain" value={L.max_pain || "—"} />
            <Stat label="PCR" value={L.pcr || "—"} />
            <Stat label="Futures" value={L.fut_state || "—"} className="text-sm" />
            <Stat label="Fut basis" value={L.fut_basis || "—"} />
            <Stat label="Δ Call OI" value={L.d_ce_oi ? Number(L.d_ce_oi).toLocaleString("en-IN") : "—"} />
            <Stat label="Δ Put OI" value={L.d_pe_oi ? Number(L.d_pe_oi).toLocaleString("en-IN") : "—"} />
            <Stat label="Seller comfort" value={comfort === null ? "—" : `${comfort > 0 ? "+" : ""}${comfort}`} className={tone(comfort)} />
          </div>
          {L["straddle_chg_%"] && (
            <p className="mt-3 text-xs text-mute">
              ATM straddle {Number(L["straddle_chg_%"]) > 0 ? "+" : ""}{L["straddle_chg_%"]}% · VIX {Number(L["vix_chg_%"]) > 0 ? "+" : ""}{L["vix_chg_%"]}% in 15 min.
              Seller comfort + means premiums and VIX are falling (sellers winning) – bad for option buyers.
            </p>
          )}
        </Card>
      )}

      {L && (
        <Card title="What makes up the score">
          <div className="space-y-2.5">
            {Object.entries(d.weights).map(([k, w]) => {
              const v = num(L[`s_${k}`]) ?? 0;
              return (
                <div key={k}>
                  <div className="mb-1 flex justify-between text-xs">
                    <span>{NAMES[k] ?? k} <span className="text-mute">{Math.round(w * 100)}%</span></span>
                    <span className={`font-mono ${tone(v * 100)}`}>{v > 0 ? "+" : ""}{v.toFixed(2)}</span>
                  </div>
                  <Bar v={v} />
                </div>
              );
            })}
          </div>
          {L.adv_dec && <p className="mt-3 text-xs text-mute">NIFTY 50 stocks up/down in the last 15 min: {L.adv_dec}</p>}
          {!!d.missing?.length && <p className="mt-1 text-xs text-warn">Not found on NSE, left out of breadth: {d.missing.join(", ")}</p>}
        </Card>
      )}

      <Card title="Today" right={<a className="text-xs text-accent" href="/api/sentiment/csv">CSV</a>}>
        {d.today.length === 0 ? <p className="text-sm text-mute">No readings today yet.</p>
          : [...d.today].reverse().map((r) => {
            const sc = num(r.score);
            return (
              <div key={r.time} className="flex items-center justify-between border-b border-line py-2 text-sm last:border-0">
                <span className="font-mono text-mute">{hhmm(r.time)}</span>
                <span className="font-mono text-xs text-mute">{r.spot}</span>
                <span className="w-28 truncate text-right text-xs text-mute">{r.label?.split(" - ")[0]}</span>
                <span className={`w-12 text-right font-mono ${tone(sc)}`}>{sc! > 0 ? "+" : ""}{sc}</span>
              </div>
            );
          })}
      </Card>

      <OpeningCard />

      <p className="px-1 text-xs text-mute">Information only – it does not change how the momentum strategy trades.</p>
    </>
  );
}
