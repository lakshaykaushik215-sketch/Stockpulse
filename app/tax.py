"""Lots, sells, realised profit and Indian capital-gains tax estimates for listed shares.

Rules used (listed equity, STT paid; Budget 2024 rates, unchanged by Budget 2026 for FY 2026-27):
  - Held more than 12 months -> long-term (LTCG) 12.5% on gains above Rs 1.25 lakh per financial year
  - Held 12 months or less   -> short-term (STCG) 20%
  - Short-term losses can offset short- and long-term gains; long-term losses only long-term gains
  - 4% health & education cess on the tax. Surcharge, grandfathering (pre-Feb 2018 buys),
    brokerage and STT are not included, so treat this as an estimate.
"""
import re
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
STCG_RATE, LTCG_RATE, LTCG_EXEMPT, CESS = 0.20, 0.125, 125000.0, 0.04


def today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def parse_date(s: str) -> str | None:
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%Y", "%d %b %Y", "%d%b%Y", "%b-%Y", "%b %Y"):
        try:
            d = datetime.strptime(s, fmt)
            return d.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


DATE_RE = re.compile(r"\b(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{4}|\d{1,2}[- ]?[A-Za-z]{3}[- ]?\d{4})\b")


def pull_date(text: str) -> tuple[str, str | None]:
    """Remove a date from a line, returning (rest, 'YYYY-MM-DD' or None)."""
    m = DATE_RE.search(text)
    if not m:
        return text, None
    d = parse_date(m.group(1))
    return (text[:m.start()] + " " + text[m.end():]).strip(), d


def fy_of(d: str) -> str:
    if not d or not re.match(r"\d{4}-\d{2}", str(d)):
        return "unknown"
    y, m = int(d[:4]), int(d[5:7])
    start = y if m >= 4 else y - 1
    return f"{start}-{str(start + 1)[2:]}"


def current_fy() -> str:
    return fy_of(today())


def is_long_term(buy: str | None, sell: str) -> bool | None:
    if not buy:
        return None
    b, s = date.fromisoformat(buy), date.fromisoformat(sell)
    try:
        anniversary = b.replace(year=b.year + 1)
    except ValueError:              # 29 Feb
        anniversary = b + timedelta(days=365)
    return s > anniversary


def tax_estimate(st_gain: float, lt_gain: float) -> dict:
    st, lt = st_gain, lt_gain
    if st < 0:                      # short-term loss can offset long-term gains
        lt, st = lt + st, 0.0
        if lt < 0:
            st, lt = lt, 0.0        # leftover loss (carry forward)
    lt_taxable = max(0.0, lt - LTCG_EXEMPT)
    st_tax = max(0.0, st) * STCG_RATE
    lt_tax = lt_taxable * LTCG_RATE
    total = (st_tax + lt_tax) * (1 + CESS)
    return {"st_net": round(st, 2), "lt_net": round(lt, 2), "lt_exempt_used": round(min(max(lt, 0), LTCG_EXEMPT), 2),
            "lt_taxable": round(lt_taxable, 2), "st_tax": round(st_tax, 2), "lt_tax": round(lt_tax, 2),
            "total_tax": round(total, 2), "exempt_left": round(max(0.0, LTCG_EXEMPT - max(lt, 0)), 2)}
