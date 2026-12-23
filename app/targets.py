"""Realistic profit targets from a stock's own past.

For every day in the last 3 years: how high did the price go at some point in the next
1 month, 3 months and 1 year? The middle of those rises (half the time it went at least
this high) is the realistic target; the top quarter is the stretch target. A calm stock gets
small targets, a fast mover bigger ones, so targets fit the stock instead of one fixed %.
"""
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

HORIZONS = {"1m": 21, "3m": 63, "1y": 250}
NAMES = {"1m": "1 month", "3m": "3 months", "1y": "1 year"}
_cache: dict = {}


def estimate(closes: list[float]) -> dict | None:
    c = np.array([x for x in closes if x], float)[-(750 + 250):]
    if len(c) < 120:
        return None
    out = {}
    for k, h in HORIZONS.items():
        if len(c) < h + 60:
            continue
        w = sliding_window_view(c[1:], h)
        start = c[:len(w)]
        up = w.max(axis=1) / start - 1
        down = w.min(axis=1) / start - 1
        end = w[:, -1] / start - 1
        out[k] = {"target": round(float(np.median(up)) * 100, 1), "stretch": round(float(np.percentile(up, 75)) * 100, 1),
                  "dip": round(float(np.median(down)) * 100, 1), "end_up": round(float((end > 0).mean()) * 100),
                  "samples": int(len(w))}
    return out or None


async def for_symbol(source, sym: str, price: float) -> dict | None:
    from . import pool
    from datetime import date
    hit = _cache.get(sym)
    if hit and hit[0] == date.today():
        est = hit[1]
    else:
        try:
            days = await pool.daily(source, sym)
        except Exception:  # noqa: BLE001
            return None
        est = estimate([d[1] for d in days])
        _cache[sym] = (date.today(), est)
    if not est:
        return None
    return {k: v | {"price": round(price * (1 + v["target"] / 100), 2),
                    "stretch_price": round(price * (1 + v["stretch"] / 100), 2)} for k, v in est.items()}


def line(t: dict, rupees) -> str:
    """One plain line, e.g. 🎯 Realistic targets: 1 month ₹1,650 (+5%) · 3 months ₹1,760 (+12%) · 1 year ₹1,980 (+27%)"""
    parts = [f"{NAMES[k]} {rupees(v['price'])} ({v['target']:+.0f}%)" for k, v in t.items()]
    return "🎯 Realistic targets: " + " · ".join(parts)
