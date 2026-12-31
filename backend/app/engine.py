"""Trading engine for BUYING NIFTY weekly options.

scan NIFTY (futures) -> classify market (up / down / range / dead / chaos) -> run only
the strategies allowed in that regime -> event / expiry / VIX checks -> pick CE (bullish)
or PE (bearish) -> size in lots -> buy -> protective SL at broker -> monitor
(premium target, premium stop, underlying invalidation, time stop, square-off)
-> sell -> record.

Principles
* An order is only "filled" when the broker says so (polled status, filled qty, avg price).
* Unfilled / rejected entries are NOT completed trades (but count as order attempts).
* Every entry gets a resting SL order at the broker immediately after the fill;
  if that cannot be placed, the position is closed at once.
* BUY side only: the engine never opens a short; brokers refuse oversized SELLs.
* Idempotency: deterministic intent key, stored before sending and used as the order tag.
* Any position/order mismatch with the broker halts new entries.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import replace
from collections import deque
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional

from .backtest import compute_metrics
from .broker.base import Broker, BrokerError
from .broker.paper import PaperBroker
from .charges import net_pnl, net_pnl_legs, target_price_for_net
from .config import Settings
from .filters import (OptionQuote, breakeven_price, compute_target, lock_stop, trail_stop, PlanContext, breakeven_win_rate, build_option_plan, event_block, expiry_block,
                      load_events, routed_scan)
from .indicators import build_features
from .marketdata import UNDERLYING, MarketHub
from .models import OrderUpdate, PositionState, Side, Signal, TradePlan, TradeRecord
from .breakout import Alert, BreakoutLog, BreakoutScanner
from .momentum import Levels, MomentumDetector, PriceWindow
from .options import option_type_for, pick_strike, round_tick
from .risk import MANUAL_STRATEGIES, RiskManager
from .store import Store
from .tick_recorder import TickRecorder
from .strategies import GROUPS, NAMES

log = logging.getLogger("engine")
LIVE_CONFIRM_PHRASE = "I UNDERSTAND REAL MONEY IS AT RISK"


class Engine:
    def __init__(self, settings: Settings, store: Store, feed, broker: Broker):
        self.s = settings
        self.store = store
        self.feed = feed
        self.broker = broker
        self.hub = MarketHub()
        self.risk = RiskManager(settings)
        self.mode = "live" if broker.is_live else "paper"
        self.running = False
        self.phase = "IDLE"            # IDLE | ENTRY_PENDING | OPEN | EXITING | EXIT_FAILED
        self.pos: Optional[PositionState] = None
        self.signals: deque = deque(maxlen=40)
        self.note = ""
        self.regime: dict = {}
        self.events = load_events(settings.events_file)
        self.lock = asyncio.Lock()
        self._last_minute: Optional[datetime] = None
        self._last_sl_check = 0.0
        self._breach_since: Optional[datetime] = None
        self._broker_bad_since: Optional[datetime] = None
        self._perf_cache: dict = {}
        self._tasks: list[asyncio.Task] = []
        self._last_fast_scan = 0.0
        self._order_events: dict[str, asyncio.Event] = {}
        # simulated prices are not worth keeping; real Kite ticks are
        self.recorder = TickRecorder(settings.tick_dir) if (settings.record_ticks and not feed.is_simulated) else None
        self._logged_keys: set = set()
        self.pending: Optional[dict] = None   # signal waiting for a pullback (PULLBACK_ATR)
        self.momo = MomentumDetector()
        self.fut_win = PriceWindow(60)               # NIFTY futures – the traded instrument confirms the index
        self.opt_win: dict[str, PriceWindow] = {}    # option premiums (subscribed strikes around ATM)
        self._lv_cache: Optional[tuple] = None
        self.momo_recent: deque = deque(maxlen=30)   # bursts seen today (newest first)
        # breakout alerts (alerts only): see breakout.py
        self.breakout = BreakoutScanner()
        self.breakout_log = BreakoutLog(Path(self.s.tick_dir).parent / "breakout_alerts.jsonl")
        self.on_breakout = None                      # callback(Alert) – phone push, set by the app
        self._restore_breakout()

    # =============================================================== lifecycle
    def now(self) -> datetime:
        return self.feed.clock.now()

    @property
    def chain(self):
        return getattr(self.feed, "chain", None)

    def on_order_update(self, order_id: str) -> None:
        """Broker pushed an order change (Kite WebSocket order update / paper fill): wake any waiter now."""
        ev = self._order_events.get(str(order_id))
        if ev is not None:
            ev.set()

    async def start(self) -> None:
        if hasattr(self.broker, "listeners"):
            self.broker.listeners.append(self.on_order_update)
        if hasattr(self.feed, "order_update_cb"):
            self.feed.order_update_cb = self.on_order_update
        await asyncio.to_thread(self.feed.seed_history, self.hub)
        self._restore_risk()
        self._refresh_perf()
        self._recenter_chain()
        self._tasks = [asyncio.create_task(self.feed.run(self._on_tick)),
                       asyncio.create_task(self._timer_loop()),
                       asyncio.create_task(self._reconcile_loop())]
        if self.recorder is not None:
            self._tasks.append(asyncio.create_task(self.recorder.run()))
        self.event("INFO", f"engine started ({self.mode}, data={'SIMULATED' if self.feed.is_simulated else 'KITE'})")
        self._auto_resume()

    def _auto_resume(self) -> None:
        """Paper only: if auto-trading was on before a restart (deploy, Kite login, crash), switch it back on.
        Not on simulated prices (Kite not logged in yet) and not after an emergency stop."""
        if self.mode != "paper" or not self.s.auto_resume_paper or self.feed.is_simulated:
            return
        if self.store.get("auto_on:paper") == "":      # never set = on; "" = turned off by emergency stop
            return
        if self.store.get(f"halt:paper:{self.now().date().isoformat()}"):
            return
        self.running = True
        self.risk.st.manual_pause = False
        self.event("INFO", "automated trading RESUMED after restart (paper)")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()

    def _restore_risk(self) -> None:
        """Daily risk counters survive restarts: rebuilt from today's trades + a persisted kill switch."""
        today = self.now().date()
        trades = self.store.trades(day=today.isoformat(), mode=self.mode, limit=5000)
        halted = self.store.get(f"halt:{self.mode}:{today.isoformat()}") or ""
        self.risk.restore(today, trades, halted, tz=self.now().tzinfo)
        st = self.risk.st
        if trades or halted:
            self.event("INFO", f"restored today's risk state: {st.completed_trades} auto + {st.manual_trades} manual "
                               f"trades, net ₹{st.realized_net:,.0f}" + (f", halted: {halted}" if halted else ""))

    def event(self, level: str, msg: str) -> None:
        log.log(logging.CRITICAL if level == "CRIT" else logging.WARNING if level == "WARN" else logging.INFO, msg)
        try:
            self.store.event(self.now(), level, msg)
        except Exception:
            log.exception("event store failed")

    # =============================================================== data
    def _on_tick(self, tick, vol) -> None:
        self.hub.update(tick, vol)
        if tick.symbol == self.s.index_symbol:
            self.momo.add(tick.ts, tick.ltp)
        elif tick.symbol == UNDERLYING:
            self.fut_win.add(tick.ts, tick.ltp)
        elif tick.symbol.startswith("NIFTY") and tick.symbol[-2:] in ("CE", "PE"):
            self.opt_win.setdefault(tick.symbol, PriceWindow(60)).add(tick.ts, tick.ltp)
        if self.recorder is not None:
            self.recorder.add(tick)
        if isinstance(self.broker, PaperBroker):
            self.broker.on_tick(tick.symbol, tick.ltp)
        if self.pos and tick.symbol == self.pos.symbol:
            p = self.pos
            p.ltp = tick.ltp
            p.extra["mfe"] = max(p.extra.get("mfe", 0.0), tick.ltp - p.entry_price)   # best / worst premium
            p.extra["mae"] = min(p.extra.get("mae", 0.0), tick.ltp - p.entry_price)   # points while in the trade
            p.unrealized = round(net_pnl(p.entry_price, tick.ltp, p.qty, 0.0, self.s.brokerage_per_order)[0], 2)

    def _spot(self) -> Optional[float]:
        t = self.hub.last_tick.get(self.s.index_symbol) or self.hub.last_tick.get(UNDERLYING)
        if t:
            return t.ltp
        df = self.hub.frame(self.s.index_symbol)
        return float(df["close"].iloc[-1]) if len(df) else None

    def _expiry(self, d: date) -> Optional[date]:
        return self.chain.nearest_expiry(d) if self.chain else None

    def oi_levels(self) -> Optional[dict]:
        """Strike with the most PUT open interest below spot = support; most CALL OI above = resistance."""
        spot = self._spot()
        if not self.chain or spot is None:
            return None
        exp = self._expiry(self.now().date())
        if exp is None:
            return None
        best_put, best_call = (None, 0), (None, 0)
        for o in self.chain.around(exp, spot, self.s.strike_step, self.s.chain_width):
            oi = self.hub.oi.get(o.tradingsymbol, 0)
            if o.opt_type == "PE" and o.strike < spot and oi > best_put[1]:
                best_put = (o.strike, oi)
            if o.opt_type == "CE" and o.strike > spot and oi > best_call[1]:
                best_call = (o.strike, oi)
        if best_put[0] is None or best_call[0] is None:
            return None
        fut = self.hub.last_tick.get(UNDERLYING)
        idx = self.hub.last_tick.get(self.s.index_symbol)
        basis = (fut.ltp - idx.ltp) if (fut and idx) else 0.0
        return {"support": best_put[0], "resistance": best_call[0], "basis": round(basis, 2),
                "put_oi": best_put[1], "call_oi": best_call[1]}

    def _recenter_chain(self) -> None:
        """Keep the options around ATM subscribed so quotes are ready when a signal fires."""
        spot = self._spot()
        if not self.chain or spot is None:
            return
        exp = self._expiry(self.now().date())
        if exp is None:
            return
        syms = [o.tradingsymbol for o in self.chain.around(exp, spot, self.s.strike_step, self.s.chain_width)]
        if self.pos:
            syms.append(self.pos.symbol)
        self.feed.ensure_options(syms)

    async def _timer_loop(self) -> None:
        while True:
            try:
                await self._tick_timer()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("timer loop error")
                self.risk.halt(f"internal error: {e}")
                self.event("CRIT", f"internal error, entries halted: {e}")
            await asyncio.sleep(0.1)

    async def _tick_timer(self) -> None:
        now = self.now()
        minute = now.replace(second=0, microsecond=0)
        if self.s.momentum_enabled:
            await self._momentum_tick(now)
        try:
            self._breakout_tick(now)
        except Exception:                                   # alerts must never disturb trading
            log.exception("breakout scan failed")
        if self.pos is not None and self.phase in ("OPEN", "EXIT_FAILED"):
            await self._monitor(now)
        if self.pending is not None and self.phase == "IDLE":
            await self._check_pullback(now)
        if self._last_minute is None or minute > self._last_minute:
            self.hub.flush(now)
            self._last_minute = minute
            self._logged_keys.clear()
            self._recenter_chain()
            if self.pos is not None and self.phase == "OPEN":
                await self._on_bar_close(now)
            if self.phase == "IDLE" and self.pending is None:
                await self._scan(now)
            return
        # fast mode: re-check the still-forming candle every few seconds so entries happen
        # the moment a level breaks, not up to a minute later at the candle close
        s = self.s
        loop_t = asyncio.get_running_loop().time()
        if (s.fast_mode and self.phase == "IDLE" and self.pending is None and (now - minute).total_seconds() >= s.fast_min_bar_sec
                and loop_t - self._last_fast_scan >= s.fast_eval_sec):
            self._last_fast_scan = loop_t
            await self._scan(now, provisional=True)

    # =============================================================== scanning
    def _vix_block(self) -> str:
        df = self.hub.frame(self.s.vix_symbol)
        t = self.hub.last_tick.get(self.s.vix_symbol)
        if df.empty or not t:
            return ""
        today = df[df.index.date == df.index[-1].date()]
        if today.empty:
            return ""
        chg = (t.ltp / float(today["open"].iloc[0]) - 1) * 100
        return f"India VIX spiking (+{chg:.1f}%)" if chg >= self.s.vix_spike_pct else ""

    async def _scan(self, now: datetime, provisional: bool = False) -> None:
        """provisional=True: evaluate the still-forming candle (fast mode). Its volume is
        projected to a full minute so volume filters compare like with like."""
        s = self.s
        if s.momentum_only:
            self.note = "momentum-only mode: waiting for a sudden NIFTY burst"
            return
        if not (s.trading_start <= now.time() <= s.last_entry):
            self.note = "outside entry window"
            return
        minute = now.replace(second=0, microsecond=0)
        expected_bar = minute - timedelta(minutes=1)
        key = UNDERLYING if self.hub.bars.get(UNDERLYING) else s.index_symbol
        snap = self.hub.snapshot(key)
        if provisional:
            cur = self.hub.current.get(key)
            if not cur or cur["ts"] != minute:
                return
            elapsed = max(1.0, (now - minute).total_seconds())
            forming = dict(cur)
            forming["volume"] = cur["volume"] * 60.0 / elapsed
            snap = snap + [forming]
            expected_bar = minute
        ctx = {"allow_short": True, "min_rs": 0.004, "open_settle_minutes": s.open_settle_minutes,
               "open_window_end": s.open_window_end, "gap_min_pct": s.gap_min_pct}
        oi = self.oi_levels()
        if oi:
            ctx.update(oi_support=oi["support"], oi_resistance=oi["resistance"], basis=oi["basis"])

        def compute():
            df = MarketHub.to_frame(snap)
            if len(df) < 60 or df.index[-1] != expected_bar:
                return None, None, "", [], ""
            f = build_features(df, s.open_settle_minutes)
            rows = list(f.itertuples())
            sig, regime, why, conflict = routed_scan(rows, len(rows) - 1, "NIFTY", s, ctx)
            return rows[-1], sig, regime, why, conflict

        row, sig, regime, regime_why, conflict = await asyncio.to_thread(compute)
        if row is None:
            if not provisional:
                self.note = "waiting for underlying data"
            return
        if provisional and sig is None:
            return
        if self.phase != "IDLE":      # something else started while we computed
            return
        nan = lambda x: x is None or (isinstance(x, float) and math.isnan(x))
        rng = None
        if regime == "RANGE":
            rng = {"high": round(row.rng_high, 1), "low": round(row.rng_low, 1)}
        if not provisional:
            self.regime = {"regime": regime, "ok": regime in ("UP", "DOWN", "RANGE"), "reasons": regime_why,
                           "range": rng, "oi": oi,
                           "adx": None if nan(row.h_adx) else round(row.h_adx, 1),
                           "atr_exp": None if nan(row.atr_exp) else round(row.atr_exp, 2),
                           "vwap_crosses": None if nan(row.vwap_x) else int(row.vwap_x),
                           "gap_pct": None if nan(row.gap_pct) else round(row.gap_pct * 100, 2)}
        if conflict:
            self._log_signal(now, "NIFTY", "-", "-", "rejected", [conflict])
        if not sig:
            return

        reasons: list[str] = []
        ok, why = self.risk.can_enter(now, "NIFTY", sig.side.value)
        if not ok:
            reasons.append(why)
        expiry = self._expiry(now.date())
        for blk in (event_block(now, self.events), expiry_block(now, expiry, s), self._vix_block()):
            if blk:
                reasons.append(blk)
        if GROUPS.get(sig.strategy) == "range" and expiry == now.date() and not s.range_on_expiry_day:
            reasons.append("range trades off on expiry day")
        if not getattr(self.feed, "connected", True):
            reasons.append("market data disconnected")
        if not self.running:
            reasons.append("auto-trading off")

        typ = option_type_for(sig.side)
        spot = self._spot() or sig.ref_price
        choice = s.range_strike_choice if GROUPS.get(sig.strategy) == "range" else s.strike_choice
        strike = pick_strike(spot, sig.side, s.strike_step, choice)
        contract = self.chain.contract(expiry, strike, typ) if (self.chain and expiry) else None
        extra = {"option": contract.tradingsymbol if contract else f"{int(strike)} {typ}", "opt_type": typ}
        plan = None
        if contract is None:
            reasons.append("option contract not found")
        else:
            self.feed.ensure_options([contract.tradingsymbol])
            qt = self.hub.last_tick.get(contract.tradingsymbol)
            if qt is None:
                reasons.append("waiting for option quote")
            elif not reasons:
                broker_ok = await asyncio.to_thread(self._broker_ok)
                try:
                    cash = await asyncio.to_thread(self.broker.available_cash)
                except BrokerError:
                    cash = 0.0
                q = OptionQuote(contract, qt.ltp, qt.bid, qt.ask, self.hub.data_age(contract.tradingsymbol))
                plan, preasons = build_option_plan(sig, q, s, PlanContext(cash, broker_ok, self.hub.data_age(key)))
                reasons += preasons
                if plan:
                    extra.update({"lots": plan.lots, "qty": plan.qty, "entry": plan.entry_est, "stop": plan.stop,
                                  "target": plan.target, "risk": round(plan.est_risk, 2),
                                  "reward": round(plan.est_reward, 2), "breakeven_wr": round(breakeven_win_rate(plan), 3)})
        if reasons:
            self._log_signal(now, "NIFTY", sig.strategy, sig.side.value, "rejected", reasons, sig.reason, extra,
                             provisional)
            return
        if s.pullback_atr > 0 and not provisional:
            level = round(sig.ref_price - sig.side.sign * s.pullback_atr * sig.atr, 2)
            self.pending = {"sig": sig, "level": level, "contract": contract, "key": key,
                            "until": now + timedelta(minutes=s.pullback_bars)}
            self._log_signal(now, "NIFTY", sig.strategy, sig.side.value, "waiting", [f"buy on dip to {level:.0f}"],
                             sig.reason, extra, provisional)
            return
        if s.pullback_atr > 0:
            return                      # pullback entries wait for a closed candle
        self._log_signal(now, "NIFTY", sig.strategy, sig.side.value, "accepted", [], sig.reason, extra, provisional)
        await self._enter(plan, now)

    async def _check_pullback(self, now: datetime) -> None:
        """Buy when NIFTY dips back to the pullback level; give up if the stop breaks or time runs out."""
        pd_ = self.pending
        sig, s = pd_["sig"], self.s
        und = self.hub.last_tick.get(pd_["key"]) or self.hub.last_tick.get(s.index_symbol)
        if und is None:
            return
        bull = sig.side is Side.BUY
        if now >= pd_["until"] or not (s.trading_start <= now.time() <= s.last_entry):
            self.pending = None
            self.event("INFO", f"{sig.strategy}: no pullback to {pd_['level']:.0f}; signal dropped")
            return
        if (und.ltp - sig.stop) * sig.side.sign <= 0:
            self.pending = None
            self.event("INFO", f"{sig.strategy}: NIFTY broke the stop before the pullback entry; signal dropped")
            return
        if (und.ltp > pd_["level"]) if bull else (und.ltp < pd_["level"]):
            return
        self.pending = None
        ok, why = self.risk.can_enter(now, "NIFTY", sig.side.value)
        if not ok or not self.running:
            return
        c = pd_["contract"]
        qt = self.hub.last_tick.get(c.tradingsymbol)
        if qt is None:
            return
        broker_ok = await asyncio.to_thread(self._broker_ok)
        try:
            cash = await asyncio.to_thread(self.broker.available_cash)
        except BrokerError:
            cash = 0.0
        sig2 = replace(sig, ref_price=und.ltp)
        q = OptionQuote(c, qt.ltp, qt.bid, qt.ask, self.hub.data_age(c.tradingsymbol))
        plan, reasons = build_option_plan(sig2, q, s, PlanContext(cash, broker_ok, self.hub.data_age(pd_["key"])))
        if not plan:
            self._log_signal(now, "NIFTY", sig.strategy, sig.side.value, "rejected", reasons, sig.reason)
            return
        self._log_signal(now, "NIFTY", sig.strategy, sig.side.value, "accepted", ["bought the pullback"], sig.reason,
                         {"option": c.tradingsymbol, "lots": plan.lots, "entry": plan.entry_est, "stop": plan.stop,
                          "target": plan.target})
        await self._enter(plan, now)

    def _log_signal(self, now, sym, strat, side, status, reasons, why="", extra=None, fast=False):
        # fast mode re-checks every few seconds: log each setup/outcome once per minute, not every 3 s
        key = (now.strftime("%H:%M"), strat, side, status, reasons[0] if reasons else "")
        if key in self._logged_keys:
            return
        self._logged_keys.add(key)
        direction = {"BUY": "bullish", "SELL": "bearish"}.get(side, side)
        self.signals.appendleft({"time": now.strftime("%H:%M:%S" if fast else "%H:%M"), "symbol": sym,
                                 "strategy": strat, "strategy_name": NAMES.get(strat, ""), "side": direction,
                                 "status": status, "reasons": reasons, "why": why, "fast": fast, **(extra or {})})

    def _broker_ok(self) -> bool:
        ok = self.broker.healthy()
        now = self.now()
        if ok:
            self._broker_bad_since = None
        else:
            self._broker_bad_since = self._broker_bad_since or now
            if (now - self._broker_bad_since).total_seconds() > 60:
                self.risk.halt("broker connectivity lost")
        return ok

    # =============================================================== orders
    async def _call(self, fn, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    async def _wait_final(self, oid: str, timeout: float) -> OrderUpdate:
        """Wait for a final order state. Wakes instantly on a broker order-update push;
        falls back to polling every 0.5 s in case a push is missed."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        ev = self._order_events.setdefault(str(oid), asyncio.Event())
        try:
            upd = await self._call(self.broker.order_status, oid)
            while not upd.is_final and loop.time() < end:
                ev.clear()
                try:
                    await asyncio.wait_for(ev.wait(), timeout=min(0.5, max(0.01, end - loop.time())))
                except asyncio.TimeoutError:
                    pass
                upd = await self._call(self.broker.order_status, oid)
            return upd
        finally:
            self._order_events.pop(str(oid), None)

    async def _cancel_and_settle(self, oid: str) -> OrderUpdate:
        try:
            await self._call(self.broker.cancel_order, oid)
        except BrokerError as e:
            log.info("cancel %s: %s", oid, e)
        return await self._wait_final(oid, 5)

    def _px(self, symbol: str, side: Side, buffer_ticks: int) -> float:
        t = self.hub.last_tick[symbol]
        tick = self.s.tick_size
        if side is Side.BUY:
            p = (t.ask or t.ltp) + buffer_ticks * tick
        else:
            p = (t.bid or t.ltp) - buffer_ticks * tick
        return round(max(tick, round(p / tick) * tick), 2)

    async def _enter(self, plan: TradePlan, now: datetime) -> None:
        sig, s = plan.signal, self.s
        tick = s.tick_size
        # manual / one-tap trades may repeat within a minute: their key includes seconds
        stamp = f"{sig.bar_time:%H%M%S}" if sig.strategy in ("MANUAL", "SCALP", "MOMO") else f"{sig.bar_time:%H%M}"
        intent = f"{plan.opt_type}{int(plan.strike)}{stamp}{sig.strategy}"
        key = f"{now:%Y%m%d}:{intent}"
        async with self.lock:
            if self.store.intent_exists(key):
                self.event("WARN", f"duplicate intent {key} suppressed")
                return
            try:
                existing = [o for o in await self._call(self.broker.orders) if o.tag == intent]
            except BrokerError as e:
                self.event("WARN", f"cannot list orders before entry: {e}")
                return
            if existing:
                self.event("CRIT", f"order with tag {intent} already at broker; entry suppressed")
                self.risk.halt("unexpected existing order")
                return
            # re-validate against CURRENT prices – the market may have moved since the bar closed
            price = self._px(plan.symbol, Side.BUY, s.marketable_limit_buffer_ticks)
            price = min(price, round(plan.entry_est + s.marketable_limit_buffer_ticks * tick, 2))   # never chase
            und = self.hub.last_tick.get(UNDERLYING) or self.hub.last_tick.get(s.index_symbol)
            und_room = (und.ltp - plan.underlying_stop) * sig.side.sign if und else 0
            worst = -net_pnl(price, plan.stop - 2 * s.slippage_ticks_per_side * tick, plan.qty, 0.0,
                             s.brokerage_per_order)[0]
            hands_off = s.manual_hands_off and sig.strategy in ("MANUAL", "SCALP")
            if und_room <= 0 or price - plan.stop < 2 * tick or (
                    not hands_off and worst > (s.max_loss_per_trade or 0) * 1.05):
                self.event("INFO", f"{plan.symbol}: price moved before entry; skipped, no order sent")
                return
            self.risk.record_order_attempt(now)
            self.phase = "ENTRY_PENDING"
            req = dict(symbol=plan.symbol, side="BUY", qty=plan.qty, order_type="LIMIT", price=price, tag=intent,
                       exchange="NFO")
            self.store.audit(now, self.mode, key, "place", "", req)
            try:
                oid = await self._call(self.broker.place_order, **req)
            except BrokerError as e:
                self.store.audit(self.now(), self.mode, key, "error", "", {"error": str(e)})
                self.event("WARN", f"entry order failed: {e}")
                self.risk.on_entry_failed()
                self.phase = "IDLE"
                return
            self.store.audit(self.now(), self.mode, key, "accepted", oid, {})
            upd = await self._wait_final(oid, s.entry_fill_timeout_sec)
            if not upd.is_final:
                upd = await self._cancel_and_settle(oid)
            self.store.audit(self.now(), self.mode, key, "final", oid, upd.__dict__)
            if upd.filled_qty <= 0:
                self.event("INFO", f"entry {plan.symbol} not filled ({upd.status} {upd.status_message}) – not counted")
                self.risk.on_entry_failed()
                self.phase = "IDLE"
                return
            if upd.filled_qty < plan.qty:
                self.event("WARN", f"partial fill {upd.filled_qty}/{plan.qty} {plan.symbol}; remainder cancelled")
            self.risk.on_entry_filled()
            qty, entry = upd.filled_qty, round(upd.avg_price, 2)
            slip = s.slippage_ticks_per_side * tick
            stop = round(entry - (plan.entry_est - plan.stop), 2)        # keep planned premium distance
            hard = round(entry - (plan.entry_est - plan.hard_stop), 2) if plan.hard_stop else stop
            if sig.strategy in ("MANUAL", "SCALP", "MOMO") and plan.target > plan.entry_est:
                target = round(entry + (plan.target - plan.entry_est), 2)   # keep the user's chosen distance
            else:
                target = compute_target(entry, stop, qty, plan.lot_size, s)
            be = breakeven_price(entry, qty, s)
            lots_now = max(1, qty // max(1, plan.lot_size))
            split = round(entry + s.split_at_points, 2) if (s.split_at_points > 0 and lots_now >= 2) else None
            self.pos = PositionState(symbol=plan.symbol, strategy=sig.strategy, side=Side.BUY, qty=qty,
                                     entry_price=entry, entry_time=self.now(), stop=hard, target=target, ltp=entry,
                                     extra={"intent": key, "tag": intent, "direction": sig.side.value,
                                            "opt_type": plan.opt_type, "strike": plan.strike,
                                            "expiry": plan.expiry.isoformat() if plan.expiry else "",
                                            "lots": max(1, qty // max(1, plan.lot_size)),
                                            "underlying_stop": plan.underlying_stop, "why": sig.reason,
                                            "initial_stop": stop, "initial_hard": hard, "soft_stop": stop,
                                            "orig_qty": qty, "legs": [], "split": split, "lot_size": plan.lot_size,
                                            "peak": entry, "be_price": be, "last_stop_move": 0.0})
            extra_txt = f" (judged on candle close, broker stop {hard})" if hard != stop else ""
            self.event("INFO", f"BOUGHT {qty} {plan.symbol} @ {entry} stop {stop}{extra_txt} target {target} "
                               f"[{sig.strategy}: {sig.reason}]")
            if s.manual_hands_off and sig.strategy in ("MANUAL", "SCALP"):
                # fully manual: no resting stop, no target, no time stop, no square-off – you exit yourself
                self.pos.extra["hands_off"] = True
                self.phase = "OPEN"
                return
            buf = s.stop_limit_buffer_ticks * tick
            sl_req = dict(symbol=plan.symbol, side="SELL", qty=qty, order_type="SL", trigger_price=hard,
                          price=round(max(tick, hard - buf), 2), tag=(intent[:18] + "SL"), exchange="NFO")
            self.store.audit(self.now(), self.mode, key, "place_sl", "", sl_req)
            try:
                self.pos.stop_order_id = await self._call(self.broker.place_order, **sl_req)
                self.store.audit(self.now(), self.mode, key, "sl_accepted", self.pos.stop_order_id, {})
            except BrokerError as e:
                self.event("CRIT", f"protective stop FAILED ({e}); closing position immediately")
                self.phase = "OPEN"
                await self._exit_locked("sl_failed")
                return
            self.phase = "OPEN"

    # =============================================================== monitoring
    async def _monitor(self, now: datetime) -> None:
        p = self.pos
        if p is None:
            return
        if self.phase == "EXIT_FAILED":
            if (now - p.extra.get("last_exit_try", now - timedelta(seconds=99))).total_seconds() > 10:
                async with self.lock:
                    await self._exit_locked(p.extra.get("exit_reason", "retry"))
            return
        loop = asyncio.get_running_loop()
        if p.stop_order_id and loop.time() - self._last_sl_check > 1.0:
            self._last_sl_check = loop.time()
            try:
                sl = await self._call(self.broker.order_status, p.stop_order_id)
            except BrokerError as e:
                self.event("WARN", f"SL status check failed: {e}")
                sl = None
            if sl and sl.status == "COMPLETE":
                async with self.lock:
                    await self._finalize(sl.avg_price, self._stop_reason(p))
                return
            if sl and sl.status in ("REJECTED", "CANCELLED"):
                self.event("CRIT", f"protective stop {sl.status}: {sl.status_message}; exiting")
                async with self.lock:
                    p.stop_order_id = None
                    await self._exit_locked("sl_missing")
                return
        s = self.s
        if p.extra.get("hands_off"):
            p.extra["peak"] = max(p.extra.get("peak", p.entry_price), p.ltp)
            return                    # fully manual trade: only EXIT NOW closes it
        if p.extra.get("split") is not None and p.ltp >= p.extra["split"]:
            async with self.lock:
                await self._sell_half(p)
            return
        held = (now - p.entry_time).total_seconds()
        reason = ""
        if self.risk.must_square_off(now):
            reason = "square_off"
        elif p.ltp >= p.target:
            reason = "target"
        elif held >= s.max_hold_minutes * 60 or (p.strategy == "MOMO" and held >= s.momentum_max_hold_sec):
            reason = "time_stop"
        elif p.strategy == "MOMO" and self._momentum_faded(p):
            reason = "fade"       # NIFTY gave back too much of the move – momentum is gone
        elif (s.scratch_minutes and held >= s.scratch_minutes * 60
              and max(p.extra.get("peak", p.entry_price), p.ltp) < p.entry_price + s.scratch_points):
            reason = "scratch"    # never got going – get out before the stop
        elif s.stop_basis != "premium" and not s.stop_on_close:
            und = self.hub.last_tick.get(UNDERLYING) or self.hub.last_tick.get(s.index_symbol)
            d = Side(p.extra["direction"])
            if und and (und.ltp - p.extra["underlying_stop"]) * d.sign <= 0:
                reason = "stop"   # the NIFTY level that invalidates the idea was broken
        if reason:
            async with self.lock:
                await self._exit_locked(reason)
            return
        if p.stop - p.ltp > 2 * self.s.stop_limit_buffer_ticks * self.s.tick_size:
            self._breach_since = self._breach_since or now
            if (now - self._breach_since).total_seconds() > 3:
                self.event("WARN", "premium below stop but SL not filled; forcing exit")
                async with self.lock:
                    await self._exit_locked(self._stop_reason(p))
            return
        self._breach_since = None
        await self._update_trailing(p, loop.time())

    @staticmethod
    def _stop_reason(p: PositionState) -> str:
        """'trail' when the stop had been moved up (breakeven / trailing), else a normal 'stop'."""
        moved = p.stop > p.extra.get("initial_hard", p.extra.get("initial_stop", p.stop)) + 1e-9
        return ("lock" if p.extra.get("locked") else "trail") if moved else "stop"

    async def _update_trailing(self, p: PositionState, loop_t: float) -> None:
        """Move the broker stop up as the premium makes new highs (breakeven at +1R, then trail)."""
        s = self.s
        p.extra["peak"] = max(p.extra.get("peak", p.entry_price), p.ltp)
        if not p.stop_order_id:
            return
        new = trail_stop(p.entry_price, p.extra["initial_stop"], p.stop, p.extra["peak"], p.extra["be_price"], s)
        if not s.stop_on_close:
            new = lock_stop(p.entry_price, p.extra["peak"], new, p.extra["be_price"], s)
        await self._move_stop(p, new, loop_t)

    async def _move_stop(self, p: PositionState, new: float, loop_t: float, force: bool = False) -> None:
        """Raise the resting broker stop to ``new`` (never lowers it)."""
        s = self.s
        if not p.stop_order_id:
            return
        tick = s.tick_size
        if new < p.stop + 2 * tick or new > p.ltp - 2 * tick:
            return                                   # not worth a modification / too close to market
        if not force and loop_t - p.extra.get("last_stop_move", 0.0) < s.min_stop_update_sec:
            return
        p.extra["last_stop_move"] = loop_t
        limit = round(max(tick, new - s.stop_limit_buffer_ticks * tick), 2)
        try:
            await self._call(self.broker.modify_order, p.stop_order_id, trigger_price=new, price=limit)
        except BrokerError as e:
            self.event("WARN", f"could not move stop to {new}: {e}")
            return
        self.store.audit(self.now(), self.mode, p.extra["intent"], "move_stop", p.stop_order_id,
                         {"from": p.stop, "to": new, "peak": p.extra["peak"]})
        label = "breakeven" if new <= p.extra["be_price"] + 1e-9 else "trailing"
        if s.lock_steps and new >= p.entry_price:
            p.extra["locked"] = True
            label = "profit-lock"
        self.event("INFO", f"{label} stop {p.symbol}: {p.stop} -> {new} (best {p.extra['peak']})")
        p.stop = new
        p.extra["soft_stop"] = max(p.extra.get("soft_stop", new), new)

    async def _on_bar_close(self, now: datetime) -> None:
        """Checks made only on a CLOSED 1-minute candle (STOP_ON_CLOSE): NIFTY invalidation, the first
        premium stop, and profit locks. The wider broker stop keeps guarding in between."""
        p, s = self.pos, self.s
        if p is None or not s.stop_on_close or p.extra.get("hands_off"):
            return
        reason = ""
        if s.stop_basis != "premium":
            key = UNDERLYING if self.hub.bars.get(UNDERLYING) else s.index_symbol
            bars = self.hub.bars.get(key)
            if bars:
                close = bars[-1]["close"]
                d = Side(p.extra["direction"])
                if (close - p.extra["underlying_stop"]) * d.sign <= 0:
                    reason = "stop"
        if not reason and s.stop_basis != "nifty" and p.ltp <= p.extra.get("soft_stop", p.stop):
            reason = self._stop_reason(p)
        if reason:
            self.event("INFO", f"{p.symbol}: stop confirmed on candle close")
            async with self.lock:
                await self._exit_locked(reason)
            return
        new = lock_stop(p.entry_price, p.ltp, p.stop, p.extra["be_price"], s)
        if new > p.stop:
            await self._move_stop(p, new, asyncio.get_running_loop().time(), force=True)

    async def _sell_half(self, p: PositionState) -> None:
        """Book half the lots at the first target; the rest keeps running with its stop at breakeven."""
        s = self.s
        p.extra["split"] = None
        lot = max(1, p.extra.get("lot_size", 1))
        hq = (p.qty // lot // 2) * lot
        if hq <= 0:
            return
        self.phase = "EXITING"          # quantity is changing: keep reconciliation quiet
        try:
            await self._sell_half_inner(p, hq)
        finally:
            if self.pos is not None and self.phase == "EXITING":
                self.phase = "OPEN"

    async def _sell_half_inner(self, p: PositionState, hq: int) -> None:
        s = self.s
        if p.stop_order_id:
            sl = await self._cancel_and_settle(p.stop_order_id)
            if sl.status == "COMPLETE":
                p.stop_order_id = None
                await self._finalize(sl.avg_price, self._stop_reason(p))
                return
            if not sl.is_final:
                self.event("CRIT", "could not cancel SL to book half; will exit fully")
                await self._exit_locked("split_failed")
                return
            p.stop_order_id = None
            if sl.filled_qty:
                p.extra["legs"].append((sl.filled_qty, sl.avg_price))
                p.qty -= sl.filled_qty
        fills, left = await self._sell_qty(p, min(hq, p.qty), "H")
        for q, px in fills:
            p.extra["legs"].append((q, px))
            p.qty -= q
        if p.qty <= 0:
            await self._finalize(p.extra["legs"][-1][1], "target")
            return
        tick = s.tick_size
        new = max(p.stop, p.extra["be_price"])
        sl_req = dict(symbol=p.symbol, side="SELL", qty=p.qty, order_type="SL", trigger_price=new,
                      price=round(max(tick, new - s.stop_limit_buffer_ticks * tick), 2),
                      tag=(p.extra["tag"][:17] + "S2"), exchange="NFO")
        try:
            p.stop_order_id = await self._call(self.broker.place_order, **sl_req)
            p.stop = new
            p.extra["soft_stop"] = max(p.extra.get("soft_stop", new), new)
            self.event("INFO", f"booked {sum(q for q, _ in fills)} {p.symbol} at the first target; "
                               f"rest {p.qty} runs with stop at breakeven {new}")
        except BrokerError as e:
            self.event("CRIT", f"stop for the remaining half FAILED ({e}); closing")
            await self._exit_locked("sl_failed")

    async def _exit_locked(self, reason: str) -> None:
        """Sell the option we hold. Caller must hold self.lock."""
        p = self.pos
        if p is None:
            return
        self.phase = "EXITING"
        p.extra["exit_reason"] = reason
        p.extra["last_exit_try"] = self.now()
        fills: list[tuple[int, float]] = list(p.extra.get("fills", []))
        if p.stop_order_id:
            sl = await self._cancel_and_settle(p.stop_order_id)
            if sl.status == "COMPLETE":
                p.stop_order_id = None
                await self._finalize(sl.avg_price, self._stop_reason(p))
                return
            if not sl.is_final:
                self.event("CRIT", "could not cancel SL order; will retry")
                self.phase = "EXIT_FAILED"
                return
            if sl.filled_qty:
                fills.append((sl.filled_qty, sl.avg_price))
            p.stop_order_id = None
        remaining = p.qty - sum(q for q, _ in fills)
        more, remaining = await self._sell_qty(p, remaining, "X")
        fills += more
        p.extra["fills"] = fills
        if remaining > 0:
            self.phase = "EXIT_FAILED"
            self.risk.halt("exit not confirmed")
            self.event("CRIT", f"EXIT NOT CONFIRMED: {remaining} {p.symbol} still open – retrying; check Kite now")
            return
        avg = sum(q * px for q, px in fills) / sum(q for q, _ in fills)
        await self._finalize(round(avg, 2), reason)

    async def _sell_qty(self, p: PositionState, remaining: int, code: str) -> tuple[list, int]:
        """Sell ``remaining`` units with marketable limit orders (up to 5 tries). Returns (fills, unsold)."""
        fills: list[tuple[int, float]] = []
        for attempt in range(5):
            if remaining <= 0 or p.symbol not in self.hub.last_tick:
                break
            price = self._px(p.symbol, Side.SELL, self.s.marketable_limit_buffer_ticks * (attempt + 1))
            req = dict(symbol=p.symbol, side="SELL", qty=remaining, order_type="LIMIT", price=price,
                       tag=(p.extra["tag"][:17] + f"{code}{attempt}"), exchange="NFO")
            self.store.audit(self.now(), self.mode, p.extra["intent"], "place_exit", "", req)
            try:
                oid = await self._call(self.broker.place_order, **req)
            except BrokerError as e:
                self.event("CRIT", f"exit order failed ({e}), attempt {attempt + 1}")
                await asyncio.sleep(1)
                continue
            upd = await self._wait_final(oid, self.s.exit_fill_timeout_sec)
            if not upd.is_final:
                upd = await self._cancel_and_settle(oid)
            self.store.audit(self.now(), self.mode, p.extra["intent"], "exit_final", oid, upd.__dict__)
            if upd.filled_qty:
                fills.append((upd.filled_qty, upd.avg_price))
                remaining -= upd.filled_qty
        return fills, remaining

    async def _finalize(self, exit_px: float, reason: str) -> None:
        p = self.pos
        now = self.now()
        legs = list(p.extra.get("legs", [])) + ([(p.qty, exit_px)] if p.qty > 0 else [])
        net, ch = net_pnl_legs(p.entry_price, legs, self.s.brokerage_per_order)
        q = sum(a for a, _ in legs)
        avg = round(sum(a * b for a, b in legs) / q, 2)
        rec = TradeRecord(p.symbol, p.strategy, p.extra.get("opt_type", ""), q, p.entry_time, p.entry_price, now,
                          avg, reason, round((avg - p.entry_price) * q, 2), round(ch.total, 2),
                          round(net, 2), p.extra.get("initial_stop", p.stop), p.target, self.mode)
        self.store.add_trade(rec)
        self.risk.on_trade_closed(now, net, "NIFTY", p.extra.get("direction", "BUY"), reason,
                                  manual=p.strategy in MANUAL_STRATEGIES)
        self.event("INFO", f"SOLD {p.symbol} @ {avg} ({reason}) net ₹{net:.2f} after ₹{ch.total:.2f} charges")
        self._journal(p, rec, now)
        self.pos = None
        self.phase = "IDLE"
        self._refresh_perf()
        try:
            if (await self._call(self.broker.net_positions)).get(rec.symbol, 0) != 0:
                self.event("CRIT", f"broker still shows {rec.symbol} position after exit")
                self.risk.halt("position mismatch after exit")
        except BrokerError as e:
            self.event("WARN", f"post-exit position check failed: {e}")

    # =============================================================== reconciliation
    async def _reconcile_loop(self) -> None:
        while True:
            await asyncio.sleep(10)
            if self.phase not in ("IDLE", "OPEN"):
                continue
            try:
                broker_pos = await self._call(self.broker.net_positions)
            except BrokerError as e:
                self.event("WARN", f"reconcile failed: {e}")
                continue
            expected = {self.pos.symbol: self.pos.qty} if self.pos else {}
            if broker_pos != expected and self.phase in ("IDLE", "OPEN"):
                self.event("CRIT", f"POSITION MISMATCH broker={broker_pos} engine={expected}; new entries halted")
                self.risk.halt("position mismatch")

    # =============================================================== controls
    def start_trading(self) -> None:
        self.running = True
        self.risk.st.manual_pause = False
        if self.mode == "paper":
            self.store.put("auto_on:paper", "1")          # remembered across restarts (see _auto_resume)
        self.event("INFO", f"automated trading STARTED ({self.mode})")

    def pause(self) -> None:
        self.risk.st.manual_pause = True
        if self.mode == "paper":
            self.store.put("auto_on:paper", "")           # a pause survives restarts until Start is pressed
        self.event("INFO", "paused – no new entries; open position still managed")

    def resume(self) -> None:
        self.risk.st.manual_pause = False
        if self.mode == "paper" and self.running:
            self.store.put("auto_on:paper", "1")
        self.event("INFO", "resumed")

    # =============================================================== momentum bursts
    async def _momentum_tick(self, now: datetime) -> None:
        """One momentum strategy: spot a trigger on the live NIFTY ticks (fast move, fresh break of a key
        level, or rejection at an OI wall), confirm it, score it and buy WITH the move (CE up / PE down)."""
        s, m = self.s, self.momo
        m.points, m.window_sec, m.recent_sec = s.burst_points, s.burst_window_sec, s.burst_recent_sec
        m.recent_fraction, m.min_ticks = s.burst_recent_fraction, s.burst_min_ticks
        m.break_points, m.break_window_sec, m.break_recent_sec = s.break_points, s.break_window_sec, s.break_recent_sec
        m.reject_points, m.reject_near = s.reject_points, s.reject_near
        b = m.check(now, self._momentum_levels(now))
        if b is None:
            return
        side = Side.BUY if b.direction == "UP" else Side.SELL
        typ = "CE" if side is Side.BUY else "PE"
        why = b.describe()
        info = {**b.as_dict(), "why": why, "score": None, "checks": []}
        self.momo_recent.appendleft(info)

        # an opposite trigger while in a momentum trade = the move is over: get out now
        p = self.pos
        if p is not None and p.strategy == "MOMO" and self.phase == "OPEN" and p.extra.get("opt_type") != typ:
            info["action"] = "exit: opposite momentum"
            self.event("INFO", f"opposite momentum ({why}) – exiting {p.symbol}")
            async with self.lock:
                if self.pos is p:
                    await self._exit_locked("reverse")
            return

        reasons = []
        if not self.running:
            reasons.append("auto-trading is off")
        elif self.risk.st.manual_pause:
            reasons.append("paused")
        elif self.pos is not None or self.phase != "IDLE":
            reasons.append("already in a trade")
        elif not (s.momentum_start <= now.time() <= s.momentum_last_entry):
            reasons.append("outside momentum window")
        elif not s.momentum_on_expiry and self._expiry(now.date()) == now.date():
            reasons.append("expiry day – momentum entries off")
        else:
            ok, r = self.risk.can_enter(now, "NIFTY", side.value)
            if not ok:
                reasons.append(r)
        contract = None
        if not reasons:
            contract, why_c = self._momentum_contract(b, side, typ, now)
            if contract is None:
                reasons.append(why_c)
        if not reasons:
            score, checks = self._momentum_score(b, side, contract, now)
            info["score"], info["checks"] = score, checks
            if score < s.momentum_min_score:
                reasons.append(f"score {score} < {s.momentum_min_score}")
        info["action"] = ("skipped: " + reasons[0]) if reasons else f"buying {int(contract.strike)} {typ}"
        self.event("INFO", f"momentum {b.direction}: {why}" + (f" – {info['action']}" if reasons else
                                                                f" – score {info['score']}, {info['action']}"))
        if reasons:
            self._log_signal(now, "NIFTY", "MOMO", side.value, "rejected", reasons, why)
            return
        res = await self.manual_entry(contract.strike, typ, s.momentum_lots, s.momentum_stop_points,
                                      target_points=s.momentum_target_points, tag="MOMO", manual=False,
                                      expiry=contract.expiry)
        if not res.get("ok"):
            info["action"] = "not filled: " + str(res.get("error", ""))
            self._log_signal(now, "NIFTY", "MOMO", side.value, "rejected", [str(res.get("error", ""))], why)
            return
        if self.pos is not None:
            self.pos.extra["momo"] = info
            self.pos.extra["und_entry"] = self.pos.extra["und_best"] = b.price

    def _momentum_faded(self, p: PositionState) -> bool:
        """True when NIFTY has given back MOMENTUM_FADE_POINTS from its best level since entry."""
        if "und_best" not in p.extra:
            return False
        t = self.hub.last_tick.get(self.s.index_symbol)
        if t is None:
            return False
        sign = Side(p.extra["direction"]).sign
        if (t.ltp - p.extra["und_best"]) * sign > 0:
            p.extra["und_best"] = t.ltp
        return (p.extra["und_best"] - t.ltp) * sign >= self.s.momentum_fade_points

    def _journal(self, p: PositionState, rec: TradeRecord, now: datetime) -> None:
        """One JSON line per momentum / scalp trade: why it was taken, how far it went for and against
        (MFE/MAE in premium points) and how it ended – the raw material for tuning the rules."""
        if p.strategy not in ("MOMO", "SCALP", "MANUAL"):
            return
        try:
            row = {**rec.as_dict(), "held_sec": round((now - p.entry_time).total_seconds(), 1),
                   "mfe_pts": round(p.extra.get("mfe", 0.0), 2), "mae_pts": round(p.extra.get("mae", 0.0), 2),
                   "momentum": p.extra.get("momo"), "und_entry": p.extra.get("und_entry"),
                   "und_exit": getattr(self.hub.last_tick.get(self.s.index_symbol), "ltp", None)}
            path = Path(self.s.tick_dir).parent / "momentum_journal.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(json.dumps(row, default=str) + "\n")
        except Exception as e:                      # never let journaling break trading
            self.event("WARN", f"journal write failed: {e}")

    def _momentum_levels(self, now: datetime) -> Levels:
        """Key levels, fixed for the current minute (so a level broken now is judged against where it was)."""
        minute = now.replace(second=0, microsecond=0)
        if self._lv_cache and self._lv_cache[0] == minute:
            return self._lv_cache[1]
        s = self.s
        hi, lo = self._prev_extremes(now) if s.break_enabled else (None, None)
        oi = self.oi_levels() if s.momentum_use_oi else None
        lv = Levels(hi, lo, oi["resistance"] if oi else None, oi["support"] if oi else None)
        self._lv_cache = (minute, lv)
        return lv

    def _quote_ok(self, c, now: datetime) -> tuple[bool, str, float]:
        s = self.s
        q = self.hub.last_tick.get(c.tradingsymbol)
        if q is None:
            return False, "no quote", 0.0
        if self.hub.data_age(c.tradingsymbol) > s.max_data_age_sec:
            return False, "stale quote", 0.0
        px = q.ltp
        spread = ((q.ask - q.bid) / px * 100) if (q.ask and q.bid and px) else None
        if spread is not None and spread > s.momentum_max_spread_pct:
            return False, f"spread {spread:.1f}% too wide", px
        if not (s.min_premium <= px <= s.max_premium):
            return False, f"premium {px:.0f} outside {s.min_premium:.0f}–{s.max_premium:.0f}", px
        return True, "", px

    def _momentum_contract(self, b, side: Side, typ: str, now: datetime):
        """AUTO: prefer 1 strike in-the-money (more points per NIFTY point, so the target comes faster)
        when its spread, premium and risk pass; otherwise at-the-money; otherwise no trade."""
        s = self.s
        exp = self._expiry(now.date())
        if not self.chain or exp is None:
            return None, "option chain not loaded"
        choices = {"AUTO": ["ITM1", "ATM"], "ATM": ["ATM"], "ITM1": ["ITM1"]}.get(s.momentum_strike.upper(), ["ATM"])
        last_err = "no valid contract"
        for ch in choices:
            strike = pick_strike(b.price, side, s.strike_step, ch)
            c = self.chain.contract(exp, float(strike), typ)
            if c is None:
                last_err = f"{int(strike)} {typ} not in chain"
                continue
            ok, err, px = self._quote_ok(c, now)
            if not ok:
                last_err = f"{int(strike)} {typ}: {err}"
                continue
            lot = c.lot_size or s.lot_size
            if px * lot * s.momentum_lots > (s.max_position_value or float("inf")):
                last_err = f"{int(strike)} {typ}: too expensive for {s.momentum_lots} lots"
                continue
            return c, ""
        return None, last_err

    def _momentum_score(self, b, side: Side, c, now: datetime) -> tuple[int, list[str]]:
        """0–100: trigger 40 · futures agree 20 · option premium moving 20 · key level / OI 20.
        Missing data scores half (never blocks on its own); data that DISAGREES scores 0."""
        s, sign = self.s, side.sign
        score, checks = 40, [f"trigger: {b.describe()}"]
        fut = self.fut_win.change(max(b.seconds, 5.0), now)
        if fut is None:
            score += 10
            checks.append("futures: no data")
        elif fut * sign >= 0.5 * abs(b.points):
            score += 20
            checks.append(f"futures agree ({fut:+.1f})")
        else:
            checks.append(f"futures do not follow ({fut:+.1f})")
        w = self.opt_win.get(c.tradingsymbol)
        opt = w.change(s.momentum_opt_window_sec, now) if w else None
        if opt is None:
            score += 10
            checks.append("option premium: no data")
        elif opt >= s.momentum_opt_confirm_points:
            score += 20
            checks.append(f"{int(c.strike)} {c.opt_type} premium {opt:+.1f} in {s.momentum_opt_window_sec:.0f}s")
        else:
            checks.append(f"{int(c.strike)} {c.opt_type} premium not moving ({opt:+.1f})")
        if b.kind in ("breakout", "reject"):
            score += 20
            checks.append(f"key level: {b.level_name} {b.level:.0f}")
        return score, checks

    def _prev_extremes(self, now: datetime) -> tuple[Optional[float], Optional[float]]:
        """Previous high / low for the breakout rule: extremes of the last BREAK_LOOKBACK_MIN closed
        1-minute NIFTY candles of today (cached per minute)."""
        minute = now.replace(second=0, microsecond=0)
        cache = getattr(self, "_extremes_cache", None)
        if cache and cache[0] == minute:
            return cache[1], cache[2]
        bars = [b for b in self.hub.bars.get(self.s.index_symbol, [])
                if b["ts"].date() == now.date() and b["ts"] < minute][-self.s.break_lookback_min:]
        hi = max(b["high"] for b in bars) if len(bars) >= 3 else None
        lo = min(b["low"] for b in bars) if len(bars) >= 3 else None
        self._extremes_cache = (minute, hi, lo)
        return hi, lo

    async def quick_scalp(self, opt_type: str, lots: Optional[int] = None, target_points: Optional[float] = None,
                          stop_points: Optional[float] = None) -> dict:
        """One-tap scalp: nearest weekly expiry, strike from SCALP_STRIKE around the live NIFTY price,
        fixed premium target and stop in points. Counted as a manual trade."""
        s = self.s
        spot = self._spot()
        if not spot:
            return {"ok": False, "error": "no NIFTY price yet"}
        opt_type = (opt_type or "").upper()
        if opt_type not in ("CE", "PE"):
            return {"ok": False, "error": "option type must be CE or PE"}
        side = Side.BUY if opt_type == "CE" else Side.SELL
        strike = pick_strike(spot, side, s.strike_step, s.scalp_strike)
        return await self.manual_entry(strike, opt_type, int(lots or s.scalp_lots),
                                       float(stop_points or s.scalp_stop_points),
                                       target_points=float(target_points or s.scalp_target_points), tag="SCALP")

    async def manual_entry(self, strike: float, opt_type: str, lots: int, stop_points: float,
                           expiry: Optional[date] = None, nifty_stop: Optional[float] = None,
                           target_points: Optional[float] = None, tag: str = "MANUAL", manual: bool = True) -> dict:
        """BUY a chosen option contract now, then manage it exactly like an automated trade
        (protective SL order, trailing/locks, time stop, square-off, daily limits).

        It does NOT need auto-trading to be on, but it does respect every risk gate
        (halt, pause, one position at a time, trade/attempt limits, entry window, max loss per trade).
        """
        s, now = self.s, self.now()
        opt_type = opt_type.upper()
        if opt_type not in ("CE", "PE"):
            return {"ok": False, "error": "option type must be CE or PE"}
        if lots < 1:
            return {"ok": False, "error": "lots must be at least 1"}
        if lots > s.max_lots:
            return {"ok": False, "error": f"{lots} lots > MAX_LOTS {s.max_lots}"}
        if stop_points <= 0:
            return {"ok": False, "error": "stop (premium points) must be > 0"}
        if self.phase != "IDLE" or self.pos is not None:
            return {"ok": False, "error": "another trade is open or in progress"}
        ok, why = self.risk.can_enter(now, "NIFTY", "BUY" if opt_type == "CE" else "SELL", manual=manual)
        if not ok:
            return {"ok": False, "error": why}
        if not getattr(self.feed, "connected", True):
            return {"ok": False, "error": "market data disconnected"}
        expiry = expiry or self._expiry(now.date())
        c = self.chain.contract(expiry, float(strike), opt_type) if (self.chain and expiry) else None
        if c is None:
            return {"ok": False, "error": f"contract {int(strike)} {opt_type} expiry {expiry} not found"}
        self.feed.ensure_options([c.tradingsymbol])
        for _ in range(50):                       # a newly subscribed contract needs a moment for its first tick
            if c.tradingsymbol in self.hub.last_tick:
                break
            await asyncio.sleep(0.1)
        qt = self.hub.last_tick.get(c.tradingsymbol)
        if qt is None:
            return {"ok": False, "error": f"no quote yet for {c.tradingsymbol}; try again in a few seconds"}
        if self.hub.data_age(c.tradingsymbol) > s.max_data_age_sec:
            return {"ok": False, "error": "option quote is stale"}

        tick = c.tick_size or s.tick_size
        lot = c.lot_size or s.lot_size
        slip = s.slippage_ticks_per_side * tick
        entry = round_tick((qt.ask + slip) if qt.ask else (qt.ltp + s.assumed_spread / 2 + slip), tick)
        if stop_points >= entry - tick:
            return {"ok": False, "error": f"stop {stop_points} pts ≥ premium {entry}"}
        stop = round_tick(entry - stop_points, tick)
        qty = lots * lot
        if entry * qty > s.max_position_value:
            return {"ok": False, "error": f"cost ₹{entry*qty:,.0f} > max position ₹{s.max_position_value:,.0f}"}
        try:
            cash = await asyncio.to_thread(self.broker.available_cash)
        except BrokerError:
            cash = 0.0
        if entry * qty > cash * s.capital_utilisation:
            return {"ok": False, "error": f"cost ₹{entry*qty:,.0f} > usable cash ₹{cash*s.capital_utilisation:,.0f}"}
        risk = -net_pnl(entry, stop - 2 * slip, qty, 0.0, s.brokerage_per_order)[0]
        if risk > s.max_loss_per_trade and not (s.manual_hands_off and tag in ("MANUAL", "SCALP")):
            return {"ok": False, "error": f"risk ₹{risk:,.0f} > max loss per trade ₹{s.max_loss_per_trade:,.0f}; "
                                          f"use fewer lots or a tighter stop"}
        if not await asyncio.to_thread(self._broker_ok):
            return {"ok": False, "error": "broker connection unhealthy"}

        side = Side.BUY if opt_type == "CE" else Side.SELL      # direction of the NIFTY view
        spot = self._spot() or 0.0
        if nifty_stop is not None and (spot - nifty_stop) * side.sign <= 0:
            return {"ok": False, "error": f"NIFTY stop {nifty_stop} is already broken (spot {spot})"}
        # no NIFTY stop given: park the invalidation level where it can never trigger
        und_stop = nifty_stop if nifty_stop is not None else (0.0 if side is Side.BUY else 1e9)
        target = (round_tick(entry + target_points, tick) if target_points and target_points > 0
                  else compute_target(entry, stop, qty, lot, s))
        reward, ch = net_pnl(entry, target, qty, slip, s.brokerage_per_order)
        reason = (f"{tag.lower()} {int(strike)} {opt_type}, {lots} lot(s), stop {stop_points:g} pts"
                  + (f", target {target_points:g} pts" if target_points else ""))
        sig = Signal("NIFTY", tag, side, spot, und_stop, 0.0, 0.0, reason, now.replace(microsecond=0))
        plan = TradePlan(signal=sig, qty=qty, entry_est=entry, stop=stop, target=target, est_charges=ch.total,
                         est_risk=risk, est_reward=reward, symbol=c.tradingsymbol, lots=lots, lot_size=lot,
                         underlying_stop=und_stop, opt_type=opt_type, strike=c.strike, expiry=c.expiry)
        self._log_signal(now, "NIFTY", tag, side.value, "accepted", [], reason,
                         {"option": c.tradingsymbol, "lots": lots, "qty": qty, "entry": entry, "stop": stop,
                          "target": target, "risk": round(risk, 2)})
        await self._enter(plan, now)
        if self.pos is None or self.pos.symbol != c.tradingsymbol:
            return {"ok": False, "error": "order not filled – see events", "plan": {"symbol": c.tradingsymbol,
                                                                                   "entry": entry, "qty": qty}}
        if nifty_stop is None:
            self.pos.extra["no_underlying_stop"] = True
        p = self.pos
        return {"ok": True, "symbol": p.symbol, "qty": p.qty, "entry": p.entry_price,
                "stop": p.extra.get("initial_stop"), "broker_stop": p.stop, "target": p.target}

    async def square_off_all(self, reason: str = "manual") -> dict:
        async with self.lock:
            if self.pos:
                await self._exit_locked(reason)
        try:
            others = await self._call(self.broker.net_positions)
        except BrokerError as e:
            return {"ok": False, "error": str(e)}
        for sym, q in others.items():
            if self.pos and sym == self.pos.symbol:
                continue
            if q < 0:
                self.event("CRIT", f"SHORT position {sym} {q} found – not opened by this system; close it in Kite")
                continue
            if sym not in self.hub.last_tick:
                self.feed.ensure_options([sym])
                self.event("CRIT", f"no quote yet for unknown position {sym}; close it in Kite or retry")
                continue
            try:
                oid = await self._call(self.broker.place_order, symbol=sym, side="SELL", qty=q, order_type="LIMIT",
                                       price=self._px(sym, Side.SELL, 5), tag="SQOFF", exchange="NFO")
                upd = await self._wait_final(oid, 5)
                self.event("WARN" if upd.status == "COMPLETE" else "CRIT", f"square-off {sym}: {upd.status}")
            except BrokerError as e:
                self.event("CRIT", f"square-off {sym} failed: {e}")
        remaining = await self._call(self.broker.net_positions)
        return {"ok": not remaining, "remaining": remaining}

    def clear_today(self) -> dict:
        """Wipe today's PAPER trades (e.g. practice on simulated prices) and reset today's counters."""
        if self.mode != "paper":
            return {"ok": False, "error": "only paper trades can be cleared"}
        if self.pos is not None or self.phase != "IDLE":
            return {"ok": False, "error": "close the open trade first"}
        today = self.now().date().isoformat()
        n = self.store.delete_trades(today, "paper")
        path = Path(self.s.tick_dir).parent / "momentum_journal.jsonl"
        if path.exists():
            keep = [ln for ln in path.read_text().splitlines()
                    if not (f'"exit_time": "{today}' in ln and '"mode": "paper"' in ln)]
            path.write_text("".join(x + "\n" for x in keep))
        self._restore_risk()
        self._refresh_perf()
        self.momo_recent.clear()
        self.event("WARN", f"cleared {n} paper trade(s) from today")
        return {"ok": True, "removed": n}

    async def emergency_stop(self) -> dict:
        self.running = False
        if self.mode == "paper":
            self.store.put("auto_on:paper", "")           # emergency stop: stays off until Start is pressed
        self.risk.halt("emergency stop")
        self.store.put(f"halt:{self.mode}:{self.now().date().isoformat()}", "emergency stop")   # survives restarts
        self.event("CRIT", "EMERGENCY STOP pressed")
        return await self.square_off_all("emergency")

    # =============================================================== reporting
    def _refresh_perf(self) -> None:
        trades = self.store.trades(mode=self.mode, limit=5000)
        self._perf_cache = compute_metrics(trades) if trades else {"trades": 0}

    def market_status(self, now: datetime) -> str:
        if now.weekday() >= 5:
            return "closed"
        t = now.time()
        if t < time(9, 0):
            return "pre-open soon"
        if t < time(9, 15):
            return "pre-open"
        return "open" if t <= time(15, 30) else "closed"

    def _index_snapshot(self) -> dict:
        out = {}
        for sym in self.s.display_indices:
            df = self.hub.frame(sym)
            t = self.hub.last_tick.get(sym)
            if df.empty and not t:
                continue
            ltp = t.ltp if t else float(df["close"].iloc[-1])
            days = sorted(set(df.index.date)) if not df.empty else []   # ticks but no candles yet
            # the exchange's official close (what Kite shows) – the last 1-minute candle of yesterday
            # differs because NSE sets the index close from closing-session prices, not the 15:29 bar
            prev_close = self.hub.prev_close.get(sym)
            if not prev_close:
                prev_close = float(df[df.index.date == days[-2]]["close"].iloc[-1]) if len(days) >= 2 else ltp
            out[sym] = {"ltp": round(ltp, 2), "change": round(ltp - prev_close, 2),
                        "change_pct": round((ltp / prev_close - 1) * 100, 2),
                        "spark": [round(x, 2) for x in df["close"].iloc[-90:].tolist()] if not df.empty else []}
        return out

    # =============================================================== breakout alerts
    def _restore_breakout(self) -> None:
        """After a restart, keep today's alert count, cooldown and results."""
        today = self.now().date().isoformat()
        rows = [r for r in self.breakout_log.read(2) if r.get("ts", "")[:10] == today]
        if not rows:
            return
        sc = self.breakout
        sc.day, sc.alerts = today, []
        for r in rows:
            r = dict(r)
            r["ts"] = datetime.fromisoformat(r["ts"])
            sc.alerts.append(Alert(**{k: v for k, v in r.items() if k in Alert.__dataclass_fields__}))
        sc.last_alert = max(a.ts for a in sc.alerts)

    def _breakout_tick(self, now: datetime) -> None:
        t = self.hub.last_tick.get(UNDERLYING)
        if t is None:
            return
        live = self.hub.current.get(UNDERLYING)
        a = self.breakout.evaluate(now, self.hub.bars.get(UNDERLYING, []), live, t.ltp, self._spot())
        if a is not None:
            exp = self._expiry(now.date())
            c = self.chain.contract(exp, float(a.strike), a.side) if (self.chain and exp) else None
            if c is not None:
                a.symbol = c.tradingsymbol
                self.feed.ensure_options([c.tradingsymbol])
                lt = self.hub.last_tick.get(c.tradingsymbol)
                a.entry_px = lt.ltp if lt else None
            self.event("INFO", f"⚡ BREAKOUT {a.text}")
            if self.on_breakout:
                asyncio.get_running_loop().run_in_executor(None, self.on_breakout, a)
        if any(x.result is None for x in self.breakout.alerts):
            px = {x.symbol: self.hub.last_tick[x.symbol].ltp for x in self.breakout.alerts
                  if x.result is None and x.symbol and x.symbol in self.hub.last_tick}
            for done in self.breakout.follow(now, px, t.ltp):
                self.breakout_log.write(done)
                self.event("INFO", f"breakout {done.strike} {done.side}: {done.result} "
                                   f"{done.result_pts:+.1f} pts{' (est.)' if done.est else ''}")

    def breakout_test(self, side: str) -> dict:
        spot = self._spot()
        t = self.hub.last_tick.get(UNDERLYING)
        if not spot:
            return {"ok": False, "error": "no NIFTY price yet"}
        a = self.breakout.test_alert(self.now(), side, spot, t.ltp if t else spot)
        exp = self._expiry(self.now().date())
        c = self.chain.contract(exp, float(a.strike), a.side) if (self.chain and exp) else None
        a.symbol = c.tradingsymbol if c else None
        self.event("INFO", f"⚡ {a.text}")
        n = self.on_breakout(a) if self.on_breakout else 0
        return {"ok": True, "alert": a.to_dict(), "pushed_to": n}

    def breakout_state(self) -> dict:
        sc = self.breakout
        return {"checks": sc.checks, "cfg": sc.cfg.__dict__,
                "alerts": [a.to_dict() for a in reversed(sc.alerts)],
                "history": list(reversed(self.breakout_log.read(30)))}

    def pos_tick(self) -> Optional[dict]:
        """Small, frequent update for the open position (the app animates between these)."""
        p = self.pos
        if p is None:
            return None
        und = self.hub.last_tick.get(UNDERLYING) or self.hub.last_tick.get(self.s.index_symbol)
        return {"type": "pos", "symbol": p.symbol, "ltp": p.ltp, "unrealized_net": p.unrealized,
                "underlying_ltp": und.ltp if und else None, "peak": p.extra.get("peak")}

    def state(self) -> dict:
        now = self.now()
        self.risk.new_day(now.date())
        p = self.pos
        pos = None
        if p:
            df = self.hub.frame(p.symbol)
            und = self.hub.last_tick.get(UNDERLYING) or self.hub.last_tick.get(self.s.index_symbol)
            held = (now - p.entry_time).total_seconds()
            pos = {"symbol": p.symbol, "strategy": p.strategy, "strategy_name": NAMES.get(p.strategy, ""),
                   "opt_type": p.extra.get("opt_type"), "strike": p.extra.get("strike"),
                   "expiry": p.extra.get("expiry"), "lots": p.extra.get("lots"), "qty": p.qty,
                   "entry_price": p.entry_price, "ltp": p.ltp, "target": p.target,
                   "stop": max(p.stop, p.extra.get("soft_stop", p.stop)), "broker_stop": p.stop,
                   "booked": [{"qty": q, "price": px} for q, px in p.extra.get("legs", [])],
                   "unrealized_net": p.unrealized,
                   "est_charges": round(net_pnl(p.entry_price, p.ltp or p.entry_price, p.qty, 0.0,
                                                self.s.brokerage_per_order)[1].total, 2),
                   "underlying_ltp": und.ltp if und else None, "underlying_stop": None if p.extra.get("no_underlying_stop") else p.extra.get("underlying_stop"),
                   "why": p.extra.get("why", ""), "entry_time": p.entry_time.strftime("%H:%M:%S"),
                   "time_left_sec": max(0, int(self.s.max_hold_minutes * 60 - held)),
                   "hands_off": bool(p.extra.get("hands_off")),
                   "initial_stop": p.extra.get("initial_stop"), "peak": p.extra.get("peak"),
                   "be_price": p.extra.get("be_price"),
                   "stop_state": ("trailing" if p.stop > (p.extra.get("be_price") or 1e18) + 1e-9 else
                                  "breakeven" if p.stop >= (p.extra.get("be_price") or 1e18) - 1e-9 else "initial"),
                   "stop_order_id": p.stop_order_id,
                   "candles": [{"time": int(ts.timestamp()), "open": r.open, "high": r.high, "low": r.low, "close": r.close}
                               for ts, r in zip(df.index[-60:], df.iloc[-60:].itertuples())]}
        exp = self._expiry(now.date())
        today = self.store.trades(day=now.date().isoformat(), mode=self.mode)
        return {
            "clock": now.isoformat(), "mode": self.mode, "running": self.running, "phase": self.phase,
            "simulated_data": bool(self.feed.is_simulated), "market_status": self.market_status(now),
            "broker": {"name": self.broker.name, "connected": self.broker.healthy()},
            "feed_connected": bool(getattr(self.feed, "connected", True)),
            "indices": self._index_snapshot(), "position": pos, "risk": self.risk.snapshot(now),
            "market": {**self.regime, "expiry": exp.isoformat() if exp else None,
                       "expiry_today": bool(exp and exp == now.date()), "vix_block": self._vix_block(),
                       "event_block": event_block(now, self.events)},
            "limits": {"max_trades": self.s.max_trades_per_day, "max_daily_loss": self.s.max_daily_loss,
                       "daily_profit_limit": self.s.daily_profit_limit, "max_loss_per_trade": self.s.max_loss_per_trade,
                       "max_position_value": self.s.max_position_value, "max_lots": self.s.max_lots,
                       "target_mode": self.s.target_mode.value, "target_amount": self.s.target_amount,
                       "target_rr": self.s.target_rr,
                       "square_off": self.s.square_off.strftime("%H:%M"), "max_hold_minutes": self.s.max_hold_minutes,
                       "fast_mode": self.s.fast_mode, "trail_enabled": self.s.trail_enabled,
                       "let_winners_run": self.s.let_winners_run,
                       "expiry_day_mode": self.s.expiry_day_mode},
            "signals": list(self.signals)[:20], "trades_today": [t.as_dict() for t in today],
            "day_net": round(sum(t.net_pnl for t in today), 2), "day_charges": round(sum(t.charges for t in today), 2),
            "performance": self._perf_cache, "note": self.note,
            "account": self.account.summary(now.date()) if getattr(self, "account", None) and self.mode == "paper" else None,
            "momentum": {"enabled": self.s.momentum_enabled, "only": self.s.momentum_only,
                         "rule": f"{self.s.burst_points:g} pts in {self.s.burst_window_sec:g}s",
                         "min_score": self.s.momentum_min_score, "max_hold_sec": self.s.momentum_max_hold_sec,
                         "levels": (lambda lv: {"high": lv.prev_high, "low": lv.prev_low, "call_wall": lv.call_wall,
                                                "put_wall": lv.put_wall})(self._lv_cache[1]) if self._lv_cache else None,
                         "target": self.s.momentum_target_points, "stop": self.s.momentum_stop_points,
                         "lots": self.s.momentum_lots, "bursts_today": self.momo.bursts_today,
                         "recent": list(self.momo_recent)[:10]},
            "live_problems": self.s.live_readiness_problems(),
        }
