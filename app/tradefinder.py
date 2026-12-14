"""'Buy now?' trade finder.

Suggests a trade only when several independent signals agree, and always with a full plan:
  entry (today's price), stop loss (just under chart support, or about 2 normal days' moves),
  target (at least 2× the risk, and only if no chart resistance is in the way).
If nothing passes every check, the answer is "no trade today", which is often the right answer.

Steps:
  1. Market: no new trades when the Nifty itself is falling.
  2. Quick scan of ~90 stocks: chart trend not down, no weak/fake breakdown, the trade-setup model
     likes it (when it has proved itself on test data), recent strength.
  3. The best few get the full check: news (only this company's), sector, company numbers,
     delivery %, results date, analysts, AI team. Signals must agree, none strongly against.
  4. Plan with reward at least 2× risk, or it is dropped.
"""
import asyncio
import logging
import time

log = logging.getLogger(__name__)
MIN_RR = 2.0
MAX_IDEAS = 3
_cache: dict = {}


def plan(price: float, chart: dict | None, setup: dict | None, sd: float) -> dict | None:
    """Entry, stop and target with reward ≥ 2× risk. None if the chart leaves too little room."""
    if not price:
        return None
    stop = None
    if chart and chart.get("stop") and price * 0.9 <= chart["stop"] <= price * 0.985:
        stop = chart["stop"]
    if stop is None and setup and setup.get("stop") and price * 0.88 <= setup["stop"] < price * 0.99:
        stop = setup["stop"]
    if stop is None:
        stop = price * (1 - min(0.08, max(0.02, 2 * sd)))
    risk = price - stop
    if risk <= 0:
        return None
    walls = [x for x in ((chart or {}).get("resistance"), (chart or {}).get("w_resistance")) if x and x > price]
    wall = min(walls) if walls else None
    target = price + MIN_RR * risk
    if wall:
        room = wall * 0.995 - price
        if room < MIN_RR * risk:
            return {"rejected": f"resistance at ₹{wall:,.0f} is too close (reward only {room / risk:.1f}× the risk)"}
        target = min(price + 2.5 * risk, wall * 0.995)
    return {"entry": round(price, 2), "stop": round(stop, 2), "target": round(target, 2),
            "risk_pct": round(risk / price * 100, 1), "reward_pct": round((target / price - 1) * 100, 1),
            "rr": round((target - price) / risk, 1), "wall": round(wall, 2) if wall else None}


def _quick(days, nifty, sym) -> dict | None:
    """Cheap first pass on the price chart only."""
    from . import chartcheck, picks, trees
    w = picks.window(days)
    if not w:
        return None
    cc = chartcheck.check(days, w["price"], "BUY")
    if not cc or cc["trend"] == "down":
        return None
    bo = cc.get("breakout")
    if bo and bo["dir"] == "down":
        return None
    st = trees.score(days, nifty) if trees.ready() else None
    if st and st["trusted"]:
        if not st["liked"]:
            return None
        pre = st["prob"] * 10
    else:
        if not (w["r5"] > 0 and w["up_days"] >= 3 and (w["rsi"] or 50) < 72):
            return None
        pre = w["r5"] / max(w["sd"], 1e-4)
    if bo and bo["dir"] == "up":
        pre += 1.0 if bo["real"] else -1.0
    return {"symbol": sym, "price": w["price"], "sd": w["sd"], "chart": cc, "setup": st, "pre": pre}


def agreement(a: dict) -> tuple[list[str], list[str]]:
    """Which signals back a buy and which are against it."""
    names = {"analysts": "analysts", "trend": "price trend", "news": "news", "market": "market & sector", "strength": "strength vs others",
             "quality": "company numbers", "delivery": "delivery %", "setup": "trade-setup model",
             "ai": "AI team", "claude": "Claude"}
    pro = [names.get(k, k) for k, v in (a.get("parts") or {}).items() if v > 0]
    con = [names.get(k, k) for k, v in (a.get("parts") or {}).items() if v < 0]
    return pro, con


async def find(source, get_quote, symbols: list[str], held: set = frozenset()) -> dict:
    """{"ideas": [...], "checked": n, "why_none": str|None, "market": mood}. Cached for 20 minutes."""
    key = tuple(sorted(set(symbols)))
    hit = _cache.get("last")
    if hit and hit[1] == key and time.time() - hit[0] < 1200:
        return hit[2]
    from . import analysis, pool, signals
    from . import backtest
    rules = backtest.rules()
    mk = await signals.market_mood(source)
    fr = await signals.fear(source)
    out = {"ideas": [], "checked": 0, "why_none": None, "market": mk, "fear": fr, "rejected": [], "rules": rules}
    if fr and fr["high"] and rules.get("fear"):
        out["why_none"] = (f"Market fear is high (India VIX {fr['vix']:.1f}). On the 2-year replay, skipping such "
                           "days gave better results, so no new trades today.")
        _cache["last"] = (time.time(), key, out)
        return out
    if mk and mk["score"] <= -2 and rules.get("market", True):
        out["why_none"] = (f"The whole market is falling (Nifty {mk['r20']:+.1f}% in a month). "
                           "Most stocks fall with it, so no new trades until it steadies.")
        _cache["last"] = (time.time(), key, out)
        return out
    nifty = await pool.daily(source, "^NSEI")
    cands = []
    for s in dict.fromkeys(symbols):
        if s.startswith("^"):
            continue
        try:
            days = await pool.daily(source, s)
        except Exception:  # noqa: BLE001
            continue
        if len(days) < 260:
            continue
        out["checked"] += 1
        q = await asyncio.to_thread(_quick, days, nifty, s)
        if q and rules.get("strength"):
            rs = backtest.strength(days, nifty)
            if not rs or rs["rank"] < backtest.RS_CUT:
                q = None
        if q:
            cands.append(q)
        await asyncio.sleep(0)
    cands.sort(key=lambda c: -c["pre"])
    limit = 1 if fr and fr["high"] else MAX_IDEAS     # nervous market: at most one trade, half size
    for c in cands[:8]:
        if len(out["ideas"]) >= limit:
            break
        quote = await get_quote(c["symbol"])
        if not quote or not quote.price:
            continue
        try:
            a = await analysis.analyse(source, quote)
        except Exception:  # noqa: BLE001
            log.exception("trade finder %s", c["symbol"])
            continue
        pro, con = agreement(a)
        p = a.get("parts") or {}
        why_not = None
        if a.get("gate"):
            why_not = "results due in the next few days"
        elif a["score"] < 2.5:
            why_not = f"signals not strong enough together (score {a['score']:+.1f})"
        elif len(pro) < 3 or len(con) > 1:
            why_not = f"signals don't agree ({len(pro)} for, {len(con)} against)"
        elif p.get("strength", 0) < 0:
            why_not = "weaker than most other stocks lately"
        elif p.get("trend", 0) < 0:
            why_not = "its price trend is down"
        elif p.get("news", 0) < 0 or p.get("market", 0) < 0:
            why_not = "bad news or a weak market/sector"
        elif (a.get("chart") or {}).get("against", 0) >= 2:
            why_not = "the chart check disagrees"
        pl = None if why_not else plan(quote.price, a.get("chart") or c["chart"], c["setup"], c["sd"])
        if pl and pl.get("rejected"):
            why_not, pl = pl["rejected"], None
        if why_not or not pl:
            out["rejected"].append({"symbol": c["symbol"], "why": why_not or "no sensible plan"})
            continue
        st = c["setup"]
        out["ideas"].append({"symbol": c["symbol"], "name": quote.name, "held": c["symbol"] in held,
                             "score": a["score"], "confidence": a["confidence"], "pro": pro, "con": con,
                             "plan": pl, "hit": st["hit"] if st and st["trusted"] else None,
                             "headline": (a.get("headlines") or [{}])[0].get("title")})
    if not out["ideas"]:
        out["why_none"] = ("No stock passed every check today. Waiting is a decision too: "
                           "the best trades are the ones where everything lines up.")
    _cache["last"] = (time.time(), key, out)
    return out


RISK_PER_TRADE = 0.01          # one stop loss should cost about 1% of your money
MAX_IN_ONE = 0.2               # and no more than 20% of your money in one trade


def size(entry: float, stop: float, capital: float, nervous: bool = False) -> dict | None:
    """How many shares, so that hitting the stop loss loses about 1% of your money (half that when the
    market is nervous), never putting more than 20% of the money into one stock."""
    if not entry or not stop or stop >= entry or not capital:
        return None
    risk_amt = capital * RISK_PER_TRADE * (0.5 if nervous else 1.0)
    qty = int(risk_amt // (entry - stop))
    qty = min(qty, int(capital * MAX_IN_ONE // entry))
    if qty < 1:
        return {"qty": 0, "cost": 0, "loss_at_stop": 0, "note": "price too high for 1% risk"}
    return {"qty": qty, "cost": round(qty * entry, 2), "loss_at_stop": round(qty * (entry - stop), 2),
            "nervous": nervous}
