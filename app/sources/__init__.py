from .base import PriceSource


def make_source(name: str) -> PriceSource:
    if name == "mock":
        from .mock import MockSource
        return MockSource()
    from .yahoo import YahooSource
    return YahooSource()
