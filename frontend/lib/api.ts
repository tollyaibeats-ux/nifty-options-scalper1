export type Signal = {
  time: string; symbol: string; strategy: string; strategy_name: string; side: string;
  status: "accepted" | "rejected"; reasons: string[]; why: string;
  qty?: number; entry?: number; stop?: number; target?: number; risk?: number; reward?: number; breakeven_wr?: number;
  option?: string; opt_type?: string; lots?: number; fast?: boolean;
};
export type Trade = {
  symbol: string; strategy: string; side: string; qty: number; entry_time: string; entry_price: number;
  exit_time: string; exit_price: number; exit_reason: string; gross_pnl: number; charges: number; net_pnl: number;
  stop: number; target: number; mode: string;
};
export type Candle = { time: number; open: number; high: number; low: number; close: number };
export type Position = {
  symbol: string; strategy: string; strategy_name: string; opt_type: "CE" | "PE"; strike: number; expiry: string;
  lots: number; qty: number; entry_price: number; ltp: number; stop: number; target: number; unrealized_net: number;
  est_charges: number; underlying_ltp: number | null; underlying_stop: number | null; why: string; entry_time: string;
  time_left_sec: number; stop_order_id: string | null; hands_off?: boolean; candles: Candle[];
  initial_stop: number; peak: number; be_price: number; stop_state: "initial" | "breakeven" | "trailing";
};
export type Market = {
  regime?: "UP" | "DOWN" | "RANGE" | "DEAD" | "CHAOS"; range?: { high: number; low: number } | null;
  oi?: { support: number; resistance: number; basis: number } | null;
  ok?: boolean; reasons?: string[]; adx?: number | null; atr_exp?: number | null; vwap_crosses?: number | null;
  gap_pct?: number | null; expiry: string | null; expiry_today: boolean; vix_block: string; event_block: string;
};
export type Metrics = {
  trades: number; win_rate?: number; profit_factor?: number | null; net_total?: number; expectancy?: number;
  expectancy_ci95?: [number, number]; avg_win?: number; avg_loss?: number; max_drawdown?: number;
  max_consecutive_losses?: number; total_charges?: number; reward_risk_realised?: number | null;
  by_strategy?: Record<string, { trades: number; net: number; wins: number }>;
};
export type State = {
  clock: string; mode: "paper" | "live"; running: boolean; phase: string; simulated_data: boolean;
  market_status: string; broker: { name: string; connected: boolean }; feed_connected: boolean;
  indices: Record<string, { ltp: number; change: number; change_pct: number; spark: number[] }>;
  position: Position | null;
  market: Market;
  risk: { completed_trades: number; remaining_trades: number; manual_trades?: number; remaining_manual?: number; realized_net: number; consecutive_losses: number;
          cooldown_until: string | null; order_attempts: number; halted_reason: string; paused: boolean; max_drawdown: number };
  limits: { max_trades: number; max_daily_loss: number | null; daily_profit_limit: number | null;
            max_loss_per_trade: number | null; max_position_value: number | null; target_mode: string;
            target_amount: number; target_rr: number; square_off: string; max_lots: number; max_hold_minutes: number; expiry_day_mode: string;
            fast_mode: boolean; trail_enabled: boolean; let_winners_run: boolean };
  signals: Signal[]; trades_today: Trade[]; day_net: number; day_charges: number;
  performance: Metrics; note: string; live_problems: string[];
  kite?: { state: "connected" | "disconnected" | "expired" | "not_logged_in" | "not_configured";
          logged_in_at: string | null; expires_at: string | null; token_valid: boolean; feed_connected: boolean;
          simulated_data: boolean; alerts_devices: number };
  account?: {
    capital: number; balance: number; realized: number; charges: number; trades: number; wins: number;
    win_pct: number | null; growth_pct: number; max_dd: number; peak: number; best: number | null; worst: number | null;
    start: string; end: string; day: number; days_total: number; started: boolean; finished: boolean;
    daily: Record<string, number>;
  } | null;
  momentum?: { enabled: boolean; only: boolean; rule: string; min_score?: number; max_hold_sec?: number;
               levels?: { high: number | null; low: number | null; call_wall: number | null; put_wall: number | null } | null; target: number; stop: number; lots: number;
               bursts_today: number;
               recent: { time: string; direction: "UP" | "DOWN"; points: number; seconds: number; action: string;
                         kind?: string; level?: number | null; why?: string; score?: number | null; checks?: string[] }[] };
};

export class ApiError extends Error {
  constructor(public status: number, public detail: unknown) {
    super(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
}

export async function api<T = unknown>(path: string, body?: unknown): Promise<T> {
  const r = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    credentials: "same-origin",
    headers: body === undefined ? {} : { "content-type": "application/json", "x-requested-with": "scalper" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new ApiError(r.status, (data as { detail?: unknown }).detail ?? r.statusText);
  return data as T;
}

export const inr = (n: number | null | undefined, d = 2) =>
  n === null || n === undefined ? "—" : `${n < 0 ? "−" : ""}₹${Math.abs(n).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d })}`;
export const pct = (n: number | null | undefined) => (n === null || n === undefined ? "—" : `${(n * 100).toFixed(1)}%`);
export const pnlColor = (n: number | null | undefined) => (!n ? "text-mute" : n > 0 ? "text-up" : "text-down");
