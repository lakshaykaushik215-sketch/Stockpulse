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

    async def history(self, symbol):
        q = self.state.get(symbol)
        p = (q.price if q else 1000) * random.uniform(0.7, 1.1)
        now, pts = time.time(), []
        for i in range(250):
            p *= 1 + random.gauss(0.0004, 0.015)
            pts.append((now - (250 - i) * 86400, p))
        return pts

    async def daily(self, symbol, years: int = 5):
        q = self.state.get(symbol)
        p = (q.price if q else 1000) * random.uniform(0.5, 0.9)
        now, pts = time.time(), []
        n = 250 * years
        for i in range(n):
            p *= 1 + random.gauss(0.0004, 0.015)
            pts.append((now - (n - i) * 86400, p, random.randint(100000, 900000)))
        return pts

    async def events(self, symbol):
        now = time.time()
        h = sum(map(ord, symbol))
        return {"earnings": [now + (h % 20 + 1) * 86400], "ex_div": now + (h % 9 + 1) * 86400,
                "div_amount": round(h % 30 + 2.5, 1), "splits": [], "dividends": [(now - 200 * 86400, 12.0)]}

    async def profile(self, symbol):
        return {}

    async def records(self, symbol):
        q = self.state.get(symbol)
        p = q.price if q else 1000
        h52 = max(p, q.high if q else p) * random.uniform(1.0, 1.04)
        return {"high52": h52, "ath": h52 * random.uniform(1.0, 1.3), "ath_date": time.time() - random.randint(30, 900) * 86400}

    async def fundamentals(self, symbol):
        q = self.state.get(symbol)
        price = q.price if q else 1000
        return {"rec_key": random.choice(["buy", "hold", "strong_buy", "underperform"]),
                "rec_mean": round(random.uniform(1.5, 3.6), 1), "target": price * random.uniform(0.9, 1.3),
                "analysts": random.randint(5, 40), "pe": random.uniform(10, 60),
                "high52": price * 1.2, "low52": price * 0.75, "revenue_growth": 0.1, "earnings_growth": 0.05,
                "roe": 0.18, "debt_to_equity": 40.0, "margin": 0.12}

    async def intraday(self, symbol):
        q = self.state.get(symbol)
        p = q.prev_close if q else 1000
        now, pts = time.time(), []
        for i in range(75):
            p *= 1 + random.gauss(0, 0.002)
            pts.append((now - (75 - i) * 300, p))
        return pts
