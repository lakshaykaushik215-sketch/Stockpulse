"""Backtest: replay the "Buy now?" rules on the last 2 years of real prices, day by day, as if
the bot had been running then. Only price data is used, so it works for every stock and can't be
blocked. It answers: how often would its trades have hit the target, how much would they have
made after charges, and what was the worst losing streak?

It also tests each extra rule on its own (market filter, relative strength, market fear) and
only switches a rule on in the live trade finder if it really improved the results.

Relative strength (also used live for every stock): how much a stock beat the Nifty over the
last 3 and 6 months, ranked against ~90 stocks. Leaders tend to keep leading.

What it can't replay: news, analysts, company numbers and delivery %, because their past values
aren't available. Those still count live, on top.
"""
import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone

import numpy as np

log = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
TEST_DAYS = 500               # about 2 years
HOLD = 10                     # trading days before a trade is closed anyway
MAX_PER_DAY = 3
COST = 0.0025                 # charges for buying and selling, about 0.25% in all
RS_CUT = 0.7                  # "strong" = in the top 30% of stocks
_state: dict = {"day": None, "report": None, "rules": {"market": True, "strength": False, "fear": False},
                "rs_dist": None}
_lock = asyncio.Lock()


def _today():
    return datetime.now(IST).strftime("%Y-%m-%d")


def _date(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- indicators (whole arrays)
def _sma(x, n):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        cs = np.cumsum(np.insert(np.nan_to_num(x), 0, 0.0))
        out[n - 1:] = (cs[n:] - cs[:-n]) / n
    return out


def _shift(x, n):
    if n == 0:
        return np.asarray(x, float).copy()
    out = np.full(len(x), np.nan)
    if n < len(x):
        out[n:] = x[:-n]
    return out


def _rsi(c, n=14):
    d = np.diff(c, prepend=c[0])
    up, dn = _sma(np.clip(d, 0, None), n), _sma(np.clip(-d, 0, None), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(dn > 0, 100 - 100 / (1 + up / dn), 100.0)


def _sd(c, n=60):
    """Rolling standard deviation of daily log returns."""
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.diff(np.log(c), prepend=np.nan)
    r = np.nan_to_num(r)
    m, m2 = _sma(r, n), _sma(r * r, n)
    return np.sqrt(np.clip(m2 - m * m, 0, None) * n / (n - 1))


def rs_raw(c, nifty_c):
    """Relative strength: average of 3- and 6-month returns minus the Nifty's."""
    with np.errstate(divide="ignore", invalid="ignore"):
        r63 = c / _shift(c, 63) - 1 - (nifty_c / _shift(nifty_c, 63) - 1)
        r126 = c / _shift(c, 126) - 1 - (nifty_c / _shift(nifty_c, 126) - 1)
    return (r63 + r126) / 2


def market_ok(n):
    """Same as the live market mood: not 'falling'."""
    s20, s50 = _sma(n, 20), _sma(n, 50)
    r5, r20 = n / _shift(n, 5) - 1, n / _shift(n, 20) - 1
    score = np.where(n > s50, 1, -1) + np.where(r20 > 0.01, 1, np.where(r20 < -0.01, -1, 0))
    score = score - ((n < s20) & (r5 < -0.02))
    return score > -2


def fear_high(v):
    """India VIX in the top 20% of its last year, or up 20%+ in 5 days."""
    out = np.zeros(len(v), bool)
    for i in range(250, len(v)):
        w = v[i - 250:i]
        w = w[~np.isnan(w)]
        if len(w) > 100 and not np.isnan(v[i]):
            out[i] = v[i] >= np.quantile(w, 0.8) or (not np.isnan(v[i - 5]) and v[i] / v[i - 5] > 1.2)
    return out


# ---------------------------------------------------------------- the replay
def _matrix(series: dict, nifty_days, vix_days):
    dates = [_date(d[0]) for d in nifty_days if d[1]]
    idx = {d: i for i, d in enumerate(dates)}
    T = len(dates)
    nifty = np.array([d[1] for d in nifty_days if d[1]], float)
    syms = list(series)
    C = np.full((len(syms), T), np.nan)
    for k, s in enumerate(syms):
        for d in series[s]:
            i = idx.get(_date(d[0]))
            if i is not None and d[1]:
                C[k, i] = d[1]
    for k in range(len(syms)):                  # carry the last price over a missing day
        row = C[k]
        for i in range(1, T):
            if np.isnan(row[i]) and not np.isnan(row[i - 1]):
                row[i] = row[i - 1]
    V = np.full(T, np.nan)
    if vix_days:
        for d in vix_days:
            i = idx.get(_date(d[0]))
            if i is not None and d[1]:
                V[i] = d[1]
    return syms, dates, nifty, C, V


def run(series: dict, nifty_days, vix_days=None) -> dict:
    syms, dates, nifty, C, V = _matrix(series, nifty_days, vix_days)
    S, T = C.shape
    if S < 10 or T < 400:
        return {"ok": False, "reason": "not enough price history"}
    start = max(260, T - TEST_DAYS - HOLD)
    mk = market_ok(nifty)
    fear = fear_high(V) if np.isfinite(V).sum() > 300 else np.zeros(T, bool)
    have_fear = bool(np.isfinite(V).sum() > 300)
    feats = []
    RS = np.full((S, T), np.nan)
    for k in range(S):
        c = C[k]
        s50, s200 = _sma(c, 50), _sma(c, 200)
        r5 = c / _shift(c, 5) - 1
        up = sum((_shift(c, j) > _shift(c, j + 1)).astype(int) for j in range(5))
        down_trend = (s50 < s200) & (c < s50)
        base = (~down_trend) & (r5 > 0) & (up >= 3) & (_rsi(c) < 72) & np.isfinite(s200)
        sd = _sd(c)
        feats.append((base, r5 / np.maximum(sd, 1e-4), sd))
        RS[k] = rs_raw(c, nifty)
    with np.errstate(invalid="ignore"):
        pct = np.full((S, T), np.nan)
        for t in range(T):
            col = RS[:, t]
            ok = np.isfinite(col)
            if ok.sum() >= 10:
                order = col[ok].argsort().argsort()
                pct[ok, t] = order / (ok.sum() - 1)

    variants = {"basic": dict(market=False, strength=False, fear=False),
                "market": dict(market=True, strength=False, fear=False),
                "market+strength": dict(market=True, strength=True, fear=False)}
    if have_fear:
        variants["market+fear"] = dict(market=True, strength=False, fear=True)
        variants["market+strength+fear"] = dict(market=True, strength=True, fear=True)
    results = {name: _simulate(C, feats, pct, mk, fear, start, T, market=v["market"], strength=v["strength"],
                               fear_on=v["fear"]) for name, v in variants.items()}
    results["any stock, any day"] = _simulate(C, feats, pct, mk, fear, start, T, everything=True)

    # switch a rule on only if it clearly helps (more profit per trade, enough trades)
    def better(a, b):
        return a["trades"] >= 30 and a["avg"] > b["avg"] + 0.0005
    rules = {"market": better(results["market"], results["basic"]) or results["market"]["avg"] >= results["basic"]["avg"]}
    cur = "market" if rules["market"] else "basic"
    rules["strength"] = better(results["market+strength"], results["market"])
    if rules["strength"]:
        cur = "market+strength"
    rules["fear"] = False
    if have_fear:
        f = "market+strength+fear" if rules["strength"] else "market+fear"
        rules["fear"] = better(results[f], results[cur])
        if rules["fear"]:
            cur = f
    last = pct[:, -1]
    return {"ok": True, "report": {"day": _today(), "stocks": S, "from": dates[start], "to": dates[-1],
                                   "variants": results, "chosen": cur, "rules": rules, "have_fear": have_fear},
            "rs_dist": np.sort(RS[np.isfinite(RS[:, -1]), -1]).tolist(),
            "rs_now": {s: (None if np.isnan(last[k]) else round(float(last[k]), 3)) for k, s in enumerate(syms)}}


def _simulate(C, feats, pct, mk, fear, start, T, market=True, strength=False, fear_on=False,
              everything=False) -> dict:
    S = C.shape[0]
    busy = np.zeros(S, int)
    pnl, rs_, streak, worst, hit_t, hit_s = [], [], 0, 0, 0, 0
    for t in range(start, T - HOLD):
        if not everything:
            if market and not mk[t]:
                continue
            if fear_on and fear[t]:
                continue
        cands = []
        for k in range(S):
            if busy[k] > t or np.isnan(C[k, t]):
                continue
            base, pre, sd = feats[k]
            if not everything:
                if not base[t]:
                    continue
                if strength and not (pct[k, t] >= RS_CUT):
                    continue
            cands.append((0.0 if everything else pre[t], k))
        if everything:
            step = max(1, len(cands) // 5)
            cands = cands[::step][:5] if t % 5 == 0 else []
        else:
            cands.sort(key=lambda x: -x[0])
            cands = cands[:MAX_PER_DAY]
        for _, k in cands:
            p0 = C[k, t]
            sd = feats[k][2][t]
            risk = p0 * min(0.08, max(0.02, 2 * (sd if np.isfinite(sd) else 0.015)))
            stop, target = p0 - risk, p0 + 2 * risk
            exit_i, res = t + HOLD, None
            for j in range(t + 1, t + HOLD + 1):
                p = C[k, j]
                if np.isnan(p):
                    continue
                if p <= stop:
                    exit_i, res = j, "stop"
                    break
                if p >= target:
                    exit_i, res = j, "target"
                    break
            p1 = C[k, exit_i]
            r = p1 / p0 - 1 - COST
            pnl.append(r)
            rs_.append((p1 - p0) / risk)
            hit_t += res == "target"
            hit_s += res == "stop"
            busy[k] = exit_i + 1
            if r < 0:
                streak += 1
                worst = max(worst, streak)
            else:
                streak = 0
    n = len(pnl)
    if not n:
        return {"trades": 0, "win": 0, "avg": 0, "avg_r": 0, "target": 0, "stop": 0, "worst_streak": 0,
                "pf": 0, "total": 0}
    a = np.array(pnl)
    gains, losses = a[a > 0].sum(), -a[a < 0].sum()
    return {"trades": n, "win": round(float((a > 0).mean()), 3), "avg": round(float(a.mean()), 4),
            "avg_r": round(float(np.mean(rs_)), 2), "target": round(hit_t / n, 3), "stop": round(hit_s / n, 3),
            "worst_streak": worst, "pf": round(float(gains / losses), 2) if losses else 99.0,
            "total": round(float(a.sum()), 3)}


# ---------------------------------------------------------------- live use
def rules() -> dict:
    return _state["rules"]


def report() -> dict | None:
    return _state["report"]


def strength(days, nifty_days) -> dict | None:
    """Relative strength of any stock, ranked against the ~90 tested stocks (0 = weakest, 1 = strongest)."""
    dist = _state["rs_dist"]
    if not dist or len(days) < 130 or len(nifty_days) < 130:
        return None
    nmap = {_date(d[0]): d[1] for d in nifty_days if d[1]}
    pairs = [(d[1], nmap.get(_date(d[0]))) for d in days if d[1]]
    pairs = [(a, b) for a, b in pairs if b]
    if len(pairs) < 130:
        return None
    c = np.array([a for a, _ in pairs], float)
    n = np.array([b for _, b in pairs], float)
    raw = float(rs_raw(c, n)[-1])
    if math.isnan(raw):
        return None
    rank = float(np.searchsorted(dist, raw) / max(1, len(dist)))
    r63 = float(c[-1] / c[-64] - 1 - (n[-1] / n[-64] - 1))
    return {"raw": round(raw, 4), "rank": round(rank, 3), "vs_nifty_3m": round(r63 * 100, 1),
            "word": "a leader" if rank >= 0.8 else "strong" if rank >= RS_CUT else
            "weak" if rank <= 0.2 else "average"}


async def ensure(source, symbols: list[str]) -> dict | None:
    if _state["day"] == _today() and _state["report"]:
        return _state["report"]
    async with _lock:
        if _state["day"] == _today() and _state["report"]:
            return _state["report"]
        from . import pool
        nifty = await pool.daily(source, "^NSEI")
        try:
            vix = await pool.daily(source, "^INDIAVIX")
        except Exception:  # noqa: BLE001
            vix = []
        series = {}
        for s in symbols[:pool.MAX_STOCKS]:
            d = await pool.daily(source, s)
            if len(d) >= 300:
                series[s] = d
        res = await asyncio.to_thread(run, series, nifty, vix)
        if not res.get("ok"):
            log.warning("backtest: %s", res.get("reason"))
            return None
        _state.update(day=_today(), report=res["report"], rules=res["report"]["rules"], rs_dist=res["rs_dist"])
        ch = res["report"]["variants"][res["report"]["chosen"]]
        log.info("backtest %s: %d trades, win %.0f%%, avg %+.2f%% per trade", res["report"]["chosen"],
                 ch["trades"], ch["win"] * 100, ch["avg"] * 100)
        return res["report"]
