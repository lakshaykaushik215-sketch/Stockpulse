"""Refreshes prices every POLL_INTERVAL seconds and fans them out to the bot and website."""
import asyncio
import logging
import time

from .models import Quote
from .sources.base import PriceSource
from .store import Store

log = logging.getLogger(__name__)


class PriceEngine:
    def __init__(self, source: PriceSource, store: Store, interval: float = 1.0):
        self.source = source
        self.store = store
        self.interval = interval
        self.quotes: dict[str, Quote] = {}
        self.extra: dict[str, float] = {}       # symbols viewed recently -> last viewed time
        self._subs: set[asyncio.Queue] = set()
        self.last_cycle_ms = 0
        self.records: dict[str, dict] = {}       # symbol -> {"ath", "ath_date", "high52", "_fetched"}
        self.events: list[dict] = []             # new highs, consumed by the bot

    # Symbols we keep refreshing: holdings + watchlist + alerts + anything viewed in the last 10 min
    def symbols(self) -> list[str]:
        now = time.time()
        self.extra = {s: t for s, t in self.extra.items() if now - t < 600}
        return sorted(self.store.tracked_symbols() | set(self.extra))

    def touch(self, sym: str):
        self.extra[sym] = time.time()

    async def get(self, sym: str) -> Quote | None:
        """Quote for any symbol; starts tracking it if new."""
        self.touch(sym)
        if sym not in self.quotes:
            got = await self.source.fetch_quotes([sym])
            if sym in got:
                self.quotes[sym] = got[sym]
        return self.quotes.get(sym)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=5)
        self._subs.add(q)
        return q

    def unsubscribe(self, q):
        self._subs.discard(q)

    def _track_highs(self, sym: str, q: Quote, old: Quote | None):
        """Record the exact time of each new day high, and spot new 52-week / all-time highs."""
        ts = q.market_time or time.time()
        if q.price > q.high:
            q.high = q.price
        same_day = old and old.market_time and q.market_time and \
            time.strftime("%Y%m%d", time.gmtime(old.market_time + 19800)) == time.strftime("%Y%m%d", time.gmtime(q.market_time + 19800))
        if same_day:
            q.high = max(q.high, old.high)
            q.high_time = old.high_time
            if q.high > old.high:
                q.high_time = ts
                self.events.append({"kind": "day", "symbol": sym, "price": q.high, "time": ts, "prev": old.high})
        elif q.price >= q.high and q.high:
            q.high_time = ts
        rec = self.records.get(sym)
        if rec:
            q.ath, q.ath_date, q.high52 = rec.get("ath", 0), rec.get("ath_date", 0), rec.get("high52", 0)
            if rec.get("high52") and q.high > rec["high52"] and same_day:
                self.events.append({"kind": "52w", "symbol": sym, "price": q.high, "time": ts, "prev": rec["high52"]})
                rec["high52"] = q.high52 = q.high
            if rec.get("ath") and q.high > rec["ath"] and same_day:
                self.events.append({"kind": "ath", "symbol": sym, "price": q.high, "time": ts, "prev": rec["ath"]})
                rec["ath"], rec["ath_date"] = q.high, ts
                q.ath, q.ath_date = q.high, ts
        del self.events[:-500]

    async def refresh_records(self):
        """All-time and 52-week highs, refreshed once a day per symbol."""
        while True:
            for sym in self.symbols():
                rec = self.records.get(sym)
                if rec and time.time() - rec.get("_fetched", 0) < 20 * 3600:
                    continue
                try:
                    got = await self.source.records(sym)
                except Exception as e:  # noqa: BLE001
                    log.debug("records %s: %s", sym, e)
                    got = {}
                if got:
                    q = self.quotes.get(sym)
                    if q:   # a high made earlier today counts too
                        got["high52"] = max(got.get("high52", 0), q.high)
                        got["ath"] = max(got.get("ath", 0), got["high52"])
                        q.ath, q.ath_date, q.high52 = got["ath"], got.get("ath_date", 0), got["high52"]
                    self.records[sym] = got | {"_fetched": time.time()}
                await asyncio.sleep(0.5)
            await asyncio.sleep(20)

    async def run(self):
        asyncio.create_task(self.refresh_records())
        while True:
            t0 = time.time()
            syms = self.symbols()
            try:
                fresh = await self.source.fetch_quotes(syms) if syms else {}
            except Exception as e:  # noqa: BLE001
                log.warning("price refresh failed: %s", e)
                fresh = {}
            for sym, q in fresh.items():
                old = self.quotes.get(sym)
                if old is not q:
                    if old and q.price > old.price:
                        q.tick = "up"
                    elif old and q.price < old.price:
                        q.tick = "down"
                    self._track_highs(sym, q, old)
                self.quotes[sym] = q
            self.last_cycle_ms = int((time.time() - t0) * 1000)
            for sub in list(self._subs):
                if sub.full():
                    try:
                        sub.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                sub.put_nowait(fresh)
            await asyncio.sleep(max(0.05, self.interval - (time.time() - t0)))
