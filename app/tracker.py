"""Keeping the advice honest.

1. Scorecard: every piece of advice (BUY / HOLD / SELL / don't-sell-at-a-loss) is logged with the
   price at that moment. About a week later it's judged against the real price:
     BUY right if the price went up, SELL right if it went down,
     HOLD (and "don't sell at a loss") right if it didn't fall more than 3%.
2. Practice mode: follows the morning picks with pretend money (₹1,00,000 to start, ₹10,000 a pick),
   with the same stop loss and range the picks show, and broker charges taken off. Nothing is
   bought or sold for real.
"""
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
JUDGE_AFTER_DAYS = 7          # about 5 trading days
HOLD_BAND = 0.03
START_CASH = 100000.0
PER_PICK = 10000.0
MAX_DAYS = 14                 # practice trades close after about 10 trading days (same as the trade plan)


def _today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def kind_of(label: str) -> str:
    """Advice label (as shown to the person) -> BUY / HOLD / SELL / KEEP (don't sell at a loss)."""
    u = label.upper()
    if "DON'T SELL" in u:
        return "KEEP"
    for k in ("SELL", "BUY", "HOLD"):
        if k in u:
            return k
    return "HOLD"


# ---------------------------------------------------------------- scorecard
def log_advice(data: dict, sym: str, label: str, price: float, day: str | None = None, rng=None,
               parts: dict | None = None):
    """One entry per stock per day (the latest advice of the day wins)."""
    if not price:
        return
    day = day or _today()
    log_ = data.setdefault("advice_log", [])
    k = kind_of(label)
    for e in reversed(log_[-60:]):
        if e["day"] == day and e["sym"] == sym and "result" not in e:
            e.update(kind=k, price=round(price, 2))
            if parts:
                e["parts"] = {a: round(b, 2) for a, b in parts.items() if b}
            if rng:
                e["rng"] = [round(rng[0], 2), round(rng[1], 2)]
            return
    e = {"day": day, "sym": sym, "kind": k, "price": round(price, 2)}
    if parts:
        e["parts"] = {a: round(b, 2) for a, b in parts.items() if b}
    if rng:
        e["rng"] = [round(rng[0], 2), round(rng[1], 2)]
    log_.append(e)
    if len(log_) > 600:
        del log_[:len(log_) - 600]


def right(kind: str, move: float) -> bool:
    if kind == "BUY":
        return move > 0
    if kind == "SELL":
        return move < 0
    return move > -HOLD_BAND


def due(data: dict, today: str | None = None) -> list[dict]:
    """Entries old enough to judge and not judged yet."""
    today = today or _today()
    cut = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=JUDGE_AFTER_DAYS)).strftime("%Y-%m-%d")
    return [e for e in data.get("advice_log", []) if "result" not in e and e["day"] <= cut]


def judge(entries: list[dict], prices: dict[str, float], today: str | None = None) -> list[dict]:
    """Mark entries with the real move. Returns the ones judged now."""
    done = []
    for e in entries:
        p = prices.get(e["sym"])
        if not p:
            continue
        move = p / e["price"] - 1
        e["result"] = round(move, 4)
        e["now"] = round(p, 2)
        e["judged"] = today or _today()
        e["ok"] = right(e["kind"], move)
        if e.get("rng"):
            e["in_rng"] = e["rng"][0] <= p <= e["rng"][1]
        done.append(e)
    return done


def totals(data: dict) -> dict:
    j = [e for e in data.get("advice_log", []) if "result" in e]
    out = {"all": len(j), "right": sum(1 for e in j if e["ok"])}
    for k in ("BUY", "HOLD", "SELL", "KEEP"):
        jj = [e for e in j if e["kind"] == k]
        out[k] = (sum(1 for e in jj if e["ok"]), len(jj))
    rr = [e for e in j if "in_rng" in e]
    out["range"] = (sum(1 for e in rr if e["in_rng"]), len(rr))
    return out


def picks_week(picks_log: dict, prices: dict[str, float], today: str | None = None) -> dict | None:
    """How last week's morning picks did up to now (each pick from its first day on the list)."""
    today = today or _today()
    start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=JUDGE_AFTER_DAYS)).strftime("%Y-%m-%d")
    first = {}
    for d in sorted(picks_log):
        if start <= d < today:
            for sym, price in picks_log[d]:
                first.setdefault(sym, (d, price))
    rows = []
    for sym, (d, price) in first.items():
        p = prices.get(sym)
        if p and price:
            rows.append({"sym": sym, "day": d, "price": price, "now": p, "move": p / price - 1})
    if not rows:
        return None
    rows.sort(key=lambda r: -r["move"])
    return {"rows": rows, "avg": sum(r["move"] for r in rows) / len(rows), "up": sum(1 for r in rows if r["move"] > 0)}


# ---------------------------------------------------------------- practice mode
def practice(data: dict) -> dict:
    return data.setdefault("practice", {"on": False})


def start(data: dict):
    data["practice"] = {"on": True, "cash": START_CASH, "start": _today(), "open": {}, "closed": []}


def buy(pr: dict, sym: str, price: float, stop: float, target: float, charge_fn) -> dict | None:
    if not pr.get("on") or sym in pr["open"] or price <= 0:
        return None
    budget = min(PER_PICK, pr["cash"])
    qty = int(budget // price)
    if qty < 1:
        return None
    cost = qty * price
    fee = charge_fn(cost)
    if cost + fee > pr["cash"]:
        return None
    pr["cash"] = round(pr["cash"] - cost - fee, 2)
    t = {"qty": qty, "price": round(price, 2), "day": _today(), "stop": round(stop, 2),
         "target": round(target, 2), "fees": round(fee, 2)}
    pr["open"][sym] = t
    return t


def exits(pr: dict, prices: dict[str, float], today: str | None = None) -> list[tuple[str, str]]:
    """Which open trades should close now: (sym, reason)."""
    today = today or _today()
    out = []
    for sym, t in pr.get("open", {}).items():
        p = prices.get(sym)
        if not p:
            continue
        age = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(t["day"], "%Y-%m-%d")).days
        if p <= t["stop"]:
            out.append((sym, "stop loss"))
        elif p >= t["target"]:
            out.append((sym, "target reached"))
        elif age >= MAX_DAYS and not t.get("hold"):
            out.append((sym, "10 trading days up"))
    return out


def sell(pr: dict, sym: str, price: float, reason: str, charge_fn) -> dict | None:
    t = pr.get("open", {}).pop(sym, None)
    if not t:
        return None
    value = t["qty"] * price
    fee = charge_fn(value)
    pnl = value - fee - t["qty"] * t["price"] - t["fees"]
    pr["cash"] = round(pr["cash"] + value - fee, 2)
    c = {"sym": sym, "qty": t["qty"], "buy": t["price"], "sell": round(price, 2), "in": t["day"], "out": _today(),
         "reason": reason, "pnl": round(pnl, 2), "pct": round(pnl / (t["qty"] * t["price"]) * 100, 2)}
    pr.setdefault("closed", []).append(c)
    return c


def summary(pr: dict, prices: dict[str, float]) -> dict:
    held = sum(t["qty"] * (prices.get(s) or t["price"]) for s, t in pr.get("open", {}).items())
    value = pr.get("cash", 0) + held
    closed = pr.get("closed", [])
    wins = sum(1 for c in closed if c["pnl"] > 0)
    return {"value": round(value, 2), "pnl": round(value - START_CASH, 2), "pct": round((value / START_CASH - 1) * 100, 2),
            "cash": pr.get("cash", 0), "open": len(pr.get("open", {})), "closed": len(closed), "wins": wins}


# ---------------------------------------------------------------- learning from the scorecard
MIN_JUDGED = 20


def signal_hits(entries: list[dict]) -> dict:
    """For each signal: how often its direction (for or against the stock) matched the real move a
    week later. Tiny moves (under 0.5%) don't count either way."""
    out = {}
    for e in entries:
        if "result" not in e or abs(e["result"]) < 0.005:
            continue
        for k, v in (e.get("parts") or {}).items():
            if not v:
                continue
            r, n = out.get(k, (0, 0))
            out[k] = (r + ((v > 0) == (e["result"] > 0)), n + 1)
    return out


def signal_weights(entries: list[dict]) -> dict:
    """weight = 1 + (accuracy − 50%) × 4, kept between 0.5 and 1.5, once a signal has 20+ judged calls."""
    return {k: round(min(1.5, max(0.5, 1 + (r / n - 0.5) * 4)), 2)
            for k, (r, n) in signal_hits(entries).items() if n >= MIN_JUDGED}


# ---------------------------------------------------------------- your calls vs the bot's (practice)
def record_decision(pr: dict, sym: str, act: str, price: float, bot_label: str | None, day: str | None = None):
    """You chose BUY / SELL / HOLD in practice; keep it with the bot's advice at that moment."""
    pr.setdefault("decisions", []).append({"day": day or _today(), "sym": sym, "act": act, "price": round(price, 2),
                                           "bot": kind_of(bot_label) if bot_label else None})
    if len(pr["decisions"]) > 300:
        del pr["decisions"][:len(pr["decisions"]) - 300]


def judge_decisions(pr: dict, prices: dict[str, float], today: str | None = None) -> list[dict]:
    """A week later: was your call right, and was the bot's? (BUY right if it rose, SELL right if it
    fell, HOLD right if it didn't fall more than 3%.)"""
    today = today or _today()
    cut = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=JUDGE_AFTER_DAYS)).strftime("%Y-%m-%d")
    done = []
    for d in pr.get("decisions", []):
        if "move" in d or d["day"] > cut:
            continue
        p = prices.get(d["sym"])
        if not p:
            continue
        mv = p / d["price"] - 1
        d.update(move=round(mv, 4), now=round(p, 2), you_ok=right(d["act"], mv))
        if d.get("bot"):
            d["bot_ok"] = right(d["bot"], mv)
        done.append(d)
    return done


def decision_totals(pr: dict) -> dict:
    j = [d for d in pr.get("decisions", []) if "move" in d]
    b = [d for d in j if "bot_ok" in d]
    return {"you": (sum(d["you_ok"] for d in j), len(j)), "bot": (sum(d["bot_ok"] for d in b), len(b)),
            "differ": sum(1 for d in b if d["bot"] != d["act"] and not (d["bot"] == "KEEP" and d["act"] == "HOLD")),
            "pending": sum(1 for d in pr.get("decisions", []) if "move" not in d)}
