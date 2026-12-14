"""Which headlines really matter for a stock, and are they good or bad for it?

1. Relevance: the headline must be about this company (its name or symbol, or for gold/silver
   ETFs the metal). Market round-ups ("stocks to watch", "Sensex ends…", "top gainers") and
   headlines about several companies at once are dropped; so are repeats of the same story.
2. Impact: good / bad / just information, with the reason (results, orders, rating change,
   regulator, management, dividend or bonus, stake sale, deal…). Business events count more
   than words like "rises" or "falls", which only describe what the price already did.
"""
import re

GENERIC_FIRST = {"tata", "state", "bank", "india", "indian", "bharat", "hindustan", "national", "the", "adani",
                 "bajaj", "mahindra", "jsw", "godrej", "aditya", "birla", "larsen", "power", "oil", "steel",
                 "new", "first", "great", "united", "general", "punjab", "central", "union", "small", "nippon"}
DROP_WORDS = {"limited", "ltd", "ltd.", "industries", "india", "corporation", "corp", "company", "co", "the",
              "of", "and", "&", "enterprises", "services", "technologies", "inc"}
COMMODITY = {"GOLD": ["gold"], "SILVER": ["silver"], "NIFTY": ["nifty"], "SMALL": ["smallcap", "small-cap", "small cap"]}

ROUNDUP = ["stocks to watch", "stocks to buy", "stocks in news", "stocks in focus", "top gainers", "top losers",
           "buzzing stocks", "market live", "live updates", "sensex", "nifty ends", "nifty closes", "closing bell",
           "opening bell", "market wrap", "trade setup", "stock market today", "shares to buy", "picks for",
           "multibagger stocks", "penny stocks", "stocks under", "dalal street week", "stock recommendations",
           "technical picks", "stocks that", "these stocks", "5 stocks", "10 stocks", "3 stocks", "stocks for"]

# (words, effect, reason, weight). Business events first; price-move words are weak.
RULES = [
    (["order win", "wins order", "bags order", "secures order", "order worth", "bags contract", "wins contract",
      "secures contract", "order inflow", "new order", "letter of award", "loa"], 1, "new orders", 2),
    (["profit rises", "profit jumps", "profit surges", "net profit up", "beats estimates", "beat estimates",
      "record profit", "revenue rises", "revenue jumps", "strong results", "strong q", "pat rises", "pat jumps",
      "margin expands", "profit grows", "earnings beat"], 1, "good results", 2),
    (["profit falls", "profit drops", "profit declines", "net loss", "loss widens", "misses estimates",
      "miss estimates", "weak results", "weak q", "revenue falls", "margin contracts", "pat falls",
      "profit slumps", "earnings miss"], -1, "weak results", 2),
    (["upgrade", "upgrades", "buy rating", "target raised", "raises target", "hikes target", "outperform",
      "overweight", "initiates coverage with buy", "top pick"], 1, "brokers more positive", 2),
    (["downgrade", "downgrades", "sell rating", "target cut", "cuts target", "lowers target", "underperform",
      "underweight", "reduce rating"], -1, "brokers more negative", 2),
    (["dividend", "bonus issue", "bonus shares", "buyback", "stock split", "special dividend"], 1,
     "dividend, bonus or buyback", 2),
    (["sebi", "probe", "raid", "penalty", "fine", "fraud", "lawsuit", "show cause", "tax demand", "gst notice",
      "ed searches", "income tax", "investigation", "scam", "ban", "insolvency", "default", "nclt"], -1,
     "regulator, legal or tax trouble", 3),
    (["resigns", "resignation", "steps down", "quits", "auditor resigns", "ceo exits", "cfo exits"], -1,
     "top management leaving", 2),
    (["pledge", "pledged", "stake sale", "offloads stake", "sells stake", "block deal", "ofs", "offer for sale",
      "promoter sells"], -1, "big holders selling or pledging", 2),
    (["promoter buys", "raises stake", "hikes stake", "increases stake", "acquires stake", "stake buy"], 1,
     "insiders or big investors buying", 2),
    (["approval", "approves", "gets nod", "usfda nod", "clearance", "licence", "license granted"], 1,
     "approval received", 1),
    (["usfda warning", "warning letter", "import alert", "recall", "plant shut", "shutdown", "fire at", "strike"],
     -1, "plant or product problem", 3),
    (["acquires", "acquisition", "merger", "partnership", "joint venture", "expansion", "new plant", "capex",
      "launches", "tie-up", "mou"], 1, "growth plans", 1),
    (["record high", "all-time high", "52-week high", "surge", "surges", "soars", "rally", "jumps", "gains",
      "climbs", "rises"], 1, "price already moving up", 0.5),
    (["52-week low", "plunge", "plunges", "slump", "slumps", "crash", "tumbles", "sinks", "falls", "drops",
      "declines", "selloff", "sell-off"], -1, "price already moving down", 0.5),
]


def _has(t: str, w: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t) is not None


def aliases(sym: str, name: str = "") -> list[str]:
    base = sym.split(".")[0].lstrip("^").upper()
    out = []
    for key, words in COMMODITY.items():
        if key in base and any(k in base for k in ("BEES", "GOLD", "SILVER", "ETF", "250", "NIFTY")):
            out += words
    if len(base) >= 3:
        out.append(base.lower())
    words = [w for w in re.split(r"[\s\-]+", (name or "").lower()) if w and w not in DROP_WORDS]
    if words:
        if len(words) >= 2:
            out.append(" ".join(words[:2]))
        if words[0] not in GENERIC_FIRST and len(words[0]) >= 4:
            out.append(words[0])
    return list(dict.fromkeys(out))


def relevance(title: str, sym: str, name: str = "") -> str:
    """direct (about this company) · roundup (a list of many stocks) · other (not about it)"""
    t = title.lower()
    if not any(_has(t, a) for a in aliases(sym, name)):
        return "other"
    if any(r in t for r in ROUNDUP) or t.count(",") >= 3:
        return "roundup"
    return "direct"


def impact(title: str) -> dict:
    """{"effect": 1 good / -1 bad / 0 info, "reason": ..., "strength": 0..}"""
    t = title.lower()
    score, reasons = 0.0, []
    for words, eff, reason, wt in RULES:
        if any(_has(t, w) for w in words):
            score += eff * wt
            reasons.append((wt, reason, eff))
    if not reasons or abs(score) < 0.5:
        return {"effect": 0, "reason": reasons[0][1] if reasons else "", "strength": 0.0}
    eff = 1 if score > 0 else -1
    top = max((r for r in reasons if r[2] == eff), key=lambda r: r[0])
    return {"effect": eff, "reason": top[1], "strength": round(abs(score), 1)}


def _key(title: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 3}


def filter_items(items: list[dict], sym: str, name: str = "") -> tuple[list[dict], int]:
    """Keep headlines really about this stock, newest first, without repeats of the same story.
    Each kept item gains "effect", "reason", "strength". Returns (kept, how many were dropped)."""
    kept, keys, dropped = [], [], 0
    for it in sorted(items, key=lambda x: -(x.get("ts") or 0)):
        if not it.get("official") and relevance(it.get("title", ""), sym, name) != "direct":
            dropped += 1
            continue
        k = _key(it["title"])
        if any(len(k & o) / max(1, len(k | o)) > 0.5 for o in keys):
            dropped += 1
            continue
        keys.append(k)
        kept.append(it | impact(it["title"]))
    return kept, dropped
