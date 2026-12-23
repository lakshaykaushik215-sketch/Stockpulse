"""The whole investing journey: shares you hold now (unrealised), shares you sold (realised),
and what it adds up to. Used by the bot (/journey), the dashboard and the full report."""
from datetime import date

from . import tax


def _d(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def xirr(flows: list[tuple[date, float]]) -> float | None:
    """Yearly return from dated cash flows (money out negative, money in positive)."""
    flows = [(d, v) for d, v in flows if d and v]
    if len(flows) < 2 or not any(v > 0 for _, v in flows) or not any(v < 0 for _, v in flows):
        return None
    t0 = min(d for d, _ in flows)
    span = (max(d for d, _ in flows) - t0).days
    if span < 30:
        return None

    def npv(r):
        return sum(v / (1 + r) ** ((d - t0).days / 365.0) for d, v in flows)
    lo, hi = -0.99, 10.0
    if npv(lo) * npv(hi) > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return round((lo + hi) / 2 * 100, 1)


def dividends(store, divs: dict) -> dict:
    """Dividends received, from each stock's ex-dividend dates and the shares owned on those days
    (buys with a date for shares held now, and sells with buy and sell dates). {sym: amount}"""
    from datetime import datetime, timedelta, timezone
    ist = timezone(timedelta(hours=5, minutes=30))
    out = {}
    for sym, items in (divs or {}).items():
        tot = 0.0
        for ts, amt in items or []:
            if not amt:
                continue
            d = datetime.fromtimestamp(ts, ist).date()
            qty = sum(l["qty"] for l in store.lots(sym) if _d(l.get("date")) and _d(l["date"]) < d) \
                if sym in store.holdings else 0
            for t in store.data.get("trades", []):
                if t["symbol"] == sym and _d(t.get("buy_date")) and _d(t.get("date")) \
                        and _d(t["buy_date"]) < d <= _d(t["date"]):
                    qty += t["qty"]
            tot += qty * amt
        if tot:
            out[sym] = round(tot, 2)
    return out


def build(store, quotes: dict, today: str | None = None, divs: dict | None = None) -> dict:
    today = today or tax.today()
    td = _d(today)
    # ---- sold (realised)
    sold = []
    for t in store.data.get("trades", []):
        gain = t["st"] + t["lt"] + t["unknown"]
        cost = t.get("cost") or 0
        bd, sd = _d(t.get("buy_date")), _d(t.get("date"))
        days = (sd - bd).days if bd and sd else None
        q = quotes.get(t["symbol"])
        sp = t.get("price") or 0
        after = round((q.price / sp - 1) * 100, 1) if q and sp else None
        sold.append({"symbol": t["symbol"], "qty": t["qty"], "buy_price": t.get("buy_price") or (cost / t["qty"] if t["qty"] else None),
                     "sell_price": sp, "buy_date": t.get("buy_date"), "sell_date": t.get("date") or None,
                     "cost": round(cost, 2), "profit": round(gain, 2),
                     "pct": round(gain / cost * 100, 1) if cost else None, "days": days,
                     "term": "long" if t["lt"] and not t["st"] else "short" if t["st"] and not t["lt"] else
                             "mixed" if t["st"] and t["lt"] else "unknown",
                     "now": q.price if q else None, "since_sale_pct": after,
                     "charges": t.get("charges"), "summary_only": t.get("summary_only", False)})
    sold.sort(key=lambda r: r["sell_date"] or "", reverse=True)
    realised = sum(r["profit"] for r in sold)
    wins = [r for r in sold if r["profit"] > 0]
    losses = [r for r in sold if r["profit"] < 0]
    # per stock (several sells of the same stock add up)
    per = {}
    for r in sold:
        p = per.setdefault(r["symbol"], {"symbol": r["symbol"], "profit": 0.0, "cost": 0.0, "qty": 0.0, "trades": 0})
        p["profit"] += r["profit"]
        p["cost"] += r["cost"]
        p["qty"] += r["qty"]
        p["trades"] += 1
    per_stock = sorted(per.values(), key=lambda p: -p["profit"])
    for p in per_stock:
        p["pct"] = round(p["profit"] / p["cost"] * 100, 1) if p["cost"] else None
        p["profit"] = round(p["profit"], 2)
    # ---- held now (unrealised)
    held = []
    for sym, h in store.holdings.items():
        q = quotes.get(sym)
        price = q.price if q else h["avg"]
        lots = store.lots(sym)
        first = min((l["date"] for l in lots if l.get("date")), default=None)
        cost = h["qty"] * h["avg"]
        val = h["qty"] * price
        held.append({"symbol": sym, "qty": h["qty"], "avg": h["avg"], "price": price, "cost": round(cost, 2),
                     "value": round(val, 2), "profit": round(val - cost, 2),
                     "pct": round((val - cost) / cost * 100, 1) if cost else None, "since": first,
                     "days": (td - _d(first)).days if first and _d(first) else None, "live": bool(q)})
    held.sort(key=lambda r: -r["value"])
    unreal = sum(r["profit"] for r in held)
    cost_now = sum(r["cost"] for r in held)
    value_now = sum(r["value"] for r in held)
    # ---- by financial year
    fy = {}
    for r in sold:
        k = tax.fy_of(r["sell_date"] or "")
        y = fy.setdefault(k, {"fy": k, "profit": 0.0, "trades": 0, "wins": 0, "st": 0.0, "lt": 0.0})
        y["profit"] += r["profit"]
        y["trades"] += 1
        y["wins"] += r["profit"] > 0
    for t in store.data.get("trades", []):
        k = tax.fy_of(t.get("date") or "")
        if k in fy:
            fy[k]["st"] += t["st"] + t["unknown"]
            fy[k]["lt"] += t["lt"]
    years = []
    for k in sorted(fy, key=lambda k: (k == "unknown", k)):
        y = fy[k]
        y["tax"] = tax.tax_estimate(y["st"], y["lt"])["total_tax"] if k != "unknown" else None
        y["profit"] = round(y["profit"], 2)
        years.append(y)
    # ---- timeline: cumulative booked profit by month
    months, run = [], 0.0
    for r in sorted([r for r in sold if r["sell_date"]], key=lambda r: r["sell_date"]):
        run += r["profit"]
        m = r["sell_date"][:7]
        if months and months[-1][0] == m:
            months[-1][1] = round(run, 2)
        else:
            months.append([m, round(run, 2)])
    # ---- yearly return (XIRR): buys out, sells in, today's value in
    flows = []
    for t in store.data.get("trades", []):
        if t.get("summary_only"):
            continue
        bd, sd = _d(t.get("buy_date")), _d(t.get("date"))
        if bd and sd and t.get("cost"):
            flows.append((bd, -t["cost"]))
            flows.append((sd, t["cost"] + t["st"] + t["lt"] + t["unknown"]))
    undated = False
    for sym in store.holdings:
        for l in store.lots(sym):
            if _d(l.get("date")):
                flows.append((_d(l["date"]), -l["qty"] * l["price"]))
            else:
                undated = True            # can't work out a fair yearly return without buy dates
    if undated:
        flows = []
    raw_flows = list(flows)
    if flows and value_now:
        flows.append((td, value_now))
    yearly = xirr(flows) if flows else None
    # ---- insights in plain words
    tips = []
    if sold:
        tips.append(f"You won on {len(wins)} of {len(sold)} sells ({round(len(wins) / len(sold) * 100)}%).")
        wd = [r["days"] for r in wins if r["days"] is not None]
        ld = [r["days"] for r in losses if r["days"] is not None]
        if wd and ld:
            a, b = sum(wd) / len(wd), sum(ld) / len(ld)
            tips.append(f"You held winners about {a:.0f} days and losers about {b:.0f} days before selling."
                        + (" Holding losers longer than winners is a common habit that costs money." if b > a * 1.2 else ""))
        if wins and losses:
            aw = sum(r["profit"] for r in wins) / len(wins)
            al = -sum(r["profit"] for r in losses) / len(losses)
            tips.append(f"An average win made {_r(aw)} and an average loss cost {_r(al)}.")
        early = [r for r in sold if r["since_sale_pct"] is not None and r["since_sale_pct"] > 15 and r["profit"] > 0]
        if early:
            names = ", ".join(r["symbol"].rsplit(".", 1)[0] for r in early[:3])
            tips.append(f"Some stocks rose more than 15% after you sold ({names}). Selling in parts, or a trailing "
                        "stop loss, can keep more of a winner.")
        saved = [r for r in sold if r["since_sale_pct"] is not None and r["since_sale_pct"] < -15]
        if saved:
            names = ", ".join(r["symbol"].rsplit(".", 1)[0] for r in saved[:3])
            tips.append(f"Good exits: {names} fell more than 15% after you sold.")
        lt_share = sum(r["profit"] for r in sold if r["term"] == "long")
        if realised > 0:
            tips.append(f"{round(max(0, lt_share) / realised * 100)}% of your booked profit came from shares held over a year "
                        "(taxed less: 12.5% instead of 20%).")
    if held:
        best = max(held, key=lambda r: r["pct"] or -999)
        worst = min(held, key=lambda r: r["pct"] or 999)
        if best["pct"] is not None:
            tips.append(f"Best stock you hold: {best['symbol'].rsplit('.', 1)[0]} ({best['pct']:+.0f}%). "
                        f"Weakest: {worst['symbol'].rsplit('.', 1)[0]} ({worst['pct']:+.0f}%).")
    dv = dividends(store, divs) if divs else {}
    div_total = round(sum(dv.values()), 2)
    if div_total:
        top = max(dv, key=dv.get)
        tips.append(f"Dividends added about {_r(div_total)} (last 2 years, from ex-dividend dates), most from "
                    f"{top.rsplit('.', 1)[0]} ({_r(dv[top])}). This is counted in your total profit.")
    invested_ever = sum(r["cost"] for r in sold) + cost_now
    total = realised + unreal + div_total
    meta = store.data.get("journey_meta") or {}
    return {
        "meta": meta, "today": today,
        "held": held, "sold": sold, "per_stock": per_stock, "years": years, "timeline": months,
        "totals": {"realised": round(realised, 2), "unrealised": round(unreal, 2), "total": round(total, 2),
                   "dividends": div_total, "dividends_by_stock": dv,
                   "invested_now": round(cost_now, 2), "value_now": round(value_now, 2),
                   "invested_ever": round(invested_ever, 2),
                   "total_pct": round(total / invested_ever * 100, 1) if invested_ever else None,
                   "sells": len(sold), "wins": len(wins), "losses": len(losses),
                   "win_rate": round(len(wins) / len(sold) * 100) if sold else None,
                   "best_sell": max(sold, key=lambda r: r["profit"]) if sold else None,
                   "worst_sell": min(sold, key=lambda r: r["profit"]) if sold else None,
                   "yearly_return": yearly},
        "tips": tips, "flows": raw_flows, "flows_today": td,
    }


def _r(x: float) -> str:
    return f"₹{x:,.0f}" if abs(x) >= 100 else f"₹{x:,.1f}"


async def dividend_data(source, store) -> dict:
    """Ex-dividend dates and amounts for stocks held now and sold (from the events feed)."""
    from . import events
    syms = [x for x in dict.fromkeys(list(store.holdings) + [t["symbol"] for t in store.data.get("trades", [])[-80:]])
            if x.endswith((".NS", ".BO"))]
    try:
        evs = await events.many(source, syms[:40])
    except Exception:  # noqa: BLE001
        return {}
    return {s: ev.get("dividends") or [] for s, ev in evs.items()}
