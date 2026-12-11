"""What you really take home when you sell: broker charges, government charges and tax.

Rates for equity delivery (checked Dec 2026 on each broker's pricing page):
  Zerodha  brokerage ₹0                               DP ₹13 + GST per stock sold that day
  Groww    0.1% of the order, min ₹5, max ₹20        DP ₹20 + GST (₹0 if under ₹100)
  Angel One 0.1% of the order, min ₹5, max ₹20       DP ₹20 + GST
  Upstox   ₹20 per order                              DP ₹20 + GST
Government charges on every sell: STT 0.1%, NSE 0.00307% (BSE 0.00375%), SEBI ₹10 per crore,
IPFT ₹10 per crore (NSE), and 18% GST on brokerage + exchange + SEBI + IPFT + DP.

When the person's broker is linked and offers a charges API (Zerodha, Angel One, Upstox), the
broker's own figure is used and only the DP charge is added (those APIs leave it out).
"""
import logging
import time

from . import tax

log = logging.getLogger("stockpulse.charges")

GST = 0.18
BROKERS = {
    "zerodha": {"name": "Zerodha", "dp": 13.0, "dp_min": 0, "brok": lambda v: 0.0},
    "groww": {"name": "Groww", "dp": 20.0, "dp_min": 100, "brok": lambda v: max(5.0, min(20.0, v * 0.001))},
    "angel": {"name": "Angel One", "dp": 20.0, "dp_min": 0, "brok": lambda v: max(5.0, min(20.0, v * 0.001))},
    "upstox": {"name": "Upstox", "dp": 20.0, "dp_min": 0, "brok": lambda v: 20.0},
    "other": {"name": "a typical broker", "dp": 20.0, "dp_min": 0, "brok": lambda v: 20.0},
}
ALIASES = {"kite": "zerodha", "angelone": "angel", "angel one": "angel", "angelbroking": "angel"}


def broker_key(name: str | None) -> str:
    n = (name or "").strip().lower()
    n = ALIASES.get(n, n)
    return n if n in BROKERS else "other"


def name_of(broker: str) -> str:
    return BROKERS[broker_key(broker)]["name"]


def dp_charge(broker: str, value: float) -> float:
    b = BROKERS[broker_key(broker)]
    return 0.0 if value < b["dp_min"] else round(b["dp"] * (1 + GST), 2)


def sell_charges(broker: str, value: float, exchange: str = "NSE") -> dict:
    """Charges on one delivery sell order of `value` rupees."""
    b = BROKERS[broker_key(broker)]
    brok = min(b["brok"](value), value * 0.025)
    stt = round(value * 0.001)                         # STT is rounded to the rupee
    exch = value * (0.0000375 if exchange == "BSE" else 0.0000307)
    sebi = value * 0.000001
    ipft = 0.0 if exchange == "BSE" else value * 0.000001
    dp = 0.0 if value < b["dp_min"] else b["dp"]
    gst = GST * (brok + exch + sebi + ipft + dp)
    total = brok + stt + exch + sebi + ipft + dp + gst
    return {"brokerage": round(brok, 2), "stt": round(stt, 2), "govt": round(exch + sebi + ipft, 2),
            "dp": round(dp * (1 + GST), 2), "gst": round(gst, 2), "total": round(total, 2),
            "source": "estimate", "broker": broker_key(broker)}


def exchange_of(sym: str) -> str:
    return "BSE" if sym.endswith(".BO") else "NSE"


_cache: dict = {}


async def for_sell(sym: str, qty: float, price: float, broker: str, client=None) -> dict:
    """Charges for selling qty × price. Asks the broker's own calculator when it can."""
    value = qty * price
    est = sell_charges(broker, value, exchange_of(sym))
    fn = getattr(client, "sell_charges", None) if client else None
    if not fn or value <= 0:
        return est
    key = (getattr(client, "broker", ""), sym, round(qty, 4), round(price))
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    try:
        api_total = await fn(sym, qty, price)
    except Exception as e:  # noqa: BLE001
        log.info("broker charges failed for %s: %s", sym, e)
        api_total = None
    if not api_total or api_total <= 0 or api_total > value * 0.05:
        _cache[key] = (time.time(), est)
        return est
    dp = dp_charge(broker, value)
    out = dict(est, total=round(api_total + dp, 2), source="broker", api_total=round(api_total, 2))
    _cache[key] = (time.time(), out)
    return out


# ---------------------------------------------------------------- profit if sold now
def split_gain(lots: list, qty: float, price: float, when: str | None = None) -> dict:
    """FIFO, without changing anything: cost and short/long/unknown-term gain of selling qty at price."""
    when = when or tax.today()
    left, cost, st, lt, unknown = qty, 0.0, 0.0, 0.0, 0.0
    for l in lots:
        if left <= 1e-9:
            break
        take = min(l["qty"], left)
        c = take * l["price"]
        g = take * price - c
        cost += c
        term = tax.is_long_term(l.get("date"), when)
        if term is None:
            unknown += g
        elif term:
            lt += g
        else:
            st += g
        left -= take
    return {"cost": cost, "st": st, "lt": lt, "unknown": unknown}


def booked_this_year(store) -> tuple[float, float]:
    fy = tax.current_fy()
    trades = [t for t in store.data.get("trades", []) if tax.fy_of(t["date"]) == fy]
    st = sum(t["st"] + t["unknown"] for t in trades)
    lt = sum(t["lt"] for t in trades)
    return st, lt


def extra_tax(store, st_gain: float, lt_gain: float) -> float:
    """How much more tax this year's total becomes if these gains are added."""
    bst, blt = booked_this_year(store)
    before = tax.tax_estimate(bst, blt)["total_tax"]
    after = tax.tax_estimate(bst + st_gain, blt + lt_gain)["total_tax"]
    return round(after - before, 2)


async def take_home(store, sym: str, price: float, qty: float | None = None, broker: str = "other",
                    client=None) -> dict | None:
    h = store.holdings.get(sym)
    if not h or not price:
        return None
    qty = min(qty or h["qty"], h["qty"])
    lots = store.lots(sym) or [{"qty": h["qty"], "price": h["avg"], "date": None}]
    g = split_gain(lots, qty, price)
    ch = await for_sell(sym, qty, price, broker, client)
    # selling costs (not STT) reduce the taxable gain; take them off the bigger part
    costs = max(0.0, ch["total"] - ch["stt"])
    st, lt = g["st"] + g["unknown"], g["lt"]
    if lt >= st:
        lt -= costs
    else:
        st -= costs
    tx = extra_tax(store, st, lt)
    value = qty * price
    gross = value - g["cost"]
    net = gross - ch["total"] - tx
    return {"symbol": sym, "qty": qty, "price": price, "value": round(value, 2), "cost": round(g["cost"], 2),
            "gross": round(gross, 2), "charges": ch, "tax": tx, "net": round(net, 2),
            "cash": round(value - ch["total"], 2), "st": round(g["st"], 2), "lt": round(g["lt"], 2),
            "unknown": round(g["unknown"], 2)}


async def sell_check(store, sym: str, price: float, broker: str = "other", client=None) -> dict | None:
    """Before suggesting a sell: would selling all now be a real profit after charges and tax?
    Also the break-even price (where selling covers your cost and the charges)."""
    r = await take_home(store, sym, price, None, broker, client)
    if not r:
        return None
    qty = r["qty"]
    be = r["cost"] / qty if qty else 0
    for _ in range(3):                                   # charges depend on the price itself
        ch = sell_charges(broker, qty * be, exchange_of(sym))["total"]
        be = (r["cost"] + ch) / qty if qty else 0
    return {"net": r["net"], "gross": r["gross"], "charges": r["charges"]["total"], "tax": r["tax"],
            "cash": r["cash"], "qty": qty, "profitable": r["net"] > 0, "breakeven": round(be, 2),
            "pct": round(r["net"] / r["cost"] * 100, 1) if r["cost"] else None}
