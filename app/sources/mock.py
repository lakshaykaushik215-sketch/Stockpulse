"""Random-walk prices. Handy for trying the bot and website when the market is closed."""
import random
import time

from ..models import Quote
from .base import PriceSource

BASE = {"RELIANCE.NS": 1290, "TCS.NS": 3450, "INFY.NS": 1610, "HDFCBANK.NS": 1780,
        "ICICIBANK.NS": 1305, "SBIN.NS": 815, "ITC.NS": 470, "TATAMOTORS.NS": 760,
        "^NSEI": 24350, "^BSESN": 80200, "^NSEBANK": 52100}


class MockSource(PriceSource):
    name = "mock"

    def __init__(self):
        self.state: dict[str, Quote] = {}

    def _init(self, sym):
        base = BASE.get(sym, random.uniform(100, 3000))
        prev = base * random.uniform(0.97, 1.03)
        self.state[sym] = Quote(symbol=sym, name=sym.split(".")[0].title() + " (demo)",
                                price=base, prev_close=prev, open=prev, high=base, low=base,
                                volume=random.randint(10**5, 10**7))

    async def fetch_quotes(self, symbols):
        out = {}
        for s in symbols:
            if s not in self.state:
                self._init(s)
            q = self.state[s]
            q.price = round(q.price * (1 + random.gauss(0, 0.0012)), 2)
            q.high, q.low = max(q.high, q.price), min(q.low, q.price)
            q.volume += random.randint(100, 5000)
            q.market_time = q.updated = time.time()
            out[s] = Quote(**{k: getattr(q, k) for k in q.__dataclass_fields__})
        return out

    def health(self):
        return {"source": "mock", "mode": "demo", "last_ok": time.time(), "error": ""}

    async def search(self, query):
        return [{"symbol": s, "name": s, "exchange": "NSE"} for s in BASE if query.upper() in s]

    async def intraday(self, symbol):
        q = self.state.get(symbol)
        p = q.prev_close if q else 1000
        now, pts = time.time(), []
        for i in range(75):
            p *= 1 + random.gauss(0, 0.002)
            pts.append((now - (75 - i) * 300, p))
        return pts
