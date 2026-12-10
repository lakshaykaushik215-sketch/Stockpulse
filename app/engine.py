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

    async def run(self):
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
                if old and q.price > old.price:
                    q.tick = "up"
                elif old and q.price < old.price:
                    q.tick = "down"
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
