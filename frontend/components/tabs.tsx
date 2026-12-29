"use client";
import dynamic from "next/dynamic";
import { useEffect, useState } from "react";
import { api, ApiError, inr, Metrics, pct, pnlColor, State } from "@/lib/api";
import { Badge, Btn, Card, HoldButton, Rolling, Sheet, Sparkline, Stat } from "./ui";

const PositionChart = dynamic(() => import("./PositionChart"), { ssr: false });

type Act = (path: string, body?: unknown) => Promise<void>;

// ======================================================================= HOME
function AccountCard({ a }: { a: NonNullable<State["account"]> }) {
  const inr = (n: number) => `₹${Math.round(n).toLocaleString("en-IN")}`;
  const sg = (n: number) => `${n >= 0 ? "+" : "−"}${inr(Math.abs(n))}`;
  const up = a.realized >= 0;
  const days = Object.entries(a.daily).sort(([x], [y]) => (x < y ? 1 : -1));
  const md = (d: string) => new Date(d + "T00:00:00").toLocaleDateString("en-IN", { day: "numeric", month: "short" });
  return (
    <Card title={`Paper account · ${inr(a.capital)} challenge`}
      right={<span className="text-xs text-mute">{!a.started ? `starts ${md(a.start)}` : a.finished ? "finished" : `trading day ${a.day} of ${a.days_total}`}</span>}>
      <div className="flex items-end justify-between">
        <div>
          <div className="text-[11px] text-mute">Balance (no refills)</div>
          <div className="font-mono text-3xl font-bold tabular-nums">{inr(a.balance)}</div>
        </div>
        <div className={`text-right font-mono ${up ? "text-up" : "text-down"}`}>
          <div className="text-lg font-semibold">{sg(a.realized)}</div>
          <div className="text-xs">{a.growth_pct >= 0 ? "+" : ""}{a.growth_pct.toFixed(1)}%</div>
        </div>
      </div>
      <div className="mt-3 grid grid-cols-4 gap-2 text-center">
        <Stat label="Trades" value={String(a.trades)} />
        <Stat label="Win rate" value={a.win_pct === null ? "—" : `${a.win_pct}%`} />
        <Stat label="Max drop" value={inr(a.max_dd)} className={a.max_dd > 0 ? "text-down" : ""} />
        <Stat label="Charges" value={inr(a.charges)} />
      </div>
      {days.length > 0 && (
        <div className="mt-3 border-t border-line pt-2">
          {days.slice(0, 7).map(([d, v]) => (
            <div key={d} className="flex justify-between py-0.5 font-mono text-sm">
              <span className="font-sans text-xs text-mute">{md(d)}</span>
              <span className={v >= 0 ? "text-up" : "text-down"}>{sg(v)}</span>
            </div>
          ))}
        </div>
      )}
      <p className="mt-2 text-xs text-mute">{md(a.start)} – {md(a.end)}. A trade that costs more than the balance is refused.</p>
    </Card>
  );
}

export function HomeTab({ s, act }: { s: State; act: Act }) {
  const r = s.risk;
  const status = r.halted_reason ? `Stopped for today: ${r.halted_reason}`
    : r.paused ? "Paused – open position still managed"
    : !s.running ? "Auto-trading is off"
    : r.cooldown_until ? `Cooldown until ${r.cooldown_until.slice(11, 16)}`
    : s.position ? "In a trade" : "Scanning for valid setups";
  return (
    <div className="space-y-3">
      {s.account && <AccountCard a={s.account} />}
      <div className="grid grid-cols-2 gap-3">
        {Object.entries(s.indices).map(([k, v]) => (
          <Card key={k} className="!p-3">
            <div className="text-[11px] text-mute">{k === "NIFTY 50" ? "NIFTY 50" : k}</div>
            <div className="font-mono text-lg tabular-nums">{v.ltp.toLocaleString("en-IN")}</div>
            <div className={`font-mono text-xs ${pnlColor(v.change)}`}>{v.change >= 0 ? "+" : ""}{v.change.toFixed(2)} ({v.change_pct.toFixed(2)}%)</div>
            <Sparkline data={v.spark} up={v.change >= 0} />
          </Card>
        ))}
      </div>

      <QuickScalpCard s={s} act={act} />

      {s.momentum?.enabled && <MomentumCard s={s} />}

      <MarketCard s={s} />

      <Card title="Today">
        <div className={`font-mono text-4xl font-semibold tabular-nums ${pnlColor(s.day_net)}`}>{inr(s.day_net)}</div>
        <div className="mt-1 text-xs text-mute">net after {inr(s.day_charges)} charges</div>
        <div className="mt-4">
          <div className="mb-1 flex justify-between text-xs text-mute">
            <span>Trades</span><span>{r.completed_trades}{s.limits.max_trades <= 10 ? ` / ${s.limits.max_trades} max` : " (no limit in paper)"}</span>
          </div>
          <div className="flex gap-1">
            {Array.from({ length: Math.min(10, Math.max(s.limits.max_trades <= 10 ? s.limits.max_trades : s.trades_today.length, 1)) }).map((_, i) => {
              const t = s.trades_today[s.limits.max_trades <= 10 ? i : Math.max(0, s.trades_today.length - 10) + i];
              return <div key={i} className={`h-2 flex-1 rounded-full ${!t ? "bg-line" : t.net_pnl > 0 ? "bg-up" : "bg-down"}`} />;
            })}
          </div>
        </div>
        <div className="mt-4 grid grid-cols-3 gap-2">
          <Stat label="Loss limit" value={inr(s.limits.max_daily_loss, 0)} />
          <Stat label="Profit stop" value={inr(s.limits.daily_profit_limit, 0)} />
          <Stat label="Square-off" value={s.limits.square_off} />
        </div>
      </Card>

      <Card title="Engine" right={<Badge tone={r.halted_reason ? "down" : s.running && !r.paused ? "up" : "warn"}>{s.phase}</Badge>}>
        <p className="mb-4 text-sm">{status}</p>
        <div className="grid grid-cols-2 gap-2">
          {!s.running ? <div className="col-span-2"><Btn big tone="up" onClick={() => act("/api/control/start", {})} disabled={!!r.halted_reason}>▶ Start automated trading</Btn></div>
            : r.paused ? <div className="col-span-2"><Btn big tone="up" onClick={() => act("/api/control/resume", {})}>Resume</Btn></div>
            : <div className="col-span-2"><Btn big tone="warn" onClick={() => act("/api/control/pause", {})}>❚❚ Pause new entries</Btn></div>}
        </div>
        <div className="mt-3"><HoldButton label="HOLD FOR EMERGENCY STOP" onConfirm={() => act("/api/control/emergency_stop", {})} /></div>
        <p className="mt-2 text-center text-[11px] text-mute">Stops trading for the day and squares off everything</p>
      </Card>

      {!s.position && s.phase === "IDLE" && <ManualEntryCard s={s} act={act} />}
    </div>
  );
}

// ======================================================================= MOMENTUM
function MomentumCard({ s }: { s: State }) {
  const m = s.momentum!;
  const lv = m.levels;
  const [open, setOpen] = useState<number | null>(null);
  return (
    <Card title="Momentum" right={<Badge tone={s.running ? "up" : "warn"}>{s.running ? "watching" : "auto off"}</Badge>}>
      <p className="text-xs text-mute">
        Buys CE when NIFTY suddenly speeds up, PE when it suddenly drops – on a fast move, a fresh break of the
        15-min high/low or an OI wall, or a sharp rejection at an OI wall. Futures and the option price must agree.
        {" "}{m.lots} lots · +{m.target} / −{m.stop} pts · out within {m.max_hold_sec ?? 40}s{m.only ? " · other strategies off" : ""}
      </p>
      {lv && (
        <p className="mt-2 font-mono text-[11px] text-mute">
          15-min high {lv.high ?? "—"} · low {lv.low ?? "—"} · call wall {lv.call_wall ?? "—"} · put wall {lv.put_wall ?? "—"}
        </p>
      )}
      <div className="mt-2 text-sm">Signals today: <span className="font-mono">{m.bursts_today}</span></div>
      {m.recent.length > 0 && (
        <div className="mt-2 divide-y divide-line">
          {m.recent.slice(0, 8).map((b, i) => (
            <button key={i} className="block w-full py-1.5 text-left text-xs" onClick={() => setOpen(open === i ? null : i)}>
              <div className="flex justify-between">
                <span className={b.direction === "UP" ? "text-up" : "text-down"}>
                  {b.time.slice(11, 19)} {b.direction === "UP" ? "▲" : "▼"} {b.points > 0 ? "+" : ""}{b.points} in {b.seconds}s
                  {b.score != null ? ` · score ${b.score}` : ""}
                </span>
                <span className="text-mute">{b.action}</span>
              </div>
              {open === i && (
                <div className="mt-1 space-y-0.5 text-[11px] text-mute">
                  <div>{b.why}</div>
                  {(b.checks ?? []).slice(1).map((c, j) => <div key={j}>· {c}</div>)}
                </div>
              )}
            </button>
          ))}
        </div>
      )}
      {!s.running && <p className="mt-2 text-xs text-warn">Press Start (Engine card) so signals are traded.</p>}
      <a href="/api/momentum/journal" className="mt-3 block text-center text-xs text-accent">Download trade journal</a>
    </Card>
  );
}

// ======================================================================= QUICK SCALP
type ScalpCfg = { lots: number; target_points: number; stop_points: number; strike: string; max_per_day: number;
                  max_lots: number; lot_size: number; strike_step: number };
const SCALP_KEY = "quickScalp.v1";

function Stepper({ label, value, set, step = 1, min = 1, max = 100 }: {
  label: string; value: number; set: (v: number) => void; step?: number; min?: number; max?: number;
}) {
  const b = "h-10 w-10 rounded-xl bg-line text-lg font-semibold active:scale-95";
  return (
    <div>
      <div className="mb-1 text-[11px] text-mute">{label}</div>
      <div className="flex items-center gap-2">
        <button className={b} onClick={() => set(Math.max(min, +(value - step).toFixed(1)))}>−</button>
        <div className="w-10 text-center font-mono text-lg tabular-nums">{value}</div>
        <button className={b} onClick={() => set(Math.min(max, +(value + step).toFixed(1)))}>+</button>
      </div>
    </div>
  );
}

function QuickScalpCard({ s, act }: { s: State; act: Act }) {
  const [cfg, setCfg] = useState<ScalpCfg | null>(null);
  const [lots, setLots] = useState(2);
  const [tgt, setTgt] = useState(8);
  const [stp, setStp] = useState(6);
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState<"" | "CE" | "PE" | "EXIT">("");

  useEffect(() => {
    api<ScalpCfg>("/api/scalp/config").then((c) => {
      setCfg(c);
      let saved: Partial<{ lots: number; tgt: number; stp: number }> = {};
      try { saved = JSON.parse(localStorage.getItem(SCALP_KEY) || "{}"); } catch { /* private mode */ }
      setLots(Math.min(c.max_lots, saved.lots ?? c.lots));
      setTgt(saved.tgt ?? c.target_points);
      setStp(saved.stp ?? c.stop_points);
    }).catch(() => {});
  }, []);
  useEffect(() => {
    if (!cfg) return;
    try { localStorage.setItem(SCALP_KEY, JSON.stringify({ lots, tgt, stp })); } catch { /* ignore */ }
  }, [cfg, lots, tgt, stp]);

  const p = s.position;
  const spot = s.indices["NIFTY 50"]?.ltp;
  const step = cfg?.strike_step ?? 50;
  const atm = spot ? Math.round(spot / step) * step : null;
  const qty = lots * (cfg?.lot_size ?? 65);
  const CH = 90;                                  // rough round-trip charges for 1–3 lots
  const used = s.risk.manual_trades ?? 0;
  const maxDay = cfg?.max_per_day ?? 3;

  const buy = async (t: "CE" | "PE") => {
    if (!armed || busy) return;
    setBusy(t);
    await act("/api/scalp", { opt_type: t, lots, target_points: tgt, stop_points: stp });
    setBusy("");
  };
  const exit = async () => {
    setBusy("EXIT");
    await act("/api/control/square_off", {});
    setBusy("");
  };

  if (p) {
    const pts = +(p.ltp - p.entry_price).toFixed(2);
    return (
      <Card title={`In trade · ${p.strike} ${p.opt_type}`} right={<Badge tone={s.mode === "live" ? "down" : "accent"}>{s.mode.toUpperCase()}</Badge>}>
        <div className="flex items-end justify-between">
          <div>
            <div className={`font-mono text-4xl font-semibold tabular-nums ${pnlColor(pts)}`}>{pts >= 0 ? "+" : ""}{pts} pts</div>
            <div className={`font-mono text-sm tabular-nums ${pnlColor(p.unrealized_net)}`}><Rolling value={p.unrealized_net} format={(n) => inr(n)} /> net</div>
          </div>
          <div className="text-right font-mono text-xs text-mute">
            <div>entry {p.entry_price}</div><div>now {p.ltp}</div>
            <div className="text-up">target {p.target}</div><div className="text-down">stop {p.stop}</div>
          </div>
        </div>
        <div className="mt-4"><Btn big tone="down" disabled={busy === "EXIT"} onClick={exit}>{busy === "EXIT" ? "Exiting…" : "■ EXIT NOW"}</Btn></div>
        <p className="mt-2 text-center text-[11px] text-mute">{p.qty} qty · stop order is resting at the broker · target exits automatically</p>
      </Card>
    );
  }

  const blocked = s.risk.halted_reason ? `Stopped for today: ${s.risk.halted_reason}` : used >= maxDay ? `Manual limit reached (${maxDay}/day)` : "";
  return (
    <Card title="Quick scalp" right={<Badge tone={s.mode === "live" ? "down" : "accent"}>{s.mode.toUpperCase()} · {used}/{maxDay}</Badge>}>
      <div className="mb-3 flex items-center justify-between text-xs text-mute">
        <span>NIFTY {spot ? spot.toLocaleString("en-IN") : "—"} · {cfg?.strike ?? "ATM"} {atm ?? "—"} · weekly {s.market.expiry ?? ""}</span>
      </div>
      <div className="mb-3 grid grid-cols-3 gap-2">
        {[1, 2, 3].filter((n) => n <= (cfg?.max_lots ?? 3)).map((n) => (
          <button key={n} onClick={() => setLots(n)}
            className={`rounded-xl py-2 text-sm font-semibold ${lots === n ? "bg-accent" : "bg-line"}`}>{n} lot{n > 1 ? "s" : ""}</button>
        ))}
      </div>
      <div className="mb-2 flex justify-between">
        <Stepper label="Target (pts)" value={tgt} set={setTgt} />
        <Stepper label="Stop (pts)" value={stp} set={setStp} />
      </div>
      <p className="mb-3 text-[11px] text-mute">
        Win ≈ <span className="text-up">{inr(tgt * qty - CH, 0)}</span> · loss ≈ <span className="text-down">{inr(-(stp * qty + CH), 0)}</span> after charges ({qty} qty)
      </p>
      <button onClick={() => setArmed(!armed)}
        className={`mb-3 w-full rounded-xl py-2 text-sm font-semibold ${armed ? "bg-warn text-black" : "bg-line"}`}>
        {armed ? "● ARMED – one tap places the order" : "○ Tap to arm one-tap buying"}
      </button>
      {blocked ? <p className="mb-2 text-center text-xs text-down">{blocked}</p> : null}
      <div className="grid grid-cols-2 gap-2">
        <button disabled={!armed || !!busy || !!blocked} onClick={() => buy("CE")}
          className="rounded-2xl bg-up py-6 text-lg font-bold text-black transition active:scale-[.97] disabled:opacity-30">
          {busy === "CE" ? "Buying…" : "BUY CE ▲"}
        </button>
        <button disabled={!armed || !!busy || !!blocked} onClick={() => buy("PE")}
          className="rounded-2xl bg-down py-6 text-lg font-bold transition active:scale-[.97] disabled:opacity-30">
          {busy === "PE" ? "Buying…" : "BUY PE ▼"}
        </button>
      </div>
      <p className="mt-2 text-center text-[11px] text-mute">
        {s.mode === "live" ? "LIVE: real orders go to Zerodha." : "Paper trade – simulated fill."} Stop order placed at the broker instantly · auto-trading waits while you are in a trade
      </p>
    </Card>
  );
}

// ======================================================================= MANUAL ENTRY
function ManualEntryCard({ s, act }: { s: State; act: Act }) {
  const [typ, setTyp] = useState<"CE" | "PE">("PE");
  const [strike, setStrike] = useState("");
  const [lots, setLots] = useState("1");
  const [stop, setStop] = useState("");
  const [niftyStop, setNiftyStop] = useState("");
  const [expiry, setExpiry] = useState(s.market.expiry ?? "");
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const valid = Number(strike) > 0 && Number(lots) >= 1 && Number(stop) > 0;
  const field = "w-full rounded-xl border border-line bg-bg p-3 text-base font-mono";
  const submit = async () => {
    setBusy(true);
    await act("/api/manual_entry", {
      strike: Number(strike), opt_type: typ, lots: Number(lots), stop_points: Number(stop),
      expiry: expiry || null, nifty_stop: niftyStop ? Number(niftyStop) : null,
    });
    setBusy(false);
    setConfirm(false);
  };
  return (
    <Card title="Manual entry" right={<Badge tone={s.mode === "live" ? "down" : "accent"}>{s.mode.toUpperCase()}</Badge>}>
      <div className="mb-2 grid grid-cols-2 gap-2">
        {(["CE", "PE"] as const).map((t) => (
          <button key={t} onClick={() => setTyp(t)}
            className={`rounded-xl py-3 text-sm font-semibold ${typ === t ? (t === "CE" ? "bg-up text-black" : "bg-down") : "bg-line"}`}>
            Buy {t}
          </button>
        ))}
      </div>
      <div className="grid grid-cols-2 gap-2">
        <label className="text-[11px] text-mute">Strike<input inputMode="numeric" value={strike} onChange={(e) => setStrike(e.target.value)} placeholder="25900" className={field} /></label>
        <label className="text-[11px] text-mute">Expiry<input type="date" value={expiry} onChange={(e) => setExpiry(e.target.value)} className={field} /></label>
        <label className="text-[11px] text-mute">Lots<input inputMode="numeric" value={lots} onChange={(e) => setLots(e.target.value)} className={field} /></label>
        <label className="text-[11px] text-mute">Stop (premium pts)<input inputMode="decimal" value={stop} onChange={(e) => setStop(e.target.value)} placeholder="15" className={field} /></label>
        <label className="col-span-2 text-[11px] text-mute">NIFTY exit level (optional)<input inputMode="decimal" value={niftyStop} onChange={(e) => setNiftyStop(e.target.value)} placeholder="none" className={field} /></label>
      </div>
      <div className="mt-3"><Btn tone={typ === "CE" ? "up" : "down"} disabled={!valid || busy} onClick={() => setConfirm(true)}>Review order</Btn></div>
      <p className="mt-2 text-center text-[11px] text-mute">Managed like an auto trade: broker stop, trailing, time stop, {s.limits.square_off} square-off and daily limits</p>
      <Sheet open={confirm} onClose={() => setConfirm(false)} title={`Buy ${strike} ${typ}`}>
        <p className="mb-3 text-sm">
          {lots} lot(s) · expiry {expiry || "nearest"} · stop {stop} pts below fill{niftyStop ? ` · exit if NIFTY crosses ${niftyStop}` : ""}
        </p>
        <p className="mb-3 text-xs text-mute">{s.mode === "live" ? "LIVE: a real order goes to Zerodha." : "Paper trade – simulated fill."} Rejected if it breaks your max-loss or position limits.</p>
        <Btn tone={typ === "CE" ? "up" : "down"} disabled={busy} onClick={submit}>{busy ? "Placing…" : "Confirm buy"}</Btn>
      </Sheet>
    </Card>
  );
}

const REGIME_HELP: Record<string, string> = {
  UP: "Uptrend – trend & breakout strategies buy CEs",
  DOWN: "Downtrend – trend & breakout strategies buy PEs",
  RANGE: "Range – bounce / failed-breakout / OI-level strategies (ITM options, small targets)",
  DEAD: "Aimless chop – only squeeze or opening breakouts may trade",
  CHAOS: "Too violent – no trades",
};

function RegimeBadge({ m }: { m: State["market"] }) {
  if (!m.regime) return <Badge>warming up</Badge>;
  const map: Record<string, [string, "up" | "down" | "accent" | "warn" | "mute"]> = {
    UP: ["UPTREND", "up"], DOWN: ["DOWNTREND", "down"], RANGE: ["RANGE", "accent"], DEAD: ["NO-TRADE ZONE", "warn"], CHAOS: ["CHAOTIC", "down"],
  };
  const [label, tone] = map[m.regime] ?? [m.regime, "mute"];
  return <Badge tone={tone}>{label}</Badge>;
}

function MarketCard({ s }: { s: State }) {
  const m = s.market || ({} as State["market"]);
  const gap = m.gap_pct;
  const gapLabel = gap === null || gap === undefined ? "—" : Math.abs(gap) < 0.3 ? `flat` : gap > 0 ? `up +${gap.toFixed(2)}%` : `down ${gap.toFixed(2)}%`;
  const blocks = [m.vix_block, m.event_block, m.expiry_today ? `expiry day (${s.limits.expiry_day_mode})` : ""].filter(Boolean);
  return (
    <Card title="Market" right={<RegimeBadge m={m} />}>
      <div className="grid grid-cols-3 gap-2">
        <Stat label="5m ADX" value={m.adx ?? "—"} className={m.adx && m.adx >= 20 ? "text-up" : "text-warn"} />
        <Stat label="Volatility" value={m.atr_exp ? `${m.atr_exp}×` : "—"} />
        <Stat label={`Open gap ${gap !== null && gap !== undefined && Math.abs(gap) < 0.3 ? `${gap.toFixed(2)}%` : ""}`} value={gapLabel} />
      </div>
      {m.regime === "RANGE" && m.range && (
        <p className="mt-2 text-xs text-accent">Range {m.range.low} – {m.range.high}: CE near the bottom, PE near the top</p>
      )}
      {m.oi && <p className="mt-1 text-[11px] text-mute">OI support {m.oi.support} (puts) · OI resistance {m.oi.resistance} (calls)</p>}
      {m.regime && <p className="mt-1 text-[11px] text-mute">{REGIME_HELP[m.regime]}</p>}
      {m.reasons && m.reasons.length > 0 && m.regime !== "RANGE" && <p className="mt-2 text-xs text-warn">{m.reasons.join(" · ")}</p>}
      {blocks.length > 0 && <p className="mt-2 text-xs text-down">{blocks.join(" · ")}</p>}
      <p className="mt-2 text-[11px] text-mute">Weekly expiry {m.expiry ?? "—"} · buying CE/PE only</p>
    </Card>
  );
}

// ======================================================================= POSITION
export function PositionTab({ s, act }: { s: State; act: Act }) {
  const p = s.position;
  const [sheet, setSheet] = useState(false);
  if (!p) {
    return (
      <Card title="Position">
        <p className="py-10 text-center text-sm text-mute">No open position.<br />The system stays flat when nothing qualifies.</p>
        <Btn tone="mute" onClick={() => setSheet(true)}>Square off all broker positions</Btn>
        <Sheet open={sheet} onClose={() => setSheet(false)} title="Square off everything?">
          <p className="mb-4 text-sm text-mute">Sells any long intraday NFO option position the broker reports, including ones the engine didn’t open.</p>
          <Btn tone="down" onClick={() => { setSheet(false); act("/api/control/square_off", {}); }}>Square off now</Btn>
        </Sheet>
      </Card>
    );
  }
  const call = p.opt_type === "CE";
  const mm = Math.floor(p.time_left_sec / 60), ss = String(p.time_left_sec % 60).padStart(2, "0");
  return (
    <div className="space-y-3">
      <Card title={`NIFTY ${p.strike} ${p.opt_type} · ${p.strategy_name}`}
        right={<Badge tone={call ? "up" : "down"}>BOUGHT {p.lots} lot{p.lots > 1 ? "s" : ""} · {p.qty}</Badge>}>
        <div className={`font-mono text-4xl font-semibold tabular-nums transition-colors duration-300 ${pnlColor(p.unrealized_net)}`}><Rolling value={p.unrealized_net} format={(n) => inr(n)} /></div>
        <div className="mt-1 text-xs text-mute">live net P&amp;L incl. est. charges {inr(p.est_charges)} · {call ? "bullish" : "bearish"} · {p.why}</div>
        <div className="mt-4 grid grid-cols-2 gap-3">
          <Stat label="Premium paid" value={p.entry_price.toFixed(2)} />
          <Stat label="Premium now" value={<Rolling value={p.ltp} format={(n) => n.toFixed(2)} />} />
          {p.hands_off ? (<>
            <Stat label="Stop" value="you exit" />
            <Stat label="Target" value="you exit" />
          </>) : (<>
            <Stat label={`Stop · ${p.stop_state}`} value={p.stop.toFixed(2)}
              className={p.stop_state === "initial" ? "text-down" : "text-up"} />
            <Stat label="Target (premium)" value={p.target.toFixed(2)} className="text-up" />
          </>)}
          <Stat label="NIFTY now" value={p.underlying_ltp?.toFixed(2) ?? "—"} />
          <Stat label="NIFTY exit level" value={p.underlying_stop != null ? p.underlying_stop.toFixed(2) : "—"} className="text-down" />
          <Stat label="Time stop in" value={p.hands_off ? "off" : `${mm}:${ss}`} className={!p.hands_off && p.time_left_sec < 120 ? "text-warn" : ""} />
          <Stat label="Best premium" value={p.peak?.toFixed(2) ?? "—"} />
          <Stat label="Breakeven at" value={p.be_price?.toFixed(2) ?? "—"} />
          <Stat label="Broker SL" value={p.hands_off ? "none – fully manual" : p.stop_order_id ? "resting ✓" : "MISSING"}
            className={p.hands_off ? "text-warn" : p.stop_order_id ? "text-up" : "text-down"} />
        </div>
        <p className="mt-3 text-[11px] text-mute">Expiry {p.expiry} · {p.symbol} · entered {p.entry_time}</p>
      </Card>
      <Card className="!p-2"><PositionChart pos={p} /></Card>
      <Btn tone="down" big onClick={() => setSheet(true)}>Exit position now</Btn>
      <Sheet open={sheet} onClose={() => setSheet(false)} title={`Exit ${p.symbol}?`}>
        <p className="mb-4 text-sm text-mute">Cancels the stop order and sells the option (marketable limit). Counts as a completed trade.</p>
        <Btn tone="down" onClick={() => { setSheet(false); act("/api/control/square_off", {}); }}>Exit now</Btn>
      </Sheet>
    </div>
  );
}

// ======================================================================= SIGNALS
export function SignalsTab({ s }: { s: State }) {
  return (
    <Card title="Signals" right={<span className="text-[11px] text-mute">every candidate, and why it was taken or skipped</span>}>
      {s.signals.length === 0 && <p className="py-8 text-center text-sm text-mute">No setups yet{s.note ? ` – ${s.note}` : ""}.</p>}
      <ul className="divide-y divide-line">
        {s.signals.map((g, i) => (
          <li key={i} className="py-3">
            <div className="flex items-center justify-between">
              <div className="font-semibold">{g.option ?? g.symbol} <span className="text-xs text-mute">{g.time} · {g.strategy !== "-" ? `${g.strategy} ${g.strategy_name}` : ""}</span></div>
              <span className="flex gap-1">{g.fast && <Badge tone="accent">⚡ intrabar</Badge>}
                <Badge tone={g.status === "accepted" ? "up" : "mute"}>{g.status === "accepted" ? `BOUGHT ${g.opt_type ?? ""}` : `skip · ${g.side}`}</Badge></span>
            </div>
            {g.why && <div className="mt-1 text-xs text-mute">{g.why}</div>}
            {g.qty !== undefined && (
              <div className="mt-1 font-mono text-[11px] text-mute">
                {g.lots} lot ({g.qty}) @ {g.entry} · SL {g.stop} · TP {g.target} · risk {inr(g.risk)} / reward {inr(g.reward)} · needs {pct(g.breakeven_wr)} wins
              </div>
            )}
            {g.reasons.length > 0 && <div className="mt-1 text-xs text-warn">{g.reasons.join(" · ")}</div>}
          </li>
        ))}
      </ul>
    </Card>
  );
}

// ======================================================================= STATS
type BT = { available: boolean; synthetic?: boolean; generated?: string;
  strategies?: Record<string, { name: string; walk_forward: { oos_metrics: Metrics; eligible_for_forward_test: boolean; gate_failures: string[] } }> };

function MetricsGrid({ m }: { m: Metrics }) {
  if (!m || !m.trades) return <p className="text-sm text-mute">No completed trades yet.</p>;
  return (
    <div className="grid grid-cols-3 gap-3">
      <Stat label="Trades" value={m.trades} />
      <Stat label="Win rate" value={pct(m.win_rate)} />
      <Stat label="Net" value={inr(m.net_total, 0)} className={pnlColor(m.net_total)} />
      <Stat label="Avg win" value={inr(m.avg_win)} className="text-up" />
      <Stat label="Avg loss" value={inr(m.avg_loss)} className="text-down" />
      <Stat label="Expectancy" value={inr(m.expectancy)} className={pnlColor(m.expectancy)} />
      <Stat label="Profit factor" value={m.profit_factor ?? "—"} />
      <Stat label="Max DD" value={inr(m.max_drawdown, 0)} />
      <Stat label="Loss streak" value={m.max_consecutive_losses ?? "—"} />
    </div>
  );
}

function PastDaysCard() {
  const [days, setDays] = useState<{ day: string; trades: number; wins: number; net: number; journal: boolean }[] | null>(null);
  useEffect(() => { api<{ days: typeof days }>("/api/paper/history").then((r) => setDays(r.days ?? [])).catch(() => setDays([])); }, []);
  return (
    <Card title="Past days (paper)">
      {days === null ? <p className="text-sm text-mute">Loading…</p>
        : days.length === 0 ? <p className="text-sm text-mute">No past days yet. Each morning at 5:50 the previous days' paper trades are saved here and the app starts clean.</p>
        : days.map((d) => (
          <div key={d.day} className="flex items-center justify-between border-b border-line py-2 text-sm last:border-0">
            <span>{d.day} <span className="text-xs text-mute">{d.trades} tr · {d.trades ? Math.round((d.wins / d.trades) * 100) : 0}% won</span></span>
            <span className="flex items-center gap-3">
              <span className={`font-mono ${pnlColor(d.net)}`}>{inr(d.net, 0)}</span>
              <a className="text-xs text-accent" href={`/api/paper/history/${d.day}/trades.csv`}>CSV</a>
            </span>
          </div>
        ))}
    </Card>
  );
}

export function StatsTab({ s }: { s: State }) {
  const m = s.performance;
  return (
    <div className="space-y-3">
      <Card title={`Performance · ${s.mode}`}><MetricsGrid m={m} /></Card>
      {m.by_strategy && (
        <Card title="By strategy">
          {Object.entries(m.by_strategy).map(([k, v]) => (
            <div key={k} className="flex justify-between border-b border-line py-2 text-sm last:border-0">
              <span>Strategy {k}</span>
              <span className="font-mono text-mute">{v.trades} tr · {pct(v.wins / v.trades)} · <span className={pnlColor(v.net)}>{inr(v.net)}</span></span>
            </div>
          ))}
        </Card>
      )}
      <Card title="Today’s trades">
        {s.trades_today.length === 0 ? <p className="text-sm text-mute">None.</p> : s.trades_today.map((t, i) => (
          <div key={i} className="border-b border-line py-2 text-sm last:border-0">
            <div className="flex justify-between"><span>{t.symbol} <span className="text-xs text-mute">{t.qty} · {t.strategy}</span></span>
              <span className={`font-mono ${pnlColor(t.net_pnl)}`}>{inr(t.net_pnl)}</span></div>
            <div className="font-mono text-[11px] text-mute">{t.entry_price} → {t.exit_price} · {t.exit_reason} · charges {inr(t.charges)}</div>
          </div>
        ))}
      </Card>
      <PastDaysCard />
      <Card title="Backtest">
        <p className="text-sm text-mute">Run and view backtests in the <span className="text-accent">Backtest</span> tab.</p>
      </Card>
    </div>
  );
}

// ======================================================================= SETTINGS
const KITE_LABEL: Record<string, [string, "up" | "down" | "warn" | "mute"]> = {
  connected: ["CONNECTED", "up"], disconnected: ["PRICES DOWN", "down"], expired: ["EXPIRED", "down"],
  not_logged_in: ["NOT LOGGED IN", "warn"], not_configured: ["NOT SET UP", "mute"],
};
const fmtTime = (iso: string | null) => {
  if (!iso) return "—";
  const d = new Date(iso);
  return d.toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
};
const b64ToBytes = (b64: string) => {
  const pad = "=".repeat((4 - (b64.length % 4)) % 4);
  const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
};

function ZerodhaCard({ s, connectKite }: { s: State; connectKite: () => void }) {
  const k = s.kite;
  const [msg, setMsg] = useState("");
  const [lbl, tone] = KITE_LABEL[k?.state ?? "not_configured"] ?? ["—", "mute"];
  const enableAlerts = async () => {
    setMsg("");
    try {
      if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
        setMsg("This browser can't show alerts. On iPhone: add the app to your Home Screen (Safari → Share → Add to Home Screen) and open it from the icon, then try again.");
        return;
      }
      const perm = await Notification.requestPermission();
      if (perm !== "granted") { setMsg("Notifications are blocked. Allow them in iPhone Settings → Notifications → (this app)."); return; }
      const reg = await navigator.serviceWorker.ready;
      const { key } = await api<{ key: string }>("/api/push/key");
      const sub = (await reg.pushManager.getSubscription())
        ?? await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(key) });
      await api("/api/push/subscribe", { subscription: sub.toJSON() });
      setMsg("Alerts are on for this phone ✓");
    } catch (e) { setMsg((e as Error).message); }
  };
  const test = async () => {
    try { await api("/api/push/test", {}); setMsg("Test alert sent – it should appear in a few seconds."); }
    catch (e) { setMsg((e as Error).message); }
  };
  return (
    <Card title="Zerodha" right={<Badge tone={tone}>{lbl}</Badge>}>
      <div className="mb-3 grid grid-cols-2 gap-3">
        <Stat label="Last logged in" value={fmtTime(k?.logged_in_at ?? null)} />
        <Stat label="Login valid until" value={k?.token_valid ? fmtTime(k?.expires_at ?? null) : "expired"} />
        <Stat label="Live prices" value={k?.feed_connected ? "streaming" : s.simulated_data ? "simulated" : "not connected"} />
        <Stat label="Alert phones" value={k?.alerts_devices ?? 0} />
      </div>
      <Btn onClick={connectKite}>Log in to Kite (daily, after 6 AM)</Btn>
      <div className="mt-2 grid grid-cols-2 gap-2">
        <Btn tone="mute" onClick={enableAlerts}>Turn on alerts</Btn>
        <Btn tone="mute" onClick={test} disabled={!k?.alerts_devices}>Send test alert</Btn>
      </div>
      {msg && <p className="mt-2 text-xs text-accent">{msg}</p>}
      <p className="mt-2 text-[11px] text-mute">
        Kite logins expire every day at 6 AM. With alerts on, your phone is notified on weekdays from 8:45 AM if Zerodha
        isn't logged in, and during market hours if live prices drop for 2+ minutes. After logging in, press Start on Home.
      </p>
    </Card>
  );
}

export function SettingsTab({ s, act, logout }: { s: State; act: Act; logout: () => void }) {
  const [liveSheet, setLiveSheet] = useState(false);
  const [pw, setPw] = useState("");
  const [phrase, setPhrase] = useState("");
  const [err, setErr] = useState("");
  const PHRASE = "I UNDERSTAND REAL MONEY IS AT RISK";
  const connectKite = async () => {
    try { const { url } = await api<{ url: string }>("/api/kite/login"); location.href = url; }
    catch (e) { setErr((e as Error).message); }
  };
  const goLive = async () => {
    setErr("");
    try { await api("/api/mode", { mode: "live", password: pw, confirm: phrase }); setLiveSheet(false); setPw(""); setPhrase(""); }
    catch (e) {
      const d = (e as ApiError).detail as { problems?: string[] } | string;
      setErr(typeof d === "object" && d?.problems ? d.problems.join("\n") : String((e as Error).message));
    }
  };
  const L = s.limits;
  return (
    <div className="space-y-3">
      <Card title="Mode">
        <div className="mb-3 flex items-center justify-between">
          <span className="text-sm">Currently</span>
          <Badge tone={s.mode === "live" ? "down" : "accent"}>{s.mode.toUpperCase()}</Badge>
        </div>
        {s.mode === "live"
          ? <Btn tone="accent" onClick={() => act("/api/mode", { mode: "paper" })}>Switch to paper trading</Btn>
          : <Btn tone="down" onClick={() => setLiveSheet(true)}>Enable live trading…</Btn>}
        {s.live_problems.length > 0 && (
          <div className="mt-3 rounded-lg bg-down/10 p-3 text-xs text-down">
            <div className="mb-1 font-semibold">Live trading blocked until:</div>
            <ul className="list-disc pl-4">{s.live_problems.map((p) => <li key={p}>{p}</li>)}</ul>
          </div>
        )}
      </Card>
      <ZerodhaCard s={s} connectKite={connectKite} />
      <Card title="Risk limits (server config)">
        <div className="grid grid-cols-2 gap-3">
          <Stat label="Target" value={L.target_mode === "risk_multiple" ? `${L.target_rr}× risk, net`
            : `${inr(L.target_amount)} ${L.target_mode === "per_share" ? "/unit" : "/trade"} net`} />
          <Stat label="Max trades/day" value={L.max_trades} />
          <Stat label="Max lots" value={L.max_lots} />
          <Stat label="Time stop" value={`${L.max_hold_minutes} min`} />
          <Stat label="Expiry day" value={L.expiry_day_mode} />
          <Stat label="Fast entries" value={L.fast_mode ? "on (intrabar)" : "off"} />
          <Stat label="Trailing stop" value={L.trail_enabled ? (L.let_winners_run ? "on · runs winners" : "on") : "off"} />
          <Stat label="Max loss/trade" value={inr(L.max_loss_per_trade, 0)} />
          <Stat label="Max premium" value={inr(L.max_position_value, 0)} />
          <Stat label="Daily loss limit" value={inr(L.max_daily_loss, 0)} />
          <Stat label="Daily profit stop" value={inr(L.daily_profit_limit, 0)} />
        </div>
        <p className="mt-3 text-[11px] text-mute">Change these in the server’s .env – not from the phone – so a stolen session can’t raise them.</p>
      </Card>
      {s.mode === "paper" && (
        <Card title="Practice trades">
          <HoldButton label="HOLD TO CLEAR TODAY'S PAPER TRADES" onConfirm={() => act("/api/paper/clear_today", {})} />
          <p className="mt-2 text-[11px] text-mute">Removes today's paper trades (e.g. made on simulated prices) and resets today's trade count and P&L. Live history is never touched.</p>
        </Card>
      )}
      <Btn tone="accent" onClick={() => window.location.reload()}>⟳ Reload app</Btn>
      <Btn tone="mute" onClick={logout}>Log out</Btn>
      {err && !liveSheet && <p className="whitespace-pre-line text-xs text-down">{err}</p>}

      <Sheet open={liveSheet} onClose={() => setLiveSheet(false)} title="Enable LIVE trading">
        <p className="mb-3 text-sm text-mute">Real orders will be placed in your Zerodha account. Losses are real. Auto-trading stays stopped until you press Start.</p>
        <input type="password" placeholder="Your PIN / password" value={pw} onChange={(e) => setPw(e.target.value)}
          className="mb-2 w-full rounded-xl border border-line bg-bg p-3 text-base" />
        <input placeholder={`Type: ${PHRASE}`} value={phrase} onChange={(e) => setPhrase(e.target.value)} autoCapitalize="characters"
          className="mb-3 w-full rounded-xl border border-line bg-bg p-3 text-base" />
        {err && <p className="mb-3 whitespace-pre-line text-xs text-down">{err}</p>}
        <Btn tone="down" disabled={phrase !== PHRASE || !pw} onClick={goLive}>Enable live trading</Btn>
      </Sheet>
    </div>
  );
}
