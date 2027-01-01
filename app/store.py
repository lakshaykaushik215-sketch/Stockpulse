"""Portfolios, watchlists, alerts and settings for every bot user, saved to data/state.json.

Each Telegram user has their own section under "users". Code reads and writes the
*current* user's section through `store.data`, `store.holdings` etc.; the current user
is set per request/task with `store.as_user(chat_id)` (a context variable, so concurrent
requests for different people never mix).
"""
import contextlib
import contextvars
import json
import threading
import time

from .config import DATA_DIR

PATH = DATA_DIR / "state.json"
USER_DEFAULT = {
    "holdings": {},          # symbol -> {"qty": float, "avg": float}
    "watchlist": ["^NSEI", "^BSESN", "^NSEBANK"],
    "alerts": [],            # {"id", "symbol", "op": "above"/"below", "price", "chat_id"}
    "move_marks": {},        # symbol -> last % change we alerted on
    "seen_news": [],
    "settings": {"updates": "hourly", "move_pct": None},
    "lots": {},              # symbol -> [{"qty", "price", "date" (YYYY-MM-DD or None)}], oldest first
    "trades": [],            # sells: {"symbol","qty","price","date","cost","st","lt","unknown"}
    "last_verdicts": {},
}
ROOT_DEFAULT = {"version": 2, "users": {}, "admins": [], "members": [], "names": {}, "invites": {},
                "angel_tokens": {}, "broker_creds": {}, "login_states": {}, "isins": {}}
USER_KEYS = set(USER_DEFAULT) | {"backup_msg_id", "synced"}
_current: contextvars.ContextVar[str | None] = contextvars.ContextVar("stockpulse_user", default=None)


def _fresh_user() -> dict:
    return json.loads(json.dumps(USER_DEFAULT))


class Store:
    def __init__(self):
        self._lock = threading.Lock()
        self.on_change = None      # set by the bot: on_change(user_id) backs that user up to Telegram
        self.root = json.loads(json.dumps(ROOT_DEFAULT))
        if PATH.exists():
            self.root.update(json.loads(PATH.read_text()))
        self._migrate()

    def _migrate(self):
        """v1 files held one person's data at the top level: move it under that person."""
        r = self.root
        if "holdings" in r or "owner_chat_ids" in r:
            owners = r.pop("owner_chat_ids", []) or []
            uid = str(owners[0]) if owners else "_default"
            user = _fresh_user()
            for k in list(r):
                if k in USER_KEYS:
                    user[k] = r.pop(k)
            r["users"].setdefault(uid, {}).update(user)
            r["admins"] = sorted(set(r.get("admins", [])) | set(owners))
            r["members"] = sorted(set(r.get("members", [])) | set(owners))
        for k, v in ROOT_DEFAULT.items():
            r.setdefault(k, json.loads(json.dumps(v)))

    # ---- who is the current user ----
    @contextlib.contextmanager
    def as_user(self, chat_id):
        tok = _current.set(str(chat_id))
        try:
            yield
        finally:
            _current.reset(tok)

    def use(self, chat_id):
        """Set the current user for the rest of this task."""
        _current.set(str(chat_id))

    @property
    def uid(self) -> str:
        u = _current.get()
        if u:
            return u
        admins = self.root.get("admins") or []
        return str(admins[0]) if admins else "_default"

    @property
    def chat_id(self) -> int | None:
        try:
            return int(self.uid)
        except ValueError:
            return None

    @property
    def data(self) -> dict:
        users = self.root["users"]
        if self.uid not in users and "_default" in users and self.uid != "_default" and \
                str(self.uid) in map(str, self.root.get("admins", [])):
            users[self.uid] = users.pop("_default")      # first owner claims data made before /start
        u = users.setdefault(self.uid, _fresh_user())
        for k, v in USER_DEFAULT.items():
            if k not in u:
                u[k] = json.loads(json.dumps(v))
        return u

    def all_users(self) -> list[int]:
        return sorted(set(self.root["members"]) | set(self.root["admins"]))

    # ---- membership ----
    def is_admin(self, chat_id) -> bool:
        return int(chat_id) in self.root["admins"]

    def is_member(self, chat_id) -> bool:
        return int(chat_id) in self.root["members"] or self.is_admin(chat_id)

    def add_member(self, chat_id, name: str = "", admin: bool = False):
        cid = int(chat_id)
        if cid not in self.root["members"]:
            self.root["members"].append(cid)
        if admin and cid not in self.root["admins"]:
            self.root["admins"].append(cid)
        if name:
            self.root["names"][str(cid)] = name
        self.save(str(cid))

    def remove_member(self, chat_id) -> bool:
        cid = int(chat_id)
        if cid not in self.root["members"] or cid in self.root["admins"]:
            return False
        self.root["members"].remove(cid)
        self.save()
        return True

    def save(self, uid: str | None = None):
        with self._lock:
            tmp = PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.root, indent=1))
            tmp.replace(PATH)
        if self.on_change:
            self.on_change(uid or self.uid)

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
            added = self.data.setdefault("added", {})
            if sym not in added:
                added[sym] = time.time()           # for split/bonus adjustments later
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
        before = {s: list(l) for s, l in (self.data.get("lots") or {}).items()}
        if replace_all:
            self.holdings.clear()
            self.data["lots"] = {}
        for sym, v in items.items():
            qty, avg = v[0], v[1]
            when = v[2] if len(v) > 2 else None
            self.data.setdefault("lots", {})[sym] = [{"qty": qty, "price": round(avg, 4), "date": when}]
        keep_dates(before, self.data.get("lots") or {})
        for sym in items:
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
        """Symbols any user needs refreshed."""
        out: set[str] = set()
        for u in self.root["users"].values():
            out |= set(u.get("holdings", {})) | set(u.get("watchlist", [])) | {a["symbol"] for a in u.get("alerts", [])} \
                | set(u.get("plans", {}))
        return out


def keep_dates(old: dict, new: dict) -> int:
    """After an import: a file without buy dates mustn't wipe the dates already set. A stock whose
    share count and average price didn't change keeps its old purchases."""
    n = 0
    for sym, lots in new.items():
        was = old.get(sym) or []
        if any(l.get("date") for l in lots) or not any(l.get("date") for l in was):
            continue
        q1, q2 = sum(l["qty"] for l in was), sum(l["qty"] for l in lots)
        if not q2 or abs(q1 - q2) > 1e-6:
            continue
        a1, a2 = (sum(l["qty"] * l["price"] for l in x) / q2 for x in (was, lots))
        if a2 and abs(a1 / a2 - 1) < 0.005:
            new[sym] = was
            n += 1
    return n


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
    return {"rows": rows, "no_price": sum(1 for r in rows if not r["ltp"]),      # counted at cost: totals incomplete
            "invested": round(invested, 2), "current": round(current, 2),
            "pnl": round(current - invested, 2),
            "pnl_pct": round((current - invested) / invested * 100, 2) if invested else 0,
            "day_change": round(day, 2),
            "day_pct": round(day / prev_val * 100, 2) if prev_val else 0}
