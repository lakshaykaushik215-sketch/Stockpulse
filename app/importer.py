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


def _table_rows(data: bytes, filename: str) -> list[list]:
    name = filename.lower()
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        out = []
        for ws in wb.worksheets:
            out.extend([list(r) for r in ws.iter_rows(values_only=True)])
        return out
    text = data.decode("utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4000], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [r for r in csv.reader(io.StringIO(text), dialect)]


def parse_file(data: bytes, filename: str) -> tuple[list[dict], list[str]]:
    table = _table_rows(data, filename)
    for hi, header in enumerate(table[:40]):           # broker files often have title rows first
        si, qi = _find(header, SYM_HEADERS), _find(header, QTY_HEADERS)
        if si is None or qi is None or si == qi:
            continue
        ai, ii = _find(header, AVG_HEADERS), _find(header, ISIN_HEADERS)
        rows, bad = [], []
        for r in table[hi + 1:]:
            if not r or si >= len(r) or not str(r[si] or "").strip():
                continue
            label = str(r[si]).strip()
            if label.lower() in ("total", "grand total"):
                continue
            qty = _num(r[qi]) if qi < len(r) else None
            avg = _num(r[ai]) if ai is not None and ai < len(r) else None
            if not qty or qty <= 0:
                bad.append(label)
                continue
            isin = str(r[ii]).strip() if ii is not None and ii < len(r) and r[ii] else ""
            rows.append({"query": label, "isin": isin, "qty": qty, "avg": avg, "line": label})
        return rows, bad
    if filename.lower().endswith((".txt", ".csv")):    # no header row: treat it like a pasted list
        return parse_text(data.decode("utf-8-sig", errors="replace").replace(",", " "))
    return [], ["Couldn't find Symbol and Quantity columns in this file"]
