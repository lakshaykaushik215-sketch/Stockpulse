"""Each person's own broker account: Angel One, Zerodha, Upstox or Groww.

A linked account is used for two things, and only ever for its owner:
  * portfolio sync: the holdings in the broker account become the person's portfolio here
  * live prices: real-time quotes where the broker's API gives them (Angel One, Upstox,
    Groww, and Zerodha only with the paid Kite Connect plan)
People without a linked account (or whose broker gives no prices) get the free Yahoo feed.

Login details are encrypted (app/crypto.py) before they're saved or backed up.
"""
import asyncio
import gzip
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote as urlquote

import httpx

from . import config
from .models import Quote
from .sources.angel import AngelClient, env_creds, totp, valid_totp_secret  # noqa: F401

log = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))

NAMES = {"angel": "Angel One", "zerodha": "Zerodha", "upstox": "Upstox", "groww": "Groww"}


def today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def yahoo_symbol(trading_symbol: str, exchange: str = "NSE") -> str:
    base = re.sub(r"-(EQ|BE|BZ|SM|ST)$", "", (trading_symbol or "").strip().upper())
    return base + (".BO" if (exchange or "NSE").upper().startswith("BSE") else ".NS")


def _num(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


class BrokerError(Exception):
    """A message that can be shown to the person as-is."""


class Base:
    broker = ""
    live_prices = True          # does this account give real-time quotes?
    daily_login = False         # needs the person to tap a login link every day

    def __init__(self, creds: dict):
        self.creds = creds
        self.client = httpx.AsyncClient(timeout=15)
        self.last_error = ""
        self.last_ok = 0.0

    @property
    def label(self) -> str:
        return NAMES.get(self.broker, self.broker)

    def _fail(self, msg):
        if msg != self.last_error:
            log.warning("%s: %s", self.label, msg)
        self.last_error = msg

    def logged_in(self) -> bool:
        return True

    async def check(self) -> None:
        """Log in once to prove the details work. Raises BrokerError with a friendly reason."""

    async def holdings(self) -> list[dict]:
        """[{symbol, qty, avg, isin}] from the broker account."""
        return []

    async def fetch_quotes(self, symbols, names: dict | None = None) -> dict[str, Quote]:
        return {}

    def health(self) -> dict:
        live = time.time() - self.last_ok < 30
        if not self.live_prices:
            mode = f"{self.label} linked (portfolio only)"
        else:
            mode = f"{self.label} live" if live else f"{self.label} (connecting)"
        return {"source": self.broker, "mode": mode, "last_ok": self.last_ok,
                "error": "" if live or not self.live_prices else self.last_error}

    async def close(self):
        await self.client.aclose()


# ---------------------------------------------------------------- Angel One
class Angel(Base):
    broker = "angel"

    def __init__(self, creds: dict, token_cache: dict):
        self.creds = creds
        self.c = AngelClient(creds, token_cache)
        self.client = self.c.client

    @property
    def last_error(self):
        return self.c.last_error

    @last_error.setter
    def last_error(self, v):
        if hasattr(self, "c"):
            self.c.last_error = v

    @property
    def last_ok(self):
        return self.c.last_ok

    @last_ok.setter
    def last_ok(self, v):
        if hasattr(self, "c"):
            self.c.last_ok = v

    async def check(self):
        if not valid_totp_secret(self.creds.get("totp_secret", "")):
            raise BrokerError("The TOTP key doesn't look right. It's the long code shown under the QR code "
                              "(letters A-Z and digits 2-7), not the 6-digit number.")
        if not await self.c.login(force=True):
            raise BrokerError(f"Angel One didn't accept the login: {self.c.last_error or 'unknown reason'}")

    async def holdings(self):
        if not await self.c.login():
            raise BrokerError(f"Angel One login failed: {self.c.last_error}")
        rows = None
        for path in ("/rest/secure/angelbroking/portfolio/v1/getAllHolding",
                     "/rest/secure/angelbroking/portfolio/v1/getHolding"):
            try:
                r = await self.client.get("https://apiconnect.angelone.in" + path, headers=self.c.headers())
                d = r.json()
            except Exception as e:  # noqa: BLE001
                self._fail(f"holdings request failed: {e!r}")
                continue
            data = d.get("data")
            if isinstance(data, dict):
                data = data.get("holdings")
            if d.get("status") and isinstance(data, list):
                rows = data
                break
            if d.get("status") and data is None:
                rows = []          # account with no holdings
                break
        if rows is None:
            raise BrokerError(f"Angel One didn't send your holdings: {self.c.last_error or 'try again later'}")
        out = []
        for h in rows:
            qty = _num(h.get("quantity")) + _num(h.get("t1quantity"))
            if qty > 0:
                out.append({"symbol": yahoo_symbol(h.get("tradingsymbol"), h.get("exchange")), "qty": qty,
                            "avg": _num(h.get("averageprice")), "isin": h.get("isin") or ""})
        return out

    async def fetch_quotes(self, symbols, names=None):
        return await self.c.fetch_quotes(symbols, names)

    async def sell_charges(self, sym, qty, price):
        """Angel One's brokerage calculator (estimateCharges). Total without the DP charge."""
        tok = await self.c.token_for(sym)
        if not tok:
            return None
        body = {"orders": [{"product_type": "DELIVERY", "transaction_type": "SELL", "quantity": str(int(qty)),
                            "price": str(int(round(price))), "exchange": tok[0],
                            "symbol_name": sym.rsplit(".", 1)[0], "token": str(tok[1])}]}
        d = await self.c._post("/rest/secure/angelbroking/brokerage/v1/estimateCharges", body)
        try:
            return float(d["data"]["summary"]["total_charges"])
        except (TypeError, KeyError, ValueError):
            return None

    def health(self):
        return self.c.health()


# ---------------------------------------------------------------- Zerodha (Kite Connect)
class Zerodha(Base):
    """Kite Connect. The access token lasts until about 6 AM the next day, so the person taps a
    login link each morning (Zerodha doesn't allow automatic logins). Holdings are free on the
    Personal plan; live quotes need the paid Connect plan, otherwise prices come from Yahoo."""
    broker = "zerodha"
    daily_login = True
    ROOT = "https://api.kite.trade"
    INDEX = {"^NSEI": "NSE:NIFTY 50", "^NSEBANK": "NSE:NIFTY BANK", "^BSESN": "BSE:SENSEX"}

    def __init__(self, creds: dict):
        super().__init__(creds)
        self.live_prices = creds.get("quotes_ok", True) is not False
        self._quotes_checked = ""

    def login_url(self, state: str) -> str:
        return (f"https://kite.zerodha.com/connect/login?v=3&api_key={urlquote(self.creds['api_key'])}"
                f"&redirect_params={urlquote('state=' + state)}")

    def logged_in(self) -> bool:
        return bool(self.creds.get("access_token")) and self.creds.get("token_day") == self._token_day()

    @staticmethod
    def _token_day() -> str:
        # tokens expire around 6 AM IST: a token made before 6 AM belongs to the previous "day"
        return (datetime.now(IST) - timedelta(hours=6)).strftime("%Y-%m-%d")

    async def exchange(self, request_token: str) -> dict:
        """Swap the request_token from Zerodha's redirect for an access token."""
        c = self.creds
        checksum = hashlib.sha256((c["api_key"] + request_token + c["api_secret"]).encode()).hexdigest()
        r = await self.client.post(self.ROOT + "/session/token", headers={"X-Kite-Version": "3"},
                                   data={"api_key": c["api_key"], "request_token": request_token, "checksum": checksum})
        d = r.json()
        if d.get("status") != "success":
            raise BrokerError(f"Zerodha refused the login: {d.get('message') or r.status_code}")
        c["access_token"] = d["data"]["access_token"]
        c["token_day"] = self._token_day()
        self.last_error = ""
        return c

    def headers(self):
        return {"X-Kite-Version": "3", "Authorization": f"token {self.creds['api_key']}:{self.creds.get('access_token', '')}"}

    async def _get(self, path, params=None):
        if not self.logged_in():
            self._fail("needs today's login")
            return None
        try:
            r = await self.client.get(self.ROOT + path, headers=self.headers(), params=params)
            d = r.json()
        except Exception as e:  # noqa: BLE001
            self._fail(f"request failed: {e!r}")
            return None
        if d.get("status") != "success":
            if d.get("error_type") == "TokenException":
                self.creds["access_token"] = ""
                self._fail("login expired, needs today's login")
            elif d.get("error_type") == "PermissionException" or r.status_code == 403:
                return {"_perm": True, "message": d.get("message")}
            else:
                self._fail(f"{d.get('message') or r.status_code}")
            return None
        return d

    async def holdings(self):
        d = await self._get("/portfolio/holdings")
        if d is None or d.get("_perm"):
            raise BrokerError("Zerodha needs today's login first: send /login" if not self.logged_in()
                              else f"Zerodha didn't send your holdings: {self.last_error or (d or {}).get('message')}")
        out = []
        for h in d.get("data") or []:
            qty = _num(h.get("quantity")) + _num(h.get("t1_quantity"))
            if qty > 0:
                out.append({"symbol": yahoo_symbol(h.get("tradingsymbol"), h.get("exchange")), "qty": qty,
                            "avg": _num(h.get("average_price")), "isin": h.get("isin") or ""})
        return out

    async def sell_charges(self, sym, qty, price):
        """Kite's virtual contract note (/charges/orders). Total without the DP charge."""
        key = self._key(sym)
        if not key or not self.logged_in():
            return None
        exch, ts = key.split(":", 1)
        order = {"order_id": "1", "exchange": exch, "tradingsymbol": ts, "transaction_type": "SELL",
                 "variety": "regular", "product": "CNC", "order_type": "MARKET", "quantity": int(qty),
                 "average_price": float(price)}
        r = await self.client.post(self.ROOT + "/charges/orders", headers=self.headers(), json=[order])
        d = r.json()
        if d.get("status") != "success" or not d.get("data"):
            return None
        return float(d["data"][0]["charges"]["total"])

    def _key(self, sym):
        if sym in self.INDEX:
            return self.INDEX[sym]
        if sym.endswith(".NS"):
            return "NSE:" + sym[:-3]
        if sym.endswith(".BO"):
            return "BSE:" + sym[:-3]
        return None

    async def fetch_quotes(self, symbols, names=None):
        if not self.live_prices or not self.logged_in():
            return {}
        names = names or {}
        keys = {self._key(s): s for s in symbols if self._key(s)}
        got = {}
        items = list(keys)
        for i in range(0, len(items), 400):
            d = await self._get("/quote", params=[("i", k) for k in items[i:i + 400]])
            if d and d.get("_perm"):
                self.live_prices = False          # free plan: no market data, use Yahoo
                self.creds["quotes_ok"] = False
                log.info("Zerodha account has no market-data plan, using Yahoo prices for it")
                return {}
            for k, row in ((d or {}).get("data") or {}).items():
                sym = keys.get(k)
                if not sym or row.get("last_price") is None:
                    continue
                o = row.get("ohlc") or {}
                got[sym] = Quote(symbol=sym, name=names.get(sym) or k.split(":", 1)[1],
                                 price=_num(row["last_price"]), prev_close=_num(o.get("close")),
                                 open=_num(o.get("open")), high=_num(o.get("high")), low=_num(o.get("low")),
                                 volume=int(_num(row.get("volume"))), market_time=_kite_time(row.get("last_trade_time") or row.get("timestamp")),
                                 market_state="LIVE")
        if got:
            self.last_ok = time.time()
            self.last_error = ""
        return got


def _kite_time(s) -> float:
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST).timestamp()
    except ValueError:
        return time.time()


# ---------------------------------------------------------------- Upstox
class Upstox(Base):
    """Uses Upstox's read-only Analytics Token: made once in the Upstox developer page, valid
    for a year, no daily login. Live quotes work from anywhere; holdings need this server's IP
    added to the Upstox app's allowed IPs."""
    broker = "upstox"
    ROOT = "https://api.upstox.com"
    INDEX = {"^NSEI": "NSE_INDEX|Nifty 50", "^NSEBANK": "NSE_INDEX|Nifty Bank", "^BSESN": "BSE_INDEX|SENSEX"}
    _instruments: dict[str, str] = {}      # NSE symbol -> instrument key (shared by everyone)
    _instruments_day = ""

    def __init__(self, creds: dict, isins: dict):
        super().__init__(creds)
        self.isins = isins                  # symbol -> ISIN, learnt from synced holdings

    def headers(self):
        return {"Accept": "application/json", "Authorization": "Bearer " + self.creds["token"].strip()}

    async def _get(self, path, params=None):
        try:
            r = await self.client.get(self.ROOT + path, headers=self.headers(), params=params)
            d = r.json()
        except Exception as e:  # noqa: BLE001
            self._fail(f"request failed: {e!r}")
            return None, 0
        if d.get("status") != "success":
            errs = d.get("errors") or [{}]
            self._fail(f"{errs[0].get('message') or r.status_code}")
            return None, r.status_code
        return d, r.status_code

    async def check(self):
        d, code = await self._get("/v2/market-quote/ltp", {"instrument_key": self.INDEX["^NSEI"]})
        if d is None:
            if code == 401:
                raise BrokerError("Upstox didn't accept that token. Copy the whole Analytics Token again "
                                  "(it's very long) and send it.")
            raise BrokerError(f"Upstox: {self.last_error}")

    async def holdings(self):
        d, code = await self._get("/v2/portfolio/long-term-holdings")
        if d is None:
            if code in (401, 403) or "ip" in self.last_error.lower():
                raise BrokerError("Upstox blocked the holdings request. In the Upstox developer page, add this "
                                  f"server's IP addresses to your app ({SERVER_IPS}), then send /sync again. "
                                  f"(Upstox said: {self.last_error})")
            raise BrokerError(f"Upstox didn't send your holdings: {self.last_error}")
        out = []
        for h in d.get("data") or []:
            qty = _num(h.get("quantity")) + _num(h.get("t1_quantity"))
            sym = yahoo_symbol(h.get("tradingsymbol") or h.get("trading_symbol"), h.get("exchange"))
            if h.get("isin"):
                self.isins[sym] = h["isin"]
            if qty > 0:
                out.append({"symbol": sym, "qty": qty, "avg": _num(h.get("average_price")), "isin": h.get("isin") or ""})
        return out

    async def _load_instruments(self):
        if Upstox._instruments_day == today_ist() and Upstox._instruments:
            return
        Upstox._instruments_day = today_ist()          # one try a day even if it fails
        try:
            async with httpx.AsyncClient(timeout=60) as c:
                r = await c.get("https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz")
            rows = json.loads(gzip.decompress(r.content))
            Upstox._instruments = {row["trading_symbol"]: row["instrument_key"] for row in rows
                                   if row.get("segment") == "NSE_EQ" and row.get("instrument_type") in ("EQ", "BE")}
            log.info("Upstox: loaded %d NSE symbols", len(Upstox._instruments))
        except Exception as e:  # noqa: BLE001
            log.warning("Upstox instrument list failed: %s", e)

    async def sell_charges(self, sym, qty, price):
        """Upstox's brokerage API (/v2/charges/brokerage). Total without the DP charge."""
        key = self._key(sym)
        if not key:
            await self._load_instruments()
            key = self._key(sym)
        if not key:
            return None
        d, _ = await self._get("/v2/charges/brokerage", {"instrument_token": key, "quantity": int(qty),
                                                          "product": "D", "transaction_type": "SELL",
                                                          "price": round(float(price), 2)})
        try:
            return float(d["data"]["charges"]["total"])
        except (TypeError, KeyError, ValueError):
            return None

    def _key(self, sym):
        if sym in self.INDEX:
            return self.INDEX[sym]
        if sym in self.isins:
            return ("BSE_EQ|" if sym.endswith(".BO") else "NSE_EQ|") + self.isins[sym]
        if sym.endswith(".NS"):
            return Upstox._instruments.get(sym[:-3])
        return None

    async def fetch_quotes(self, symbols, names=None):
        names = names or {}
        if any(s.endswith(".NS") and s not in self.isins for s in symbols):
            await self._load_instruments()
        keys = {self._key(s): s for s in symbols if self._key(s)}
        got = {}
        items = list(keys)
        for i in range(0, len(items), 450):
            d, _ = await self._get("/v2/market-quote/quotes", {"instrument_key": ",".join(items[i:i + 450])})
            for k, row in ((d or {}).get("data") or {}).items():
                sym = keys.get(row.get("instrument_token")) or keys.get(k.replace(":", "|"))
                if not sym or row.get("last_price") is None:
                    continue
                o = row.get("ohlc") or {}
                ltp = _num(row["last_price"])
                prev = ltp - _num(row.get("net_change")) if row.get("net_change") is not None else _num(o.get("close"))
                ts = _num(row.get("last_trade_time")) / 1000 or time.time()
                got[sym] = Quote(symbol=sym, name=names.get(sym) or k.split(":", 1)[-1], price=ltp, prev_close=prev,
                                 open=_num(o.get("open")), high=_num(o.get("high")), low=_num(o.get("low")),
                                 volume=int(_num(row.get("volume"))), market_time=ts, market_state="LIVE")
        if got:
            self.last_ok = time.time()
            self.last_error = ""
        return got


# ---------------------------------------------------------------- Groww
class Groww(Base):
    """Groww Trading API (needs Groww's paid Trading API subscription). Uses the TOTP-type API
    key, so it logs in by itself every day like Angel One."""
    broker = "groww"
    ROOT = "https://api.groww.in"
    INDEX = {"^NSEI": "NSE_NIFTY", "^NSEBANK": "NSE_BANKNIFTY", "^BSESN": "BSE_SENSEX"}

    def __init__(self, creds: dict):
        super().__init__(creds)
        self.token = ""
        self.token_day = ""
        self.next_try = 0.0
        self.prev: dict[str, tuple[str, float]] = {}      # symbol -> (day, previous close)

    async def login(self, force=False) -> bool:
        if self.token and self.token_day == today_ist() and not force:
            return True
        if time.time() < self.next_try and not force:
            return False
        try:
            r = await self.client.post(self.ROOT + "/v1/token/api/access",
                                       headers={"Authorization": "Bearer " + self.creds["api_key"].strip(),
                                                "Content-Type": "application/json", "Accept": "application/json"},
                                       json={"key_type": "totp", "totp": totp(self.creds["totp_secret"])})
            d = r.json()
        except Exception as e:  # noqa: BLE001
            self.next_try = time.time() + 120
            self._fail(f"login failed: {e!r}")
            return False
        tok = d.get("token") or (d.get("payload") or {}).get("token")
        if not tok:
            self.next_try = time.time() + 600        # Groww allows only 150 logins a day
            self._fail(f"login refused: {d.get('message') or (d.get('error') or {}).get('message') or r.status_code}")
            return False
        self.token, self.token_day, self.last_error = tok, today_ist(), ""
        return True

    async def check(self):
        if not valid_totp_secret(self.creds.get("totp_secret", "")):
            raise BrokerError("The TOTP key doesn't look right. It's the long code shown with the QR code "
                              "when you made the TOTP key (letters A-Z and digits 2-7), not the 6-digit number.")
        if not await self.login(force=True):
            raise BrokerError(f"Groww didn't accept the login: {self.last_error}. Check the API key is the "
                              "TOTP type and that your Trading API subscription is active.")

    async def _get(self, path, params=None):
        if not await self.login():
            return None
        try:
            r = await self.client.get(self.ROOT + path, params=params,
                                      headers={"Authorization": "Bearer " + self.token, "Accept": "application/json",
                                               "X-API-VERSION": "1.0"})
            d = r.json()
        except Exception as e:  # noqa: BLE001
            self._fail(f"request failed: {e!r}")
            return None
        if r.status_code == 401:
            self.token = ""
            self._fail("session expired, logging in again")
            return None
        if d.get("status") != "SUCCESS":
            self._fail(f"{(d.get('error') or {}).get('message') or d.get('message') or r.status_code}")
            return None
        return d.get("payload")

    async def holdings(self):
        p = await self._get("/v1/holdings/user")
        if p is None:
            raise BrokerError(f"Groww didn't send your holdings: {self.last_error}")
        out = []
        for h in p.get("holdings") or []:
            qty = _num(h.get("quantity"))
            if qty > 0:
                out.append({"symbol": yahoo_symbol(h.get("trading_symbol"), "NSE"), "qty": qty,
                            "avg": _num(h.get("average_price")), "isin": h.get("isin") or ""})
        return out

    def _key(self, sym):
        if sym in self.INDEX:
            return self.INDEX[sym]
        if sym.endswith(".NS"):
            return "NSE_" + sym[:-3]
        if sym.endswith(".BO"):
            return "BSE_" + sym[:-3]
        return None

    async def _prev_close(self, sym, key):
        day = today_ist()
        if sym in self.prev and self.prev[sym][0] == day:
            return self.prev[sym][1]
        exch, ts = key.split("_", 1)
        p = await self._get("/v1/live-data/quote", {"exchange": exch, "segment": "CASH", "trading_symbol": ts})
        val = 0.0
        if p:
            if p.get("day_change") is not None and p.get("last_price") is not None:
                val = _num(p["last_price"]) - _num(p["day_change"])
            else:
                val = _ohlc(p.get("ohlc")).get("close", 0.0)
        self.prev[sym] = (day, val)
        return val

    async def fetch_quotes(self, symbols, names=None):
        names = names or {}
        keys = {self._key(s): s for s in symbols if self._key(s)}
        items = list(keys)
        got = {}
        for i in range(0, len(items), 50):
            chunk = ",".join(items[i:i + 50])
            ltp = await self._get("/v1/live-data/ltp", {"segment": "CASH", "exchange_symbols": chunk}) or {}
            ohlc = await self._get("/v1/live-data/ohlc", {"segment": "CASH", "exchange_symbols": chunk}) or {}
            for k, price in ltp.items():
                sym = keys.get(k)
                if not sym or price is None:
                    continue
                o = _ohlc(ohlc.get(k))
                prev = await self._prev_close(sym, k)
                got[sym] = Quote(symbol=sym, name=names.get(sym) or k.split("_", 1)[1], price=_num(price),
                                 prev_close=prev or o.get("close", 0.0), open=o.get("open", 0.0),
                                 high=o.get("high", 0.0), low=o.get("low", 0.0), market_time=time.time(),
                                 market_state="LIVE")
        if got:
            self.last_ok = time.time()
            self.last_error = ""
        return got


def _ohlc(v) -> dict:
    if isinstance(v, dict):
        return {k: _num(x) for k, x in v.items()}
    return {k: _num(x) for k, x in re.findall(r"(open|high|low|close)\s*:\s*([\d.]+)", str(v or ""))}


SERVER_IPS = "74.220.52.173 and 74.220.60.219"


# ---------------------------------------------------------------- everyone's accounts
class BrokerPool:
    def __init__(self, store, crypto):
        self.store = store
        self.crypto = crypto
        self.clients: dict[str, Base] = {}
        self._sig: dict[str, str] = {}
        self.on_login = None                  # set by the bot: on_login(uid) after a Zerodha login
        self._migrate()

    def _migrate(self):
        r = self.store.root
        old = r.pop("angel_creds", None) or {}
        bc = r.setdefault("broker_creds", {})
        for uid, enc in old.items():
            if uid in bc:
                continue
            try:
                creds = self.crypto.decrypt_json(enc)
                bc[uid] = self.crypto.encrypt_json({"broker": "angel", **creds})
            except Exception:  # noqa: BLE001
                pass

    def creds_for(self, uid) -> dict | None:
        enc = self.store.root.setdefault("broker_creds", {}).get(str(uid))
        if enc:
            try:
                c = self.crypto.decrypt_json(enc)
                c.setdefault("broker", "angel")
                return c
            except Exception:  # noqa: BLE001
                log.warning("Couldn't decrypt saved broker details for a user; they need to /connect again")
        admins = [str(a) for a in self.store.root.get("admins", [])]
        if admins and str(uid) == admins[0]:
            env = env_creds()          # the owner's Angel One account from the host's settings
            if env:
                return {"broker": "angel", "from_env": True, **env}
        return None

    def save_creds(self, uid, creds: dict | None):
        bc = self.store.root.setdefault("broker_creds", {})
        if creds:
            bc[str(uid)] = self.crypto.encrypt_json(creds)
        else:
            bc.pop(str(uid), None)
        self.store.save(str(uid))

    def make(self, creds: dict) -> Base:
        b = creds.get("broker", "angel")
        body = {k: v for k, v in creds.items() if k not in ("broker", "from_env")}
        if b == "zerodha":
            return Zerodha(body)
        if b == "upstox":
            return Upstox(body, self.store.root.setdefault("isins", {}))
        if b == "groww":
            return Groww(body)
        return Angel({k: body[k] for k in ("api_key", "client_code", "pin", "totp_secret")},
                     self.store.root.setdefault("angel_tokens", {}))

    def client_for(self, uid) -> Base | None:
        uid = str(uid)
        creds = self.creds_for(uid)
        if not creds:
            old = self.clients.pop(uid, None)
            if old:
                asyncio.ensure_future(old.close())
            return None
        sig = hashlib.sha256(json.dumps(creds, sort_keys=True).encode()).hexdigest()
        c = self.clients.get(uid)
        if not c or self._sig.get(uid) != sig:
            if c:
                asyncio.ensure_future(c.close())
            c = self.make(creds)
            self.clients[uid] = c
            self._sig[uid] = sig
        return c

    def persist(self, uid, client: Base):
        """Save state a client learnt (Zerodha's daily token, 'no market-data plan')."""
        creds = self.creds_for(uid)
        if not creds or creds.get("from_env"):
            return
        new = {"broker": creds["broker"], **client.creds}
        if new != creds:
            self.save_creds(uid, new)
            self._sig[str(uid)] = hashlib.sha256(json.dumps(new, sort_keys=True).encode()).hexdigest()

    def linked_users(self) -> list[str]:
        return [u for u in map(str, self.store.all_users()) if self.creds_for(u)]

    def live_users(self) -> list[str]:
        """People whose own account gives real-time prices right now."""
        out = []
        for u in self.linked_users():
            c = self.client_for(u)
            if c and c.live_prices and c.logged_in():
                out.append(u)
        return out

    # ---- Zerodha's daily login ----
    def new_login_state(self, uid) -> str:
        states = self.store.root.setdefault("login_states", {})
        now = time.time()
        for k in [k for k, v in states.items() if v.get("exp", 0) < now]:
            del states[k]
        st = secrets.token_urlsafe(12)
        states[st] = {"uid": str(uid), "exp": now + 3 * 3600}
        return st

    def login_link(self, uid) -> str | None:
        c = self.client_for(uid)
        if not isinstance(c, Zerodha):
            return None
        return c.login_url(self.new_login_state(uid))

    async def finish_zerodha(self, state: str, request_token: str) -> str:
        st = self.store.root.setdefault("login_states", {}).pop(state or "", None)
        if not st or st.get("exp", 0) < time.time():
            raise BrokerError("This login link has expired. Send /login in the bot for a new one.")
        uid = st["uid"]
        c = self.client_for(uid)
        if not isinstance(c, Zerodha):
            raise BrokerError("Zerodha isn't linked for this account any more. Send /connect in the bot.")
        await c.exchange(request_token)
        self.persist(uid, c)
        if self.on_login:
            asyncio.ensure_future(self.on_login(uid))
        return uid


def callback_url(broker: str) -> str:
    return f"{config.PUBLIC_URL}/broker/{broker}/callback" if config.PUBLIC_URL else \
        f"http://localhost:{config.WEB_PORT}/broker/{broker}/callback"
