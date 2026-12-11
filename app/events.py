"""Company events for stocks people hold: results dates, dividends, bonus issues and splits.

- /events lists what's coming up (and recent splits/bonus issues).
- A reminder goes out the day before results or an ex-dividend date.
- When a split or bonus happens after a stock was added here, the quantity and buy price are
  adjusted automatically (Yahoo reports a bonus as a split: a 1:1 bonus = 2-for-1).
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
_cache: dict[str, tuple[float, dict]] = {}


def day(ts: float) -> str:
    return datetime.fromtimestamp(ts, IST).strftime("%a %d %b").replace(" 0", " ")


def ist_date(ts: float):
    return datetime.fromtimestamp(ts, IST).date()


async def get(source, sym: str) -> dict:
    hit = _cache.get(sym)
    if hit and time.time() - hit[0] < 12 * 3600:
        return hit[1]
    try:
        ev = await source.events(sym)
    except Exception as e:  # noqa: BLE001
        log.debug("events %s: %s", sym, e)
        ev = {}
    ev = {"earnings": [], "ex_div": None, "div_amount": None, "splits": [], "dividends": [], **(ev or {})}
    _cache[sym] = (time.time(), ev)
    return ev


async def many(source, syms) -> dict[str, dict]:
    sem = asyncio.Semaphore(3)

    async def one(s):
        async with sem:
            return s, await get(source, s)
    return dict(await asyncio.gather(*(one(s) for s in syms)))


def last_dividend(ev: dict) -> float | None:
    divs = [a for _, a in ev.get("dividends") or [] if a]
    return divs[-1] if divs else None


def bonus_word(num: float, den: float) -> str:
    """2-for-1 split shown as 'split or 1:1 bonus' since Yahoo can't tell them apart."""
    r = num / den
    if r > 1 and abs(num - round(num)) < 1e-6 and abs(den - round(den)) < 1e-6:
        extra = int(round(num - den))
        return f"{int(num)}-for-{int(den)} split / {extra}:{int(den)} bonus"
    return f"{num:g}-for-{den:g} split"


def upcoming(ev: dict, horizon_days: int = 60) -> list[tuple[float, str]]:
    now = time.time()
    end = now + horizon_days * 86400
    out = []
    for t in ev.get("earnings") or []:
        if now - 86400 <= t <= end:
            out.append((t, "📢 Results"))
            break
    t = ev.get("ex_div")
    if t and now - 86400 <= t <= end:
        amt = last_dividend(ev)
        out.append((t, "💰 Ex-dividend" + (f" (last dividend ₹{amt:g} per share)" if amt else "")))
    return out


def apply_splits(store, sym: str, ev: dict) -> list[str]:
    """Adjust the current user's holding for splits/bonus issues that happened after it was added."""
    d = store.data
    added = d.setdefault("added", {})
    if sym not in store.holdings:
        return []
    since = added.setdefault(sym, time.time())
    done = d.setdefault("splits_done", {}).setdefault(sym, [])
    msgs = []
    for ts, num, den in ev.get("splits") or []:
        if ts <= since or ts in done or not num or not den:
            continue
        ratio = num / den
        lots = store.lots(sym)
        for lot in lots:
            lot["qty"] = round(lot["qty"] * ratio, 6)
            lot["price"] = round(lot["price"] / ratio, 4)
        d["lots"][sym] = lots
        store._sync_holding(sym)
        done.append(ts)
        # stop loss, target and buy-at levels move with the price
        p = (d.get("plans") or {}).get(sym)
        if p:
            for k in ("sl", "target", "buy", "trail_high"):
                if p.get(k):
                    p[k] = round(p[k] / ratio, 2)
        # advice given before the split is compared at the new share size
        for e in d.get("advice_log", []):
            if e["sym"] == sym and "result" not in e and datetime.strptime(e["day"], "%Y-%m-%d").replace(tzinfo=IST).timestamp() < ts:
                e["price"] = round(e["price"] / ratio, 2)
        t = ((d.get("practice") or {}).get("open") or {}).get(sym)
        if t:
            t.update(qty=int(t["qty"] * ratio), price=round(t["price"] / ratio, 2),
                     stop=round(t["stop"] / ratio, 2), target=round(t["target"] / ratio, 2))
        h = store.holdings[sym]
        msgs.append(f"✂️ <b>{sym.removesuffix('.NS').removesuffix('.BO')}</b>: {bonus_word(num, den)} on {day(ts)}. "
                    f"Updated your holding to {h['qty']:g} shares at ₹{h['avg']:,.2f} each (same total value)"
                    + (", and your stop loss / target to match." if p else "."))
    if msgs:
        store.save()
    return msgs
