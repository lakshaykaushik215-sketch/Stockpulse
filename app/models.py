from dataclasses import dataclass, asdict, field
import time


@dataclass
class Quote:
    symbol: str
    name: str = ""
    price: float = 0.0
    prev_close: float = 0.0
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    volume: int = 0
    currency: str = "INR"
    market_time: float = 0.0          # exchange timestamp of the last trade
    updated: float = field(default_factory=time.time)
    tick: str = "flat"                # up / down / flat vs the previous refresh
    market_state: str = ""
    high_time: float = 0.0            # when today's high was hit (unix time)
    ath: float = 0.0                  # all-time high
    ath_date: float = 0.0
    high52: float = 0.0               # 52-week high

    @property
    def change(self) -> float:
        return self.price - self.prev_close if self.prev_close else 0.0

    @property
    def change_pct(self) -> float:
        return (self.change / self.prev_close * 100) if self.prev_close else 0.0

    def to_dict(self) -> dict:
        d = asdict(self)
        d["change"] = round(self.change, 2)
        d["change_pct"] = round(self.change_pct, 2)
        d["from_ath_pct"] = round((self.price / self.ath - 1) * 100, 2) if self.ath else None
        return d
