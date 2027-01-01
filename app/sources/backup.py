"""Backup prices for when Yahoo doesn't answer: the exchanges' own websites.

Order: NSE's quote page, then BSE's, then NSE's official end-of-day file (yesterday's or today's close).
Exchanges sometimes refuse cloud servers, so each one is tested at startup (the result is on
/healthz) and left alone for a while after a failure. Used only for the few stocks Yahoo missed.
"""
import csv
import io
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from ..models import Quote

log = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/158.0.0.0 Safari/537.36",
      "Accept": "*/*", "Accept-Language": "en-US,en;q=0.5"}
NSE = "https://www.nseindia.in"
BSE = "https://api.bseindia.com"


def _f(v) -> float:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def parse_nse(j: dict, sym: str) -> Quote | None:
    r = ((j or {}).get("equityResponse") or [None])[0] or {}
    m, t = r.get("metaData") or {}, r.get("tradeInfo") or {}
    price = _f((r.get("orderBook") or {}).get("lastPrice")) or _f(t.get("lastPrice"))
    if price <= 0 or str(m.get("symbol", "")).upper() != sym.rsplit(".", 1)[0].upper():
        return None
    when = 0.0
    try:
        when = datetime.strptime(r.get("lastUpdateTime", ""), "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST).timestamp()
    except ValueError:
        pass
    return Quote(symbol=sym, name=m.get("companyName") or sym, price=price, prev_close=_f(m.get("previousClose")),
                 open=_f(m.get("open")), high=_f(m.get("dayHigh")), low=_f(m.get("dayLow")),
                 volume=int(_f(t.get("totalTradedVolume"))), currency="INR", market_time=when)


def parse_bse(j: dict, sym: str) -> Quote | None:
    h = (j or {}).get("Header") or {}
    price = _f(h.get("LTP"))
    if price <= 0:
        return None
    return Quote(symbol=sym, name=sym, price=price, prev_close=_f(h.get("PrevClose")), open=_f(h.get("Open")),
                 high=_f(h.get("High")), low=_f(h.get("Low")), volume=0, currency="INR", market_time=0.0)


def parse_day(text: str, when: float) -> dict[str, Quote]:
    """NSE's daily price file -> {"ITC.NS": Quote} with that day's close."""
    rd = csv.DictReader(io.StringIO(text), skipinitialspace=True)
    out = {}
    for row in rd:
        row = {(k or "").strip().upper(): (v or "").strip() if isinstance(v, str) else "" for k, v in row.items()}
        price = _f(row.get("CLOSE_PRICE"))
        if row.get("SERIES") not in ("EQ", "BE", "BZ") or price <= 0:
            continue
        s = row["SYMBOL"] + ".NS"
        out[s] = Quote(symbol=s, name=s, price=price, prev_close=_f(row.get("PREV_CLOSE")), open=_f(row.get("OPEN_PRICE")),
                       high=_f(row.get("HIGH_PRICE")), low=_f(row.get("LOW_PRICE")), volume=int(_f(row.get("TTL_TRD_QNTY"))),
                       currency="INR", market_time=when)
    return out


class Backup:
    def __init__(self):
        self.nse = httpx.AsyncClient(headers=UA | {"Referer": NSE + "/get-quotes/equity?symbol=HDFCBANK"},
                                     timeout=12, follow_redirects=True)
        self.bse = httpx.AsyncClient(headers=UA | {"Referer": "https://www.bseindia.com/", "Origin": "https://www.bseindia.com"},
                                     timeout=12, follow_redirects=True)
        self.status = {"nse": "not tested", "bse": "not tested", "daily_file": "not tested"}
        self.down = {"nse": 0.0, "bse": 0.0}
        self.codes: dict[str, str] = {"RELIANCE.NS": "500325"}
        self.day: dict[str, Quote] = {}              # NSE's official end-of-day file
        self.day_date = ""
        self.day_try = 0.0

    def _bad(self, which: str, why: str):
        self.status[which] = why
        self.down[which] = time.time() + 1800

    async def _get(self, which: str, url: str, params: dict) -> httpx.Response | None:
        if time.time() < self.down[which]:
            return None
        try:
            r = await getattr(self, which).get(url, params=params)
        except httpx.HTTPError as e:
            self._bad(which, e.__class__.__name__)
            return None
        if r.status_code != 200:
            self._bad(which, f"HTTP {r.status_code}")
            return None
        return r

    async def from_nse(self, sym: str) -> Quote | None:
        for series in ("EQ", "BE"):
            r = await self._get("nse", NSE + "/api/NextApi/apiClient/GetQuoteApi",
                                {"functionName": "getSymbolData", "marketType": "N", "series": series,
                                 "symbol": sym.rsplit(".", 1)[0]})
            if r is None:
                return None
            try:
                q = parse_nse(r.json(), sym)
            except (ValueError, AttributeError, TypeError, IndexError):
                self._bad("nse", "unreadable answer")
                return None
            if q:
                self.status["nse"] = "ok"
                return q
        return None

    async def bse_code(self, sym: str) -> str | None:
        base = sym.rsplit(".", 1)[0].upper()
        if re.fullmatch(r"\d{6}", base):
            return base
        if sym not in self.codes:
            r = await self._get("bse", BSE + "/BseIndiaAPI/api/PeerSmartSearch/w", {"Type": "SS", "text": base})
            if r is None:
                return None
            m = re.search(rf"<\w+>{re.escape(base)}</\w+>\s+\w+\s+(\d{{6}})", r.text.replace("&nbsp;", " "))
            self.codes[sym] = m.group(1) if m else ""
        return self.codes[sym] or None

    async def from_bse(self, sym: str) -> Quote | None:
        code = await self.bse_code(sym)
        if not code:
            return None
        r = await self._get("bse", BSE + "/BseIndiaAPI/api/getScripHeaderData/w", {"scripcode": code})
        if r is None:
            return None
        try:
            q = parse_bse(r.json(), sym)
        except (ValueError, AttributeError, TypeError):
            self._bad("bse", "unreadable answer")
            return None
        if q:
            self.status["bse"] = "ok"
        return q

    async def load_day(self):
        """The newest official daily file (published in the evening). Checked at most once an hour."""
        if time.time() - self.day_try < 3600:
            return
        self.day_try = time.time()
        d = datetime.now(IST).date()
        for _ in range(7):
            if d.isoformat() == self.day_date:
                return
            if d.weekday() < 5:
                try:
                    r = await self.nse.get(f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv")
                except httpx.HTTPError as e:
                    self.status["daily_file"] = e.__class__.__name__
                    return
                if r.status_code == 200 and "SYMBOL" in r.text[:200].upper():
                    when = datetime(d.year, d.month, d.day, 15, 30, tzinfo=IST).timestamp()
                    self.day, self.day_date = parse_day(r.text, when), d.isoformat()
                    self.status["daily_file"] = f"ok, {len(self.day)} stocks, {self.day_date}"
                    return
                if r.status_code != 404:                     # 404 = not published yet, or a holiday
                    self.status["daily_file"] = f"HTTP {r.status_code}"
                    return
            d -= timedelta(days=1)

    async def test(self):
        """Which of them answers this server? Shown on /healthz."""
        for name, f in (("nse", self.from_nse), ("bse", self.from_bse)):
            try:
                q = await f("RELIANCE.NS")
                if not q and self.status[name] in ("not tested", "ok"):
                    self.status[name] = "no price in the answer"
            except Exception as e:  # noqa: BLE001
                self.status[name] = e.__class__.__name__
        await self.load_day()
        log.info("Backup prices: %s", self.status)
