"""Claude reads the numbers and the news for a stock and gives its own buy/hold/sell view with
reasons. Switched on by adding ANTHROPIC_API_KEY in the host's settings (Render → Environment).
Optional: CLAUDE_MODEL to pick another model (default claude-opus-5-5).
"""
import json
import logging
import os
import time

log = logging.getLogger(__name__)
_cache: dict[str, tuple[float, dict]] = {}
CACHE_SECONDS = 6 * 3600
_client = None

SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["BUY", "HOLD", "SELL"]},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "summary": {"type": "string"},
        "reasons": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["verdict", "confidence", "summary", "reasons", "risks"],
    "additionalProperties": False,
}

SYSTEM = """You are a careful equity analyst for Indian retail investors (NSE/BSE stocks).
You get one stock's data: price and trend numbers, analyst consensus, results of small
time-series AI models (RNN/LSTM/GRU) tested on past prices, and recent news headlines.
Give a buy / hold / sell view for the next few weeks with the reasons behind it.

Rules:
- Base the view only on the data given. Do not invent figures, events or news.
- Weigh news by what it means for the business (results, orders, regulation, management,
  sector moves), not by tone alone. Say when headlines are old, minor or just noise.
- Lines marked [chart] are facts read from the stock's own price chart, with their source.
  Do not contradict them; when a target or range runs into a [chart] resistance, say so.
- Treat the AI model result as one weak input. If it was not trusted, ignore its direction.
- When the evidence is mixed or thin, say HOLD with low confidence rather than guessing.
- Write for a non-expert in plain English: summary in 1-2 sentences, 3-5 short reasons,
  1-3 key risks. Use ₹ for prices. No guarantees and no position-size advice."""


def enabled() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY", "").strip())


def model() -> str:
    return os.getenv("CLAUDE_MODEL", "").strip() or "claude-opus-5-5"


def cached(symbol: str) -> dict | None:
    hit = _cache.get(symbol)
    return hit[1] if hit and time.time() - hit[0] < CACHE_SECONDS else None


def _brief(symbol, name, quote, formula: dict, ml: dict | None, headlines: list[dict]) -> str:
    lines = [f"Stock: {symbol} ({name})",
             f"Price ₹{quote.price:,.2f}, today {quote.change_pct:+.2f}%",
             f"Day range ₹{quote.low:,.2f} to ₹{quote.high:,.2f}"]
    if quote.high52:
        lines.append(f"52-week high ₹{quote.high52:,.2f}")
    if quote.ath:
        lines.append(f"All-time high ₹{quote.ath:,.2f}")
    lines.append(f"\nRule-based checks (score {formula['score']:+g}, view {formula['verdict']}):")
    lines += [f"- {r}" for r in formula["reasons"]]
    lines.append("\nTime-series AI models:")
    if ml and ml.get("ok"):
        m = ml["models"]
        lines.append(f"- Tested on the last {ml['test_days']} trading days they hadn't seen, predicting "
                     f"the {ml['horizon']}-day direction. Accuracy: "
                     + ", ".join(f"{k} {v['accuracy'] * 100:.0f}%" for k, v in m.items())
                     + f"; no-skill guess {ml['baseline'] * 100:.0f}%")
        if ml.get("trusted"):
            lines.append(f"- Best model {ml['best']} is trusted; it gives a {ml['prob_up'] * 100:.0f}% chance "
                         f"of a higher price in {ml['horizon']} trading days")
        else:
            lines.append("- None beat the no-skill guess clearly, so they are NOT trusted for this stock")
    else:
        lines.append("- Not available: " + ((ml or {}).get("reason") or "still training"))
    lines.append("\nRecent headlines (newest first):")
    if headlines:
        for h in headlines[:12]:
            age = (time.time() - h.get("ts", time.time())) / 3600
            when = f"{age:.0f}h ago" if age < 48 else f"{age / 24:.0f} days ago"
            lines.append(f"- {h['title']} ({h.get('source', '')}, {when})")
    else:
        lines.append("- none found")
    return "\n".join(lines)


async def claude_view(symbol, name, quote, formula: dict, ml: dict | None, headlines: list[dict]) -> dict | None:
    """Claude's view, cached for 6 hours per stock. None if switched off; {"error": ...} on failure."""
    if not enabled():
        return None
    c = cached(symbol)
    if c:
        return c
    global _client
    import anthropic
    if _client is None:
        _client = anthropic.AsyncAnthropic()
    try:
        resp = await _client.beta.messages.create(
            model=model(),
            max_tokens=16000,
            system=SYSTEM,
            messages=[{"role": "user", "content": _brief(symbol, name, quote, formula, ml, headlines)}],
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.AuthenticationError:
        return {"error": "Claude didn't accept the API key (check ANTHROPIC_API_KEY on Render)"}
    except anthropic.PermissionDeniedError:
        return {"error": "the Claude API key has no access to this model"}
    except anthropic.RateLimitError:
        return {"error": "Claude is busy or the account is out of credit, try later"}
    except anthropic.APIStatusError as e:
        log.warning("Claude error %s: %s", e.status_code, e.message)
        return {"error": f"Claude error {e.status_code}"}
    except anthropic.APIConnectionError:
        return {"error": "couldn't reach Claude"}
    if resp.stop_reason == "refusal":
        return {"error": "Claude declined to give a view on this one"}
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        out = json.loads(text)
    except ValueError:
        return {"error": "Claude's answer couldn't be read"}
    out["model"] = resp.model
    _cache[symbol] = (time.time(), out)
    return out
