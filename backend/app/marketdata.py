"""Market data: tick -> 1-minute candle aggregation, staleness tracking, and two
feeds: Kite WebSocket (real) and a simulator (demo / UI testing only).
"""
from __future__ import annotations

import asyncio
import logging
import math
import random
import threading
from datetime import date, datetime, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .models import Tick
from .options import OptionChain, bs_price, weekly_expiry_for, years_to_expiry

IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger("marketdata")

# hub key for the signal series (near-month NIFTY futures: has real volume)
UNDERLYING = "NIFTY-FUT"


class RealClock:
    def now(self) -> datetime:
        return datetime.now(IST)


class VirtualClock:
    """Simulated session clock: one market minute every ``sec_per_min`` real seconds."""

    def __init__(self, start: datetime, sec_per_min: float):
        self.start_virtual = start
        self.start_real = datetime.now(IST)
        self.speed = 60.0 / sec_per_min

    def now(self) -> datetime:
        real = (datetime.now(IST) - self.start_real).total_seconds()
        return self.start_virtual + timedelta(seconds=real * self.speed)


class MarketHub:
    MAX_BARS = 1600  # ~4 sessions of 1m bars

    def __init__(self):
        self.bars: dict[str, list[dict]] = {}
        self.current: dict[str, dict] = {}
        self.last_tick: dict[str, Tick] = {}
        self.last_cum_vol: dict[str, int] = {}
        self.last_tick_wall: dict[str, datetime] = {}
        self.oi: dict[str, int] = {}
        self.prev_close: dict[str, float] = {}

    def seed(self, symbol: str, df: pd.DataFrame) -> None:
        self.bars[symbol] = [dict(ts=ts, open=r.open, high=r.high, low=r.low, close=r.close, volume=r.volume)
                             for ts, r in zip(df.index, df.itertuples())][-self.MAX_BARS:]

    def update(self, t: Tick, vol_increment: Optional[int] = None) -> list[str]:
        """Apply a tick; returns symbols whose 1-minute bar just closed."""
        closed = []
        self.last_tick[t.symbol] = t
        if t.oi:
            self.oi[t.symbol] = t.oi
        if t.prev_close:
            self.prev_close[t.symbol] = t.prev_close
        self.last_tick_wall[t.symbol] = datetime.now(IST)
        minute = t.ts.replace(second=0, microsecond=0)
        if vol_increment is None:
            prev = self.last_cum_vol.get(t.symbol)
            vol_increment = 0 if prev is None else max(0, t.volume_traded - prev)
            self.last_cum_vol[t.symbol] = t.volume_traded
        cur = self.current.get(t.symbol)
        lst = self.bars.get(t.symbol)
        if cur is None and lst and minute <= lst[-1]["ts"]:
            # late tick for a minute flush() already closed (exchange time lags the wall clock):
            # fold it into that bar instead of starting a duplicate. Copy-on-write so a snapshot
            # being read in a worker thread never sees a half-updated bar.
            if minute == lst[-1]["ts"]:
                b = lst[-1]
                lst[-1] = dict(b, high=max(b["high"], t.ltp), low=min(b["low"], t.ltp), close=t.ltp,
                               volume=b["volume"] + vol_increment)
            return closed
        if cur and minute > cur["ts"]:
            self._close(t.symbol)
            closed.append(t.symbol)
            cur = None
        if cur is None:
            self.current[t.symbol] = dict(ts=minute, open=t.ltp, high=t.ltp, low=t.ltp, close=t.ltp, volume=vol_increment)
        else:
            cur["high"] = max(cur["high"], t.ltp)
            cur["low"] = min(cur["low"], t.ltp)
            cur["close"] = t.ltp
            cur["volume"] += vol_increment
        return closed

    def flush(self, now: datetime) -> list[str]:
        """Close bars whose minute has passed even if no new tick arrived."""
        out = []
        minute = now.replace(second=0, microsecond=0)
        for sym, cur in list(self.current.items()):
            if cur and minute > cur["ts"]:
                self._close(sym)
                out.append(sym)
        return out

    def _close(self, sym: str) -> None:
        cur = self.current.pop(sym)
        lst = self.bars.setdefault(sym, [])
        if lst and cur["ts"] <= lst[-1]["ts"]:
            # A tick stamped with an older exchange/last-trade time (common right after a
            # restart, when history is already seeded up to the previous minute) built a bar
            # for a minute we already have. Appending it would create duplicate timestamps,
            # which breaks pandas alignment in build_features. Keep the existing bar.
            log.warning("dropping stale %s bar %s (last closed %s)", sym, cur["ts"], lst[-1]["ts"])
            return
        lst.append(cur)
        if len(lst) > self.MAX_BARS:
            del lst[: len(lst) - self.MAX_BARS]

    def snapshot(self, sym: str) -> list[dict]:
        """Copy of closed bars. Call on the event-loop thread; closed bars are immutable."""
        return list(self.bars.get(sym, []))

    def frame(self, sym: str) -> pd.DataFrame:
        return self.to_frame(self.snapshot(sym))

    @staticmethod
    def to_frame(lst: list[dict]) -> pd.DataFrame:
        if not lst:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        df = pd.DataFrame(lst).set_index("ts")
        df.index = pd.DatetimeIndex(df.index)
        if not df.index.is_monotonic_increasing or df.index.has_duplicates:
            # safety net: indicators need one row per minute, in order (last write wins)
            df = df[~df.index.duplicated(keep="last")].sort_index()
        return df

    def data_age(self, sym: str) -> float:
        w = self.last_tick_wall.get(sym)
        return (datetime.now(IST) - w).total_seconds() if w else math.inf


# ============================================================================ simulated feed

class SimulatedFeed:
    """Simulated NIFTY index, futures, India VIX and a weekly option chain priced
    with Black-Scholes.  FOR DEMO / UI TESTING ONLY – it says nothing about
    real profitability."""

    is_simulated = True

    def __init__(self, index_symbol: str = "NIFTY 50", vix_symbol: str = "INDIA VIX", sec_per_min: float = 2.0,
                 seed: int = 42, lot_size: int = 65, step: int = 50):
        today = datetime.now(IST).date()
        while today.weekday() >= 5:
            today -= timedelta(days=1)
        self.clock = VirtualClock(datetime(today.year, today.month, today.day, 9, 15, tzinfo=IST), sec_per_min)
        self.index_symbol, self.vix_symbol = index_symbol, vix_symbol
        self.rng = random.Random(seed)
        self.spot = 24000.0
        self.vix = 13.0
        self.vix_open = 13.0
        self.drift = 0.0
        self.connected = True
        self._ticks_per_min = 20
        self._sec_per_min = sec_per_min
        self.lot_size, self.step = lot_size, step
        self.subscribed: set[str] = set()
        self.chain: Optional[OptionChain] = None

    def _build_chain(self, center: float) -> None:
        exp = weekly_expiry_for(self.clock.now().date())
        rows, tok = [], 1000
        atm = round(center / self.step) * self.step
        for k in range(-20, 21):
            strike = atm + k * self.step
            for typ in ("CE", "PE"):
                rows.append(dict(tradingsymbol=f"NIFTY{exp:%y%m%d}{int(strike)}{typ}", instrument_token=tok, name="NIFTY",
                                 expiry=exp, strike=float(strike), instrument_type=typ, lot_size=self.lot_size,
                                 tick_size=0.05, segment="NFO-OPT"))
                tok += 1
        rows.append(dict(tradingsymbol="NIFTYSIMFUT", instrument_token=999, name="NIFTY", expiry=exp + timedelta(days=21),
                         strike=0.0, instrument_type="FUT", lot_size=self.lot_size, tick_size=0.05, segment="NFO-FUT"))
        self.chain = OptionChain(rows, "NIFTY")

    def seed_history(self, hub: MarketHub) -> None:
        from .backtest import synthetic_day_bars
        d0 = self.clock.now().date()
        back = list(pd.bdate_range(end=d0 - timedelta(days=1), periods=2))
        idx_frames, p = [], self.spot
        for k, d in enumerate(back):
            df = synthetic_day_bars(d.date(), p, seed=101 + k, with_volume=False)
            idx_frames.append(df)
            p = float(df["close"].iloc[-1])
        idx = pd.concat(idx_frames)
        hub.seed(self.index_symbol, idx)
        fut = idx.copy()
        fut[["open", "high", "low", "close"]] *= 1.001
        fut["volume"] = synthetic_day_bars(d0, 1, seed=7)["volume"].to_numpy().tolist() * 2
        hub.seed(UNDERLYING, fut.round(2))
        vix = idx.copy()
        vix[["open", "high", "low", "close"]] = 13.0
        vix["volume"] = 0
        hub.seed(self.vix_symbol, vix)
        self.spot = p * (1 + self.rng.gauss(0, 0.004))   # overnight gap
        self._build_chain(self.spot)

    def ensure_options(self, symbols: list[str]) -> None:
        self.subscribed |= set(symbols)

    def _sim_oi(self, c) -> int:
        base = 2_000_000 if c.strike % 500 == 0 else 1_000_000 if c.strike % 100 == 0 else 300_000
        side = (c.strike < self.spot) if c.opt_type == "PE" else (c.strike > self.spot)
        return int(base * (1.5 if side else 0.4) * (1 + 0.05 * math.sin(c.strike)))

    def _opt_price(self, sym: str, now: datetime) -> float:
        c = self.chain.by_symbol[sym]
        t = years_to_expiry(now, c.expiry)
        return max(0.05, round(round(bs_price(self.spot, c.strike, t, self.vix / 100, c.opt_type) / 0.05) * 0.05, 2))

    async def run(self, on_tick: Callable[[Tick, int], None]) -> None:
        dt = self._sec_per_min / self._ticks_per_min
        while True:
            now = self.clock.now()
            if self.rng.random() < 0.006:
                self.drift = self.rng.choice([-1, 0, 0, 1]) * self.rng.uniform(0.00001, 0.00004)
            self.spot *= math.exp(self.drift + self.rng.gauss(0, 0.00010))
            self.vix = max(9.0, self.vix * math.exp(self.rng.gauss(0, 0.002)))
            sp = round(self.spot, 2)
            on_tick(Tick(self.index_symbol, sp, 0, now), 0)
            fut = round(round(sp * 1.001 / 0.05) * 0.05, 2)
            on_tick(Tick(UNDERLYING, fut, 0, now, bid=round(fut - 0.05, 2), ask=round(fut + 0.05, 2)),
                    int(np.random.lognormal(7.0, 0.6)))
            on_tick(Tick(self.vix_symbol, round(self.vix, 2), 0, now), 0)
            for sym in list(self.subscribed):
                if sym in self.chain.by_symbol:
                    px = self._opt_price(sym, now)
                    half = 0.05 if px < 100 else 0.10
                    c = self.chain.by_symbol[sym]
                    on_tick(Tick(sym, px, 0, now, bid=round(max(0.05, px - half), 2), ask=round(px + half, 2),
                                 oi=self._sim_oi(c)), int(np.random.lognormal(6.0, 0.7)))
            await asyncio.sleep(dt)


# ============================================================================ Kite feed

class KiteFeed:
    """Live ticks from Kite WebSocket: NIFTY 50, INDIA VIX, near-month NIFTY futures
    and the options around ATM (re-centred as the market moves).  FULL mode for bid/ask."""

    is_simulated = False

    def __init__(self, kite, api_key: str, access_token: str, index_symbol: str = "NIFTY 50",
                 vix_symbol: str = "INDIA VIX", underlying: str = "NIFTY"):
        self.kite = kite
        self.api_key = api_key
        self.access_token = access_token
        self.index_symbol, self.vix_symbol, self.underlying = index_symbol, vix_symbol, underlying
        self.clock = RealClock()
        self.connected = False
        self.token_to_sym: dict[int, str] = {}
        self.sym_to_token: dict[str, int] = {}
        self.chain: Optional[OptionChain] = None
        self.fut_symbol: Optional[str] = None
        self._ws = None
        self._pending: set[int] = set()
        self.order_update_cb: Optional[Callable[[str], None]] = None

    def _load_instruments(self) -> None:
        for ins in self.kite.instruments("NSE"):
            if ins["tradingsymbol"] in (self.index_symbol, self.vix_symbol):
                self.token_to_sym[ins["instrument_token"]] = ins["tradingsymbol"]
                self.sym_to_token[ins["tradingsymbol"]] = ins["instrument_token"]
        self.chain = OptionChain(self.kite.instruments("NFO"), self.underlying)
        fut = self.chain.near_future(datetime.now(IST).date())
        if fut:
            self.fut_symbol = fut["tradingsymbol"]
            self.token_to_sym[int(fut["instrument_token"])] = UNDERLYING
            self.sym_to_token[UNDERLYING] = int(fut["instrument_token"])
        for o in self.chain.options:
            self.sym_to_token[o.tradingsymbol] = o.token

    def seed_history(self, hub: MarketHub) -> None:
        self._load_instruments()
        to = datetime.now(IST)
        frm = to - timedelta(days=6)
        for sym in (self.index_symbol, self.vix_symbol, UNDERLYING):
            tok = self.sym_to_token.get(sym)
            if not tok:
                log.error("instrument for %s not found", sym)
                continue
            try:
                rows = self.kite.historical_data(tok, frm, to, "minute")
            except Exception as e:
                log.error("history %s failed: %s", sym, e)
                continue
            if rows:
                df = pd.DataFrame(rows).set_index("date")[["open", "high", "low", "close", "volume"]]
                df.index = pd.DatetimeIndex(df.index).tz_convert(IST)
                hub.seed(sym, df[df.index < to.replace(second=0, microsecond=0)])

    def ensure_options(self, symbols: list[str]) -> None:
        new = []
        for s in symbols:
            tok = self.sym_to_token.get(s)
            if tok and tok not in self.token_to_sym:
                self.token_to_sym[tok] = s
                new.append(tok)
        if not new:
            return
        if self._ws is not None and self.connected:
            ws = self._ws

            def _sub():
                try:
                    ws.subscribe(new)
                    ws.set_mode(ws.MODE_FULL, new)
                except Exception as e:
                    log.error("subscribe failed: %s", e)
            self._in_reactor(_sub)    # the socket belongs to the Twisted thread
        else:
            self._pending.update(new)

    async def run(self, on_tick: Callable[[Tick, Optional[int]], None]) -> None:
        from kiteconnect import KiteTicker
        loop = asyncio.get_running_loop()
        kws = KiteTicker(self.api_key, self.access_token, reconnect=True, reconnect_max_tries=50)
        self._ws = kws
        no_volume = {self.index_symbol, self.vix_symbol}

        def _on_ticks(ws, ticks):
            for t in ticks:
                sym = self.token_to_sym.get(t["instrument_token"])
                if not sym:
                    continue
                depth = t.get("depth") or {}
                bid = (depth.get("buy") or [{}])[0].get("price") if depth else None
                ask = (depth.get("sell") or [{}])[0].get("price") if depth else None
                ts = t.get("exchange_timestamp") or t.get("last_trade_time") or datetime.now(IST)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=IST)
                tick = Tick(sym, float(t["last_price"]), int(t.get("volume_traded") or 0), ts, bid or None, ask or None,
                            int(t.get("oi") or 0) or None, float((t.get("ohlc") or {}).get("close") or 0) or None)
                loop.call_soon_threadsafe(on_tick, tick, 0 if sym in no_volume else None)

        def _on_connect(ws, resp):
            self.connected = True
            toks = list(self.token_to_sym) + list(self._pending)
            self._pending.clear()
            ws.subscribe(toks)
            ws.set_mode(ws.MODE_FULL, toks)

        def _on_close(ws, code, reason):
            self.connected = False
            log.error("ticker closed %s %s", code, reason)

        def _on_error(ws, code, reason):
            self.connected = False
            log.error("ticker error %s %s", code, reason)

        kws.on_ticks, kws.on_connect, kws.on_close, kws.on_error = _on_ticks, _on_connect, _on_close, _on_error
        kws.on_reconnect = lambda ws, n: log.warning("ticker reconnect #%s", n)

        def _on_order_update(ws, data):
            # Kite pushes order changes over the ticker socket: lets the engine react without polling
            if self.order_update_cb and data.get("order_id"):
                loop.call_soon_threadsafe(self.order_update_cb, str(data["order_id"]))
        kws.on_order_update = _on_order_update
        # threaded=True: KiteTicker runs Twisted's reactor in its own daemon thread WITHOUT signal
        # handlers (they only work in the main thread). The reactor can't be restarted in a process,
        # so after an engine restart (e.g. the next day's Kite login) we only open a new socket on it.
        from twisted.internet import reactor
        if reactor.running:
            reactor.callFromThread(kws.connect, threaded=True)
        else:
            kws.connect(threaded=True)
        try:
            while True:
                await asyncio.sleep(3600)
        finally:
            # engine stopped/rebuilt: close this socket so it stops feeding the old engine
            self.connected = False
            self._in_reactor(kws.close)

    @staticmethod
    def _in_reactor(fn) -> None:
        from twisted.internet import reactor
        try:
            if reactor.running:
                reactor.callFromThread(fn)
            else:
                fn()
        except Exception as e:
            log.error("ticker call failed: %s", e)
