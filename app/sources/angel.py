"""Angel One SmartAPI: real-time NSE/BSE prices from your own Angel One account.

Logs in by itself every day using your client ID, PIN and TOTP key, so nothing
needs to be done by hand. Anything Angel can't serve (indices it doesn't know,
charts, analyst data, search) falls back to the free Yahoo source.

Settings (Render > your service > Environment):
    ANGEL_API_KEY      API key from smartapi.angelone.in (create an app, type "Market feeds")
    ANGEL_CLIENT_CODE  your Angel One client ID
    ANGEL_PIN          your 4-digit login PIN
    ANGEL_TOTP_SECRET  the TOTP key shown when you enable TOTP (the text code under the QR)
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
from .base import PriceSource
from .yahoo import YahooSource

log = logging.getLogger(__name__)
ROOT = "https://apiconnect.angelone.in"
IST = timezone(timedelta(hours=5, minutes=30))
# Index tokens on Angel One
INDEX_TOKENS = {"^NSEI": ("NSE", "99926000"), "^NSEBANK": ("NSE", "99926009"), "^BSESN": ("BSE", "99919000")}


def totp(secret: str, now: float | None = None, step: int = 30, digits: int = 6) -> str:
    key = base64.b32decode(secret.replace(" ", "").upper() + "=" * (-len(secret.replace(" ", "")) % 8))
    counter = struct.pack(">Q", int((now or time.time()) // step))
    h = hmac.new(key, counter, hashlib.sha1).digest()
    o = h[-1] & 0x0F
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** digits
    return str(code).zfill(digits)


def _normalise_env():
    """Accept keys typed with stray spaces or lowercase in the host's settings form."""
    for k in list(os.environ):
        nk = k.strip().upper()
        if nk.startswith("ANGEL_") and nk != k and not os.environ.get(nk):
            os.environ[nk] = os.environ[k]
    for k in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"):
        if k in os.environ:
            os.environ[k] = os.environ[k].strip()


def configured() -> bool:
    _normalise_env()
    return all(os.getenv(k) for k in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"))


def _parse_time(s: str | None) -> float:
    if not s:
        return time.time()
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s.strip(), fmt).replace(tzinfo=IST).timestamp()
        except ValueError:
            pass
    return time.time()


class AngelSource(PriceSource):
    name = "angel"

    def __init__(self, store=None):
        self.api_key = os.environ["ANGEL_API_KEY"].strip()
        self.client_code = os.environ["ANGEL_CLIENT_CODE"].strip()
        self.pin = os.environ["ANGEL_PIN"].strip()
        self.totp_secret = os.environ["ANGEL_TOTP_SECRET"].strip()
        self.store = store                     # token cache is saved with your portfolio
        self.yahoo = YahooSource()
        self.client = httpx.AsyncClient(timeout=10)
        self.jwt = ""
        self.login_day = ""
        self.next_login_try = 0.0
        self.tokens: dict[str, tuple[str, str] | None] = {}   # symbol -> (exchange, token) or None if unknown
        self.names: dict[str, str] = {}
        self.cache: dict[str, Quote] = {}
        self.last_error = ""
        self.last_ok = 0.0
        self.mode = "starting"
        self.batch_ok = True
        if store is not None:
            for k, v in store.data.get("angel_tokens", {}).items():
                self.tokens[k] = tuple(v) if v else None

    # ---------- auth ----------
    def headers(self) -> dict:
        h = {"Content-Type": "application/json", "Accept": "application/json", "X-UserType": "USER",
             "X-SourceID": "WEB", "X-ClientLocalIP": "127.0.0.1", "X-ClientPublicIP": "127.0.0.1",
             "X-MACAddress": "00:00:00:00:00:00", "X-PrivateKey": self.api_key}
        if self.jwt:
            h["Authorization"] = "Bearer " + self.jwt
        return h

    def _fail(self, msg):
        if msg != self.last_error:
            log.warning("Angel One: %s", msg)
        self.last_error = msg

    async def login(self) -> bool:
        today = datetime.now(IST).strftime("%Y-%m-%d")
        if self.jwt and self.login_day == today:
            return True
        if time.time() < self.next_login_try:
            return False
        self.jwt = ""
        try:
            r = await self.client.post(ROOT + "/rest/auth/angelbroking/user/v1/loginByPassword",
                                       headers=self.headers(),
                                       json={"clientcode": self.client_code, "password": self.pin,
                                             "totp": totp(self.totp_secret)})
            d = r.json()
        except Exception as e:  # noqa: BLE001
            self.next_login_try = time.time() + 60
            self._fail(f"login failed: {e!r}")
            return False
        if not d.get("status") or not (d.get("data") or {}).get("jwtToken"):
            self.next_login_try = time.time() + 120
            self._fail(f"login refused: {d.get('message') or d.get('errorcode') or r.status_code}. "
                       "Check ANGEL_CLIENT_CODE, ANGEL_PIN, ANGEL_TOTP_SECRET and ANGEL_API_KEY")
            return False
        self.jwt = d["data"]["jwtToken"]
        self.login_day = today
        log.info("Angel One login OK, live prices on")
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
            self.jwt = ""                # token expired: log in again next time
            self._fail(f"session expired ({d.get('message')}), logging in again")
            return None
        if r.status_code == 429 or d.get("errorcode") == "AB1004":
            self._fail("Angel rate limit, slowing down")
            await asyncio.sleep(1)
            return None
        return d

    # ---------- symbol -> Angel token ----------
    async def token_for(self, sym: str) -> tuple[str, str] | None:
        if sym in INDEX_TOKENS:
            return INDEX_TOKENS[sym]
        if sym in self.tokens:
            return self.tokens[sym]
        if not (sym.endswith(".NS") or sym.endswith(".BO")):
            self.tokens[sym] = None
            return None
        exch = "NSE" if sym.endswith(".NS") else "BSE"
        base = sym.rsplit(".", 1)[0]
        d = await self._post("/rest/secure/angelbroking/order/v1/searchScrip", {"exchange": exch, "searchscrip": base})
        if d is None:
            return None              # try again later
        found = None
        for it in d.get("data") or []:
            ts = (it.get("tradingsymbol") or "").upper()
            if ts in (f"{base}-EQ", base, f"{base}-BE"):
                found = (exch, str(it.get("symboltoken")))
                if ts.endswith("-EQ") or exch == "BSE":
                    break
        self.tokens[sym] = found
        if self.store is not None:
            self.store.data["angel_tokens"] = {k: list(v) if v else None for k, v in self.tokens.items()}
        await asyncio.sleep(0.3)         # searchScrip has a low rate limit
        return found

    # ---------- quotes ----------
    async def _quote_batch(self, exch_tokens: dict[str, list[str]]) -> list[dict]:
        d = await self._post("/rest/secure/angelbroking/market/v1/quote",
                             {"mode": "FULL", "exchangeTokens": exch_tokens})
        if not d or not d.get("status"):
            if d:
                self._fail(f"quote error: {d.get('message')}")
            return []
        return (d.get("data") or {}).get("fetched") or []

    async def fetch_quotes(self, symbols):
        if not symbols:
            return {}
        sym_tok: dict[str, tuple[str, str]] = {}
        for s in symbols:
            t = await self.token_for(s)
            if t:
                sym_tok[s] = t
        by_key = {(e, t): s for s, (e, t) in sym_tok.items()}
        got: dict[str, Quote] = {}
        if sym_tok:
            groups: dict[str, list[str]] = {}
            for e, t in sym_tok.values():
                groups.setdefault(e, []).append(t)
            requests = []
            if self.batch_ok:
                for e, toks in groups.items():
                    for i in range(0, len(toks), 50):
                        requests.append({e: toks[i:i + 50]})
            else:                               # API only takes one token per request
                requests = [{e: [t]} for e, toks in groups.items() for t in toks]
            for req in requests:
                rows = await self._quote_batch(req)
                n_asked = sum(len(v) for v in req.values())
                if self.batch_ok and n_asked > 1 and len(rows) == 1:
                    self.batch_ok = False       # fall back to one-by-one next round
                for row in rows:
                    sym = by_key.get((row.get("exchange"), str(row.get("symbolToken"))))
                    if not sym or row.get("ltp") is None:
                        continue
                    got[sym] = Quote(
                        symbol=sym, name=self.names.get(sym) or row.get("tradingSymbol", sym).removesuffix("-EQ"),
                        price=float(row["ltp"]), prev_close=float(row.get("close") or 0),
                        open=float(row.get("open") or 0), high=float(row.get("high") or 0),
                        low=float(row.get("low") or 0), volume=int(row.get("tradeVolume") or 0),
                        market_time=_parse_time(row.get("exchFeedTime") or row.get("exchTradeTime")),
                        market_state="LIVE")
        if got:
            self.last_ok = time.time()
            self.last_error = ""
            self.mode = "Angel One live"
        missing = [s for s in symbols if s not in got]
        if missing:                              # anything Angel couldn't give us
            yq = await self.yahoo.fetch_quotes(missing)
            for s, q in yq.items():
                self.names.setdefault(s, q.name)
            got.update(yq)
            if not self.last_ok or time.time() - self.last_ok > 30:
                self.mode = "Yahoo (Angel One not working)"
        for s in got:
            if s not in self.names and s in self.yahoo.cache:
                self.names[s] = self.yahoo.cache[s].name
        if any(s not in self.names for s in got) and not getattr(self, "_naming", False):
            asyncio.create_task(self._fill_names([s for s in got if s not in self.names]))
        self.cache.update(got)
        return {s: self.cache[s] for s in symbols if s in self.cache}

    async def _fill_names(self, syms):
        self._naming = True
        try:
            got = await self.yahoo.fetch_quotes(syms[:20])
            for s, q in got.items():
                self.names[s] = q.name
        finally:
            self._naming = False

    def health(self):
        return {"source": "angel", "mode": self.mode, "last_ok": self.last_ok,
                "error": self.last_error if time.time() - self.last_ok > 15 else ""}

    # Everything else comes from Yahoo
    async def search(self, query):
        return await self.yahoo.search(query)

    async def intraday(self, symbol):
        return await self.yahoo.intraday(symbol)

    async def history(self, symbol):
        return await self.yahoo.history(symbol)

    async def fundamentals(self, symbol):
        return await self.yahoo.fundamentals(symbol)

    async def records(self, symbol):
        return await self.yahoo.records(symbol)

    async def close(self):
        await self.client.aclose()
        await self.yahoo.close()
