"""Long-term habits: the monthly to-do, a money goal, the March tax-free profit booking, and a
record of how the long-term picks really did.

All plain arithmetic on the portfolio; nothing here guesses prices.
"""
import math
from datetime import date, datetime

from . import longterm, tax

RETURNS = {"safe": 0.10, "balanced": 0.12, "aggressive": 0.13}   # a year, before tax: careful long-run guesses


def _name(s: str) -> str:
    return s.rsplit(".", 1)[0]


# ---------------------------------------------------------------- monthly to-do
def monthly_todo(amount: float, risk: str, values: dict, prices: dict, plan_stocks: list[str],
                 rk: list[dict] | None) -> list[dict]:
    """Where this month's money should go: fill the biggest gaps against the target mix.
    values: {sym: current value}. Up to 3 buys, at least ₹1,000 each."""
    idx_w, stock_w, _trade_w, n = longterm.PROFILES.get(risk, longterm.PROFILES["balanced"])
    merged: dict = {}
    for s_, v in values.items():                 # a BSE share counts with its NSE twin
        merged[longterm.twin(s_)] = merged.get(longterm.twin(s_), 0.0) + v
    values = merged
    idx_share = idx_w / (idx_w + stock_w)                  # trading money is left out of monthly buys
    stocks = [s for s in plan_stocks if s != longterm.INDEX_ETF]
    if not stocks and rk:
        held = [s for s in values if s != longterm.INDEX_ETF and not s.startswith("^")]
        good = {r["symbol"] for r in rk if r["pct"] >= 0.5 and not r["falling"]}
        stocks = [s for s in held if s in good]
        stocks += [r["symbol"] for r in longterm.select(rk, n, exclude=set(stocks))][:max(0, n - len(stocks))]
    total = sum(values.values()) + amount
    target = {longterm.INDEX_ETF: total * idx_share}
    for s in stocks:
        target[s] = total * (1 - idx_share) / max(1, len(stocks))
    gaps = sorted(((t - values.get(s, 0.0), s) for s, t in target.items()), reverse=True)
    left, out = amount, []
    for gap, s in gaps:
        if left < 1000 or len(out) >= 3:
            break
        put = min(left, max(gap, 0)) if len(out) < 2 else left
        if put < 1000:
            continue
        p = prices.get(s)
        qty = int(put // p) if p else None
        if p and qty == 0:
            continue
        spend = qty * p if p else put
        out.append({"symbol": s, "label": _name(s), "amount": round(spend), "qty": qty, "price": p, "done": False,
                    "why": "index fund: the steady base" if s == longterm.INDEX_ETF else "below its share of your plan"})
        left -= spend
    if out and left >= 500 and out[0]["symbol"] == longterm.INDEX_ETF and out[0]["price"]:
        extra = int(left // out[0]["price"])
        out[0]["qty"] += extra
        out[0]["amount"] = round(out[0]["qty"] * out[0]["price"])
    return out


# ---------------------------------------------------------------- goal
def goal_plan(goal: float, years: float, now_value: float, risk: str = "balanced", sip_now: float = 0.0) -> dict:
    r = RETURNS.get(risk, 0.12)
    m = r / 12
    n = max(1, round(years * 12))
    grow_now = now_value * (1 + m) ** n
    need = max(0.0, goal - grow_now)
    sip = need * m / ((1 + m) ** n - 1) if need else 0.0
    proj = grow_now + (sip_now * (((1 + m) ** n - 1) / m) if sip_now else 0.0)
    return {"goal": goal, "years": years, "risk": risk, "rate": r, "now": round(now_value),
            "sip_needed": round(math.ceil(sip / 100) * 100), "progress": round(min(1.0, now_value / goal), 3) if goal else 0,
            "projected": round(proj), "on_track": bool(sip_now and proj >= goal)}


# ---------------------------------------------------------------- March: book tax-free profit
def harvest(holdings: dict, lots_of, prices: dict, trades: list, today: str | None = None) -> dict | None:
    """Long-term profit up to ₹1.25 lakh a year is tax-free. Selling and buying back the same shares
    books that profit without changing what you own, so later tax is lower. Picks the lots that
    give the most profit per share, until the yearly limit is used."""
    td = today or tax.today()
    fy = tax.fy_of(td)
    booked = sum(t["lt"] for t in trades if tax.fy_of(t["date"]) == fy)
    room = tax.LTCG_EXEMPT - max(0.0, booked)
    if room < 2000:
        return None
    cands = []
    for s in holdings:
        p = prices.get(s)
        if not p:
            continue
        for l in lots_of(s):
            if l.get("date") and tax.is_long_term(l["date"][:10], td) and p > l["price"]:
                cands.append((p - l["price"], s, l, p))
    cands.sort(key=lambda x: -x[0] / x[3])                 # most profit per rupee sold first
    picks, gain = [], 0.0
    for per, s, l, p in cands:
        if room - gain < 500:
            break
        q = min(l["qty"], math.floor((room - gain) / per))
        if q <= 0:
            continue
        picks.append({"symbol": s, "label": _name(s), "qty": q, "price": p, "gain": round(q * per)})
        gain += q * per
    if not picks:
        return None
    return {"fy": fy, "room": round(room), "booked": round(gain), "saves": round(gain * tax.LTCG_RATE * (1 + tax.CESS)),
            "sells": picks}


# ---------------------------------------------------------------- did the long-term picks work?
def track_add(track: list, month: str, picks: list[dict], nifty: float | None) -> bool:
    if not picks or any(t["month"] == month for t in track):
        return False
    track.append({"month": month, "picks": {r["symbol"]: r["price"] for r in picks}, "nifty": nifty})
    del track[:-36]
    return True


def track_report(track: list, prices: dict, nifty_now: float | None) -> list[dict]:
    out = []
    for t in track:
        rets = [prices[s] / p0 - 1 for s, p0 in t["picks"].items() if prices.get(s) and p0]
        if not rets:
            continue
        mine = sum(rets) / len(rets)
        nf = (nifty_now / t["nifty"] - 1) if nifty_now and t.get("nifty") else None
        out.append({"month": t["month"], "picks": round(mine * 100, 1), "nifty": round(nf * 100, 1) if nf is not None else None,
                    "beat": nf is not None and mine > nf, "count": len(rets)})
    return out[::-1]


def month_now() -> str:
    return datetime.now(longterm.IST).strftime("%Y-%m")


def is_march(d: date | None = None) -> bool:
    return (d or datetime.now(longterm.IST).date()).month == 3
