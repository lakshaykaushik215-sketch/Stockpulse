"""Price source interface.

To plug in a broker feed later (Upstox, Zerodha Kite, Angel One SmartAPI),
write a class with these methods and register it in sources/__init__.py.
Everything else (bot, website, alerts) keeps working unchanged.
"""
from ..models import Quote


class PriceSource:
    name = "base"

    async def fetch_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        raise NotImplementedError

    async def search(self, query: str) -> list[dict]:
        """Return [{symbol, name, exchange}] for a free-text query."""
        return []

    async def intraday(self, symbol: str) -> list[tuple[float, float]]:
        """Return [(unix_ts, price)] for today's chart."""
        return []

    async def daily(self, symbol: str, years: int = 5) -> list[tuple[float, float, float | None]]:
        """Daily (time, close, volume) for several years, for the AI models."""
        return []

    async def events(self, symbol: str) -> dict:
        """{"earnings": [ts], "ex_div": ts|None, "div_amount": float|None,
            "splits": [(ts, numerator, denominator)], "dividends": [(ts, amount)]}"""
        return {"earnings": [], "ex_div": None, "div_amount": None, "splits": [], "dividends": []}

    async def history(self, symbol: str) -> list[tuple[float, float]]:
        """Return ~1 year of daily closes [(unix_ts, close)]."""
        return []

    async def fundamentals(self, symbol: str) -> dict:
        """Analyst data: rec_key, rec_mean (1 strong buy .. 5 sell), target, analysts, pe, high52, low52."""
        return {}

    async def profile(self, symbol: str) -> dict:
        """{"sector": ..., "industry": ...}"""
        return {}

    async def records(self, symbol: str) -> dict:
        """{"ath": all-time high, "ath_date": unix ts, "high52": 52-week high}"""
        return {}

    def health(self) -> dict:
        return {"source": self.name, "mode": "", "last_ok": 0, "error": ""}

    async def close(self) -> None:
        pass
