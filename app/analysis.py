"""Buy / hold / sell view for a stock.

Combines three independent signals into one score:
  1. Analysts: Yahoo's consensus rating and average target price
  2. Price trend: 50/200-day averages, RSI, 3-month return, distance from the 52-week high/low
  3. News mood: tone of the last few days of headlines (simple keyword scoring)

This is a data summary to help you decide, not financial advice.
"""
import asyncio
import re
import time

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


def news_mood(items: list[dict]) -> tuple[float, list[dict]]:
    """Return (score -1..1, headlines with their tone)."""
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


async def analyse(source, quote, holding: dict | None = None) -> dict:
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
    mood, scored = news_mood(base["news"])
    if scored:
        parts["news"] = 1 if mood > 0.25 else -1 if mood < -0.25 else 0
        good = sum(1 for s in scored if s["tone"] > 0)
        bad = sum(1 for s in scored if s["tone"] < 0)
        reasons.append(f"News last few days: {good} positive, {bad} negative, {len(scored) - good - bad} neutral")

    score = parts["analysts"] + parts["trend"] + parts["news"]
    if score >= 3:
        verdict = "BUY"
    elif score <= -2:
        verdict = "SELL"
    else:
        verdict = "HOLD"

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
    confidence = "high" if abs(score) >= 4 and agree >= 2 else "medium" if abs(score) >= 2 else "low"
    return {"symbol": sym, "verdict": verdict, "score": round(score, 1), "confidence": confidence,
            "parts": parts, "reasons": reasons, "personal": personal,
            "headlines": sorted(scored, key=lambda s: -abs(s["tone"]))[:4], "rsi": rsi}
