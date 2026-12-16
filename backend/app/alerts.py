"""Phone alerts (Web Push) and the Zerodha connection watchdog.

* Web Push works on iPhone (iOS 16.4+) only for the app added to the Home Screen, and on Android/desktop
  browsers. The server keeps its own VAPID key pair (generated once, stored encrypted in the database).
* The watchdog checks the Zerodha connection every minute on weekdays and alerts when:
    - it is 08:45–15:30 and Zerodha is not logged in / the daily token has expired (Kite tokens die ~06:00)
    - it is 09:15–15:30 and live prices are disconnected for 2+ minutes
  Each alert repeats at most every ALERT_REPEAT_MIN minutes while the problem lasts, and a short
  "connected again" alert follows a disconnection alert.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import datetime, time, timedelta
from typing import Callable, Optional

log = logging.getLogger("alerts")

LOGIN_WINDOW = (time(8, 45), time(15, 30))
MARKET_WINDOW = (time(9, 15), time(15, 30))


def last_kite_reset(now: datetime) -> datetime:
    """Kite access tokens expire at about 06:00 IST every day: the most recent 06:00 before ``now``."""
    six = now.replace(hour=6, minute=0, second=0, microsecond=0)
    return six if now >= six else six - timedelta(days=1)


class Push:
    def __init__(self, store, vault, contact: str = "mailto:alerts@example.com"):
        self.store, self.vault, self.contact = store, vault, contact
        self._vapid = None

    # ------------------------------------------------------------------ keys
    def _keys(self):
        if self._vapid is not None:
            return self._vapid
        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid01
        raw = self.store.get("vapid_private_pem")
        v = None
        if raw:
            try:
                v = Vapid01.from_pem(self.vault.decrypt(raw).encode())
            except Exception:
                v = None
        if v is None:
            v = Vapid01()
            v.generate_keys()
            try:
                self.store.put("vapid_private_pem", self.vault.encrypt(v.private_pem().decode()))
            except RuntimeError:            # no MASTER_KEY: keep the key in memory only (alerts reset on restart)
                log.warning("MASTER_KEY not set – push key not saved; phones must re-enable alerts after a restart")
        pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self._vapid = (v, base64.urlsafe_b64encode(pub).rstrip(b"=").decode())
        return self._vapid

    def public_key(self) -> str:
        return self._keys()[1]

    # ------------------------------------------------------------------ subscriptions
    def subs(self) -> list[dict]:
        try:
            return json.loads(self.store.get("push_subs") or "[]")
        except Exception:
            return []

    def subscribe(self, sub: dict) -> int:
        if not isinstance(sub, dict) or not sub.get("endpoint") or not (sub.get("keys") or {}).get("p256dh"):
            raise ValueError("invalid push subscription")
        lst = [s for s in self.subs() if s.get("endpoint") != sub["endpoint"]] + [sub]
        self.store.put("push_subs", json.dumps(lst[-10:]))       # at most 10 devices
        return len(lst[-10:])

    # ------------------------------------------------------------------ send
    def send(self, title: str, body: str, tag: str = "scalper") -> int:
        """Blocking – call through asyncio.to_thread. Returns the number of devices reached."""
        from pywebpush import WebPushException, webpush
        subs = self.subs()
        if not subs:
            return 0
        v, _ = self._keys()
        ok, keep = 0, []
        payload = json.dumps({"title": title, "body": body, "tag": tag})
        for s in subs:
            try:
                webpush(s, payload, vapid_private_key=v, vapid_claims={"sub": self.contact}, ttl=600)
                ok += 1
                keep.append(s)
            except WebPushException as e:
                code = getattr(e.response, "status_code", None)
                if code not in (404, 410):          # 404/410 = the phone unsubscribed: forget it
                    keep.append(s)
                log.warning("push failed (%s): %s", code, e)
            except Exception as e:
                keep.append(s)
                log.warning("push failed: %s", e)
        if len(keep) != len(subs):
            self.store.put("push_subs", json.dumps(keep))
        return ok


class KiteWatchdog:
    """Minute-by-minute check of the Zerodha connection with rate-limited alerts."""

    def __init__(self, status: Callable[[], dict], notify: Callable[[str, str, str], None],
                 now: Callable[[], datetime], repeat_min: int = 30):
        self.status, self.notify, self.now = status, notify, now
        self.repeat = timedelta(minutes=repeat_min)
        self.last_sent: dict[str, datetime] = {}
        self.down_checks = 0
        self.feed_alerted = False

    def _due(self, key: str, now: datetime) -> bool:
        t = self.last_sent.get(key)
        if t is None or now - t >= self.repeat:
            self.last_sent[key] = now
            return True
        return False

    def check(self) -> Optional[tuple[str, str, str]]:
        now = self.now()
        if now.weekday() >= 5:                     # weekends (exchange holidays are not known here)
            return None
        st = self.status()
        t = now.time()
        if st["state"] in ("not_logged_in", "expired") and LOGIN_WINDOW[0] <= t <= LOGIN_WINDOW[1]:
            if self._due("login", now):
                msg = ("Your Zerodha login expired at 6 AM." if st["state"] == "expired"
                       else "Zerodha is not logged in today.")
                return ("Log in to Zerodha", msg + " Open the app and tap Log in to Kite – paper auto-trading "
                        "switches back on by itself.", "kite-login")
            return None
        # from 08:45, not only market hours: a login Zerodha has cancelled shows up as a refused price feed,
        # and you want to hear about it before the open, not at 09:17
        if st["state"] == "disconnected" and LOGIN_WINDOW[0] <= t <= MARKET_WINDOW[1]:
            self.down_checks += 1
            if self.down_checks >= 2 and self._due("feed", now):
                self.feed_alerted = True
                return ("Live prices disconnected", "The app lost the Zerodha price feed. It is retrying – "
                        "if this continues, log in to Kite again.", "kite-feed")
            return None
        self.down_checks = 0
        if st["state"] == "connected" and self.feed_alerted:
            self.feed_alerted = False
            self.last_sent.pop("feed", None)
            return ("Zerodha connected again", "Live prices are back.", "kite-feed")
        return None

    async def run(self, every_sec: float = 60.0) -> None:
        while True:
            try:
                msg = self.check()
                if msg:
                    await asyncio.to_thread(self.notify, *msg)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("watchdog error")
            await asyncio.sleep(every_sec)
