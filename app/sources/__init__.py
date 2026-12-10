from .base import PriceSource


def make_source(name: str, store=None) -> PriceSource:
    """The shared price source (Yahoo, or mock for demos). Broker accounts are per person,
    handled by the engine through app.brokers.BrokerPool."""
    if name == "mock":
        from .mock import MockSource
        return MockSource()
    from .yahoo import YahooSource
    return YahooSource()
