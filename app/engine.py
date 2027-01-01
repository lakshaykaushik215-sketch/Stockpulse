"""Refreshes prices every POLL_INTERVAL seconds and fans them out to the bot and website."""
import asyncio
import logging
import time
from collections import ChainMap

from .models import Quote
from .sources.base import PriceSource
from .store import Store

log = logging.getLogger(__name__)


class PriceEngine:
    """Keeps two price books: the shared free feed (Yahoo) and live broker prices fetched
    with each linked person's own account (Angel One, Upstox, Groww, Zerodha with market data).
    `engine.quotes` shows the current user's view: their broker's prices if their account
    gives live prices, otherwise Yahoo."""

    def __init__(self, source: PriceSource, store: Store, interval: float = 1.0, brokers=None):
        self.source = source
        self.store = store
        self.interval = interval
        self.brokers = brokers                       # BrokerPool or None
        self.yahoo_quotes: dict[str, Quote] = {}
        self.broker_quotes: dict[str, Quote] = {}
        self.names: dict[str, str] = {}
        self.extra: dict[tuple[str, str], float] = {}   # (user, symbol) viewed recently -> time
        self._subs: set[asyncio.Queue] = set()
        self.last_cycle_ms = 0
        self.saved: dict[str, Quote] = {}            # last prices kept over a restart (shown, never used for alerts)
        self.recall((store.root.get("px") or {}).get("p"))
        self._gone: set[str] = set()                 # tracked stocks with no price yet
        self._retry = 5.0
        self.records: dict[str, dict] = {}       # symbol -> {"ath", "ath_date", "high52", "_fetched"}
        self.events: list[dict] = []             # new highs, consumed by the bot
        self._linked: set[str] = set()

    # ---- per-user view ----
    def is_linked(self, uid: str | None = None) -> bool:
        return str(uid or self.store.uid) in self._linked if self.brokers else False

    @property
    def quotes(self):
        if self.is_linked():
            return ChainMap(self.broker_quotes, self.yahoo_quotes)
        return self.yahoo_quotes

    def source_for(self, uid: str, sym: str) -> str:
        return "broker" if self.is_linked(uid) and sym in self.broker_quotes else "yahoo"

    @property
    def shown(self):
        """Prices for display: live ones, else the last saved ones."""
        return ChainMap(self.broker_quotes, self.yahoo_quotes, self.saved) if self.is_linked() \
            else ChainMap(self.yahoo_quotes, self.saved)

    def remember(self) -> dict:
        """{symbol: [price, previous close, time]} of every held stock, for the backup."""
        held = {s for u in self.store.root["users"].values() for s in u.get("holdings", {})} | {"^NSEI"}
        out = {}
        for s in sorted(held):
            q = self.broker_quotes.get(s) or self.yahoo_quotes.get(s)
            if q and q.price:
                out[s] = [round(q.price, 2), round(q.prev_close, 2), int(q.market_time or time.time())]
        return out

    def recall(self, px: dict):
        for s, v in (px or {}).items():
            try:
                self.saved[s] = Quote(symbol=s, name=self.names.get(s, s), price=float(v[0]), prev_close=float(v[1]),
                                      market_time=float(v[2]))
            except (TypeError, ValueError, IndexError):
                continue

    STUCK_AFTER = 20 * 60

    def stuck(self, uid: str, now: float | None = None) -> list[str]:
        """Held stocks whose price is missing or hasn't been refreshed for 20 minutes."""
        now = now or time.time()
        held = self.store.root["users"].get(str(uid), {}).get("holdings", {})
        broker_ok = self.is_linked(uid)
        got = getattr(self.source, "got_at", None)
        out = []
        for s in held:
            if broker_ok and s in self.broker_quotes:
                continue
            if s not in self.yahoo_quotes or (got is not None and now - got.get(s, 0) > self.STUCK_AFTER):
                out.append(s)
        if not out and len(held) >= 3:               # answers arrive, but with old trades while the market moves
            n = self.yahoo_quotes.get("^NSEI")
            if n and n.market_time and now - n.market_time < 900:
                old = [s for s in held if (q := self.yahoo_quotes.get(s)) and q.market_time and now - q.market_time > 3600
                       and not (broker_ok and s in self.broker_quotes)]
                if len(old) * 2 >= len(held):
                    out = old
        return sorted(out)

    def health(self) -> dict:
        if self.is_linked():
            c = self.brokers.client_for(self.store.uid)
            if c:
                h = c.health()
                if h["error"]:
                    h["mode"] = f"{c.label} not working, showing Yahoo prices"
                return h
        return self.source.health()

    # ---- which symbols to refresh ----
    def user_symbols(self, uid: str) -> set[str]:
        u = self.store.root["users"].get(str(uid), {})
        now = time.time()
        extra = {s for (who, s), t in self.extra.items() if who == str(uid) and now - t < 600}
        return set(u.get("holdings", {})) | set(u.get("watchlist", [])) | \
            {a["symbol"] for a in u.get("alerts", [])} | set(u.get("plans", {})) | extra

    def symbols(self) -> list[str]:
        now = time.time()
        self.extra = {k: t for k, t in self.extra.items() if now - t < 600}
        return sorted(self.store.tracked_symbols() | {s for (_, s) in self.extra})

    def touch(self, sym: str):
        self.extra[(self.store.uid, sym)] = time.time()

    async def get(self, sym: str) -> Quote | None:
        """Quote for any symbol in the current user's view; starts tracking it if new."""
        self.touch(sym)
        view = self.quotes
        if sym in view and (not self.is_linked() or sym in self.broker_quotes):
            return view[sym]
        if self.is_linked():
            c = self.brokers.client_for(self.store.uid)
            if c:
                got = await c.fetch_quotes([sym], self.names)
                if sym in got:
                    self.broker_quotes[sym] = got[sym]
                    return got[sym]
        if sym not in self.yahoo_quotes:
            got = await self.source.fetch_quotes([sym])
            if sym in got:
                self.yahoo_quotes[sym] = got[sym]
                self.names.setdefault(sym, got[sym].name)
        return self.quotes.get(sym)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=5)
        self._subs.add(q)
        return q

    def unsubscribe(self, q):
        self._subs.discard(q)

    async def _refresh(self):
        users = [str(u) for u in self.store.all_users()] or [self.store.uid]
        linked = set(self.brokers.live_users()) if self.brokers else set()
        self._linked = linked
        need = {u: self.user_symbols(u) for u in users}
        yahoo_need: set[str] = set()
        for u in users:
            if u not in linked:
                yahoo_need |= need[u]
        # Each linked person's own session fetches their symbols (shared symbols fetched once)
        assigned: dict[str, set[str]] = {}
        taken: set[str] = set()
        for u in sorted(linked):
            mine = need.get(u, set()) - taken
            assigned[u] = mine
            taken |= mine
        fresh_broker: dict[str, Quote] = {}
        if assigned:
            results = await asyncio.gather(*(self.brokers.client_for(u).fetch_quotes(sorted(s), self.names)
                                             for u, s in assigned.items() if s and self.brokers.client_for(u)),
                                           return_exceptions=True)
            for r in results:
                if isinstance(r, dict):
                    fresh_broker.update(r)
            missed = taken - set(fresh_broker)
            yahoo_need |= missed                             # fallback for anything the broker couldn't give
            for sym in missed:
                self.broker_quotes.pop(sym, None)
            for u in assigned:
                c = self.brokers.clients.get(u)
                if c is not None and c.creds.get("quotes_ok") is False and not getattr(c, "_saved_flag", False):
                    c._saved_flag = True
                    self.brokers.persist(u, c)
        fresh_yahoo = await self.source.fetch_quotes(sorted(yahoo_need)) if yahoo_need else {}
        for book, fresh, src in ((self.broker_quotes, fresh_broker, "broker"), (self.yahoo_quotes, fresh_yahoo, "yahoo")):
            for sym, q in fresh.items():
                old = book.get(sym)
                if old is not q:
                    if sym in self.names and src == "broker":
                        q.name = self.names[sym]
                    if old and q.price > old.price:
                        q.tick = "up"
                    elif old and q.price < old.price:
                        q.tick = "down"
                    self._track_highs(sym, q, old, src)
                book[sym] = q
                if src == "yahoo":
                    self.names.setdefault(sym, q.name)
        missing_names = [s for s in fresh_broker if s not in self.names]
        if missing_names and not getattr(self, "_naming", False):
            asyncio.create_task(self._fill_names(missing_names[:20]))
        return {**fresh_yahoo, **fresh_broker}

    async def _fill_names(self, syms):
        self._naming = True
        try:
            got = await self.source.fetch_quotes(syms)
            for s, q in got.items():
                self.names[s] = q.name
                if s in self.broker_quotes:
                    self.broker_quotes[s].name = q.name
        finally:
            self._naming = False

    def _track_highs(self, sym: str, q: Quote, old: Quote | None, src: str = "yahoo"):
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
                self.events.append({"kind": "day", "src": src, "symbol": sym, "price": q.high, "time": ts, "prev": old.high})
        elif q.price >= q.high and q.high:
            q.high_time = ts
        rec = self.records.get(sym)
        if rec:
            q.ath, q.ath_date, q.high52 = rec.get("ath", 0), rec.get("ath_date", 0), rec.get("high52", 0)
            if rec.get("high52") and q.high > rec["high52"] and same_day:
                self.events.append({"kind": "52w", "src": src, "symbol": sym, "price": q.high, "time": ts, "prev": rec["high52"]})
                rec["high52"] = q.high52 = q.high
            if rec.get("ath") and q.high > rec["ath"] and same_day:
                self.events.append({"kind": "ath", "src": src, "symbol": sym, "price": q.high, "time": ts, "prev": rec["ath"]})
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
                    books = [b[sym] for b in (self.yahoo_quotes, self.broker_quotes) if sym in b]
                    for q in books:   # a high made earlier today counts too
                        got["high52"] = max(got.get("high52", 0), q.high)
                    got["ath"] = max(got.get("ath", 0), got.get("high52", 0))
                    for q in books:
                        q.ath, q.ath_date, q.high52 = got["ath"], got.get("ath_date", 0), got["high52"]
                    self.records[sym] = got | {"_fetched": time.time()}
                await asyncio.sleep(0.5)
            await asyncio.sleep(20)

    # How often prices are fetched. Every fetch costs data on the server's monthly allowance, so:
    # market hours: every 15 s (5 s while a dashboard is open); market closed: every 30 minutes.
    MARKET_PACE, WATCHED_PACE, CLOSED_PACE = 15.0, 5.0, 1800.0

    def pace(self) -> float:
        if self.source.name == "mock":
            return self.interval
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
        mins = now.hour * 60 + now.minute
        from . import config
        gb = config.data_gb()
        if gb > config.DATA_LIMIT_GB * 0.8:        # near the monthly limit: slow right down
            return max(self.interval, 300.0 if now.weekday() < 5 and 9 * 60 <= mins <= 15 * 60 + 45 else self.CLOSED_PACE)
        if now.weekday() < 5 and 9 * 60 <= mins <= 15 * 60 + 45:
            return max(self.interval, self.WATCHED_PACE if self._subs else self.MARKET_PACE)
        return max(self.interval, self.CLOSED_PACE)

    def _price_missing(self, waited: float) -> bool:
        """A tracked stock has no price: refresh now instead of waiting out a long pause. This happens
        at startup (saved stocks are restored after the first round) and after an upload. Stocks the
        price site doesn't know are retried less and less often."""
        gone = {s for s in self.symbols() if s not in self.yahoo_quotes and s not in self.broker_quotes}
        if gone - self._gone:                       # something new: start with quick retries
            self._retry = 5.0
        self._gone = gone
        if not gone or waited < self._retry:
            return False
        self._retry = min(self._retry * 2, self.CLOSED_PACE)
        return True

    async def run(self):
        asyncio.create_task(self.refresh_records())
        while True:
            t0 = time.time()
            try:
                fresh = await self._refresh()
            except Exception as e:  # noqa: BLE001
                log.exception("price refresh failed: %s", e)
                fresh = {}
            self.last_cycle_ms = int((time.time() - t0) * 1000)
            for sub in list(self._subs):
                if sub.full():
                    try:
                        sub.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                sub.put_nowait(fresh)
            wait = self.pace()
            self.current_pace = wait
            end = t0 + wait
            while time.time() < end:              # wake early when a dashboard opens or the market opens
                await asyncio.sleep(min(5.0, max(0.05, end - time.time())))
                if self.pace() < wait or self._price_missing(time.time() - t0):
                    break
