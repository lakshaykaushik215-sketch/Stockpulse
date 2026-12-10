"""Your portfolio, watchlist and alerts, saved to data/state.json."""
import json
import threading
import time

from .config import DATA_DIR

PATH = DATA_DIR / "state.json"
DEFAULT = {
    "owner_chat_ids": [],
    "holdings": {},          # symbol -> {"qty": float, "avg": float}
    "watchlist": ["^NSEI", "^BSESN", "^NSEBANK"],
    "alerts": [],            # {"id", "symbol", "op": "above"/"below", "price", "chat_id"}
    "move_marks": {},        # symbol -> last % change we alerted on
    "seen_news": [],
    "settings": {"updates": "hourly", "move_pct": None},
}


class Store:
    def __init__(self):
        self._lock = threading.Lock()
        self.on_change = None      # set by the bot to back up the portfolio to Telegram
        self.data = json.loads(json.dumps(DEFAULT))
        if PATH.exists():
            self.data.update(json.loads(PATH.read_text()))

    def save(self):
        with self._lock:
            tmp = PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2))
            tmp.replace(PATH)
        if self.on_change:
            self.on_change()

    # ---- holdings ----
    @property
    def holdings(self) -> dict:
        return self.data["holdings"]

    def buy(self, sym: str, qty: float, price: float):
        h = self.holdings.get(sym, {"qty": 0, "avg": 0})
        new_qty = h["qty"] + qty
        h["avg"] = round((h["qty"] * h["avg"] + qty * price) / new_qty, 4) if new_qty else 0
        h["qty"] = new_qty
        self.holdings[sym] = h
        self.save()

    def set_holdings(self, items: dict[str, tuple[float, float]], replace_all: bool = False):
        """Bulk import: set exact qty/avg for each symbol (no averaging)."""
        if replace_all:
            self.holdings.clear()
        for sym, (qty, avg) in items.items():
            self.holdings[sym] = {"qty": qty, "avg": round(avg, 4)}
        self.save()

    @property
    def settings(self) -> dict:
        self.data.setdefault("settings", {"updates": "hourly", "move_pct": None})
        return self.data["settings"]

    def sell(self, sym: str, qty: float | None = None) -> bool:
        if sym not in self.holdings:
            return False
        if qty is None or qty >= self.holdings[sym]["qty"]:
            del self.holdings[sym]
        else:
            self.holdings[sym]["qty"] -= qty
        self.save()
        return True

    # ---- watchlist ----
    @property
    def watchlist(self) -> list:
        return self.data["watchlist"]

    def watch(self, sym):
        if sym not in self.watchlist:
            self.watchlist.append(sym)
            self.save()

    def unwatch(self, sym) -> bool:
        if sym in self.watchlist:
            self.watchlist.remove(sym)
            self.save()
            return True
        return False

    # ---- alerts ----
    def add_alert(self, sym, op, price, chat_id) -> dict:
        a = {"id": int(time.time() * 1000) % 10**7, "symbol": sym, "op": op,
             "price": price, "chat_id": chat_id}
        self.data["alerts"].append(a)
        self.save()
        return a

    def remove_alert(self, aid: int) -> bool:
        before = len(self.data["alerts"])
        self.data["alerts"] = [a for a in self.data["alerts"] if a["id"] != aid]
        self.save()
        return len(self.data["alerts"]) < before

    def tracked_symbols(self) -> set[str]:
        return set(self.holdings) | set(self.watchlist) | {a["symbol"] for a in self.data["alerts"]}


def portfolio_summary(store: Store, quotes: dict) -> dict:
    rows, invested, current, day = [], 0.0, 0.0, 0.0
    for sym, h in store.holdings.items():
        q = quotes.get(sym)
        ltp = q.price if q else 0.0
        inv = h["qty"] * h["avg"]
        cur = h["qty"] * ltp if q else inv
        dchg = h["qty"] * q.change if q else 0.0
        invested += inv
        current += cur
        day += dchg
        rows.append({"symbol": sym, "name": q.name if q else sym, "qty": h["qty"], "avg": h["avg"],
                     "ltp": ltp, "invested": round(inv, 2), "current": round(cur, 2),
                     "pnl": round(cur - inv, 2), "pnl_pct": round((cur - inv) / inv * 100, 2) if inv else 0,
                     "day_change": round(dchg, 2), "day_pct": round(q.change_pct, 2) if q else 0,
                     "tick": q.tick if q else "flat",
                     "high": q.high if q else 0, "high_time": q.high_time if q else 0,
                     "ath": q.ath if q else 0,
                     "from_ath_pct": round((q.price / q.ath - 1) * 100, 2) if q and q.ath else None})
    rows.sort(key=lambda r: -r["current"])
    prev_val = current - day
    return {"rows": rows, "invested": round(invested, 2), "current": round(current, 2),
            "pnl": round(current - invested, 2),
            "pnl_pct": round((current - invested) / invested * 100, 2) if invested else 0,
            "day_change": round(day, 2),
            "day_pct": round(day / prev_val * 100, 2) if prev_val else 0}
