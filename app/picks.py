"""Morning picks: which stocks look good to buy today, and which of your stocks look weak.

Every trading morning (before 9 AM) the bot looks at about 60 big NSE stocks plus everything
people hold or watch, and keeps only stocks whose last 5 trading days were strong:
  - up over the 5 days, and by more than the Nifty 50
  - up on at least 3 of the 5 days
  - above their 20-day average on every one of the 5 days
  - not overheated (RSI under 75)
Then the AI team (RNN, LSTM, GRU) checks the next 5 days, and the best few are suggested,
each with a stop loss and a likely range. Weak holdings (the mirror image) get a sell warning.
Picks are recorded, and 5 trading days later the bot reports how they did.
"""
import logging
import math
from datetime import datetime

from . import chartcheck, ml, pool

log = logging.getLogger(__name__)

UNIVERSE = ("RELIANCE TCS HDFCBANK ICICIBANK BHARTIARTL INFY SBIN HINDUNILVR ITC LT BAJFINANCE KOTAKBANK "
            "HCLTECH MARUTI AXISBANK SUNPHARMA M&M ULTRACEMCO TITAN NTPC ONGC ADANIPORTS POWERGRID TATASTEEL "
            "BAJAJFINSV ASIANPAINT WIPRO NESTLEIND JSWSTEEL COALINDIA ADANIENT GRASIM TECHM HINDALCO SBILIFE "
            "BEL TRENT EICHERMOT HDFCLIFE CIPLA DRREDDY BAJAJ-AUTO SHRIRAMFIN APOLLOHOSP TATACONSUM HEROMOTOCO "
            "INDUSINDBK JIOFIN ETERNAL TMPV DMART HAL IRFC VBL PIDILITIND DIVISLAB TVSMOTOR LTIM BANKBARODA "
            "DLF GODREJCP SIEMENS").split()
UNIVERSE = [s + ".NS" for s in UNIVERSE]
_today_picks: dict = {}


def _today():
    return datetime.now(ml.IST).strftime("%Y-%m-%d")


def _sma(c, n, end):
    seg = c[max(0, end - n):end]
    return sum(seg) / len(seg) if seg else None


def _rsi(c, n=14):
    if len(c) <= n:
        return None
    gains = losses = 0.0
    for a, b in zip(c[-n - 1:-1], c[-n:]):
        d = b - a
        gains += max(d, 0)
        losses += max(-d, 0)
    if losses == 0:
        return 100.0
    rs = gains / losses
    return 100 - 100 / (1 + rs)


def window(days: list) -> dict | None:
    """The last 5 trading days of one stock."""
    c = [d[1] for d in days if d[1]]
    v = [d[2] or 0 for d in days if d[1]]
    if len(c) < 30:
        return None
    r5 = c[-1] / c[-6] - 1
    up_days = sum(1 for i in range(-5, 0) if c[i] > c[i - 1])
    above = [c[i] > _sma(c, 20, len(c) + i + 1) for i in range(-5, 0)]
    below = [c[i] < _sma(c, 20, len(c) + i + 1) for i in range(-5, 0)]
    v5 = sum(v[-5:]) / 5
    v20 = sum(v[-25:-5]) / 20 if sum(v[-25:-5]) else 0
    rets = [math.log(b / a) for a, b in zip(c[-61:-1], c[-60:]) if a and b]
    sd = (sum((r - sum(rets) / len(rets)) ** 2 for r in rets) / (len(rets) - 1)) ** 0.5 if len(rets) > 20 else 0.02
    return {"price": c[-1], "r5": r5, "up_days": up_days, "above_all": all(above), "below_all": all(below),
            "down_days": 5 - up_days, "vol_ratio": (v5 / v20) if v20 else 1.0, "rsi": _rsi(c), "sd": sd,
            "low5": min(c[-5:]), "high5": max(c[-5:])}


async def compute(source, extra: list[str] = ()) -> dict:
    """Today's market-wide picks (done once a day)."""
    if _today_picks.get("day") == _today():
        return _today_picks
    syms = list(dict.fromkeys(UNIVERSE + [s for s in extra if s.endswith((".NS", ".BO"))]))
    await pool.ensure(source, syms)
    nifty = window(await pool.daily(source, "^NSEI"))
    n5 = nifty["r5"] if nifty else 0.0
    cands, seen = [], 0
    for s in syms:
        days = await pool.daily(source, s)
        w = window(days)
        if not w:
            continue
        seen += 1
        ai = pool.stock_view(s, [d[1] for d in days], [d[2] or 0 for d in days]) if pool.ready() else None
        w["symbol"] = s
        w["ai"] = ai
        w["vs_nifty"] = w["r5"] - n5
        strong = (w["r5"] > 0 and w["vs_nifty"] > 0 and w["up_days"] >= 3 and w["above_all"]
                  and (w["rsi"] or 50) < 75)
        ai_ok = True
        if ai and ai["weight"] > 0:
            ai_ok = ai["calib_up"] is not None and ai["calib_up"] >= ai["up_rate"]
        w["strong"] = strong
        if strong and ai_ok:
            score = w["r5"] / max(w["sd"] * math.sqrt(5), 1e-4) + 0.4 * (w["up_days"] - 3) \
                + 0.3 * min(2.0, w["vol_ratio"] - 1)
            if ai and ai["weight"] > 0:
                score += (ai["rank"] - 50) / 25 * ai["weight"]
            # chart check: a resistance just overhead leaves little room, so it counts against the pick
            cc = chartcheck.check(days, w["price"], "BUY", None, ai)
            w["chart"] = cc
            if cc and cc.get("resistance"):
                room = cc["resistance"] / w["price"] - 1
                if room < 0.03:
                    score -= 1.0
            w["score"] = score
            cands.append(w)
    cands.sort(key=lambda w: -w["score"])
    rep = pool.report() or {}
    out = {"day": _today(), "buys": cands[:5], "checked": seen, "strong": len(cands), "nifty_r5": n5,
           "ai_weight": rep.get("weight"), "ai_stocks": rep.get("stocks")}
    _today_picks.clear()
    _today_picks.update(out)
    return out


async def weak_holdings(source, holdings: dict) -> list[dict]:
    """Stocks you hold whose last 5 days look weak (and the AI team agrees, when it counts)."""
    out = []
    for s in holdings:
        if not s.endswith((".NS", ".BO")):
            continue
        days = await pool.daily(source, s)
        w = window(days)
        if not w:
            continue
        weak = w["r5"] < -0.02 and (w["below_all"] or w["down_days"] >= 4)
        ai = pool.stock_view(s, [d[1] for d in days], [d[2] or 0 for d in days]) if pool.ready() else None
        if weak and ai and ai["weight"] > 0 and ai["calib_up"] is not None and ai["calib_up"] > ai["up_rate"] + 0.02:
            weak = False                 # AI team expects a bounce: don't push a sell
        if weak:
            w["symbol"], w["ai"] = s, ai
            out.append(w)
    return sorted(out, key=lambda w: w["r5"])


def plan(w: dict) -> dict:
    """Buy plan for one pick: stop loss, likely range next week."""
    p, s5 = w["price"], w["sd"] * math.sqrt(5)
    ai = w.get("ai") or {}
    if ai.get("move_trusted") and ai.get("move_factor"):
        s5 *= max(0.6, min(1.8, float(ai["move_factor"])))
    stop = w["low5"] * 0.99 if w["low5"] >= p * 0.94 else p * 0.95
    cs = (w.get("chart") or {}).get("stop")
    if cs and p * 0.92 <= cs < p:
        stop = max(stop, cs)                     # just under real support on the chart
    return {"stop": stop, "lo": p * math.exp(-s5), "hi": p * math.exp(s5)}


# ---------------------------------------------------------------- track record of picks
def record(log_: dict, picks: dict):
    log_[picks["day"]] = [[w["symbol"], round(w["price"], 2)] for w in picks["buys"]]
    for d in sorted(log_)[:-60]:
        log_.pop(d, None)


async def results(source, log_: dict, today: str) -> dict | None:
    """How picks from about a week ago did (5+ trading days old)."""
    old = [d for d in sorted(log_) if d < today]
    if len(old) < 5:
        return None
    day = old[-5]
    picks = log_[day]
    if not picks:
        return None
    rets = []
    for sym, price in picks:
        days = await pool.daily(source, sym)
        if days:
            rets.append(days[-1][1] / price - 1)
    if not rets:
        return None
    ndays = await pool.daily(source, "^NSEI")
    n_then = next((d[1] for d in ndays if datetime.fromtimestamp(d[0], ml.IST).strftime("%Y-%m-%d") >= day), None)
    nifty = (ndays[-1][1] / n_then - 1) if ndays and n_then else None
    return {"day": day, "avg": sum(rets) / len(rets), "up": sum(r > 0 for r in rets), "n": len(rets), "nifty": nifty}
