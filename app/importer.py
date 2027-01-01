"""Bulk portfolio import: a pasted list, or a holdings file exported from a broker
(Zerodha, Groww, Upstox, Angel One, ...) as CSV or Excel."""
import csv
import io
import re

SYM_HEADERS = ("trading symbol", "tradingsymbol", "symbol", "instrument", "scrip", "stock name",
               "stock", "company", "security", "name")
QTY_HEADERS = ("quantity", "qty", "shares", "units", "holding")
AVG_HEADERS = ("average buy price", "avg. cost", "avg cost", "average price", "avg price", "average cost",
               "buy average", "buy avg", "avg", "average", "buy price", "cost price", "purchase price", "cost")
ISIN_HEADERS = ("isin",)
EXCH_HEADERS = ("exchange", "exch", "exchange name")
DATE_HEADERS = ("buy date", "purchase date", "trade date", "date of purchase", "date")


def _num(x) -> float | None:
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = re.sub(r"[₹,\s]|rs\.?|inr", "", str(x), flags=re.I)
    try:
        return float(s)
    except ValueError:
        return None


def parse_text(text: str) -> tuple[list[dict], list[str]]:
    """Lines like 'RELIANCE 10 1250', 'INFY, 5, 1500', 'TCS 2 @ ₹3,400', 'Tata Motors 20 760'."""
    rows, bad = [], []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("/"):
            continue
        from .tax import pull_date
        clean, when = pull_date(line)
        clean = re.sub(r"(?i)\brs\.?|₹|inr", " ", clean)
        clean = re.sub(r"\s[-–—]+(?=\s)", " ", clean)            # 'SBIN - 50 - 610' -> 'SBIN 50 610'
        all_thousands = all(re.match(r"\d,\d", clean[max(0, i - 1):i + 2]) for i, c in enumerate(clean) if c == ",")
        if all_thousands or ", " in clean:
            clean = re.sub(r"(?<=\d),(?=\d)", "", clean)      # 1,500.50 -> 1500.50 (commas+spaces used as separators)
        clean = re.sub(r"[,;|@:\t]", " ", clean)
        clean = re.sub(r"(?i)\b(qty|quantity|shares?|avg|price|at|x)\b", " ", clean)
        toks = clean.split()
        nums = []
        while toks and _num(toks[-1]) is not None and len(nums) < 2:
            nums.insert(0, _num(toks.pop()))
        if not toks or not nums:
            bad.append(line)
            continue
        qty = nums[0]
        avg = nums[1] if len(nums) > 1 else None
        if qty <= 0:
            bad.append(line)
            continue
        rows.append({"query": " ".join(toks), "qty": qty, "avg": avg, "line": line, "date": when})
    return rows, bad


def _find(header: list[str], names) -> int | None:
    h = [str(c or "").strip().lower() for c in header]
    for n in names:                       # exact match first, in priority order
        for i, c in enumerate(h):
            if c == n:
                return i
    for n in names:
        for i, c in enumerate(h):
            if n in c and "ltp" not in c and "value" not in c and "p&l" not in c:
                return i
    return None


def _sheets(data: bytes, filename: str) -> list[tuple[str, list[list]]]:
    """[(sheet name, rows)]. CSV/text files count as one sheet."""
    name = filename.lower()
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        return [(ws.title, [list(r) for r in ws.iter_rows(values_only=True)]) for ws in wb.worksheets]
    text = data.decode("utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4000], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [("file", [r for r in csv.reader(io.StringIO(text), dialect)])]


def _date(v) -> str | None:
    from datetime import date, datetime
    from .tax import parse_date
    if isinstance(v, (datetime, date)):
        return v.strftime("%Y-%m-%d")
    if v is None or str(v).strip() == "":
        return None
    return parse_date(str(v).strip().split(" ")[0])


def parse_file_report(data: bytes, filename: str) -> tuple[list[dict], list[str], dict]:
    """Like parse_file, plus a report of what was read: sheets, header row, columns used, skipped rows."""
    report = {"file": filename, "sheets": [], "used": [], "skipped": []}
    rows, bad = [], []
    for title, table in _sheets(data, filename):
        report["sheets"].append(f"{title} ({len(table)} rows)")
        found = False
        for hi, header in enumerate(table[:40]):           # broker files often have title rows first
            si, qi = _find(header, SYM_HEADERS), _find(header, QTY_HEADERS)
            if si is None or qi is None or si == qi:
                continue
            ai, ii, di = _find(header, AVG_HEADERS), _find(header, ISIN_HEADERS), _find(header, DATE_HEADERS)
            xi = _find(header, EXCH_HEADERS)
            if di in (si, qi, ai):
                di = None
            col = lambda i: str(header[i]).strip() if i is not None else None  # noqa: E731
            used = {"sheet": title, "header_row": hi + 1, "symbol": col(si), "quantity": col(qi),
                    "avg_price": col(ai), "isin": col(ii), "buy_date": col(di), "rows": 0}
            for n, r in enumerate(table[hi + 1:], start=hi + 2):
                if not r or si >= len(r) or not str(r[si] or "").strip():
                    continue
                label = str(r[si]).strip()
                if label.lower() in ("total", "grand total", "net total"):
                    continue
                qty = _num(r[qi]) if qi < len(r) else None
                avg = _num(r[ai]) if ai is not None and ai < len(r) else None
                if not qty or qty <= 0:
                    bad.append(label)
                    report["skipped"].append(f"{title} row {n}: {label} (quantity "
                                             f"{'missing' if qty is None else 'is ' + str(r[qi])})")
                    continue
                isin = str(r[ii]).strip() if ii is not None and ii < len(r) and r[ii] else ""
                when = _date(r[di]) if di is not None and di < len(r) else None
                exch = str(r[xi]).strip().upper() if xi is not None and xi < len(r) and r[xi] else ""
                rows.append({"query": label, "isin": isin, "qty": qty, "avg": avg, "line": label, "date": when,
                             "exch": exch})
                used["rows"] += 1
            report["used"].append(used)
            found = True
            break
        if not found and table:
            report["skipped"].append(f"Sheet {title}: not read (no stock name and quantity columns found)")
    if not report["used"]:
        report["skipped"] = [x for x in report["skipped"] if not x.startswith("Sheet ")]
        if filename.lower().endswith((".txt", ".csv")):    # no header row: treat it like a pasted list
            rows, bad = parse_text(data.decode("utf-8-sig", errors="replace").replace(",", " "))
            report["used"].append({"sheet": "file", "header_row": None, "symbol": "(no header: read as a list)",
                                   "quantity": None, "avg_price": None, "isin": None, "buy_date": None,
                                   "rows": len(rows)})
            report["skipped"] += [f"{b} (couldn't read)" for b in bad]
        else:
            bad = ["Couldn't find Symbol and Quantity columns in this file"]
            report["skipped"].append(bad[0])
    return rows, bad, report


def parse_file(data: bytes, filename: str) -> tuple[list[dict], list[str]]:
    rows, bad, _ = parse_file_report(data, filename)
    return rows, bad
