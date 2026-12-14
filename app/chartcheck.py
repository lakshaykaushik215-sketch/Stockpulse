"""Chart check: before any advice, pull the facts from the stock's own price chart and test the
advice against them, so nothing is said that the chart doesn't back up.

It works like a lookup step (retrieval) before the answer:
  1. Retrieve: support and resistance levels (where the price turned before, with dates),
     moving averages, 52-week and all-time highs and lows, volume, recent returns.
  2. Check: is the AI team's direction and the "can go up to" target in line with the chart?
     Is there a resistance level in the way? Where would a sensible stop loss sit?
  3. Every statement carries where it came from (which days on the chart), so it can be checked.
No language model is needed, so nothing can be made up. When Claude is switched on, it gets
these facts as its source material.
"""
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def _day(ts) -> str:
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %Y")


def _r(x) -> str:
    return f"₹{x:,.0f}" if x >= 100 else f"₹{x:,.1f}"


def _sma(c, n):
    return sum(c[-n:]) / n if len(c) >= n else None


def _swings(ts, c, look=250, k=5):
    """Turning points of the last `look` days: (kind, price, ts)."""
    start = max(k, len(c) - look)
    out = []
    for i in range(start, len(c) - k):
        seg = c[i - k:i + k + 1]
        if c[i] == min(seg):
            out.append(("low", c[i], ts[i]))
        elif c[i] == max(seg):
            out.append(("high", c[i], ts[i]))
    return out


def _levels(points, tol=0.015):
    """Group turning points that are within 1.5% of each other into levels: [(price, touches, last_ts, dates)]."""
    pts = sorted(points, key=lambda p: p[1])
    groups = []
    for p in pts:
        if groups and abs(p[1] / groups[-1][-1][1] - 1) <= tol:
            groups[-1].append(p)
        else:
            groups.append([p])
    out = []
    for g in groups:
        price = sum(x[1] for x in g) / len(g)
        out.append((price, len(g), max(x[2] for x in g), sorted(x[2] for x in g)))
    return out


def check(days: list, price: float, verdict: str | None = None, outlook: dict | None = None,
          ai: dict | None = None) -> dict | None:
    """days: [(ts, close, volume)] daily. Returns facts (each with a source), checks and levels."""
    days = [d for d in days if d[1]]
    if len(days) < 60 or not price:
        return None
    ts = [d[0] for d in days]
    c = [d[1] for d in days]
    v = [d[2] or 0 for d in days]
    facts, checks = [], []

    # 1. support and resistance from turning points
    sw = _swings(ts, c)
    lv = _levels(sw)
    sup = [l for l in lv if l[0] < price * 0.995]
    res = [l for l in lv if l[0] > price * 1.005]
    support = max(sup, key=lambda l: (l[0], l[1])) if sup else None
    strong_sup = max([l for l in sup if l[1] >= 2], key=lambda l: l[0], default=None)
    resistance = min(res, key=lambda l: l[0]) if res else None
    strong_res = min([l for l in res if l[1] >= 2], key=lambda l: l[0], default=None)
    for name, l in (("Support", strong_sup or support), ("Resistance", strong_res or resistance)):
        if l:
            when = ", ".join(_day(t) for t in l[3][-3:])
            facts.append({"text": f"{name} near {_r(l[0])} ({(l[0] / price - 1) * 100:+.1f}%): the price turned "
                                  f"{'up' if name == 'Support' else 'down'} here {l[1]} time{'s' if l[1] > 1 else ''}",
                          "source": f"chart turning points on {when}"})

    # 2. trend from moving averages
    s20, s50, s200 = _sma(c, 20), _sma(c, 50), _sma(c, 200)
    above = [n for n, s in (("20", s20), ("50", s50), ("200", s200)) if s and price > s]
    below = [n for n, s in (("20", s20), ("50", s50), ("200", s200)) if s and price <= s]
    trend = "up" if s50 and s200 and s50 > s200 and price > s50 else \
        "down" if s50 and s200 and s50 < s200 and price < s50 else "mixed"
    avg_txt = ", ".join(f"{n}-day {_r(s)}" for n, s in (("20", s20), ("50", s50), ("200", s200)) if s)
    facts.append({"text": f"Trend {trend}: price is above its {', '.join(above) or 'none'}"
                          + (f" and below its {', '.join(below)}" if below else "") + "-day averages",
                  "source": f"averages of daily closes up to {_day(ts[-1])} ({avg_txt})"})

    # 3. highs and lows
    y = c[-250:]
    yts = ts[-250:]
    hi_i, lo_i = max(range(len(y)), key=lambda i: y[i]), min(range(len(y)), key=lambda i: y[i])
    facts.append({"text": f"52-week high {_r(y[hi_i])} ({(y[hi_i] / price - 1) * 100:+.1f}%), low {_r(y[lo_i])} "
                          f"({(y[lo_i] / price - 1) * 100:+.1f}%)",
                  "source": f"closes on {_day(yts[hi_i])} and {_day(yts[lo_i])}"})
    ath_i = max(range(len(c)), key=lambda i: c[i])
    if c[ath_i] > y[hi_i] * 1.001:
        facts.append({"text": f"Highest close in the chart's {len(c) // 250 or 1} years: {_r(c[ath_i])}",
                      "source": f"close on {_day(ts[ath_i])}"})

    # 4. recent moves and volume
    r5 = c[-1] / c[-6] - 1
    r21 = c[-1] / c[-22] - 1 if len(c) > 22 else None
    up_days = sum(1 for i in range(-5, 0) if c[i] > c[i - 1])
    facts.append({"text": f"Last 5 days {r5 * 100:+.1f}% ({up_days} of 5 up)"
                          + (f", last month {r21 * 100:+.1f}%" if r21 is not None else ""),
                  "source": f"closes {_day(ts[-6])} to {_day(ts[-1])}"})
    if sum(v[-50:]):
        v5, v50 = sum(v[-5:]) / 5, sum(v[-50:]) / 50
        upv = [v[i] for i in range(-20, 0) if c[i] > c[i - 1]]
        dnv = [v[i] for i in range(-20, 0) if c[i] <= c[i - 1]]
        acc = (sum(upv) / len(upv)) / (sum(dnv) / len(dnv)) if upv and dnv and sum(dnv) else None
        facts.append({"text": f"Volume {'higher than usual' if v5 > v50 * 1.15 else 'lower than usual' if v5 < v50 * 0.85 else 'about normal'} "
                              f"({v5 / v50:.1f}× the 50-day average)"
                              + (f"; on up days it traded {acc:.1f}× the volume of down days"
                                 + (" (buyers stronger)" if acc > 1.15 else " (sellers stronger)" if acc < 0.87 else "")
                                 if acc else ""),
                      "source": f"daily volumes up to {_day(ts[-1])}"})

    # 4b. weekly levels: the same turning points on a weekly chart are slower but stronger
    weekly = _weekly(ts, c)
    w_sup = w_res = None
    if len(weekly[1]) >= 30:
        wl = _levels(_swings(weekly[0], weekly[1], look=104, k=2), tol=0.025)
        ws = [l for l in wl if l[0] < price * 0.99]
        wr = [l for l in wl if l[0] > price * 1.01]
        w_sup = max(ws, key=lambda l: l[0]) if ws else None
        w_res = min(wr, key=lambda l: l[0]) if wr else None
        txt = []
        if w_sup:
            txt.append(f"support {_r(w_sup[0])} ({(w_sup[0] / price - 1) * 100:+.1f}%)")
        if w_res:
            txt.append(f"resistance {_r(w_res[0])} ({(w_res[0] / price - 1) * 100:+.1f}%)")
        if txt:
            facts.append({"text": "Weekly chart: " + ", ".join(txt),
                          "source": "weekly turning points of the last 2 years"})

    # 4c. breakout or breakdown today: real ones come with clearly higher volume
    breakout = None
    if len(c) > 25 and sum(v[-21:-1]):
        prev_hi, prev_lo = max(c[-21:-1]), min(c[-21:-1])
        vx = v[-1] / (sum(v[-21:-1]) / 20)
        if c[-1] > prev_hi * 1.003 or c[-1] < prev_lo * 0.997:
            up = c[-1] > prev_hi
            breakout = {"dir": "up" if up else "down", "real": vx >= 1.5, "vol": round(vx, 1),
                        "level": round(prev_hi if up else prev_lo, 2)}
            word = "Broke above its 20-day high" if up else "Broke below its 20-day low"
            facts.append({"text": f"{word} ({_r(breakout['level'])}) on {vx:.1f}× usual volume: "
                                  + ("a real move, many traders took part" if vx >= 1.5 else
                                     "weak volume, such moves often fail and come back"),
                          "source": f"close and volume on {_day(ts[-1])} vs the 20 days before"})
            checks.append({"ok": vx >= 1.5, "text": ("Breakout backed by volume" if vx >= 1.5 else
                                                     "Breakout without volume: could be a fake move") if up else
                           ("Breakdown backed by heavy selling" if vx >= 1.5 else
                            "Breakdown on light volume: may bounce back")})

    # 5. checks: does the advice fit the chart?
    block = strong_res or resistance
    lean = None
    if ai and ai.get("call_prob") is not None:
        d = ai["call_prob"] - ai.get("up_rate", 0.5)
        lean = "up" if d >= 0.02 else "down" if d <= -0.02 else None
    if lean == "up" and trend == "down":
        checks.append({"ok": False, "text": "The AI team leans up, but the chart trend is down: treat the AI call with care"})
    elif lean == "down" and trend == "up":
        checks.append({"ok": False, "text": "The AI team leans down, but the chart trend is up: a dip, not a clear sell signal"})
    elif lean:
        checks.append({"ok": True, "text": f"The AI team's direction ({lean}) matches the chart trend"})
    if verdict == "BUY" and trend == "down":
        checks.append({"ok": False, "text": "Advice says BUY but the chart trend is down: wait for it to get back above "
                                            f"its 50-day average ({_r(s50)})" if s50 else "Advice says BUY against a down trend"})
    if verdict == "SELL" and trend == "up":
        checks.append({"ok": False, "text": "Advice says SELL but the chart trend is still up: not urgent"})
    target = outlook.get("up_to") if outlook else None
    if target and block and block[0] < target[0] * 0.99:
        checks.append({"ok": False, "text": f"To reach {_r(target[0])} it first has to get past resistance near {_r(block[0])}"})
    elif target:
        checks.append({"ok": True, "text": f"No resistance on the chart before {_r(target[0])}"})
    # the AI team's own expected move (what the three models' calls returned on past tests)
    if ai and ai.get("calib_ret") is not None and ai.get("horizon"):
        aim = price * (1 + ai["calib_ret"] / 100)           # calib_ret is in percent
        hz = ai["horizon"]
        facts.append({"text": f"AI team (RNN+LSTM+GRU) expects about {ai['calib_ret']:+.1f}% in {hz} trading days, "
                              f"so around {_r(aim)}",
                      "source": "average result of the same kind of call on past test data"})
        if aim > price and block and block[0] < aim:
            checks.append({"ok": False, "text": f"AI team's aim ({_r(aim)}) is above resistance at {_r(block[0])}: "
                                                "it may stall there first"})
        elif aim > price:
            checks.append({"ok": True, "text": f"AI team's aim ({_r(aim)}) has no resistance in the way"})
        sb = strong_sup or support
        if aim < price and sb and sb[0] > aim:
            checks.append({"ok": True, "text": f"AI team sees a dip to {_r(aim)}, but support near {_r(sb[0])} may hold it"})
    wk = outlook.get("week") if outlook else None
    if wk and wk[1] > y[hi_i] * 1.002:
        checks.append({"ok": False, "text": f"The top of next week's range ({_r(wk[1])}) would be a new 52-week high: possible, but needs strength"})
    # chart-based stop loss: just under the nearest real support, if it isn't too far
    stop = None
    base = strong_sup or support
    if base and base[0] >= price * 0.9:
        stop = round(base[0] * 0.99, 2)
        checks.append({"ok": True, "text": f"Sensible stop loss: just under support, about {_r(stop)} "
                                           f"({(stop / price - 1) * 100:+.1f}%)"})
    agree = sum(1 for x in checks if x["ok"])
    against = sum(1 for x in checks if not x["ok"])
    return {"facts": facts, "checks": checks, "trend": trend, "stop": stop,
            "support": round((strong_sup or support)[0], 2) if (strong_sup or support) else None,
            "resistance": round((strong_res or resistance)[0], 2) if (strong_res or resistance) else None,
            "agree": agree, "against": against, "as_of": _day(ts[-1]),
            "w_support": round(w_sup[0], 2) if w_sup else None,
            "w_resistance": round(w_res[0], 2) if w_res else None, "breakout": breakout}


def _weekly(ts, c):
    """Last close of each week."""
    wts, wc, last = [], [], None
    for t, x in zip(ts, c):
        wk = datetime.fromtimestamp(t, IST).isocalendar()[:2]
        if wk == last:
            wts[-1], wc[-1] = t, x
        else:
            wts.append(t)
            wc.append(x)
            last = wk
    return wts, wc


def short_lines(cc: dict, n=3) -> list[str]:
    """The few lines for the simple answer."""
    out = []
    if cc.get("support"):
        out.append(f"Support {_r(cc['support'])}")
    if cc.get("resistance"):
        out.append(f"resistance {_r(cc['resistance'])}")
    head = f"📚 Chart check ({cc['trend']} trend" + ("; " + ", ".join(out) if out else "") + ")"
    lines = [head]
    for x in cc["checks"][:n]:
        lines.append(("✅ " if x["ok"] else "⚠️ ") + x["text"])
    return lines
