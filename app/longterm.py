"""Long-term investing: build and keep a portfolio that can grow over years.

1. Long-term picks: about 130 big NSE stocks ranked every day on what has worked over years:
     quality  (profit growth, return on equity, low debt, profit margin)      35%
     value    (price compared with profits: lower P/E is better)             20%
     strength (last 12 months' rise, leaving out the latest month)           30%
     calm     (smaller daily swings)                                          15%
   Stocks in a clear long fall are left out, and at most 3 come from one sector.
2. Portfolio check-up: too much in one stock or sector, too few or too many stocks, weak or
   falling companies, no index fund. Gives a score and a short list of what to trim, keep or add.
3. Portfolio builder: money + risk level -> index fund + quality stocks + trading money, with
   share counts and a monthly SIP split.
4. Rebalance: once a month, what has changed and what to swap.
5. Am I beating the Nifty? Your yearly return vs the same money put in the Nifty on the same days.
6. Tax-smart selling: profits on shares held over a year are taxed 12.5% instead of 20%, and the
   first ₹1.25 lakh of long-term profit a year is tax-free.

The price part (strength + calm) is backtested on the last 4 years; the company numbers can't be
replayed (their past values aren't available), so they are explained, not backtested.
"""
import asyncio
import logging
import math
from datetime import date, datetime, timedelta, timezone

import numpy as np

log = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
EXTRA = """ABB BOSCHLTD HAVELLS POLYCAB DIXON COFORGE MPHASIS PERSISTENT TATAELXSI LUPIN TORNTPHARM ZYDUSLIFE
MANKIND MAXHEALTH ICICIGI ICICIPRULI CHOLAFIN MUTHOOTFIN BAJAJHLDNG HDFCAMC PFC RECLTD CANBK PNB UNIONBANK
IDFCFIRSTB FEDERALBNK AUBANK TATAPOWER ADANIGREEN ADANIPOWER JSWENERGY GAIL IOC BPCL HINDPETRO VEDL NMDC
JINDALSTEL AMBUJACEM SHREECEM INDIGO IRCTC BHEL CUMMINSIND SOLARINDS MARICO DABUR COLPAL BRITANNIA
UNITDSPL INDHOTEL PAGEIND MOTHERSON ASHOKLEY TIINDIA SRF PIIND LODHA GODREJPROP NAUKRI POLICYBZR CDSL
MAZDOCK BHARATFORG CGPOWER ABBOTINDIA ALKEM AUROPHARMA LICI SBICARD TORNTPOWER NHPC""".split()
# Low-price stocks (often called penny stocks): busy, well-known NSE names that usually trade
# under ₹100-150. Only the ones that pass a safety check (making a profit, not deep in debt,
# decent company numbers, not in a long fall) are ever suggested, and only as a small part.
PENNY = """IDEA YESBANK SUZLON IOB UCOBANK CENTRALBK BANKINDIA MAHABANK SJVN IRFC NBCC IRB GMRAIRPORT HFCL
SAIL TRIDENT RTNPOWER JPPOWER RPOWER TTML NLCINDIA IREDA HUDCO ZEEL SOUTHBANK NETWORK18 ALOKINDS
PCJEWELLER IRCON NATIONALUM MMTC HCC EASEMYTRIP ONGC BHEL""".split()
LOW_PRICE = 100              # "low-price" = share price at or under ₹100
LOW_SHARE = {"safe": 0.0, "balanced": 0.05, "aggressive": 0.10}   # most money in low-price stocks
INDEX_ETF = "NIFTYBEES.NS"
WEIGHTS = {"quality": 0.35, "value": 0.20, "strength": 0.30, "calm": 0.15}
SECTOR_CAP = 3
PROFILES = {"safe": (0.70, 0.25, 0.05, 8), "balanced": (0.55, 0.35, 0.10, 10), "aggressive": (0.40, 0.45, 0.15, 12)}
MAX_STOCK = 0.20             # check-up: more than 20% in one stock is a lot
MAX_SECTOR = 0.35
_state: dict = {"day": None, "ranks": None, "bt": None}
_lock = asyncio.Lock()


def twin(sym: str) -> str:
    """A BSE share (INFY.BO) is the same company as its NSE share (INFY.NS): rank them as one.
    BSE number codes (500209.BO) have no NSE name, so they stay as they are."""
    if sym.endswith(".BO") and not sym[:-3].isdigit():
        return sym[:-3] + ".NS"
    return sym


def twins(syms) -> set:
    return {twin(s) for s in syms} | set(syms)


def universe() -> list[str]:
    from . import picks
    return list(dict.fromkeys(picks.UNIVERSE + [s + ".NS" for s in EXTRA + PENNY]))


def _today():
    return datetime.now(IST).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- price factors
def price_factors(closes: list[float]) -> dict | None:
    c = np.array([x for x in closes if x], float)
    if len(c) < 260:
        return None
    mom = c[-22] / c[-253] - 1                 # 12 months, leaving out the last month
    mom6 = c[-1] / c[-127] - 1
    r = np.diff(np.log(c[-253:]))
    vol = float(r.std() * math.sqrt(250))
    s200 = float(c[-200:].mean())
    falling = c[-1] < s200 and mom < -0.2
    return {"mom": float(mom), "mom6": float(mom6), "vol": vol, "above200": bool(c[-1] > s200),
            "falling": bool(falling), "price": float(c[-1])}


def _pct(vals: dict, higher_better=True) -> dict:
    """Rank each value 0..1 against the others (missing values get the middle)."""
    have = {k: v for k, v in vals.items() if v is not None and not (isinstance(v, float) and math.isnan(v))}
    out = {k: 0.5 for k in vals}
    if len(have) < 3:
        return out
    order = sorted(have, key=lambda k: have[k], reverse=not higher_better)
    for i, k in enumerate(order):
        out[k] = i / (len(order) - 1)
    return out


def score_all(data: dict) -> list[dict]:
    """data: {sym: {"px": price_factors, "fund": fundamentals, "sector": str}} -> ranked list."""
    syms = [s for s, d in data.items() if d.get("px")]
    f = {s: data[s].get("fund") or {} for s in syms}
    roe = _pct({s: f[s].get("roe") for s in syms})
    growth = _pct({s: f[s].get("earnings_growth") for s in syms})
    debt = _pct({s: f[s].get("debt_to_equity") for s in syms}, higher_better=False)
    margin = _pct({s: f[s].get("margin") for s in syms})
    ey = _pct({s: (1 / f[s]["pe"]) if f[s].get("pe") and f[s]["pe"] > 0 else -1.0 if f[s].get("pe") else None
               for s in syms})
    mom = _pct({s: data[s]["px"]["mom"] for s in syms})
    mom6 = _pct({s: data[s]["px"]["mom6"] for s in syms})
    calm = _pct({s: data[s]["px"]["vol"] for s in syms}, higher_better=False)
    out = []
    for s in syms:
        q = 0.3 * roe[s] + 0.3 * growth[s] + 0.2 * debt[s] + 0.2 * margin[s]
        st = 0.7 * mom[s] + 0.3 * mom6[s]
        parts = {"quality": q, "value": ey[s], "strength": st, "calm": calm[s]}
        total = sum(WEIGHTS[k] * v for k, v in parts.items())
        px = data[s]["px"]
        why = []
        fd = f[s]
        if fd.get("roe") is not None and roe[s] >= 0.7:
            why.append(f"high return on equity ({fd['roe'] * 100:.0f}%)")
        if fd.get("earnings_growth") is not None and growth[s] >= 0.7:
            why.append(f"profit growing {fd['earnings_growth'] * 100:.0f}%")
        if fd.get("debt_to_equity") is not None and debt[s] >= 0.7:
            why.append("little debt")
        if ey[s] >= 0.7 and fd.get("pe"):
            why.append(f"fair price (P/E {fd['pe']:.0f})")
        if mom[s] >= 0.7:
            why.append(f"strong year ({px['mom'] * 100:+.0f}%)")
        if calm[s] >= 0.7:
            why.append("steady price")
        low = px["price"] <= LOW_PRICE
        profitable = (fd.get("pe") or 0) > 0 or (fd.get("roe") or 0) > 0 or (fd.get("margin") or 0) > 0
        low_ok = bool(low and not px["falling"] and profitable and q >= 0.4 and debt[s] >= 0.2)
        out.append({"symbol": s, "score": round(total, 3), "parts": {k: round(v, 2) for k, v in parts.items()},
                    "sector": data[s].get("sector") or "Other", "price": px["price"], "falling": px["falling"],
                    "why": why[:3], "pe": fd.get("pe"), "low": low, "low_ok": low_ok})
    out.sort(key=lambda r: -r["score"])
    for i, r in enumerate(out):
        r["rank"] = i + 1
        r["pct"] = round(1 - i / max(1, len(out) - 1), 3)
    return out


def select(ranks: list[dict], n: int, exclude: set = frozenset(), cap: int = SECTOR_CAP,
           start_sectors: dict | None = None) -> list[dict]:
    """Top n, skipping falling stocks and low-price stocks that fail the safety check,
    at most `cap` per sector."""
    per = dict(start_sectors or {})
    out = []
    for r in ranks:
        if r["symbol"] in exclude or r["falling"] or (r.get("low") and not r.get("low_ok")):
            continue
        if per.get(r["sector"], 0) >= cap:
            continue
        per[r["sector"]] = per.get(r["sector"], 0) + 1
        out.append(r)
        if len(out) >= n:
            break
    return out


def low_picks(ranks: list[dict], n: int = 6, exclude: set = frozenset()) -> list[dict]:
    """Best low-price stocks (under ₹100) that pass the safety check, at most 2 per sector."""
    return select([r for r in ranks if r.get("low_ok")], n, exclude=exclude, cap=2)


# ---------------------------------------------------------------- backtest of the price part
def backtest(series: dict, nifty_days, top: int = 15, step: int = 21) -> dict | None:
    """Every month, hold the top 15 by strength + calm (equal money in each); compare with the Nifty."""
    from .backtest import _date
    dates = [_date(d[0]) for d in nifty_days if d[1]]
    idx = {d: i for i, d in enumerate(dates)}
    T = len(dates)
    if T < 600 or len(series) < 20:
        return None
    nifty = np.array([d[1] for d in nifty_days if d[1]], float)
    syms = list(series)
    C = np.full((len(syms), T), np.nan)
    for k, s in enumerate(syms):
        for d in series[s]:
            i = idx.get(_date(d[0]))
            if i is not None and d[1]:
                C[k, i] = d[1]
        for i in range(1, T):
            if np.isnan(C[k, i]) and not np.isnan(C[k, i - 1]):
                C[k, i] = C[k, i - 1]
    start = 260
    value, nval, held, curve, ncurve = 1.0, 1.0, [], [1.0], [1.0]
    t = start
    while t + step < T:
        sc = {}
        for k in range(len(syms)):
            w = C[k, :t + 1]
            w = w[~np.isnan(w)]
            pf = price_factors(list(w))
            if pf and not pf["falling"]:
                sc[k] = pf
        if len(sc) < top:
            t += step
            continue
        mom = _pct({k: v["mom"] for k, v in sc.items()})
        calm = _pct({k: v["vol"] for k, v in sc.items()}, higher_better=False)
        pick = sorted(sc, key=lambda k: -(0.65 * mom[k] + 0.35 * calm[k]))[:top]
        turnover = len(set(pick) - set(held)) / top
        rets = [C[k, t + step] / C[k, t] - 1 for k in pick if C[k, t] and not np.isnan(C[k, t + step])]
        value *= 1 + (sum(rets) / len(rets) if rets else 0) - turnover * 0.003
        nval *= nifty[t + step] / nifty[t]
        curve.append(value)
        ncurve.append(nval)
        held = pick
        t += step
    years = (t - start) / 250
    if years < 1:
        return None

    def dd(cv):
        peak, worst = cv[0], 0.0
        for v in cv:
            peak = max(peak, v)
            worst = min(worst, v / peak - 1)
        return worst
    return {"years": round(years, 1), "cagr": round(float(value ** (1 / years) - 1), 4),
            "nifty_cagr": round(float(nval ** (1 / years) - 1), 4), "max_dd": round(float(dd(curve)), 3),
            "nifty_max_dd": round(float(dd(ncurve)), 3), "from": dates[start], "to": dates[t], "top": top,
            "beat": bool(value > nval)}


# ---------------------------------------------------------------- daily refresh
def ranks() -> list[dict] | None:
    return _state["ranks"]


def backtest_report() -> dict | None:
    return _state["bt"]


async def ensure(source, extra: list[str] = ()) -> list[dict] | None:
    if _state["day"] == _today() and _state["ranks"]:
        return _state["ranks"]
    async with _lock:
        if _state["day"] == _today() and _state["ranks"]:
            return _state["ranks"]
        from . import pool, sectors
        syms = list(dict.fromkeys(universe() + [twin(s) for s in extra if s.endswith((".NS", ".BO"))]))
        sem = asyncio.Semaphore(3)
        data, series = {}, {}

        async def one(s):
            async with sem:
                try:
                    days = await pool.daily(source, s)
                except Exception:  # noqa: BLE001
                    return
                px = price_factors([d[1] for d in days])
                if not px:
                    return
                try:
                    fund = await source.fundamentals(s)
                except Exception:  # noqa: BLE001
                    fund = {}
                try:
                    sec = await sectors.sector_of(source, s)
                except Exception:  # noqa: BLE001
                    sec = "Other"
                data[s] = {"px": px, "fund": fund or {}, "sector": sec}
                series[s] = days
        await asyncio.gather(*(one(s) for s in syms))
        if len(data) < 10:
            log.warning("long-term ranks: only %d stocks had data", len(data))
            return _state["ranks"]
        rk = score_all(data)
        try:
            nifty = await pool.daily(source, "^NSEI")
            bt = await asyncio.to_thread(backtest, series, nifty)
        except Exception:  # noqa: BLE001
            log.exception("long-term backtest")
            bt = None
        _state.update(day=_today(), ranks=rk, bt=bt)
        log.info("long-term ranks: %d stocks; backtest %s", len(rk), bt)
        return rk


# ---------------------------------------------------------------- tax-smart selling
def tax_wait(lots: list[dict], price: float, today: str | None = None) -> dict | None:
    """Profit on shares held under a year: how many days until it counts as long-term, and the tax saved."""
    from .tax import CESS, LTCG_RATE, STCG_RATE
    td = datetime.strptime(today or _today(), "%Y-%m-%d").date()
    best = None
    for l in lots:
        if not l.get("date"):
            continue
        bd = datetime.strptime(l["date"][:10], "%Y-%m-%d").date()
        lt_day = date(bd.year + 1, bd.month, min(bd.day, 28)) + timedelta(days=1)
        gain = (price - l["price"]) * l["qty"]
        if gain <= 0 or td >= lt_day:
            continue
        days = (lt_day - td).days
        saved = gain * (STCG_RATE - LTCG_RATE) * (1 + CESS)
        if best is None or days < best["days"]:
            best = {"days": days, "on": lt_day.isoformat(), "gain": round(gain, 2), "saved": round(saved, 2)}
    return best


# ---------------------------------------------------------------- portfolio check-up
def doctor(holdings: dict, prices: dict, lots: dict, rk: list[dict] | None, sector_of: dict,
           today: str | None = None) -> dict:
    """Score 0-100 and a short list of actions."""
    rows = []
    total = 0.0
    for s, h in holdings.items():
        if s.startswith("^"):
            continue
        p = prices.get(s) or h["avg"]
        v = h["qty"] * p
        total += v
        rows.append({"symbol": s, "value": v, "price": p, "avg": h["avg"], "gain_pct": (p / h["avg"] - 1) * 100 if h["avg"] else 0})
    if not rows or total <= 0:
        return {"score": None, "rows": [], "flags": [], "actions": []}
    rmap = {r["symbol"]: r for r in (rk or [])}
    owned = twins(holdings)
    n_ranked = len(rk or [])
    secs: dict[str, float] = {}
    for r in rows:
        r["weight"] = r["value"] / total
        r["sector"] = sector_of.get(r["symbol"], "Other")
        secs[r["sector"]] = secs.get(r["sector"], 0) + r["weight"]
        info = rmap.get(r["symbol"]) or rmap.get(twin(r["symbol"]))
        r["rank"] = info["rank"] if info else None
        r["pct"] = info["pct"] if info else None
        r["falling"] = info["falling"] if info else False
        r["tax"] = tax_wait(lots.get(r["symbol"], []), r["price"], today)
    is_index = {INDEX_ETF, "NIFTYBEES.BO", "SETFNIF50.NS", "SETFNIF50.BO", "UTINIFTETF.NS", "ICICINIFTY.NS",
                "JUNIORBEES.NS", "NIFTYBEES", "590103.BO"}
    index_w = sum(r["weight"] for r in rows if r["symbol"] in is_index)
    from .sectors import GOLD, METALS, fund_group
    funds = {r["symbol"]: g for r in rows if (g := fund_group(r["symbol"]))}
    for s, g in funds.items():
        if s not in is_index:
            next(r for r in rows if r["symbol"] == s)["fund"] = g
    everything = [r for r in rows if r["symbol"] not in is_index]
    stocks = [r for r in everything if not r.get("fund")]      # companies; funds aren't "weak" or "low-price"
    flags, actions = [], []
    score = 100
    for r in sorted(everything, key=lambda r: -r["weight"]):
        if r["weight"] > MAX_STOCK:
            score -= 10
            flags.append(f"{r['weight'] * 100:.0f}% of your money is in {r['symbol'].rsplit('.', 1)[0]} (safer: under 20%)")
            act = {"do": "trim", "symbol": r["symbol"], "to": MAX_STOCK,
                   "text": f"Trim {r['symbol'].rsplit('.', 1)[0]} to about 15–20% of your money"}
            if r["tax"]:
                act["text"] += (f", ideally after {datetime.strptime(r['tax']['on'], '%Y-%m-%d').strftime('%d %b %Y')} "
                                f"(saves about ₹{r['tax']['saved']:,.0f} tax)")
            actions.append(act)
    for sec, w in sorted(secs.items(), key=lambda x: -x[1]):
        if w > MAX_SECTOR and sec != "Other":
            score -= 10
            flags.append(f"{w * 100:.0f}% of your money is in {sec} (safer: under 35%)")
    # Copper, steel, Vedanta, silver and gold often move together, so they are also counted as one
    metal_rows = sorted((r for r in rows if r["sector"] in METALS or r["sector"] == GOLD), key=lambda r: -r["weight"])
    metal_co = sum(r["weight"] for r in metal_rows if r["sector"] in METALS)
    metal_w = sum(r["weight"] for r in metal_rows)
    metals = None
    if metal_w > MAX_SECTOR:
        if metal_co <= MAX_SECTOR and metal_w - metal_co <= MAX_SECTOR:       # not already flagged above
            score -= 10
        need = total * (metal_w / MAX_SECTOR - 1)
        flags[:] = [f for f in flags if not any(f.endswith(f"is in {m} (safer: under 35%)") for m in (*METALS, GOLD))]
        metals = {"weight": metal_w, "companies": metal_co, "gold_silver": metal_w - metal_co,
                  "names": [_name(r["symbol"]) for r in metal_rows[:3]], "need": round(need, -3)}
        flags.append(f"{metal_w * 100:.0f}% of your money is in metals altogether: {metal_co * 100:.0f}% metal companies and "
                     f"{(metal_w - metal_co) * 100:.0f}% gold and silver (safer: under 35%). They often fall together")
    if len(stocks) < 5:
        score -= 15
        flags.append(f"Only {len(stocks)} stock{'s' if len(stocks) != 1 else ''}: one bad result can hurt a lot (aim for 8–15)")
    elif len(stocks) > 25:
        score -= 10
        flags.append(f"{len(stocks)} stocks is a lot to follow; 10–20 good ones are easier and do as well")
    tiny = [r for r in stocks if r["weight"] < 0.02]
    if len(tiny) >= 3:
        score -= 5
        flags.append(f"{len(tiny)} very small holdings (under 2% each) barely move your result")
    weak = [r for r in stocks if (r["pct"] is not None and r["pct"] < 0.3) or r["falling"]]
    for r in weak:
        score -= 6
        why = "in a long fall" if r["falling"] else f"ranks {r['rank']} of {n_ranked} on quality, price and strength"
        flags.append(f"{r['symbol'].rsplit('.', 1)[0]} looks weak ({why})")
    lows = [r for r in stocks if (rmap.get(r["symbol"]) or rmap.get(twin(r["symbol"])) or {}).get("low") or r["price"] <= LOW_PRICE]
    low_w = sum(r["weight"] for r in lows)
    if low_w > 0.10:
        score -= 8
        flags.append(f"{low_w * 100:.0f}% of your money is in low-price stocks (safer: under 10%)")
    for r in lows:
        info = rmap.get(r["symbol"]) or rmap.get(twin(r["symbol"]))
        if info and not info.get("low_ok") and r not in weak:
            score -= 4
            flags.append(f"{r['symbol'].rsplit('.', 1)[0]} is a risky low-price stock (weak company numbers or a long fall)")
            weak.append(r)
    held_secs: dict[str, int] = {m: 99 for m in METALS} if metals else {}      # no more metal stocks for now
    for r in stocks:
        held_secs[r["sector"]] = held_secs.get(r["sector"], 0) + 1
    if rk:
        used: set = set()
        for r in sorted(weak, key=lambda r: r["pct"] if r["pct"] is not None else 0)[:4]:
            alt = next((x for x in rk if x["sector"] == r["sector"] and x["symbol"] not in owned and not x["falling"]
                        and x["symbol"] not in used and not (x.get("low") and not x.get("low_ok"))
                        and x["pct"] >= 0.7), None)
            if alt:
                used.add(alt["symbol"])
            text = f"Review {r['symbol'].rsplit('.', 1)[0]}"
            if alt:
                text += f": a stronger {r['sector']} stock is {alt['symbol'].rsplit('.', 1)[0]} (rank {alt['rank']})"
            if r["tax"]:
                text += f". If you sell, waiting until {datetime.strptime(r['tax']['on'], '%Y-%m-%d').strftime('%d %b')} saves about ₹{r['tax']['saved']:,.0f} tax"
            elif r["gain_pct"] < 0:
                text += ". Selling at a loss can cut tax on your other profits this year"
            actions.append({"do": "review", "symbol": r["symbol"], "alt": alt["symbol"] if alt else None, "text": text})
    if index_w < 0.3:
        score -= 10 if index_w == 0 else 5
        flags.append("No Nifty index fund" if index_w == 0 else f"Only {index_w * 100:.0f}% in a Nifty index fund")
        actions.append({"do": "add", "symbol": INDEX_ETF,
                        "text": "Add a Nifty 50 index fund or ETF (like NIFTYBEES) as a steady base: aim for 40–60% of your money over time"})
    if rk:
        adds = select(rk, 3, exclude=owned, start_sectors=held_secs)
        if adds and (len(stocks) < 12 or weak):
            actions.append({"do": "add", "symbols": [a["symbol"] for a in adds],
                            "text": "Good stocks to add, in sectors you're light on: "
                                    + ", ".join(a["symbol"].rsplit(".", 1)[0] for a in adds)})
    good = [r for r in stocks if r["pct"] is not None and r["pct"] >= 0.7 and r["weight"] <= MAX_STOCK]
    if good:
        actions.append({"do": "keep", "symbols": [r["symbol"] for r in good],
                        "text": "Keep: " + ", ".join(r["symbol"].rsplit(".", 1)[0] for r in good[:6]) + " (rank well)"})
    plan = simple_plan(everything, weak, index_w, actions, n_ranked, metals)
    if low_w > 0.10:
        msg = "Don't put more money into low-price stocks: keep them under 10% of your portfolio."
        plan = [msg] if plan[0].startswith("Nothing") else (plan[:1] + [msg] + plan[1:])[:4]
    return {"score": max(0, min(100, score)), "rows": rows, "flags": flags, "actions": actions, "sectors": secs, "plan": plan,
            "index_weight": index_w, "stocks": len(stocks), "total": total, "metals": metals}


def _name(s: str) -> str:
    return s.rsplit(".", 1)[0]


def _lakh(x: float) -> str:
    return f"₹{x / 1e5:.1f} lakh" if x >= 1e5 else f"₹{x:,.0f}"


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def simple_plan(stocks: list[dict], weak: list[dict], index_w: float, actions: list[dict], n_ranked: int,
                metals: dict | None = None) -> list[str]:
    """At most 4 short steps in plain words, most important first. No selling needed for most of it:
    new money goes where it's needed, which also avoids tax."""
    steps = []
    if index_w < 0.3:
        steps.append("Put your next money into a Nifty 50 index fund (NIFTYBEES) until it's about half of your portfolio.")
    heavy = [r for r in sorted(stocks, key=lambda r: -r["weight"]) if r["weight"] > MAX_STOCK]
    if heavy:
        t = f"Stop buying more {_join([_name(r['symbol']) for r in heavy[:3]])}: too much of your money is already there."
        taxed = next((r for r in heavy if r.get("tax")), None)
        if taxed:
            t += (f" If you want to sell some, wait until {datetime.strptime(taxed['tax']['on'], '%Y-%m-%d').strftime('%d %b %Y')}"
                  f" to save about ₹{taxed['tax']['saved']:,.0f} tax.")
        steps.append(t)
    if metals:
        t = (f"Put new money outside metals for now ({_join(metals['names'])} are your biggest). About {_lakh(metals['need'])} "
             "added elsewhere over the coming months brings metals under 35% without selling.")
        steps.append(t)
    swaps = [a for a in actions if a["do"] == "review" and a.get("alt")]
    if swaps:
        pairs = [f"{_name(a['symbol'])} → {_name(a['alt'])}" for a in swaps[:2]]
        steps.append(f"Slowly swap weak stocks for stronger ones in the same field: {', '.join(pairs)}. "
                     "Sell the weak one when it's in profit, or now if it's at a loss (the loss cuts your tax).")
    elif weak:
        steps.append(f"Keep an eye on {_join([_name(r['symbol']) for r in weak[:3]])}: they look weak. Don't add more money to them.")
    adds = next((a for a in actions if a["do"] == "add" and a.get("symbols")), None)
    if adds:
        steps.append(f"Add new stocks a little each month: {_join([_name(x) for x in adds['symbols']])}.")
    if not steps:
        steps.append("Nothing to change. Keep holding, and add money every month.")
    return steps[:4]


# ---------------------------------------------------------------- portfolio builder
def build_plan(capital: float, risk: str, rk: list[dict], prices: dict, held: set = frozenset(),
               monthly: float = 0.0) -> dict:
    idx_w, stock_w, trade_w, n = PROFILES.get(risk, PROFILES["balanced"])
    picks = select(rk or [], n)
    idx_amt, stock_amt, trade_amt = capital * idx_w, capital * stock_w, capital * trade_w
    low = [r for r in low_picks(rk or [], 3, exclude={p["symbol"] for p in picks})] if LOW_SHARE.get(risk) else []
    low_amt = capital * LOW_SHARE.get(risk, 0) if low else 0.0
    stock_amt -= low_amt
    low_rows = []
    for p in low:
        price = prices.get(p["symbol"]) or p["price"]
        q = int(low_amt / len(low) // price) if price else 0
        low_rows.append({"symbol": p["symbol"], "sector": p["sector"], "price": price, "qty": q, "cost": q * price,
                         "why": p["why"], "rank": p["rank"], "held": p["symbol"] in twins(held)})
    etf = prices.get(INDEX_ETF)
    idx_units = int(idx_amt // etf) if etf else None
    per = stock_amt / max(1, len(picks))
    rows = []
    for p in picks:
        price = prices.get(p["symbol"]) or p["price"]
        q = int(per // price) if price else 0
        rows.append({"symbol": p["symbol"], "sector": p["sector"], "price": price, "qty": q, "cost": q * price,
                     "why": p["why"], "rank": p["rank"], "held": p["symbol"] in twins(held)})
    sip = None
    if monthly:
        sip = {"index": round(monthly * idx_w / (idx_w + stock_w)), "stocks": round(monthly * stock_w / (idx_w + stock_w))}
    return {"risk": risk, "capital": capital, "index": {"symbol": INDEX_ETF, "amount": idx_amt, "units": idx_units, "price": etf},
            "stocks": rows, "stock_amount": stock_amt, "trade_amount": trade_amt, "split": (idx_w, round(stock_amt / capital, 3) if capital else stock_w, trade_w),
            "low": {"amount": low_amt, "stocks": low_rows},
            "sip": sip}


# ---------------------------------------------------------------- you vs the Nifty
def vs_nifty(flows: list, today, value_now: float, nifty_days) -> dict | None:
    """flows: [(date, amount)] buys negative, sells positive (without today's value)."""
    from .journey import xirr
    if not flows or not value_now or not nifty_days:
        return None
    nd = sorted((datetime.fromtimestamp(d[0], IST).date(), d[1]) for d in nifty_days if d[1])
    if not nd:
        return None
    dates = [d for d, _ in nd]

    def nifty_on(d):
        import bisect
        i = bisect.bisect_right(dates, d) - 1
        return nd[max(0, i)][1]
    units = 0.0
    for d, amt in flows:
        units += -amt / nifty_on(d)              # buy Nifty with each buy, sell Nifty with each sale
    n_value = units * nd[-1][1]
    mine = xirr(list(flows) + [(today, value_now)])
    theirs = xirr(list(flows) + [(today, n_value)]) if n_value > 0 else None
    if mine is None or theirs is None:
        return None
    return {"you": mine, "nifty": theirs, "value": value_now, "nifty_value": round(n_value, 2),
            "since": min(d for d, _ in flows).isoformat(), "beat": mine > theirs}


def view(sym: str) -> dict | None:
    """Where one stock stands in the long-term ranking, in plain words (None if it isn't ranked)."""
    rk = _state["ranks"]
    if not rk:
        return None
    r = next((x for x in rk if x["symbol"] == sym), None) or next((x for x in rk if x["symbol"] == twin(sym)), None)
    if not r:
        return None
    word = ("in a long fall: not one to hold for years right now" if r["falling"] else
            "a strong long-term stock" if r["pct"] >= 0.8 else "good for the long term" if r["pct"] >= 0.5 else
            "average for the long term" if r["pct"] >= 0.3 else "weak for the long term")
    return {"rank": r["rank"], "of": len(rk), "pct": r["pct"], "why": r["why"], "falling": r["falling"],
            "word": word, "sector": r["sector"]}
