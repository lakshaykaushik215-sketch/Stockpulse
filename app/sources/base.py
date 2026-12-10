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

    def health(self) -> dict:
        return {"source": self.name, "mode": "", "last_ok": 0, "error": ""}

    async def close(self) -> None:
        pass
