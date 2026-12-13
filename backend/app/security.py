"""Dashboard authentication and secret encryption.

* Dashboard login: either a simple PIN/password in DASHBOARD_PASSWORD (hashed in
  memory at startup – fine on home Wi-Fi or Tailscale), or an scrypt hash in
  DASHBOARD_PASSWORD_HASH (python -m app.security hash "your-password").
* "Remember this phone": sessions last SESSION_DAYS (default 30) and survive
  server restarts (only a SHA-256 of each token is stored).
* Sessions: random 256-bit tokens in an HttpOnly, SameSite=Lax cookie (Lax so the Kite login redirect works; POSTs also need an X-Requested-With header),
  12 h expiry; login attempts rate-limited per IP.
* Kite access tokens are encrypted at rest with Fernet (MASTER_KEY).
  Generate a key with: python -m app.security key
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import sys
import time
from typing import Optional

from cryptography.fernet import Fernet

SESSION_TTL = 12 * 3600  # default when no explicit ttl is given


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt_b64, h_b64 = stored.split("$")
        h = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt_b64), n=2 ** 14, r=8, p=1)
        return hmac.compare_digest(h, base64.b64decode(h_b64))
    except Exception:
        return False


class Sessions:
    def __init__(self, store=None, ttl_sec: int = SESSION_TTL):
        self._s: dict[str, float] = {}
        self._fails: dict[str, list[float]] = {}
        self.store = store
        self.ttl = ttl_sec

    @staticmethod
    def _key(tok: str) -> str:
        return "sess:" + hashlib.sha256(tok.encode()).hexdigest()

    def create(self) -> str:
        tok = secrets.token_urlsafe(32)
        exp = time.time() + self.ttl
        self._s[tok] = exp
        if self.store is not None:
            self.store.put(self._key(tok), str(exp))
        return tok

    def valid(self, tok: Optional[str]) -> bool:
        if not tok:
            return False
        exp = self._s.get(tok)
        if exp is None and self.store is not None:
            raw = self.store.get(self._key(tok))
            exp = float(raw) if raw else None
            if exp:
                self._s[tok] = exp
        if not exp or exp < time.time():
            self.revoke(tok)
            return False
        return True

    def revoke(self, tok: str) -> None:
        self._s.pop(tok, None)
        if self.store is not None:
            self.store.put(self._key(tok), "0")

    def too_many_failures(self, ip: str) -> bool:
        now = time.time()
        self._fails[ip] = [t for t in self._fails.get(ip, []) if now - t < 900]
        return len(self._fails[ip]) >= 5

    def record_failure(self, ip: str) -> None:
        self._fails.setdefault(ip, []).append(time.time())


class Vault:
    def __init__(self, key: Optional[str]):
        self.f = Fernet(key.encode()) if key else None

    def encrypt(self, s: str) -> str:
        if not self.f:
            raise RuntimeError("MASTER_KEY not set – refusing to store secrets unencrypted")
        return self.f.encrypt(s.encode()).decode()

    def decrypt(self, s: str) -> str:
        if not self.f:
            raise RuntimeError("MASTER_KEY not set")
        return self.f.decrypt(s.encode()).decode()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "key":
        print(Fernet.generate_key().decode())
    elif len(sys.argv) >= 3 and sys.argv[1] == "hash":
        print(hash_password(sys.argv[2]))
    else:
        print("usage: python -m app.security key | hash <password>")
