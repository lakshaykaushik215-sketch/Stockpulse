"""Read a broker Excel/CSV statement completely: trade history (tradebook), profit & loss
statements with sold shares, and current holdings. Works with Zerodha, Groww, Angel One,
Upstox and most other brokers by recognising column headings.

Everything comes out in one shape:
  buys/sells  - transactions: {label, isin, date, side, qty, price}        (tradebook)
  closed      - sold positions: {label, isin, qty, buy_date, buy_price, sell_date, sell_price, profit}
  open        - shares still held: {label, isin, qty, avg, date}
  summary     - per-stock realised profit with no dates (Zerodha P&L summary)
"""
import re
from datetime import date, datetime

from .importer import _num, _sheets
from .tax import parse_date

# field -> heading names, most specific first. Headings are compared lower-case, without punctuation.
FIELDS = {
    "symbol": ["trading symbol", "tradingsymbol", "symbol", "scrip name", "scrip", "stock name", "stock",
               "security name", "security", "instrument", "company name", "company", "share name", "name"],
    "isin": ["isin", "isin code"],
    "side": ["trade type", "buy sell", "buysell", "transaction type", "txn type", "side", "action", "type", "b s"],
    "date": ["trade date", "order execution time", "execution time", "transaction date", "date"],
    "qty": ["quantity", "qty", "shares", "no of shares", "units", "traded qty", "net qty"],
    "price": ["trade price", "price", "rate", "traded price", "avg price", "average price", "net rate"],
    "buy_date": ["buy date", "entry date", "purchase date", "date of purchase", "acquisition date", "buy trade date"],
    "sell_date": ["sell date", "exit date", "sale date", "date of sale", "sell trade date", "transfer date"],
    "buy_qty": ["buy qty", "buy quantity", "bought qty"],
    "sell_qty": ["sell qty", "sell quantity", "sold qty"],
    "buy_price": ["buy price", "buy rate", "buy avg", "buy average", "avg buy price", "average buy price",
                  "purchase price", "entry price", "buy avg price", "cost price", "avg cost", "average cost"],
    "sell_price": ["sell price", "sell rate", "sell avg", "sell average", "avg sell price", "average sell price",
                   "sale price", "exit price", "sell avg price"],
    "buy_value": ["buy value", "buy amount", "purchase value", "cost of acquisition", "buy val", "total buy value",
                  "invested value", "invested amount", "investment value"],
    "sell_value": ["sell value", "sell amount", "sale value", "sale consideration", "sell val", "total sell value",
                   "full value of consideration"],
    "profit": ["realised p l", "realized p l", "realised pnl", "realized pnl", "realised profit", "realized profit",
               "profit loss", "profit", "p l", "pnl", "gain loss", "net p l", "capital gain"],
    "open_qty": ["open quantity", "open qty", "holding qty", "quantity available", "closing qty", "balance qty"],
    "open_value": ["open value", "holding value at cost"],
    "avg": ["average buy price", "avg buy price", "average price", "avg price", "avg cost", "average cost",
            "buy average", "cost price"],
}


def _norm(h) -> str:
    s = str(h or "").strip().lower()
    s = s.replace("&", " ").replace("/", " ").replace("_", " ").replace(".", " ").replace("-", " ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _map_header(row) -> dict:
    """{field: column index} for one heading row."""
    cells = [_norm(c) for c in row]
    out, taken = {}, set()
    # exact matches first (most reliable), then "starts with"
    for mode in ("exact", "starts"):
        for field, names in FIELDS.items():
            if field in out:
                continue
            for n in names:
                hit = None
                for i, c in enumerate(cells):
                    if i in taken or not c:
                        continue
                    if (mode == "exact" and c == n) or (mode == "starts" and c.startswith(n + " ")
                                                        and not re.search(r"\b(ltp|pct|percent|charges|value unreal|discrepant|pledged|long term|short term|"
                                                                          r"t1|blocked|collateral|type)\b", c)):
                        hit = i
                        break
                if hit is not None:
                    out[field] = hit
                    taken.add(hit)
                    break
    # "Open Value Unrealized P&L" style headings belong to open positions, not realised profit
    if "profit" in out and "unreal" in cells[out["profit"]]:
        out.pop("profit")
    if "price" in out and "avg" in out and out["price"] == out["avg"]:
        out.pop("avg")
    return out


def _kind(f: dict) -> str | None:
    if "symbol" not in f:
        return None
    if "side" in f and ("qty" in f) and ("price" in f) and ("date" in f):
        return "tradebook"
    has_sell = any(k in f for k in ("sell_price", "sell_value", "sell_date"))
    has_buy = any(k in f for k in ("buy_price", "buy_value", "buy_date"))
    per_trade = any(k in f for k in ("buy_price", "sell_price", "buy_date", "sell_date"))
    if has_sell and has_buy and per_trade and any(k in f for k in ("qty", "buy_qty", "sell_qty")):
        return "closed"
    if "profit" in f and ("buy_value" in f or "sell_value" in f) and not has_buy:
        return "summary"
    if "buy_value" in f and "sell_value" in f:
        return "summary"
    if any(k in f for k in ("qty", "open_qty")) and any(k in f for k in ("avg", "price", "buy_price", "buy_value", "open_value")):
        return "holdings"
    if "qty" in f or "open_qty" in f:
        return "holdings"
    return None


def _score(f: dict) -> int:
    return len(f) + (5 if _kind(f) else 0)


def _date(v) -> str | None:
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, (int, float)) and 20000 < v < 80000:          # Excel serial date
        from datetime import timedelta
        return (datetime(1899, 12, 30) + timedelta(days=float(v))).strftime("%Y-%m-%d")
    s = str(v or "").strip()
    if not s:
        return None
    s = s.replace("T", " ").split(" ")[0]
    return parse_date(s)


def _side(v) -> str | None:
    s = str(v or "").strip().lower()
    if s in ("b", "buy", "bought", "purchase", "p", "buy order") or s.startswith("buy"):
        return "buy"
    if s in ("s", "sell", "sold", "sale") or s.startswith("sell"):
        return "sell"
    return None


def _cell(r, f, k):
    i = f.get(k)
    return r[i] if i is not None and i < len(r) else None


SKIP_LABELS = re.compile(r"^(total|grand total|net total|sub ?total|summary|charges|net|disclaimer)\b", re.I)


def parse(data: bytes, filename: str) -> dict:
    out = {"file": filename, "buys_sells": [], "closed": [], "open": [], "summary": [],
           "sheets": [], "used": [], "skipped": []}
    for title, table in _sheets(data, filename):
        out["sheets"].append(f"{title} ({len(table)} rows)")
        # a sheet can hold more than one table (e.g. Zerodha: equity, then mutual funds)
        hi = 0
        found_any = False
        while hi < len(table):
            best, best_i = None, None
            for i in range(hi, min(len(table), hi + 40)):
                f = _map_header(table[i])
                if _kind(f) and (best is None or _score(f) > _score(best)):
                    best, best_i = f, i
                    if _score(best) >= 9:
                        break
            if best is None:
                break
            found_any = True
            kind = _kind(best)
            used = {"sheet": title, "header_row": best_i + 1, "kind": kind, "rows": 0,
                    "columns": {k: str(table[best_i][i]).strip() for k, i in best.items()}}
            end = best_i + 1
            blank_run = 0
            for n in range(best_i + 1, len(table)):
                r = table[n]
                end = n + 1
                if not r or all(c is None or str(c).strip() == "" for c in r):
                    blank_run += 1
                    if blank_run >= 2 and used["rows"]:
                        break
                    continue
                blank_run = 0
                if n > best_i + 1 and _kind(_map_header(r)) and len(_map_header(r)) >= 3:
                    end = n                       # the next table starts here
                    break
                label = str(_cell(r, best, "symbol") or "").strip()
                if not label or SKIP_LABELS.match(label):
                    continue
                isin = str(_cell(r, best, "isin") or "").strip()
                isin = isin if re.fullmatch(r"IN[A-Z0-9]{10}", isin) else ""
                row_no = n + 1
                if kind == "tradebook":
                    side, qty, price, d = (_side(_cell(r, best, "side")), _num(_cell(r, best, "qty")),
                                           _num(_cell(r, best, "price")), _date(_cell(r, best, "date")))
                    if not side or not qty or qty <= 0 or not price or not d:
                        out["skipped"].append(f"{title} row {row_no}: {label} (missing buy/sell, quantity, price or date)")
                        continue
                    out["buys_sells"].append({"label": label, "isin": isin, "date": d, "side": side,
                                              "qty": abs(qty), "price": price, "row": row_no})
                elif kind == "closed":
                    qty = _num(_cell(r, best, "qty")) or _num(_cell(r, best, "sell_qty")) or _num(_cell(r, best, "buy_qty"))
                    bv, sv = _num(_cell(r, best, "buy_value")), _num(_cell(r, best, "sell_value"))
                    bp = _num(_cell(r, best, "buy_price")) or (bv / qty if bv and qty else None)
                    sp = _num(_cell(r, best, "sell_price")) or (sv / qty if sv and qty else None)
                    bd, sd = _date(_cell(r, best, "buy_date")), _date(_cell(r, best, "sell_date"))
                    profit = _num(_cell(r, best, "profit"))
                    if not qty or qty <= 0:
                        out["skipped"].append(f"{title} row {row_no}: {label} (no quantity)")
                        continue
                    if not sp and not sd:                 # bought, not sold yet
                        if bp:
                            out["open"].append({"label": label, "isin": isin, "qty": qty, "avg": bp, "date": bd,
                                                "row": row_no})
                            used["rows"] += 1
                        else:
                            out["skipped"].append(f"{title} row {row_no}: {label} (no buy price)")
                        continue
                    if not bp and profit is not None and sp:
                        bp = sp - profit / qty
                    if not bp or not sp:
                        out["skipped"].append(f"{title} row {row_no}: {label} (missing buy or sell price)")
                        continue
                    out["closed"].append({"label": label, "isin": isin, "qty": abs(qty), "buy_date": bd, "buy_price": bp,
                                          "sell_date": sd, "sell_price": sp, "profit": profit, "row": row_no})
                elif kind == "summary":
                    profit = _num(_cell(r, best, "profit"))
                    bv, sv = _num(_cell(r, best, "buy_value")), _num(_cell(r, best, "sell_value"))
                    oq = _num(_cell(r, best, "open_qty"))
                    qty = _num(_cell(r, best, "qty"))
                    if profit is None and bv is not None and sv is not None and not oq:
                        profit = sv - bv
                    if profit:
                        out["summary"].append({"label": label, "isin": isin, "qty": qty, "buy_value": bv,
                                               "sell_value": sv, "profit": profit, "row": row_no})
                    if oq and oq > 0:
                        ov = _num(_cell(r, best, "open_value"))
                        avg = (ov / oq) if ov else None
                        out["open"].append({"label": label, "isin": isin, "qty": oq, "avg": avg, "date": None,
                                            "row": row_no})
                else:   # holdings
                    qty = _num(_cell(r, best, "open_qty")) or _num(_cell(r, best, "qty"))
                    avg = (_num(_cell(r, best, "avg")) or _num(_cell(r, best, "buy_price"))
                           or _num(_cell(r, best, "price")))
                    if not avg:
                        bv = _num(_cell(r, best, "buy_value")) or _num(_cell(r, best, "open_value"))
                        avg = bv / qty if bv and qty else None
                    if not qty or qty <= 0:
                        out["skipped"].append(f"{title} row {row_no}: {label} (quantity "
                                              f"{'missing' if qty is None else 'is 0'})")
                        continue
                    out["open"].append({"label": label, "isin": isin, "qty": qty, "avg": avg,
                                        "date": _date(_cell(r, best, "buy_date")) or _date(_cell(r, best, "date")),
                                        "row": row_no})
                used["rows"] += 1
            out["used"].append(used)
            hi = max(end, best_i + 1)
        if not found_any and table:
            out["skipped"].append(f"Sheet {title}: not read (no stock and quantity columns found)")
    return out


def kind_of(st: dict) -> str:
    if st["buys_sells"]:
        return "tradebook"
    if st["closed"] or st["summary"]:
        return "history"
    if st["open"]:
        return "holdings"
    return "empty"


# ---------------------------------------------------------------- turn into lots and trades
def replay(buys_sells: list[dict]) -> tuple[dict, list[dict], list[str]]:
    """FIFO over a tradebook. Returns ({key: [lots]}, closed trades, warnings). key = (label, isin)."""
    from .tax import is_long_term
    lots: dict = {}
    trades, warn = [], []
    order = sorted(enumerate(buys_sells), key=lambda t: (t[1]["date"], 0 if t[1]["side"] == "buy" else 1, t[0]))
    for _, t in order:
        key = t["isin"] or t["label"].upper()
        book = lots.setdefault(key, [])
        if t["side"] == "buy":
            book.append({"qty": t["qty"], "price": t["price"], "date": t["date"], "label": t["label"], "isin": t["isin"]})
            continue
        left = t["qty"]
        cost = st = lt = unknown = 0.0
        first_buy = None
        while left > 1e-9 and book:
            l = book[0]
            take = min(l["qty"], left)
            c = take * l["price"]
            g = take * t["price"] - c
            cost += c
            first_buy = first_buy or l["date"]
            term = is_long_term(l["date"], t["date"])
            if term is None:
                unknown += g
            elif term:
                lt += g
            else:
                st += g
            l["qty"] -= take
            left -= take
            if l["qty"] <= 1e-9:
                book.pop(0)
        sold = t["qty"] - left
        if left > 1e-9:
            warn.append(f"{t['label']}: sold {t['qty']:g} on {t['date']} but the file shows only {sold:g} bought "
                        "before that (the rest was bought before this file starts)")
            unknown += left * t["price"]          # no cost known for these
        trades.append({"label": t["label"], "isin": t["isin"], "qty": t["qty"], "price": t["price"], "date": t["date"],
                       "cost": round(cost, 2), "st": round(st, 2), "lt": round(lt, 2), "unknown": round(unknown, 2),
                       "buy_date": first_buy, "buy_price": round(cost / sold, 4) if sold else None,
                       "no_cost_qty": round(left, 6) if left > 1e-9 else 0})
    return lots, trades, warn


def closed_to_trades(closed: list[dict]) -> list[dict]:
    from .tax import is_long_term, today
    out = []
    for c in closed:
        cost = c["qty"] * c["buy_price"]
        gain = c["qty"] * c["sell_price"] - cost
        term = is_long_term(c["buy_date"], c["sell_date"] or today()) if c["buy_date"] and c["sell_date"] else None
        out.append({"label": c["label"], "isin": c["isin"], "qty": c["qty"], "price": round(c["sell_price"], 4),
                    "date": c["sell_date"] or "", "cost": round(cost, 2),
                    "st": round(gain, 2) if term is False else 0.0, "lt": round(gain, 2) if term else 0.0,
                    "unknown": round(gain, 2) if term is None else 0.0,
                    "buy_date": c["buy_date"], "buy_price": round(c["buy_price"], 4)})
    return out
