"""Understand plain messages (English or Hinglish), so nobody has to remember commands.

  "should i sell infy"            -> /advice INFY
  "icici kharidu?"                -> /buynow ICICIBANK
  "practice buy icici 10"         -> /practice buy ICICIBANK 10
  "stop loss tcs 3500"            -> /stoploss TCS 3500
  "how much will i get for itc"   -> /sellnow ITC
  "what should i buy today"       -> /buynow
  "news reliance"                 -> /news RELIANCE

Free and instant: simple word rules, no AI service. Anything not understood falls back to
looking up the stock, with buttons for every action.
"""
import re

ALIASES = {"icici": "ICICIBANK", "icici bank": "ICICIBANK", "hdfc": "HDFCBANK", "hdfc bank": "HDFCBANK",
           "sbi": "SBIN", "state bank": "SBIN", "airtel": "BHARTIARTL", "bharti airtel": "BHARTIARTL",
           "infosys": "INFY", "infy": "INFY", "tata motors": "TATAMOTORS", "l&t": "LT", "larsen": "LT",
           "kotak": "KOTAKBANK", "kotak bank": "KOTAKBANK", "axis": "AXISBANK", "axis bank": "AXISBANK",
           "bajaj finance": "BAJFINANCE", "maruti": "MARUTI", "hul": "HINDUNILVR", "hindustan unilever": "HINDUNILVR",
           "asian paints": "ASIANPAINT", "adani ports": "ADANIPORTS", "adani enterprises": "ADANIENT",
           "power grid": "POWERGRID", "sun pharma": "SUNPHARMA", "tata steel": "TATASTEEL", "tata power": "TATAPOWER",
           "m&m": "M&M", "mahindra": "M&M", "ultratech": "ULTRACEMCO", "nestle": "NESTLEIND", "zomato": "ETERNAL",
           "eternal": "ETERNAL", "paytm": "PAYTM", "nykaa": "NYKAA", "jio financial": "JIOFIN", "hal": "HAL",
           "bel": "BEL", "irfc": "IRFC", "coal india": "COALINDIA", "hero": "HEROMOTOCO", "dmart": "DMART",
           "nifty": "^NSEI", "sensex": "^BSESN", "bank nifty": "^NSEBANK", "banknifty": "^NSEBANK"}

FILLER = set("""a an the i me my mine we our is are was am be do does did should shall can could will would
please pls plz tell show give what whats what's how hows how's much many of for to in on at it its this that
now today right abhi aaj kya kitna kitne mujhe mera meri mere hai hain ka ki ke ko se me mein karu karoon
karna chahiye chahiye ya or and with stock stocks share shares about any some ok okay hey hi hello bhai sir
want wanna like if get gets when price wala wali hmm hmmm thanks thank thx ty yes yeah yep no nope nice
good great cool okie okiee okayy done hii bye haan han accha acha theek thik""".split())

# (words that must appear, command, needs a stock: True / False / None = optional)
RULES = [
    (("goal", "target amount", "i want to have", "retire", "crore in", "lakh in"), "/goal", "numbers"),
    (("to do", "todo", "to-do", "monthly", "every month", "har mahine", "this month buy", "what to buy this month"), "/todo", "numbers"),
    (("tax free", "tax-free", "harvest", "book profit tax", "1.25 lakh"), "/harvest", False),
    (("check my portfolio", "portfolio check", "check up", "checkup", "doctor", "portfolio health", "rebalance",
      "what should i change", "improve my portfolio", "fix my portfolio", "diversif"), "/doctor", False),
    (("build", "make a portfolio", "make me a portfolio", "create portfolio", "new portfolio", "where to invest",
      "how to invest", "invest "), "/build", "numbers"),
    (("beat nifty", "beating nifty", "beating the nifty", "vs nifty", "compare with nifty", "better than nifty"),
     "/vsnifty", False),
    (("long term", "longterm", "long-term", "hold for years", "multibagger", "best stocks", "good stocks",
      "profitable stocks", "which shares", "which stocks"), "/longterm", False),
    (("portfolio", "my stocks", "holdings", "how am i doing", "my profit", "my loss", "p&l", "pnl"), "/portfolio", False),
    (("practice", "pretend", "paper", "dummy", "demo trade"), "/practice", None),
    (("buy now", "what to buy", "what should i buy", "kya kharid", "kya khareed", "trade idea", "any trade",
      "best trade", "kharidu", "khareedu", "kharidna", "khareedna", "should i buy", "buy kar", "can i buy",
      "worth buying", "good buy", "entry"), "/buynow", None),
    (("take home", "how much will i get", "kitna milega", "if i sell", "sell now", "after tax", "real profit"),
     "/sellnow", None),
    (("stop loss", "stoploss", "sl"), "/stoploss", True),
    (("target",), "/target", True),
    (("buy at", "alert me at", "when it falls to", "buy when"), "/buyat", True),
    (("should i sell", "sell karu", "bechu", "bech du", "bechna", "hold or sell", "sell or hold", "should i hold",
      "advice", "kaisa hai", "how is", "outlook", "analysis", "analyse", "analyze", "review"), "/advice", None),
    (("news", "khabar"), "/news", None),
    (("chart", "levels", "support", "resistance"), "/why", True),
    (("results", "dividend", "events", "split", "bonus"), "/events", None),
    (("tax", "capital gain"), "/pnl", False),
    (("picks", "morning list"), "/picks", False),
    (("scorecard", "was it right", "accuracy", "how accurate"), "/scorecard", False),
    (("backtest", "past 2 years", "past results"), "/backtest", False),
    (("ai model", "aimodels", "models"), "/aimodels", False),
    (("market", "nifty today", "sensex today"), "/market", False),
    (("watchlist",), "/watchlist", False),
    (("watch",), "/watch", True),
    (("alerts",), "/alerts", False),
    (("journey", "growth"), "/journey", False),
    (("excel", "export", "download"), "/export", False),
    (("dashboard", "website", "web"), "/web", False),
    (("capital", "trading money"), "/capital", None),
    (("help", "commands", "what can you do", "kya kar sakte"), "/help", False),
    (("menu", "buttons"), "/menu", False),
]
ACTION_WORDS = {"buy": "buy", "kharid": "buy", "khareed": "buy", "sell": "sell", "bech": "sell", "hold": "hold",
                "rakh": "hold", "keep": "hold"}


def _clean(text: str) -> str:
    t = re.sub(r"(?<![a-z])rs\.?(?=\s|\d)", " ", text.lower().replace("₹", " "))
    t = re.sub(r"[?!,;:\"']", " ", t)
    return " " + re.sub(r"\s+", " ", t).strip() + " "


def _numbers(t: str) -> list[str]:
    out = []
    for m in re.finditer(r"(?<![a-z])(\d[\d,]*(?:\.\d+)?)\s*(k|l|lakh|lac)?(?![a-z0-9])", t):
        v = float(m.group(1).replace(",", ""))
        v *= {"k": 1e3, "l": 1e5, "lakh": 1e5, "lac": 1e5}.get(m.group(2) or "", 1)
        out.append(f"{v:g}" if v != int(v) else str(int(v)))
    return out


def stock_words(t: str, drop: tuple = ()) -> str:
    """What is left after removing the intent words, numbers and filler: the stock name."""
    for w in sorted(drop, key=len, reverse=True):
        t = t.replace(" " + w.strip() + " ", " ")
    for w in ACTION_WORDS:
        t = re.sub(rf"\b{w}\w*\b", " ", t)
    t = re.sub(r"(?<![a-z])\d[\d,]*(?:\.\d+)?\s*(k|l|lakh|lac)?(?![a-z0-9])", " ", t)
    words = [w for w in t.split() if w not in FILLER]
    name = " ".join(words).strip(" .-")
    if not name:
        return ""
    for alias in sorted(ALIASES, key=len, reverse=True):
        if re.fullmatch(re.escape(alias), name) or re.search(rf"(^| ){re.escape(alias)}( |$)", name):
            return ALIASES[alias]
    return name.upper() if len(words) == 1 else name


def parse(text: str) -> tuple[str, list[str]] | None:
    """Plain message -> (command, args), or None if it isn't clearly asking for something."""
    t = _clean(text)
    nums = _numbers(t)
    if "practice" not in t:
        if re.search(r"\b(alert|notify|remind|bata)", t) and nums and \
                re.search(r"\b(above|below|over|under|upar|niche|neeche|crosses|cross|falls|drops|rises|goes)\b", t):
            stock = stock_words(t, ("alert", "notify", "remind", "bata", "above", "below", "over", "under", "upar", "niche",
                                    "neeche", "crosses", "cross", "falls", "drops", "rises", "goes", "when", "if", "me", "jab",
                                    "jaye", "jaaye", "jata", "jaata", "hai", "to", "toh", "hits", "reaches", "price"))
            if stock:
                way = "below" if re.search(r"\b(below|under|niche|neeche|falls|drops)\b", t) else "above"
                return "/alert", [stock, way, nums[0]]
        if re.match(r"\s*(sold|sell|becha|bech diya)\b", t) and len(nums) >= 2:
            stock = stock_words(t, ("sold", "sell", "becha", "bech diya", "at", "shares", "share"))
            if stock:
                return "/sell", [stock] + nums[:2]
    for words, cmd, needs in RULES:
        hit = [w for w in words if (" " + w.strip() + " ") in t or (len(w) > 5 and w in t)]
        if not hit:
            continue
        stock = stock_words(t, tuple(words))
        if cmd == "/practice":
            act = next((v for k, v in ACTION_WORDS.items() if k in t), None)
            if act and stock:
                return cmd, [act, stock] + (nums[:1] if act == "buy" else [])
            return cmd, []
        if cmd == "/capital":
            return cmd, nums[:1]
        if needs == "numbers":
            risk = next((r for r in ("safe", "balanced", "aggressive") if r in t), "")
            return cmd, nums[:2] + ([risk] if risk else [])
        if needs is True and not stock:
            continue
        if needs is False:
            return cmd, []
        if cmd in ("/stoploss", "/target", "/buyat"):
            return cmd, [stock] + nums[:1]
        return cmd, [stock] if stock else []
    return None
