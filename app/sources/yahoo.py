import asyncio
import logging
import time

import httpx

from ..models import Quote
from .base import PriceSource

log = logging.getLogger(__name__)
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept": "application/json,text/plain,*/*",
      "Accept-Language": "en-IN,en;q=0.9"}
HOSTS = ["https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"]


class YahooSource(PriceSource):
    """Free Yahoo Finance feed. NSE/BSE prices may lag the exchange.

    Fast path: one batched /v7/finance/quote request for every symbol (needs a
    cookie + "crumb", fetched automatically). If Yahoo refuses that, it falls back
    to per-symbol /v8/finance/chart requests, spread out so we stay under the
    rate limit.
    """

    name = "yahoo"

    def __init__(self, concurrency: int = 6):
        self.client = httpx.AsyncClient(headers=UA, timeout=10, follow_redirects=True)
        self.sem = asyncio.Semaphore(concurrency)
        self.crumb: str | None = None
        self.crumb_failed_at = 0.0
        self.crumb_wait = 300.0
        self.blocked = {h: 0.0 for h in HOSTS}        # host -> time until which it asked us to stay away
        self.pause = {h: 15.0 for h in HOSTS}
        self.bg_next = 0.0                            # background history requests are spaced out
        self.host_i = 0
        self.last_fetch: dict[str, float] = {}
        self.got_at: dict[str, float] = {}            # when Yahoo last really answered for each stock
        self.cache: dict[str, Quote] = {}
        self.last_error = ""
        self.last_ok = 0.0
        self.mode = "starting"

    @property
    def host(self):
        return HOSTS[self.host_i % len(HOSTS)]

    def _fail(self, msg: str):
        if msg != self.last_error:
            log.warning("Yahoo: %s", msg)
        self.last_error = msg

    @property
    def backoff_until(self) -> float:
        """Prices pause only while both Yahoo hosts are refusing us."""
        return min(self.blocked.values())

    def _rate_limited(self, host: str | None = None):
        """Yahoo said "too many requests": leave that host alone (15 s, then 30, 60, 120) and use the other."""
        host = host or self.host
        now = time.time()
        if now >= self.blocked[host]:                 # several answers from one burst count once
            self.blocked[host] = now + self.pause[host]
            self.pause[host] = min(self.pause[host] * 2, 120.0)
        if self.host == host:
            self.host_i += 1
        if self.backoff_until > now:
            self._fail("Yahoo is limiting requests (HTTP 429), retrying shortly")

    # ---------- batched quotes with crumb ----------
    async def _get_crumb(self) -> str | None:
        if self.crumb:
            return self.crumb
        if time.time() - self.crumb_failed_at < self.crumb_wait:
            return None
        try:
            await self.client.get("https://fc.yahoo.com", timeout=6)   # sets the session cookie (404 is normal)
        except httpx.HTTPError:
            pass
        try:
            r = await self.client.get(f"{self.host}/v1/test/getcrumb")
            text = r.text.strip()
            if r.status_code == 200 and text and "<" not in text and len(text) < 40:
                self.crumb = text
                self.crumb_wait = 300.0
                log.info("Yahoo session ready (batched quotes)")
                return text
            # A 429 here is about this one endpoint (Yahoo often refuses it to cloud servers). It must
            # not pause the per-stock prices, which still work.
        except httpx.HTTPError as e:
            log.info("crumb request failed: %r", e)
        self.crumb_failed_at = time.time()
        self.crumb_wait = min(self.crumb_wait * 2, 6 * 3600.0)      # 10 min, 20 min ... 6 hours
        return None

    async def _batch(self, symbols: list[str]) -> dict[str, Quote] | None:
        crumb = await self._get_crumb()
        if not crumb:
            return None
        out: dict[str, Quote] = {}
        for i in range(0, len(symbols), 50):
            chunk = symbols[i:i + 50]
            try:
                r = await self.client.get(f"{self.host}/v7/finance/quote",
                                          params={"symbols": ",".join(chunk), "crumb": crumb})
            except httpx.HTTPError as e:
                self._fail(f"network error: {e!r}")
                return out or None
            if r.status_code == 429:
                self._rate_limited()
                return out or None
            if r.status_code in (401, 403):
                self.crumb = None          # session expired, get a new one next time
                self.crumb_failed_at = 0
                return out or None
            if r.status_code != 200:
                self._fail(f"quote request returned HTTP {r.status_code}")
                return out or None
            for m in (r.json().get("quoteResponse") or {}).get("result") or []:
                if m.get("regularMarketPrice") is None:
                    continue
                q = Quote(
                    symbol=m["symbol"],
                    name=m.get("longName") or m.get("shortName") or m["symbol"],
                    price=float(m["regularMarketPrice"]),
                    prev_close=float(m.get("regularMarketPreviousClose") or 0),
                    open=float(m.get("regularMarketOpen") or 0),
                    high=float(m.get("regularMarketDayHigh") or 0),
                    low=float(m.get("regularMarketDayLow") or 0),
                    volume=int(m.get("regularMarketVolume") or 0),
                    currency=m.get("currency") or "INR",
                    market_time=float(m.get("regularMarketTime") or 0),
                    market_state=m.get("marketState") or "",
                )
                out[q.symbol] = q
        return out

    # ---------- per-symbol chart fallback ----------
    async def _chart(self, sym: str, interval: str, rng: str, events: str | None = None) -> dict | None:
        background = rng != "1d"                     # history for the picks and AI: live prices go first
        if background:
            now = time.time()
            at = max(now, self.bg_next)
            self.bg_next = at + 0.25
            await asyncio.sleep(at - now)
            if time.time() < self.backoff_until:
                await asyncio.sleep(min(30.0, self.backoff_until - time.time() + 0.5))
        r = None
        for _ in HOSTS:                              # if one Yahoo host refuses, ask the other
            host = next((h for h in (self.host, *HOSTS) if self.blocked[h] <= time.time()), None)
            if not host:
                return None
            async with self.sem:
                try:
                    r = await self.client.get(f"{host}/v8/finance/chart/{sym}",
                                              params={"interval": interval, "range": rng,
                                                      **({"events": events} if events else {})})
                except httpx.HTTPError as e:
                    self._fail(f"network error: {e!r}")
                    return None
            if r.status_code != 429:
                break
            self._rate_limited(host)
        if r.status_code == 429:
            return None
        if r.status_code == 200:
            self.pause[host] = 15.0
        if r.status_code != 200:
            if r.status_code != 404:
                self._fail(f"chart request returned HTTP {r.status_code}")
            return None
        res = (r.json().get("chart") or {}).get("result") or []
        return res[0] if res else None

    async def _one(self, sym: str) -> Quote | None:
        res = await self._chart(sym, "1d", "1d")
        if not res:
            return None
        m = res.get("meta", {})
        price = m.get("regularMarketPrice")
        if price is None:
            return None
        opens = (((res.get("indicators") or {}).get("quote") or [{}])[0].get("open") or [None])
        return Quote(
            symbol=sym,
            name=m.get("longName") or m.get("shortName") or sym,
            price=float(price),
            prev_close=float(m.get("chartPreviousClose") or m.get("previousClose") or 0),
            open=float(opens[-1] or 0) if opens else 0.0,
            high=float(m.get("regularMarketDayHigh") or 0),
            low=float(m.get("regularMarketDayLow") or 0),
            volume=int(m.get("regularMarketVolume") or 0),
            currency=m.get("currency") or "INR",
            market_time=float(m.get("regularMarketTime") or 0),
        )

    async def fetch_quotes(self, symbols):
        if not symbols:
            return {}
        if time.time() < self.backoff_until:
            return {s: self.cache[s] for s in symbols if s in self.cache}
        got = await self._batch(symbols)
        if got:
            self.mode = "batched"
        else:
            # Fallback: at most ~5 chart requests per second, oldest symbols first.
            self.mode = "per-stock"
            now = time.time()
            # Stocks with no price yet are always fetched (else a new list takes hours to fill
            # when the market is shut and refreshes are 30 minutes apart); then the 5 oldest.
            new = [s for s in symbols if s not in self.cache]
            old = sorted((s for s in symbols if s in self.cache), key=lambda s: self.last_fetch.get(s, 0))
            late = [s for s in old if now - self.last_fetch.get(s, 0) > 600]   # market shut: refresh them all
            due = (new + (late or old[:max(0, 5 - len(new))]))[:60]
            for s in due:
                self.last_fetch[s] = now
            results = await asyncio.gather(*(self._one(s) for s in due))
            got = {q.symbol: q for q in results if q}
        if got:
            self.last_ok = time.time()
            self.last_error = ""
            self.cache.update(got)
            self.got_at.update(dict.fromkeys(got, time.time()))
        # Return everything we know, so stocks not refreshed this second keep their last price
        return {s: self.cache[s] for s in symbols if s in self.cache}

    def health(self) -> dict:
        return {"source": self.name, "mode": self.mode, "last_ok": self.last_ok, "error": self.last_error}

    async def search(self, query):
        try:
            r = await self.client.get(f"{self.host}/v1/finance/search",
                                      params={"q": query, "quotesCount": 10, "newsCount": 0})
            items = r.json().get("quotes", [])
        except Exception as e:  # noqa: BLE001
            self._fail(f"search failed: {e!r}")
            return []
        out = []
        for it in items:
            sym = it.get("symbol", "")
            if not sym:
                continue
            out.append({"symbol": sym,
                        "name": it.get("longname") or it.get("shortname") or sym,
                        "exchange": it.get("exchDisp") or it.get("exchange", "")})
        out.sort(key=lambda x: 0 if x["symbol"].endswith(".NS") else 1 if x["symbol"].endswith(".BO") else 2)
        return out

    async def intraday(self, symbol):
        res = await self._chart(symbol, "5m", "1d")
        if not res:
            return []
        ts = res.get("timestamp") or []
        closes = (((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
        return [(t, c) for t, c in zip(ts, closes) if c is not None]

    async def history(self, symbol):
        res = await self._chart(symbol, "1d", "1y")
        if not res:
            return []
        ts = res.get("timestamp") or []
        closes = (((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
        return [(t, c) for t, c in zip(ts, closes) if c is not None]

    async def daily(self, symbol, years: int = 5):
        """[(time, close, volume)] for the AI models."""
        res = await self._chart(symbol, "1d", f"{years}y")
        if not res:
            return []
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        ts = res.get("timestamp") or []
        return [(t, c, v) for t, c, v in zip(ts, q.get("close") or [], q.get("volume") or [None] * len(ts)) if c]

    async def records(self, symbol):
        out = {}
        res = await self._chart(symbol, "1mo", "max")
        if res:
            ts = res.get("timestamp") or []
            highs = (((res.get("indicators") or {}).get("quote") or [{}])[0].get("high") or [])
            pts = [(h, t) for t, h in zip(ts, highs) if h is not None]
            if pts:
                out["ath"], out["ath_date"] = max(pts)
        res = await self._chart(symbol, "1d", "1y")
        if res:
            highs = (((res.get("indicators") or {}).get("quote") or [{}])[0].get("high") or [])
            highs = [h for h in highs if h is not None]
            if highs:
                out["high52"] = max(highs)
            meta_hi = (res.get("meta") or {}).get("fiftyTwoWeekHigh")
            if meta_hi:
                out["high52"] = max(out.get("high52", 0), float(meta_hi))
        if out.get("high52") and out.get("ath", 0) < out["high52"]:
            out["ath"], out["ath_date"] = out["high52"], time.time()
        return out

    async def fundamentals(self, symbol):
        crumb = await self._get_crumb()
        params = {"modules": "financialData,summaryDetail,defaultKeyStatistics"}
        if crumb:
            params["crumb"] = crumb
        try:
            r = await self.client.get(f"{self.host}/v10/finance/quoteSummary/{symbol}", params=params)
            res = ((r.json().get("quoteSummary") or {}).get("result") or [{}])[0]
        except Exception as e:  # noqa: BLE001
            log.debug("fundamentals %s: %s", symbol, e)
            return {}

        def raw(mod, key):
            v = (res.get(mod) or {}).get(key)
            return v.get("raw") if isinstance(v, dict) else v
        return {"rec_key": raw("financialData", "recommendationKey"),
                "rec_mean": raw("financialData", "recommendationMean"),
                "target": raw("financialData", "targetMeanPrice"),
                "target_high": raw("financialData", "targetHighPrice"),
                "target_low": raw("financialData", "targetLowPrice"),
                "analysts": raw("financialData", "numberOfAnalystOpinions"),
                "pe": raw("summaryDetail", "trailingPE"),
                "high52": raw("summaryDetail", "fiftyTwoWeekHigh"),
                "low52": raw("summaryDetail", "fiftyTwoWeekLow"),
                "revenue_growth": raw("financialData", "revenueGrowth"),
                "earnings_growth": raw("financialData", "earningsGrowth"),
                "roe": raw("financialData", "returnOnEquity"),
                "debt_to_equity": raw("financialData", "debtToEquity"),
                "margin": raw("financialData", "profitMargins")}

    async def profile(self, symbol):
        crumb = await self._get_crumb()
        params = {"modules": "assetProfile"}
        if crumb:
            params["crumb"] = crumb
        try:
            r = await self.client.get(f"{self.host}/v10/finance/quoteSummary/{symbol}", params=params)
            res = ((r.json().get("quoteSummary") or {}).get("result") or [{}])[0]
            ap = res.get("assetProfile") or {}
            return {"sector": ap.get("sector") or "", "industry": ap.get("industry") or ""}
        except Exception as e:  # noqa: BLE001
            log.debug("profile %s: %s", symbol, e)
            return {}

    async def events(self, symbol):
        """Upcoming results / dividend dates, plus splits and dividends of the last 2 years.
        Yahoo shows bonus issues as splits (a 1:1 bonus is a 2-for-1 split)."""
        out = {"earnings": [], "ex_div": None, "div_amount": None, "splits": [], "dividends": []}
        crumb = await self._get_crumb()
        params = {"modules": "calendarEvents,summaryDetail"}
        if crumb:
            params["crumb"] = crumb
        try:
            r = await self.client.get(f"{self.host}/v10/finance/quoteSummary/{symbol}", params=params)
            res = ((r.json().get("quoteSummary") or {}).get("result") or [{}])[0]
            cal = res.get("calendarEvents") or {}
            out["earnings"] = [d.get("raw") for d in (cal.get("earnings") or {}).get("earningsDate") or [] if d.get("raw")]
            ex = cal.get("exDividendDate") or (res.get("summaryDetail") or {}).get("exDividendDate") or {}
            out["ex_div"] = ex.get("raw") if isinstance(ex, dict) else None
            rate = (res.get("summaryDetail") or {}).get("dividendRate") or {}
            out["div_amount"] = rate.get("raw") if isinstance(rate, dict) else None
        except Exception as e:  # noqa: BLE001
            log.debug("events %s: %s", symbol, e)
        res = await self._chart(symbol, "1d", "2y", events="div|split")
        ev = (res or {}).get("events") or {}
        for v in (ev.get("splits") or {}).values():
            if v.get("numerator") and v.get("denominator"):
                out["splits"].append((int(v["date"]), float(v["numerator"]), float(v["denominator"])))
        for v in (ev.get("dividends") or {}).values():
            out["dividends"].append((int(v["date"]), float(v.get("amount") or 0)))
        out["splits"].sort()
        out["dividends"].sort()
        return out

    async def close(self):
        await self.client.aclose()
