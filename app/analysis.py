"""Buy / hold / sell view for a stock.

Combines independent signals into one score:
  1. Analysts: Yahoo's consensus rating and average target price
  2. Price trend: 50/200-day averages, RSI, 3-month return, distance from the 52-week high/low
  3. News mood: tone of the last few days of headlines (simple keyword scoring)
  4. AI models: RNN / LSTM / GRU tested on the stock's own past prices; the best one votes,
     only if it beat a no-skill guess (app/ml.py)
  5. Claude: reads all of the above plus the headlines and gives its own view (app/llm.py),
     when ANTHROPIC_API_KEY is set

This is a data summary to help you decide, not financial advice.
"""
import asyncio
import re
import time

from . import llm, ml
from .news import news_for

POS = ["surge", "surges", "soar", "jump", "jumps", "rally", "rallies", "gains", "rises", "climbs", "beats",
       "record high", "all-time high", "52-week high", "upgrade", "upgrades", "outperform", "buy rating",
       "target raised", "raises target", "hikes target", "strong", "profit rises", "profit jumps", "growth",
       "order win", "wins order", "bags order", "contract", "approval", "approves", "dividend", "bonus",
       "buyback", "expansion", "partnership", "acquires", "robust", "bullish", "upbeat", "beat estimates"]
NEG = ["fall", "falls", "plunge", "plunges", "slump", "slumps", "drop", "drops", "declines", "tumbles", "sinks",
       "crash", "downgrade", "downgrades", "underperform", "sell rating", "target cut", "cuts target", "misses",
       "loss", "losses", "profit falls", "profit drops", "weak", "probe", "raid", "penalty", "fine", "fraud",
       "lawsuit", "resigns", "default", "pledge", "52-week low", "bearish", "concern", "warning", "ban",
       "slowdown", "miss estimates", "outflow", "selloff", "sell-off"]
_cache: dict[str, tuple[float, dict]] = {}


def _sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


def _rsi(vals, n=14):
    if len(vals) <= n:
        return None
    gains = losses = 0.0
    for a, b in zip(vals[-n - 1:-1], vals[-n:]):
        d = b - a
        gains += max(d, 0)
        losses += max(-d, 0)
    if losses == 0:
        return 100.0
    rs = (gains / n) / (losses / n)
    return 100 - 100 / (1 + rs)


def news_mood(items: list[dict], sym: str | None = None, name: str = "") -> tuple[float, list[dict]]:
    """Return (score -1..1, headlines with their tone). With a symbol, only headlines really about
    that company count, and business events (results, orders, regulator…) weigh more than price words."""
    if sym:
        from . import newsfilter
        kept, _ = newsfilter.filter_items(items, sym, name)
        scored = [it | {"tone": it["effect"]} for it in kept]
        if not scored:
            return 0.0, []
        w = [min(3.0, max(0.5, it["strength"])) if it["effect"] else 0.5 for it in scored]
        return sum(it["tone"] * x for it, x in zip(scored, w)) / sum(w), scored
    scored = []
    for it in items:
        t = " " + it["title"].lower() + " "
        p = sum(1 for w in POS if re.search(r"\b" + re.escape(w) + r"\b", t))
        n = sum(1 for w in NEG if re.search(r"\b" + re.escape(w) + r"\b", t))
        tone = (p > n) - (n > p)
        scored.append(it | {"tone": tone})
    if not scored:
        return 0.0, []
    return sum(s["tone"] for s in scored) / len(scored), scored


CLAUDE_POINTS = {"BUY": 2.0, "HOLD": 0.0, "SELL": -2.0}
CONF_WEIGHT = {"high": 1.0, "medium": 0.75, "low": 0.5}


async def analyse(source, quote, holding: dict | None = None, deep: bool = False) -> dict:
    """deep=True also trains the AI models for this stock if needed and asks Claude
    (slower, used when someone asks about one stock). Otherwise cached results are used."""
    sym = quote.symbol
    hit = _cache.get(sym)
    if hit and time.time() - hit[0] < 900:
        base = hit[1]
    else:
        hist, fund, news = await asyncio.gather(source.history(sym), source.fundamentals(sym),
                                                news_for(sym, quote.name, 10))
        base = {"hist": [c for _, c in hist], "fund": fund or {}, "news": news}
        _cache[sym] = (time.time(), base)

    price = quote.price
    closes = base["hist"] + ([price] if price else [])
    fund, reasons, score = base["fund"], [], 0.0
    parts = {"analysts": 0.0, "trend": 0.0, "news": 0.0}

    # 1. Analysts
    rm, tgt, n_an = fund.get("rec_mean"), fund.get("target"), fund.get("analysts") or 0
    if rm and n_an:
        a = 2 if rm <= 2 else 1 if rm <= 2.5 else -2 if rm >= 3.5 else -1 if rm >= 3 else 0
        parts["analysts"] += a
        word = {2: "Strong buy", 1: "Buy", 0: "Hold", -1: "Underperform", -2: "Sell"}[a]
        reasons.append(f"Analysts ({n_an}): {word} on average ({rm:.1f} on a 1 to 5 scale)")
    if tgt and price:
        up = (tgt / price - 1) * 100
        parts["analysts"] += 1 if up > 15 else -1 if up < 0 else 0
        reasons.append(f"Average target ₹{tgt:,.0f}, {up:+.1f}% from here")

    # 2. Price trend
    s50, s200, rsi = _sma(closes, 50), _sma(closes, 200), _rsi(closes)
    if s50:
        above = price > s50
        parts["trend"] += 1 if above else -1
        reasons.append(f"Price is {'above' if above else 'below'} its 50-day average (₹{s50:,.0f})")
    if s50 and s200:
        golden = s50 > s200
        parts["trend"] += 1 if golden else -1
        reasons.append("Long-term trend is " + ("up (50-day above 200-day average)" if golden
                                               else "down (50-day below 200-day average)"))
    if rsi is not None:
        if rsi >= 70:
            parts["trend"] -= 1
            reasons.append(f"RSI {rsi:.0f}: overbought, a pullback is common from here")
        elif rsi <= 30:
            parts["trend"] += 1
            reasons.append(f"RSI {rsi:.0f}: oversold, often near a short-term bottom")
        else:
            reasons.append(f"RSI {rsi:.0f}: neutral")
    if len(closes) > 63:
        r3 = (price / closes[-64] - 1) * 100
        parts["trend"] += 0.5 if r3 > 0 else -0.5
        reasons.append(f"3-month return {r3:+.1f}%")
    hi, lo = fund.get("high52") or (max(closes) if closes else None), fund.get("low52") or (min(closes) if closes else None)
    if hi and lo and hi > lo:
        pos = (price - lo) / (hi - lo) * 100
        reasons.append(f"52-week range ₹{lo:,.0f} to ₹{hi:,.0f} (now {pos:.0f}% of the way up)")

    # 3. News mood
    mood, scored = news_mood(base["news"], sym, quote.name)
    if scored:
        parts["news"] = 1 if mood > 0.25 else -1 if mood < -0.25 else 0
        good = sum(1 for s in scored if s["tone"] > 0)
        bad = sum(1 for s in scored if s["tone"] < 0)
        reasons.append(f"News last few days (only headlines about this company): {good} good, {bad} bad, "
                       f"{len(scored) - good - bad} just information")

    # 3b. Market and sector mood, delivery %, company numbers, the tree model's setup score
    ex = await _extras(source, sym, fund, holding)
    for k in ("market", "strength", "quality", "delivery", "setup"):
        parts[k] = ex["parts"].get(k, 0.0)
    reasons.extend(ex["reasons"])

    def to_verdict(sc):
        return "BUY" if sc >= 3 else "SELL" if sc <= -2 else "HOLD"

    formula_score = sum(parts.values())
    formula = {"score": round(formula_score, 1), "verdict": to_verdict(formula_score), "reasons": list(reasons)}

    # 4. AI time-series models
    from . import pool
    ai = None
    try:
        ai = await pool.view_for(source, sym)       # team AI (trained on many stocks), works for every stock
    except Exception:  # noqa: BLE001
        ai = None
    if ai is None:
        ai = ml.cached(sym)
    if deep and ai is None:
        try:
            ai = await ml.run_for(source, sym)
        except Exception:  # noqa: BLE001
            ai = None
    parts["ai"] = ml.vote(ai)
    ai_lines = ml.explain(ai)

    # 4b. Chart check: pull the facts from the chart first, so the advice (and Claude, if on) is grounded on them
    from . import chartcheck
    try:
        days = await pool.daily(source, sym)
    except Exception:  # noqa: BLE001
        days = []
    chart_pre = chartcheck.check(days, price, ai=ai) if days else None
    if chart_pre:
        formula["reasons"] = formula["reasons"] + [f"[chart] {f['text']} (source: {f['source']})"
                                                   for f in chart_pre["facts"]]

    # 5. Claude
    claude = llm.cached(sym)
    if deep and claude is None and llm.enabled():
        claude = await llm.claude_view(sym, quote.name, quote, formula, ai, base["news"])
    parts["claude"] = 0.0
    if claude and not claude.get("error"):
        parts["claude"] = CLAUDE_POINTS[claude["verdict"]] * CONF_WEIGHT.get(claude["confidence"], 0.5)

    for k in parts:                      # signals that were right more often (scorecard) count a bit more
        parts[k] *= WEIGHTS.get(k, 1.0)
    score = sum(parts.values())
    verdict = to_verdict(score)
    gate = None
    if verdict == "BUY" and not holding and ex.get("results_in") is not None:
        gate = (f"Results are due in {ex['results_in']} day(s). Prices often jump either way on results, "
                "so wait for them before buying.")
        verdict = "HOLD"
        reasons.append(gate)

    # Personal angle for stocks you own
    personal = None
    if holding and holding.get("avg"):
        gain = (price / holding["avg"] - 1) * 100
        if verdict == "SELL" and gain < 0:
            personal = f"You're {gain:.1f}% down on this. Signals are weak, so review whether to cut the loss or wait."
        elif verdict == "SELL":
            personal = f"You're up {gain:.1f}%. Signals are weak, so consider booking some profit."
        elif gain > 40 and rsi and rsi >= 70:
            personal = f"You're up {gain:.1f}% and it looks overbought. Some investors book partial profit here."
        elif verdict == "BUY":
            personal = f"You're {gain:+.1f}% on this. Signals support holding or adding on dips."
        else:
            personal = f"You're {gain:+.1f}% on this. Nothing strong either way, so holding is reasonable."

    agree = sum(1 for v in parts.values() if (v > 0) == (score > 0) and v != 0)
    against = sum(1 for v in parts.values() if v != 0 and (v > 0) != (score > 0))
    confidence = "high" if abs(score) >= 4 and agree >= 3 and against == 0 else \
        "medium" if abs(score) >= 2 and agree >= 2 else "low"
    outlook = price_outlook(price, closes, fund, ai, verdict, agree, against)
    chart = chartcheck.check(days, price, verdict, outlook, ai) if chart_pre else None
    if chart:
        # when the chart disagrees with the advice, lower the confidence instead of hiding it
        if chart["against"] >= 2 and confidence != "low":
            confidence = "medium" if confidence == "high" else "low"
        elif chart["against"] == 1 and confidence == "high":
            confidence = "medium"
        if chart.get("stop") and outlook is not None:
            outlook["chart_stop"] = chart["stop"]
    tg = None
    if deep:
        try:
            from . import targets
            tg = await targets.for_symbol(source, sym, price)
        except Exception:  # noqa: BLE001
            __import__("logging").getLogger(__name__).exception("targets")
    return {"symbol": sym, "verdict": verdict, "score": round(score, 1), "confidence": confidence,
            "outlook": outlook, "targets": tg,
            "parts": {k: round(v, 2) for k, v in parts.items()}, "reasons": reasons, "personal": personal,
            "formula": {"score": formula["score"], "verdict": formula["verdict"]},
            "ai": ai, "ai_lines": ai_lines, "claude": claude, "claude_on": llm.enabled(), "chart": chart,
            "why": why_lines(parts, score, verdict, ai, claude) + ([gate] if gate else []),
            "results_in": ex.get("results_in"), "gate": gate, "setup": ex.get("setup"),
            "market": ex.get("market"), "sector": ex.get("sector"), "strength": ex.get("strength"),
            "fear": ex.get("fear"), "delivery": ex.get("delivery"),
            "quality": ex.get("quality"),
            "headlines": sorted(scored, key=lambda s: -abs(s["tone"]))[:4], "rsi": rsi}


WEIGHTS: dict = {}          # learned from the scorecard: {part: 0.5..1.5}, set by the bot


async def _extras(source, sym: str, fund: dict, holding: dict | None) -> dict:
    """Market/sector mood, delivery %, company numbers, results date and the tree model. Each one
    is optional: if a source fails, that signal simply doesn't count."""
    from . import backtest, events, pool, signals, trees

    async def safe(coro, t=25):
        try:
            return await asyncio.wait_for(coro, t)
        except Exception:  # noqa: BLE001
            return None
    mk, sec, ev, fr = await asyncio.gather(safe(signals.market_mood(source)), safe(signals.sector_mood(source, sym)),
                                           safe(events.get(source, sym)), safe(signals.fear(source)))
    parts, reasons, out = {}, [], {"market": mk, "sector": sec, "fear": fr}
    if mk or sec:
        m = (mk or {}).get("score", 0) * 0.5 + (sec or {}).get("score", 0) * (0.5 if mk else 1.0)
        parts["market"] = max(-1.5, min(1.5, m))
        if mk:
            reasons.append(f"Market (Nifty 50) mood: {mk['word']} ({mk['r20']:+.1f}% in a month)")
        if sec:
            reasons.append(f"{sec['sector']} sector mood: {sec['word']} ({sec['r20']:+.1f}% in a month)")
    if fr:
        reasons.append(f"Market fear (India VIX {fr['vix']:.1f}): {fr['word']}")
    try:
        sd, nd = await asyncio.gather(pool.daily(source, sym), pool.daily(source, "^NSEI"))
        rs = backtest.strength(sd, nd)
    except Exception:  # noqa: BLE001
        rs = None
    out["strength"] = rs
    if rs:
        parts["strength"] = 1.0 if rs["rank"] >= 0.8 else -1.0 if rs["rank"] <= 0.2 else 0.0
        reasons.append(f"Strength vs other stocks: {rs['word']} (stronger than {rs['rank'] * 100:.0f}% of ~90 big stocks; "
                       f"{rs['vs_nifty_3m']:+.1f}% vs the Nifty in 3 months)")
    q = signals.quality(fund)
    out["quality"] = q
    if q:
        parts["quality"] = q["score"] * 0.5
        reasons.append("Company numbers: " + ", ".join(q["why"]))
    d = signals.delivery_signal(signals.delivery_cached(), sym)
    out["delivery"] = d
    if d:
        parts["delivery"] = float(d["score"])
        reasons.append(f"Delivery {d['pct']:.0f}% of traded shares (usual {d['avg']:.0f}%): {d['word']}")
    if ev:
        now = time.time()
        soon = [t for t in ev.get("earnings") or [] if now - 86400 <= t <= now + 3.5 * 86400]
        if soon:
            out["results_in"] = max(0, int((soon[0] - now) // 86400 + 1))
    if trees.ready():
        try:
            days, nifty = await asyncio.gather(pool.daily(source, sym), pool.daily(source, "^NSEI"))
            st = trees.score(days, nifty)
        except Exception:  # noqa: BLE001
            st = None
        out["setup"] = st
        if st and st["trusted"]:
            parts["setup"] = 1.0 if st["liked"] else -0.5 if st["decile"] <= 3 else 0.0
            if st.get("hit") is not None:
                reasons.append(f"Trade-setup model: in past setups like this the target was hit first "
                               f"{st['hit'] * 100:.0f}% of the time")
    out["parts"], out["reasons"] = parts, reasons
    return out


def _round_price(x: float) -> float:
    """Round to a price a person would say: ₹1,612 / ₹84.5 / ₹23,450."""
    if x >= 10000:
        return round(x / 10) * 10
    if x >= 100:
        return round(x)
    return round(x, 1)


def price_outlook(price, closes, fund, ai, verdict, agree, against) -> dict:
    """Plain-language outlook: likely range next week / next month, how high it can go,
    and the level to watch below. Ranges come from how much this stock has usually moved
    (last ~3 months), nudged by the AI model's direction when it's trusted; about 2 out of
    3 times the price stays inside them."""
    import math
    out = {}
    if not price or len(closes) < 30:
        return out
    rets = [math.log(b / a) for a, b in zip(closes[-61:-1], closes[-60:]) if a and b]
    if len(rets) < 20:
        return out
    m = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
    tilt = 0.0
    if ai and ai.get("trusted") and ai.get("prob_up") is not None:
        tilt = (ai["prob_up"] - 0.5) * 0.8          # -0.4..+0.4 of one standard move
    factor = 1.0
    if ai and ai.get("move_trusted") and ai.get("move_factor"):
        factor = max(0.6, min(1.8, float(ai["move_factor"])))   # AI team: bigger or smaller move than usual
        out["ai_range"] = round(factor, 2)
    for key, days in (("week", 5), ("month", 21)):
        s = sd * math.sqrt(days) * (factor if key == "week" else math.sqrt(factor))
        lo, hi = price * math.exp((tilt - 1) * s), price * math.exp((tilt + 1) * s)
        out[key] = (_round_price(lo), _round_price(hi))
    # how far it can go: nearest meaningful level above
    levels = []
    hi52 = fund.get("high52") or (max(closes[-250:]) if closes else 0)
    if hi52 and hi52 > price * 1.01:
        levels.append((hi52, "its 52-week high"))
    tgt = fund.get("target")
    if tgt and tgt > price * 1.01:
        levels.append((tgt, "analysts' average target"))
    if levels:
        val, label = min(levels)
        out["up_to"] = (_round_price(val), label, round((val / price - 1) * 100))
    else:
        out["up_to"] = None                       # at or near its high already
    low20 = min(closes[-20:])
    if price * 0.85 <= low20 < price * 0.995:
        out["watch"] = (_round_price(low20), round((low20 / price - 1) * 100))
    elif out.get("week"):
        w = out["week"][0]
        out["watch"] = (w, round((w / price - 1) * 100))
    strong = agree >= 3 and against == 0
    out["line"] = {
        "BUY": "Most signals point up." if not strong else "Signals point clearly up.",
        "SELL": "Most signals point down." if not strong else "Signals point clearly down.",
        "HOLD": "Signals are mixed: no strong reason to buy or sell right now.",
    }[verdict]
    out["strength"] = "strong" if strong else "moderate" if verdict != "HOLD" else "neutral"
    return out


def why_lines(parts: dict, score: float, verdict: str, ai: dict | None, claude: dict | None) -> list[str]:
    """How each input pushed the answer, so the final call is easy to follow."""
    def pts(v):
        return f"{v:+.1f}" if v else "0"
    ai_name = ("AI team (RNN+LSTM+GRU)" if ai and ai.get("team") else
               f"AI model ({ai['best']})" if ai and ai.get("ok") and ai.get("trusted") else "AI models")
    names = [("analysts", "Analysts"), ("trend", "Price trend"), ("news", "News mood"),
             ("market", "Market & sector"), ("strength", "Strength vs others"), ("quality", "Company numbers"), ("delivery", "Delivery %"),
             ("setup", "Trade-setup model"), ("ai", ai_name)]
    if llm.enabled() or (claude and not claude.get("error")):
        names.append(("claude", "Claude"))
    out = []
    for key, label in names:
        v = parts.get(key, 0.0)
        note = ""
        if key == "ai" and not v:
            note = (" (no clear direction)" if ai and ai.get("trusted") else
                    " (not trusted for this stock)" if ai and ai.get("ok") else " (not ready)")
        elif key == "ai" and ai and ai.get("prob_up") is not None:
            note = f" ({ai['prob_up'] * 100:.0f}% chance up in {ai['horizon']} days)"
        if key == "claude":
            if claude and not claude.get("error"):
                note = f" (says {claude['verdict']}, {claude['confidence']} confidence)"
            elif claude and claude.get("error"):
                note = f" ({claude['error']})"
            else:
                note = " (off)" if not llm.enabled() else " (not asked yet)"
        if key in ("market", "strength", "quality", "delivery", "setup") and not v:
            continue
        if WEIGHTS.get(key, 1.0) != 1.0 and v:
            note += f" (×{WEIGHTS[key]:.2f} from its track record)"
        out.append(f"{label}: {pts(v)}{note}")
    out.append(f"Total {score:+.1f} → {verdict} (BUY at +3 or more, SELL at -2 or less, HOLD in between)")
    return out


def suggested_levels(a: dict, price: float) -> tuple[float | None, float | None]:
    """(stop loss, target) to suggest: stop just under chart support (or the recent low), target the
    nearest real level above (52-week high or analysts' target)."""
    o = a.get("outlook") or {}
    ch = a.get("chart") or {}
    stop = ch.get("stop") if ch.get("stop") and price * 0.88 <= ch["stop"] < price else None
    if not stop and o.get("watch") and price * 0.85 <= o["watch"][0] < price:
        stop = o["watch"][0]
    target = o["up_to"][0] if o.get("up_to") and o["up_to"][0] > price else None
    return stop, target
