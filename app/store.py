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
    "lots": {},              # symbol -> [{"qty", "price", "date" (YYYY-MM-DD or None)}], oldest first
    "trades": [],            # sells: {"symbol","qty","price","date","cost","st","lt","unknown"}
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

    # ---- lots (each purchase, for tax) ----
    def lots(self, sym: str) -> list:
        lots = self.data.setdefault("lots", {})
        h = self.holdings.get(sym)
        have = sum(l["qty"] for l in lots.get(sym, []))
        if h and abs(have - h["qty"]) > 1e-9:       # older data without lots: one lot, date unknown
            lots[sym] = [{"qty": h["qty"], "price": h["avg"], "date": None}]
        if not h:
            lots.pop(sym, None)
        return lots.get(sym, [])

    def _sync_holding(self, sym: str):
        lots = self.data["lots"].get(sym, [])
        qty = sum(l["qty"] for l in lots)
        if qty <= 1e-9:
            self.holdings.pop(sym, None)
            self.data["lots"].pop(sym, None)
        else:
            self.holdings[sym] = {"qty": round(qty, 6),
                                  "avg": round(sum(l["qty"] * l["price"] for l in lots) / qty, 4)}

    def buy(self, sym: str, qty: float, price: float, when: str | None = None):
        from .tax import today
        lots = self.lots(sym)
        lots.append({"qty": qty, "price": price, "date": when or today()})
        lots.sort(key=lambda l: l["date"] or "0000")
        self.data["lots"][sym] = lots
        self._sync_holding(sym)
        self.save()

    def set_holdings(self, items: dict, replace_all: bool = False):
        """Bulk import: set exact qty/avg (and optional buy date) for each symbol, no averaging."""
        if replace_all:
            self.holdings.clear()
            self.data["lots"] = {}
        for sym, v in items.items():
            qty, avg = v[0], v[1]
            when = v[2] if len(v) > 2 else None
            self.data.setdefault("lots", {})[sym] = [{"qty": qty, "price": round(avg, 4), "date": when}]
            self._sync_holding(sym)
        self.save()

    def set_buy_date(self, sym: str, when: str) -> bool:
        lots = self.lots(sym)
        undated = [l for l in lots if not l["date"]] or lots
        if not undated:
            return False
        for l in undated:
            l["date"] = when
        lots.sort(key=lambda l: l["date"] or "0000")
        self.save()
        return True

    @property
    def settings(self) -> dict:
        self.data.setdefault("settings", {"updates": "hourly", "move_pct": None})
        return self.data["settings"]

    def sell(self, sym: str, qty: float | None = None, price: float | None = None,
             when: str | None = None) -> dict | None:
        """FIFO sell. Records the trade with short/long-term gains when a price is given."""
        from .tax import is_long_term, today
        if sym not in self.holdings:
            return None
        lots = self.lots(sym)
        qty = min(qty or self.holdings[sym]["qty"], self.holdings[sym]["qty"])
        when = when or today()
        left, cost, st, lt, unknown = qty, 0.0, 0.0, 0.0, 0.0
        for l in lots:
            if left <= 1e-9:
                break
            take = min(l["qty"], left)
            c = take * l["price"]
            cost += c
            if price is not None:
                g = take * price - c
                term = is_long_term(l["date"], when)
                if term is None:
                    unknown += g
                elif term:
                    lt += g
                else:
                    st += g
            l["qty"] -= take
            left -= take
        self.data["lots"][sym] = [l for l in lots if l["qty"] > 1e-9]
        self._sync_holding(sym)
        trade = {"symbol": sym, "qty": qty, "price": price, "date": when, "cost": round(cost, 2),
                 "st": round(st, 2), "lt": round(lt, 2), "unknown": round(unknown, 2)}
        if price is not None:
            self.data.setdefault("trades", []).append(trade)
        self.save()
        return trade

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
