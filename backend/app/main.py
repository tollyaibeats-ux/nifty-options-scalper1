"""FastAPI application: REST + WebSocket API and the static mobile dashboard."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .alerts import KiteWatchdog, Push, last_kite_reset
from .paper_history import PaperHistory
from .backtest_job import FILES, HISTORY_DIR, REPORT_PATH, TRADES_PATH, BacktestJob
from .broker.paper import PaperBroker
from .config import Settings
from .engine import LIVE_CONFIRM_PHRASE, Engine
from .marketdata import IST, KiteFeed, SimulatedFeed
from .breakout_backtest import log_report as breakout_bt_report
from .opening_backtest import log_report as open_bt_report
from .opening_candle import fetch as opening_fetch, log_report as opening_log_report
from .paper_account import PaperAccount
from .seller_sentiment import SellerSentiment
from .supertrend_view import TIMEFRAMES, summary as st_summary, view as st_view
from .security import Sessions, Vault, hash_password, verify_password
from .store import Store

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format='{"t":"%(asctime)s","lvl":"%(levelname)s","src":"%(name)s","msg":"%(message)s"}')
log = logging.getLogger("api")

COOKIE = "scalper_session"


class App:
    """Holds the long-lived objects so the engine can be rebuilt (e.g. after Kite login)."""

    def __init__(self):
        self.s = Settings.from_env()
        self.store = Store(self.s.database_url)
        self.account = PaperAccount(self.store, days=int(os.getenv("PAPER_ACCOUNT_DAYS", "20")),
                                    holidays={x.strip() for x in os.getenv("NSE_HOLIDAYS", "").split(",") if x.strip()})
        self.store.after_trade = self.account.on_trade
        self.session_days = int(os.getenv("SESSION_DAYS", "30"))
        self.sessions = Sessions(self.store, self.session_days * 86400)
        self.vault = Vault(os.getenv("MASTER_KEY"))
        self.pw_hash = os.getenv("DASHBOARD_PASSWORD_HASH", "")
        simple = os.getenv("DASHBOARD_PASSWORD", "")
        if simple and not self.pw_hash:
            self.pw_hash = hash_password(simple)
            if len(simple) < 6:
                log.warning("DASHBOARD_PASSWORD is a short PIN – only expose the dashboard on home Wi-Fi or Tailscale")
        self.api_key = os.getenv("KITE_API_KEY", "")
        self.api_secret = os.getenv("KITE_API_SECRET", "")
        self.engine: Optional[Engine] = None
        self.backtest = BacktestJob(self.s)
        # Apple's push service rejects VAPID "sub" claims like mailto:…@localhost (403 BadJwtToken):
        # use the app's public https address
        dom = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
        contact = os.getenv("PUSH_CONTACT", "").strip() or (f"https://{dom}" if dom else "mailto:alerts@example.com")
        self.push = Push(self.store, self.vault, contact)
        data_root = Path(self.s.tick_dir).parent
        self.history = PaperHistory(self.store, data_root / "paper_history", data_root / "momentum_journal.jsonl")
        self._hist_task = None
        self.watchdog = KiteWatchdog(self.kite_status, self.notify, lambda: datetime.now(IST),
                                     repeat_min=int(os.getenv("ALERT_REPEAT_MIN", "30")))
        self._wd_task = None
        self.kite = None
        self.sentiment = SellerSentiment(data_root, lambda: self.kite if self.kite_token_valid() else None,
                                         lambda: datetime.now(IST))
        self._sent_task = None

    # ---------------------------------------------------------------- kite
    def _kite_client(self):
        from kiteconnect import KiteConnect
        return KiteConnect(api_key=self.api_key)

    def kite_login_at(self) -> Optional[datetime]:
        raw = self.store.get("kite_login_at")
        if raw:
            try:
                return datetime.fromisoformat(raw)
            except ValueError:
                return None
        return None

    def kite_token_valid(self, now: Optional[datetime] = None) -> bool:
        """Kite access tokens expire at ~06:00 IST daily: valid only if obtained after the last 06:00."""
        now = now or datetime.now(IST)
        if not self.store.get("kite_access_token"):
            return False
        at = self.kite_login_at()
        if at is None:                               # older logins: only the day was stored
            return self.store.get("kite_token_day") == now.date().isoformat() and now.time() >= time(6, 0)
        return at >= last_kite_reset(now)

    def kite_token(self) -> Optional[str]:
        if not self.kite_token_valid():
            return None  # Kite tokens expire daily; force a fresh login each morning
        try:
            return self.vault.decrypt(self.store.get("kite_access_token"))
        except Exception:
            return None

    def kite_status(self) -> dict:
        """connected | disconnected (valid token, feed down) | expired | not_logged_in | not_configured"""
        now = datetime.now(IST)
        at = self.kite_login_at()
        valid = self.kite_token_valid(now)
        e = self.engine
        simulated = bool(e and e.feed.is_simulated)
        feed_ok = bool(e and not simulated and getattr(e.feed, "connected", False))
        if self.s.data_source != "kite" or not self.api_key:
            state = "not_configured"
        elif not valid:
            state = "expired" if (at and at < last_kite_reset(now)) or self.store.get("kite_access_token") else "not_logged_in"
        elif simulated:
            state = "not_logged_in"                  # token saved but the engine has not switched yet
        else:
            state = "connected" if feed_ok else "disconnected"
        expires = None
        if at:
            nxt = at.replace(hour=6, minute=0, second=0, microsecond=0)
            expires = (nxt if at < nxt else nxt + timedelta(days=1)).isoformat()
        return {"state": state, "logged_in_at": at.isoformat() if at else None, "expires_at": expires,
                "token_valid": valid, "feed_connected": feed_ok, "simulated_data": simulated,
                "alerts_devices": len(self.push.subs())}

    def build_engine(self, live: bool = False) -> Engine:
        s = self.s
        tok = self.kite_token() if s.data_source == "kite" else None
        if s.data_source == "kite" and tok:
            kite = self._kite_client()
            kite.set_access_token(tok)
            self.kite = kite
            feed = KiteFeed(kite, self.api_key, tok, s.index_symbol, s.vix_symbol, s.underlying)
        else:
            if s.data_source == "kite":
                log.warning("DATA_SOURCE=kite but no valid access token today; using SIMULATED data until you log in")
            feed = SimulatedFeed(s.index_symbol, s.vix_symbol, sec_per_min=float(os.getenv("SIM_SECONDS_PER_MINUTE", "2")),
                                 seed=int(os.getenv("SIM_SEED", "42")), lot_size=s.lot_size, step=s.strike_step)
        if live:
            from .broker.kite_broker import KiteBroker
            broker = KiteBroker(self.kite, "NFO", s.algo_id)
        else:
            broker = PaperBroker(cash=float(os.getenv("PAPER_CAPITAL", "50000")),
                                 slippage=s.slippage_ticks_per_side * s.tick_size)
            broker.cash_fn = self.account.balance        # the ₹ challenge balance – no refills
        eng = Engine(s, self.store, feed, broker)
        eng.account = self.account
        eng.on_breakout = lambda a: self.push.send(f"⚡ {'TEST · ' if a.test else ''}BUY NIFTY {a.strike} {a.side}",
                                                   a.text, "breakout")
        return eng

    def notify(self, title: str, body: str, tag: str = "scalper") -> int:
        n = self.push.send(title, body, tag)
        log.warning("alert sent to %d device(s): %s – %s", n, title, body)
        if self.engine:
            self.engine.event("WARN", f"ALERT: {title} – {body}")
        return n

    def roll_history(self, everything: bool = False) -> list[str]:
        """Archive paper trades day-wise (daily from 05:50, or ALL with everything=True) and refresh."""
        now = datetime.now(IST)
        days = self.history.archive(before=None) if everything else self.history.roll_if_due(now)
        if days and self.engine:
            self.engine._restore_risk()
            self.engine._refresh_perf()
            self.engine.event("WARN", f"paper trades archived day-wise: {', '.join(days)}")
        return days

    async def history_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.roll_history)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("paper history roll-over failed")
            await asyncio.sleep(60)

    def account_reset_once(self) -> None:
        """PAPER_ACCOUNT_RESET=<new value>: fresh paper account – wipes ALL paper history (trades, day archives,
        momentum journal), sets the balance to PAPER_CAPITAL from PAPER_ACCOUNT_START (YYYY-MM-DD) and leaves
        auto-trading OFF until Start is pressed. Runs once per value."""
        token = os.getenv("PAPER_ACCOUNT_RESET", "").strip()
        if not token or self.store.get("paper_account_token") == token:
            return
        import shutil
        from datetime import date as _date
        n = self.store.delete_all_paper()
        shutil.rmtree(self.history.root, ignore_errors=True)
        if self.history.journal.exists():
            self.history.journal.unlink()
        start = _date.fromisoformat(os.getenv("PAPER_ACCOUNT_START", datetime.now(IST).date().isoformat()))
        cap = float(os.getenv("PAPER_CAPITAL", "50000"))
        self.account.reset(cap, start)
        self.store.put("auto_on:paper", "")
        self.store.put("paper_account_token", token)
        log.warning("paper account reset: ₹%s from %s, %d paper trades and all day archives removed", cap, start, n)

    def one_time_clear(self) -> None:
        """CLEAR_PAPER_HISTORY_ONCE=<any new value>: archive and clear ALL paper trades once on start-up."""
        token = os.getenv("CLEAR_PAPER_HISTORY_ONCE", "").strip()
        if token and self.store.get("paper_clear_token") != token:
            days = self.roll_history(everything=True)
            self.store.put("paper_clear_token", token)
            log.warning("one-time clear: archived and removed paper trades of %s", days or "no days")

    async def restart_engine(self, live: bool = False) -> None:
        if self.engine:
            await self.engine.stop()
        self.engine = self.build_engine(live)
        await self.engine.start()


A = App()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not A.pw_hash:
        log.error("set DASHBOARD_PASSWORD (simple PIN) or DASHBOARD_PASSWORD_HASH – the dashboard refuses all logins")
    await asyncio.to_thread(A.account_reset_once)
    await A.restart_engine(live=False)  # ALWAYS boot in paper mode
    await asyncio.to_thread(A.one_time_clear)
    A._hist_task = asyncio.create_task(A.history_loop())
    A._wd_task = asyncio.create_task(A.watchdog.run())
    A._sent_task = asyncio.create_task(A.sentiment.loop())
    asyncio.create_task(_opening_log_once())
    asyncio.create_task(_breakout_test_once())
    asyncio.create_task(_breakout_bt_once())
    asyncio.create_task(_research_once())
    yield
    for t in (A._wd_task, A._hist_task, A._sent_task):
        if t:
            t.cancel()
    if A.backtest.running:
        A.backtest.cancel()
    if A.engine:
        await A.engine.stop()


app = FastAPI(title="Kite Scalper", lifespan=lifespan, docs_url=None, redoc_url=None)


# ---------------------------------------------------------------- auth helpers
def _secure_cookie() -> bool:
    return os.getenv("COOKIE_SECURE", "true").lower() == "true"


def require_session(request: Request) -> str:
    tok = request.cookies.get(COOKIE)
    if not A.sessions.valid(tok):
        raise HTTPException(401, "login required")
    # CSRF defence: SameSite=Lax cookie + custom header that cross-site forms cannot set
    if request.method != "GET" and request.headers.get("x-requested-with") != "scalper":
        raise HTTPException(403, "bad request origin")
    return tok


class LoginBody(BaseModel):
    password: str


@app.post("/api/auth/login")
async def login(body: LoginBody, request: Request, response: Response):
    ip = request.client.host if request.client else "?"
    if A.sessions.too_many_failures(ip):
        raise HTTPException(429, "too many attempts, wait 15 minutes")
    if not A.pw_hash or not verify_password(body.password, A.pw_hash):
        A.sessions.record_failure(ip)
        await asyncio.sleep(1)
        raise HTTPException(401, "wrong password")
    tok = A.sessions.create()
    response.set_cookie(COOKIE, tok, httponly=True, secure=_secure_cookie(), samesite="lax",
                        max_age=A.session_days * 86400)
    return {"ok": True}


@app.post("/api/auth/logout")
async def logout(response: Response, tok: str = Depends(require_session)):
    A.sessions.revoke(tok)
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/auth/me")
async def me(request: Request):
    return {"authenticated": A.sessions.valid(request.cookies.get(COOKIE))}


# ---------------------------------------------------------------- state
@app.get("/api/health")
async def health():
    e = A.engine
    return {"ok": e is not None, "phase": e.phase if e else None, "mode": e.mode if e else None}


@app.get("/api/state")
async def state(_: str = Depends(require_session)):
    return {**A.engine.state(), "kite": A.kite_status()}


@app.get("/api/trades")
async def trades(mode: Optional[str] = None, _: str = Depends(require_session)):
    return [t.as_dict() for t in A.store.trades(mode=mode or A.engine.mode, limit=500)]


@app.get("/api/events")
async def events(_: str = Depends(require_session)):
    return A.store.recent_events(100)


# ---------------------------------------------------------------- in-app backtest
class BacktestBody(BaseModel):
    source: str = "kite"            # kite (download fresh history) | saved (last download) | simulated
    days: int = 365
    target_rr: Optional[float] = None
    regime_filter: Optional[bool] = None
    strategies: Optional[list[str]] = None
    compare: Optional[bool] = None    # compare the stop / exit fixes side by side (1 trade a day, fixed lots)
    lots: Optional[int] = None
    trades_per_day: Optional[int] = None   # compare run only: 1, 2 or 3


def _kite_for_backtest():
    tok = A.kite_token()
    if not tok or not A.api_key:
        return None
    k = A._kite_client()
    k.set_access_token(tok)
    return k


@app.post("/api/backtest/run")
async def backtest_run(body: BacktestBody, _: str = Depends(require_session)):
    if body.source not in ("kite", "saved", "simulated"):
        raise HTTPException(400, "source must be kite, saved or simulated")
    if not (20 <= body.days <= 1100):
        raise HTTPException(400, "days must be between 20 and 1100")
    if body.target_rr is not None and not (0.5 <= body.target_rr <= 5):
        raise HTTPException(400, "target_rr must be between 0.5 and 5")
    if body.trades_per_day is not None and not (1 <= body.trades_per_day <= 3):
        raise HTTPException(400, "trades_per_day must be 1, 2 or 3")
    if body.lots is not None and not (1 <= body.lots <= 3):
        raise HTTPException(400, "lots must be 1, 2 or 3")
    params = {k: v for k, v in body.model_dump().items() if v is not None}
    try:
        A.backtest.start(params, _kite_for_backtest)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.get("/api/backtest/status")
async def backtest_status(_: str = Depends(require_session)):
    st = dict(A.backtest.state)
    st["kite_ready"] = _kite_for_backtest() is not None
    st["has_saved_data"] = (HISTORY_DIR / FILES["index"]).exists()
    return st


@app.post("/api/backtest/cancel")
async def backtest_cancel(_: str = Depends(require_session)):
    A.backtest.cancel()
    return {"ok": True}


@app.get("/api/backtest/latest")
async def backtest_latest(_: str = Depends(require_session)):
    if not REPORT_PATH.exists():
        return {"available": False}
    return {"available": True, **json.loads(REPORT_PATH.read_text())}


@app.get("/api/backtest/trades.csv")
async def backtest_trades(_: str = Depends(require_session)):
    if not TRADES_PATH.exists():
        raise HTTPException(404, "no backtest yet")
    return Response(TRADES_PATH.read_text(), media_type="text/csv",
                    headers={"content-disposition": "attachment; filename=backtest_trades.csv"})


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    if not A.sessions.valid(websocket.cookies.get(COOKIE)):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    try:
        n = 0
        while True:
            if n % 4 == 0:                                   # full state once a second
                await websocket.send_text(json.dumps({**A.engine.state(), "kite": A.kite_status()}, default=str))
            elif A.engine and (pt := A.engine.pos_tick()):   # open trade: price + P&L 4× a second
                await websocket.send_text(json.dumps(pt, default=str))
            n += 1
            await asyncio.sleep(0.25)
    except (WebSocketDisconnect, RuntimeError):
        pass


# ---------------------------------------------------------------- controls
@app.post("/api/control/{action}")
async def control(action: str, _: str = Depends(require_session)):
    e = A.engine
    if action == "start":
        e.start_trading()
    elif action == "pause":
        e.pause()
    elif action == "resume":
        e.resume()
    elif action == "square_off":
        return await e.square_off_all("manual")
    elif action == "emergency_stop":
        return await e.emergency_stop()
    else:
        raise HTTPException(404, "unknown action")
    return {"ok": True}


class ManualEntryBody(BaseModel):
    strike: float
    opt_type: str                       # CE | PE
    lots: int = 1
    stop_points: float                  # premium points below the fill price
    expiry: Optional[date] = None       # default: nearest weekly expiry
    nifty_stop: Optional[float] = None  # optional NIFTY level that invalidates the trade


class ScalpBody(BaseModel):
    opt_type: str                             # CE | PE
    lots: Optional[int] = None                # default SCALP_LOTS
    target_points: Optional[float] = None     # default SCALP_TARGET_POINTS
    stop_points: Optional[float] = None       # default SCALP_STOP_POINTS


@app.post("/api/paper/clear_today")
async def paper_clear_today(_: str = Depends(require_session)):
    res = A.engine.clear_today()
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "not cleared"))
    return res


# ---------------------------------------------------------------- seller sentiment (information only)
@app.get("/api/sentiment")
async def sentiment(day: Optional[str] = None, _: str = Depends(require_session)):
    st = A.sentiment.status()
    if day:
        st["today"] = A.sentiment.rows(day)
    return st


@app.post("/api/sentiment/run")
async def sentiment_run(_: str = Depends(require_session)):
    last = A.sentiment.last_run
    if last and (datetime.now(IST) - last).total_seconds() < 60:
        raise HTTPException(429, "just updated – try again in a minute")
    if A.sentiment.get_kite() is None:
        raise HTTPException(412, "log in to Kite first")
    try:
        row = await A.sentiment.run_now()
    except Exception as e:
        raise HTTPException(502, f"could not read market data: {e}")
    return {"ok": True, "row": row}


@app.get("/api/supertrend")
async def supertrend_api(tf: int = 5, n: int = 10, mult: float = 3.0, _: str = Depends(require_session)):
    if tf not in TIMEFRAMES or not 2 <= n <= 50 or not 0.5 <= mult <= 10:
        raise HTTPException(400, "tf must be 1/3/5/15, ATR period 2–50, multiplier 0.5–10")
    if not A.engine:
        raise HTTPException(503, "engine not running")
    bars = list(A.engine.hub.bars.get(A.s.index_symbol, []))
    now = datetime.now(IST)
    v = await asyncio.to_thread(st_view, bars, now, tf, n, mult)
    v["all"] = await asyncio.to_thread(st_summary, bars, now, n, mult)
    v["simulated"] = A.engine.feed.is_simulated
    return v


_opening_cache: dict = {}


async def _breakout_bt_once(delay: float = 15):
    """BREAKOUT_BT_ONCE=<new value>: backtest the breakout alerts (needs a valid Kite login) and log the results."""
    token = os.getenv("BREAKOUT_BT_ONCE", "").strip()
    if not token or A.store.get("breakout_bt_token") == token:
        return
    await asyncio.sleep(delay)
    if not (A.kite_token_valid() and A.kite is not None):
        return
    try:
        await asyncio.to_thread(breakout_bt_report, A.kite, logging.getLogger("breakout"), 60)
        A.store.put("breakout_bt_token", token)
    except Exception as e:
        logging.getLogger("breakout").warning("breakout backtest failed: %s", e)


async def _research_once(delay: float = 20):
    """RESEARCH_ONCE=<new value>: download ~2 years of NIFTY minute data (needs Kite), then run the research
    study in its own low-priority process so the live engine is not slowed. Results go to the log."""
    token = os.getenv("RESEARCH_ONCE", "").strip()
    if not token or A.store.get("research_token") == token:
        return
    await asyncio.sleep(delay)
    if not (A.kite_token_valid() and A.kite is not None):
        return
    lg = logging.getLogger("research")
    out = Path(A.s.tick_dir).parent / "research"
    try:
        from .research import fetch_data
        info = await asyncio.to_thread(fetch_data, A.kite, out, int(os.getenv("RESEARCH_DAYS", "730")))
        lg.info("research fetched %s", info)
        A.store.put("research_token", token)
        cmd = [sys.executable, "-m", "app.research", str(out)]
        if shutil.which("nice"):
            cmd = ["nice", "-n", "15"] + cmd
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=str(Path(__file__).parent.parent))
        while line := await proc.stdout.readline():
            lg.info(line.decode(errors="replace").rstrip()[:6000])
        lg.info("research process exit %s", await proc.wait())
    except Exception as e:
        lg.warning("research failed: %s", e)


async def _breakout_test_once():
    """BREAKOUT_TEST_ONCE=<new value>: 30 s after start, send one test CE and one test PE signal."""
    token = os.getenv("BREAKOUT_TEST_ONCE", "").strip()
    if not token or A.store.get("breakout_test_token") == token:
        return
    await asyncio.sleep(30)
    for side in ("CE", "PE"):
        try:
            res = await asyncio.to_thread(A.engine.breakout_test, side)
            logging.getLogger("breakout").info("test %s signal: %s", side, res)
        except Exception as e:
            logging.getLogger("breakout").warning("test %s signal failed: %s", side, e)
        await asyncio.sleep(5)
    A.store.put("breakout_test_token", token)


async def _opening_log_once():
    """At startup, write the first-5-minute candle analysis to the log (needs a valid Kite login)."""
    await asyncio.sleep(15)
    if A.kite_token_valid() and A.kite is not None:
        try:
            await asyncio.to_thread(opening_log_report, A.kite, logging.getLogger("opening"), 30)
        except Exception as e:
            logging.getLogger("opening").warning("first-5min report failed: %s", e)
        try:
            await asyncio.to_thread(open_bt_report, A.kite, logging.getLogger("opening"), 120)
        except Exception as e:
            logging.getLogger("opening").warning("opening backtest failed: %s", e)


@app.get("/api/opening")
async def opening(days: int = 30, csv: bool = False, _: str = Depends(require_session)):
    """First 5-minute NIFTY candle (09:15–09:20) of each of the last `days` trading days."""
    if not 1 <= days <= 60:
        raise HTTPException(400, "days must be 1–60")
    kite = A.kite if A.kite_token_valid() else None
    if kite is None:
        raise HTTPException(412, "log in to Kite first")
    hit = _opening_cache.get(days)
    if not hit or (datetime.now(IST) - hit[0]).total_seconds() > 300:
        try:
            data = await asyncio.to_thread(opening_fetch, kite, days)
        except Exception as e:
            raise HTTPException(502, f"could not read history from Kite: {e}")
        hit = _opening_cache[days] = (datetime.now(IST), data)
    data = hit[1]
    if csv:
        lines = ["date,open,high,low,close,range,move,gap"] + [
            f"{d['date']},{d['open']},{d['high']},{d['low']},{d['close']},{d['range']},{d['move']},{'' if d['gap'] is None else d['gap']}"
            for d in data["days"]]
        return Response("\n".join(lines) + "\n", media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=nifty_first_5min.csv"})
    return data


# ---------------------------------------------------------------- breakout alerts
@app.get("/api/breakout")
async def breakout(_: str = Depends(require_session)):
    if not A.engine:
        raise HTTPException(503, "engine not running")
    st = await asyncio.to_thread(A.engine.breakout_state)
    st["simulated"] = A.engine.feed.is_simulated
    return st


@app.post("/api/breakout/test/{side}")
async def breakout_test(side: str, _: str = Depends(require_session)):
    if side not in ("CE", "PE"):
        raise HTTPException(400, "side must be CE or PE")
    res = await asyncio.to_thread(A.engine.breakout_test, side)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error"))
    return res


class BreakoutBuy(BaseModel):
    side: str
    strike: int
    lots: Optional[int] = None


@app.post("/api/breakout/buy")
async def breakout_buy(body: BreakoutBuy, _: str = Depends(require_session)):
    """One tap from an alert: paper-buy that exact strike (counted as your manual trade)."""
    if body.side not in ("CE", "PE"):
        raise HTTPException(400, "side must be CE or PE")
    cfg = A.engine.breakout.cfg
    lots = body.lots or A.s.scalp_lots
    res = await A.engine.manual_entry(float(body.strike), body.side, lots, cfg.sl_pts, target_points=cfg.target_pts)
    if not res.get("ok"):
        A.engine.event("WARN", f"breakout buy {body.strike} {body.side} refused: {res.get('error')}")
        raise HTTPException(400, res.get("error", "rejected"))
    return res


@app.get("/api/sentiment/csv")
async def sentiment_csv(_: str = Depends(require_session)):
    f = A.sentiment.log_file
    if not f.exists():
        raise HTTPException(404, "no sentiment data yet")
    return FileResponse(f, media_type="text/csv", filename="seller_sentiment.csv")


@app.get("/api/paper/history")
async def paper_history(_: str = Depends(require_session)):
    return {"days": await asyncio.to_thread(A.history.days)}


@app.get("/api/paper/history/{day}/{name}")
async def paper_history_file(day: str, name: str, _: str = Depends(require_session)):
    p = A.history.file(day, name)
    if p is None:
        raise HTTPException(404, "not found")
    return FileResponse(p, filename=f"paper_{day}_{name}")


@app.get("/api/kite/status")
async def kite_status(_: str = Depends(require_session)):
    return A.kite_status()


class PushSub(BaseModel):
    subscription: dict


@app.get("/api/push/key")
async def push_key(_: str = Depends(require_session)):
    return {"key": await asyncio.to_thread(A.push.public_key)}


@app.post("/api/push/subscribe")
async def push_subscribe(body: PushSub, _: str = Depends(require_session)):
    try:
        n = A.push.subscribe(body.subscription)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "devices": n}


@app.post("/api/push/test")
async def push_test(_: str = Depends(require_session)):
    if not A.push.subs():
        raise HTTPException(400, "no phone has turned on alerts yet")
    n = await asyncio.to_thread(A.notify, "Test alert", "Alerts are working on this phone.", "test")
    if n == 0:
        raise HTTPException(502, "the alert could not be delivered – tap Turn on alerts again, then retry")
    return {"ok": True, "devices": n}


@app.get("/api/momentum/journal")
async def momentum_journal(_: str = Depends(require_session)):
    """Every momentum / scalp trade with its reasons, MFE/MAE and outcome (JSON lines) – for tuning."""
    path = Path(A.engine.s.tick_dir).parent / "momentum_journal.jsonl"
    if not path.exists():
        raise HTTPException(404, "no momentum trades journaled yet")
    return FileResponse(path, media_type="application/x-ndjson", filename="momentum_journal.jsonl")


@app.get("/api/scalp/config")
async def scalp_config(_: str = Depends(require_session)):
    s = A.engine.s
    return {"lots": s.scalp_lots, "target_points": s.scalp_target_points, "stop_points": s.scalp_stop_points,
            "strike": s.scalp_strike, "max_per_day": s.max_manual_trades_per_day, "max_lots": s.max_lots,
            "lot_size": s.lot_size, "strike_step": s.strike_step}


@app.post("/api/scalp")
async def scalp(body: ScalpBody, _: str = Depends(require_session)):
    if body.target_points is not None and not (1 <= body.target_points <= 100):
        raise HTTPException(400, "target must be 1–100 points")
    if body.stop_points is not None and not (1 <= body.stop_points <= 100):
        raise HTTPException(400, "stop must be 1–100 points")
    res = await A.engine.quick_scalp(body.opt_type, body.lots, body.target_points, body.stop_points)
    if not res.get("ok"):
        A.engine.event("WARN", f"Quick Scalp {body.opt_type} refused: {res.get('error')}")
        raise HTTPException(400, res.get("error", "scalp rejected"))
    return res


@app.post("/api/manual_entry")
async def manual_entry(body: ManualEntryBody, _: str = Depends(require_session)):
    res = await A.engine.manual_entry(body.strike, body.opt_type, body.lots, body.stop_points,
                                      body.expiry, body.nifty_stop)
    if not res.get("ok"):
        A.engine.event("WARN", f"manual order {body.opt_type} refused: {res.get('error')}")
        raise HTTPException(400, res.get("error", "manual entry rejected"))
    return res


class ModeBody(BaseModel):
    mode: str
    password: Optional[str] = None
    confirm: Optional[str] = None


@app.post("/api/mode")
async def set_mode(body: ModeBody, _: str = Depends(require_session)):
    e = A.engine
    if e.pos is not None or e.phase != "IDLE":
        raise HTTPException(409, "close the open position first")
    if body.mode == "paper":
        await A.restart_engine(live=False)
        return {"ok": True, "mode": "paper"}
    if body.mode != "live":
        raise HTTPException(400, "mode must be paper or live")
    problems = A.s.live_readiness_problems()
    if A.kite_token() is None:
        problems.append("Kite is not logged in today")
    if problems:
        raise HTTPException(412, {"problems": problems})
    if not body.password or not verify_password(body.password, A.pw_hash):
        raise HTTPException(401, "password required to enable live trading")
    if body.confirm != LIVE_CONFIRM_PHRASE:
        raise HTTPException(400, f'type exactly: "{LIVE_CONFIRM_PHRASE}"')
    await A.restart_engine(live=True)
    A.engine.event("CRIT", "LIVE TRADING ENABLED by dashboard user (auto-trading still stopped until Start)")
    return {"ok": True, "mode": "live"}


# ---------------------------------------------------------------- Kite login
@app.get("/api/kite/login")
async def kite_login(_: str = Depends(require_session)):
    if not A.api_key:
        raise HTTPException(412, "KITE_API_KEY not configured")
    return {"url": A._kite_client().login_url()}


@app.get("/api/kite/callback")
async def kite_callback(request: Request, request_token: str = "", status: str = ""):
    # Kite redirects the browser here; the dashboard session cookie must be present.
    if not A.sessions.valid(request.cookies.get(COOKIE)):
        raise HTTPException(401, "log in to the dashboard first, then connect Kite")
    if status != "success" or not request_token:
        raise HTTPException(400, "Kite login failed")
    kite = A._kite_client()
    try:
        data = await asyncio.to_thread(kite.generate_session, request_token, api_secret=A.api_secret)
    except Exception as e:
        raise HTTPException(400, f"session exchange failed: {e}")
    A.store.put("kite_access_token", A.vault.encrypt(data["access_token"]))
    A.store.put("kite_token_day", datetime.now(IST).date().isoformat())
    A.store.put("kite_login_at", datetime.now(IST).isoformat(timespec="seconds"))
    if A.engine.phase == "IDLE" and A.engine.pos is None:
        await A.restart_engine(live=False)
    asyncio.create_task(_breakout_bt_once(delay=5))
    asyncio.create_task(_research_once(delay=10))
    return RedirectResponse("/?kite=connected")


# ---------------------------------------------------------------- dashboard (static Next.js export)
STATIC = Path(os.getenv("STATIC_DIR", Path(__file__).resolve().parent.parent / "static"))
if STATIC.exists():
    app.mount("/_next", StaticFiles(directory=STATIC / "_next"), name="next")

    @app.get("/{path:path}")
    async def spa(path: str):
        # the page and service worker must never be cached, or a Home Screen app keeps showing an old
        # version after an update (the hashed /_next files can be cached safely)
        nc = {"Cache-Control": "no-cache, no-store, must-revalidate"}
        f = (STATIC / path).resolve()
        if path and f.is_file() and STATIC.resolve() in f.parents:
            return FileResponse(f, headers=nc if f.suffix in (".html", ".js", ".json") else None)
        return FileResponse(STATIC / "index.html", headers=nc)
