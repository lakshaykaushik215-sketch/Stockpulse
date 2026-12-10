"""Angel One SmartAPI: real-time NSE/BSE prices, one session per person.

Every user links their *own* account (/connect in the bot, see app/brokers.py). The owner
can also set Angel One in the host's environment:
    ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_PIN, ANGEL_TOTP_SECRET
Each session logs in by itself every day with the TOTP key. People who haven't linked
an account get the free Yahoo prices; nobody's account is used for someone else.
"""
import asyncio
import base64
import hashlib
import hmac
import logging
import os
import struct
import time
from datetime import datetime, timedelta, timezone

import httpx

from ..models import Quote

log = logging.getLogger(__name__)
ROOT = "https://apiconnect.angelone.in"
IST = timezone(timedelta(hours=5, minutes=30))
INDEX_TOKENS = {"^NSEI": ("NSE", "99926000"), "^NSEBANK": ("NSE", "99926009"), "^BSESN": ("BSE", "99919000")}
ENV_KEYS = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")


def totp(secret: str, now: float | None = None, step: int = 30, digits: int = 6) -> str:
    sec = secret.replace(" ", "").upper()
    key = base64.b32decode(sec + "=" * (-len(sec) % 8))
    counter = struct.pack(">Q", int((now or time.time()) // step))
    h = hmac.new(key, counter, hashlib.sha1).digest()
    o = h[-1] & 0x0F
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** digits
    return str(code).zfill(digits)


def valid_totp_secret(secret: str) -> bool:
    try:
        totp(secret)
        return len(secret.replace(" ", "")) >= 16
    except Exception:  # noqa: BLE001
        return False


def _normalise_env():
    """Accept keys typed with stray spaces or lowercase in the host's settings form."""
    for k in list(os.environ):
        nk = k.strip().upper()
        if nk.startswith("ANGEL_") and nk != k and not os.environ.get(nk):
            os.environ[nk] = os.environ[k]
    for k in ENV_KEYS:
        if k in os.environ:
            os.environ[k] = os.environ[k].strip()


def configured() -> bool:
    _normalise_env()
    return all(os.getenv(k) for k in ENV_KEYS)


def env_creds() -> dict | None:
    if not configured():
        return None
    return {"api_key": os.environ["ANGEL_API_KEY"], "client_code": os.environ["ANGEL_CLIENT_CODE"],
            "pin": os.environ["ANGEL_PIN"], "totp_secret": os.environ["ANGEL_TOTP_SECRET"]}


def _parse_time(s: str | None) -> float:
    if not s:
        return time.time()
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s.strip(), fmt).replace(tzinfo=IST).timestamp()
        except ValueError:
            pass
    return time.time()


class AngelClient:
    """One person's Angel One session."""

    def __init__(self, creds: dict, token_cache: dict):
        self.creds = {k: str(v).strip() for k, v in creds.items()}
        self.tokens = token_cache                # shared symbol -> [exchange, token] cache (public data)
        self.client = httpx.AsyncClient(timeout=10)
        self.jwt = ""
        self.login_day = ""
        self.next_login_try = 0.0
        self.last_error = ""
        self.last_ok = 0.0
        self.batch_ok = True

    def headers(self) -> dict:
        h = {"Content-Type": "application/json", "Accept": "application/json", "X-UserType": "USER",
             "X-SourceID": "WEB", "X-ClientLocalIP": "127.0.0.1", "X-ClientPublicIP": "127.0.0.1",
             "X-MACAddress": "00:00:00:00:00:00", "X-PrivateKey": self.creds["api_key"]}
        if self.jwt:
            h["Authorization"] = "Bearer " + self.jwt
        return h

    def _fail(self, msg):
        if msg != self.last_error:
            log.warning("Angel One (%s…): %s", self.creds.get("client_code", "?")[:3], msg)
        self.last_error = msg

    async def login(self, force: bool = False) -> bool:
        today = datetime.now(IST).strftime("%Y-%m-%d")
        if self.jwt and self.login_day == today and not force:
            return True
        if time.time() < self.next_login_try and not force:
            return False
        self.jwt = ""
        try:
            r = await self.client.post(ROOT + "/rest/auth/angelbroking/user/v1/loginByPassword",
                                       headers=self.headers(),
                                       json={"clientcode": self.creds["client_code"], "password": self.creds["pin"],
                                             "totp": totp(self.creds["totp_secret"])})
            d = r.json()
        except Exception as e:  # noqa: BLE001
            self.next_login_try = time.time() + 60
            self._fail(f"login failed: {e!r}")
            return False
        if not d.get("status") or not (d.get("data") or {}).get("jwtToken"):
            self.next_login_try = time.time() + 300
            self._fail(f"login refused: {d.get('message') or d.get('errorcode') or r.status_code}")
            return False
        self.jwt = d["data"]["jwtToken"]
        self.login_day = today
        self.last_error = ""
        return True

    async def _post(self, path: str, body: dict) -> dict | None:
        if not await self.login():
            return None
        try:
            r = await self.client.post(ROOT + path, headers=self.headers(), json=body)
            d = r.json()
        except Exception as e:  # noqa: BLE001
            self._fail(f"request failed: {e!r}")
            return None
        if r.status_code in (401, 403) or str(d.get("errorcode", "")).startswith("AG80"):
            self.jwt = ""
            self._fail(f"session expired ({d.get('message')}), logging in again")
            return None
        if r.status_code == 429 or d.get("errorcode") == "AB1004":
            self._fail("rate limit, slowing down")
            await asyncio.sleep(1)
            return None
        return d

    async def token_for(self, sym: str):
        if sym in INDEX_TOKENS:
            return INDEX_TOKENS[sym]
        if sym in self.tokens:
            v = self.tokens[sym]
            return tuple(v) if v else None
        if not (sym.endswith(".NS") or sym.endswith(".BO")):
            self.tokens[sym] = None
            return None
        exch = "NSE" if sym.endswith(".NS") else "BSE"
        base = sym.rsplit(".", 1)[0]
        d = await self._post("/rest/secure/angelbroking/order/v1/searchScrip", {"exchange": exch, "searchscrip": base})
        if d is None:
            return None
        found = None
        for it in d.get("data") or []:
            ts = (it.get("tradingsymbol") or "").upper()
            if ts in (f"{base}-EQ", base, f"{base}-BE"):
                found = [exch, str(it.get("symboltoken"))]
                if ts.endswith("-EQ") or exch == "BSE":
                    break
        self.tokens[sym] = found
        await asyncio.sleep(0.3)         # searchScrip has a low rate limit
        return tuple(found) if found else None

    async def _quote_batch(self, exch_tokens):
        d = await self._post("/rest/secure/angelbroking/market/v1/quote",
                             {"mode": "FULL", "exchangeTokens": exch_tokens})
        if not d or not d.get("status"):
            if d:
                self._fail(f"quote error: {d.get('message')}")
            return []
        return (d.get("data") or {}).get("fetched") or []

    async def fetch_quotes(self, symbols, names: dict | None = None) -> dict[str, Quote]:
        names = names or {}
        sym_tok = {}
        for s in symbols:
            t = await self.token_for(s)
            if t:
                sym_tok[s] = tuple(t)
        by_key = {(e, t): s for s, (e, t) in sym_tok.items()}
        groups: dict[str, list[str]] = {}
        for e, t in sym_tok.values():
            groups.setdefault(e, []).append(t)
        if self.batch_ok:
            reqs = [{e: toks[i:i + 50]} for e, toks in groups.items() for i in range(0, len(toks), 50)]
        else:                               # API only takes one token per request
            reqs = [{e: [t]} for e, toks in groups.items() for t in toks]
        got = {}
        for req in reqs:
            rows = await self._quote_batch(req)
            if self.batch_ok and sum(len(v) for v in req.values()) > 1 and len(rows) == 1:
                self.batch_ok = False
            for row in rows:
                sym = by_key.get((row.get("exchange"), str(row.get("symbolToken"))))
                if not sym or row.get("ltp") is None:
                    continue
                got[sym] = Quote(
                    symbol=sym, name=names.get(sym) or row.get("tradingSymbol", sym).removesuffix("-EQ"),
                    price=float(row["ltp"]), prev_close=float(row.get("close") or 0),
                    open=float(row.get("open") or 0), high=float(row.get("high") or 0),
                    low=float(row.get("low") or 0), volume=int(row.get("tradeVolume") or 0),
                    market_time=_parse_time(row.get("exchFeedTime") or row.get("exchTradeTime")),
                    market_state="LIVE")
        if got:
            self.last_ok = time.time()
            self.last_error = ""
        return got

    def health(self) -> dict:
        live = time.time() - self.last_ok < 30
        return {"source": "angel", "mode": "Angel One live" if live else "Angel One (connecting)",
                "last_ok": self.last_ok, "error": "" if live else self.last_error}

    async def close(self):
        await self.client.aclose()
