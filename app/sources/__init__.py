from .base import PriceSource


def make_source(name: str, store=None) -> PriceSource:
    if name == "mock":
        from .mock import MockSource
        return MockSource()
    from . import angel
    if name == "angel" or (name == "yahoo" and angel.configured()):
        if angel.configured():
            return angel.AngelSource(store)
        import logging
        logging.getLogger(__name__).warning("DATA_SOURCE=angel but ANGEL_* settings are missing, using Yahoo")
    from .yahoo import YahooSource
    return YahooSource()
