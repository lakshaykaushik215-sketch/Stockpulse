"""Extra information for the advice, beyond one stock's own price:

- Market mood: is the Nifty in an up or down trend? Most stocks follow the market.
- Sector mood: the stock's sector index (Nifty IT, Bank, Pharma…).
- Delivery %: from NSE's daily file (sec_bhavdata_full), the share of traded shares that were
  actually taken home, not bought and sold the same day. Rising delivery on an up day = real buying.
- Big investors: FII and DII buying or selling for the whole market (NSE), best effort.
- Company numbers: profit growth, return on equity, debt and valuation (Yahoo).
- NSE company announcements (filings) as extra, official news, best effort.

Everything is cached and every source can fail without breaking the advice: a missing source
simply doesn't count.
"""
import asyncio
import csv
import io
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0 Safari/537.36", "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}

SECTOR_INDEX = {"Banks": "^NSEBANK", "IT": "^CNXIT", "Pharma & health": "^CNXPHARMA", "Cars & auto": "^CNXAUTO",
                "FMCG": "^CNXFMCG", "Metals": "^CNXMETAL", "Metals & materials": "^CNXMETAL",
                "Oil & gas": "^CNXENERGY", "Power": "^CNXENERGY", "Real estate": "^CNXREALTY",
                "Infra & capital goods": "^CNXINFRA", "Cement & building": "^CNXINFRA",
                "Consumer & retail": "^CNXCONSUM", "Telecom": "^CNXMEDIA", "Telecom & media": "^CNXMEDIA",
                "Finance": "NIFTY_FIN_SERVICE.NS"}
_cache: dict = {}


def _get(key, ttl):
    hit = _cache.get(key)
    return hit[1] if hit and time.time() - hit[0] < ttl else None


def _put(key, val):
    _cache[key] = (time.time(), val)
    return val


# ---------------------------------------------------------------- trend mood of an index
def mood(days: list) -> dict | None:
    """days: [(ts, close, vol)]. score -2..+2 from the 50-day average and the last month."""
    c = [d[1] for d in days if d[1]]
    if len(c) < 60:
        return None
    p = c[-1]
    s20, s50 = sum(c[-20:]) / 20, sum(c[-50:]) / 50
    r5, r20 = p / c[-6] - 1, p / c[-21] - 1
    score = (1 if p > s50 else -1) + (1 if r20 > 0.01 else -1 if r20 < -0.01 else 0)
    if p < s20 and r5 < -0.02:
        score -= 1                       # falling right now
    score = max(-2, min(2, score))
    word = {2: "strong", 1: "positive", 0: "mixed", -1: "weak", -2: "falling"}[score]
    return {"score": score, "word": word, "r5": round(r5 * 100, 2), "r20": round(r20 * 100, 2),
            "above50": p > s50}


async def market_mood(source) -> dict | None:
    hit = _get("market", 3600)
    if hit is not None:
        return hit or None
    from . import pool
    try:
        m = mood(await pool.daily(source, "^NSEI"))
    except Exception:  # noqa: BLE001
        m = None
    return _put("market", m or {}) or None


async def sector_mood(source, sym: str) -> dict | None:
    from . import pool, sectors
    try:
        sec = await sectors.sector_of(source, sym)
    except Exception:  # noqa: BLE001
        return None
    idx = SECTOR_INDEX.get(sec)
    if not idx:
        return None
    key = "sector " + idx
    hit = _get(key, 3600)
    if hit is None:
        try:
            hit = _put(key, mood(await pool.daily(source, idx)) or {})
        except Exception:  # noqa: BLE001
            hit = _put(key, {})
    return (hit | {"sector": sec, "index": idx}) if hit else None


# ---------------------------------------------------------------- NSE: delivery %, FII/DII, filings
_nse_client: httpx.AsyncClient | None = None
_nse_cookie_at = 0.0


_down_until = 0.0


def nse_down(minutes: int = 60):
    """NSE often blocks cloud servers: after a failure, leave it alone for a while."""
    global _down_until
    _down_until = time.time() + minutes * 60


def nse_ok() -> bool:
    return time.time() >= _down_until


async def _nse() -> httpx.AsyncClient:
    """NSE's website wants a browser-like visit first (cookies) before its data pages answer."""
    global _nse_client, _nse_cookie_at
    if _nse_client is None:
        _nse_client = httpx.AsyncClient(timeout=15, headers=UA, follow_redirects=True)
    if time.time() - _nse_cookie_at > 1800:
        try:
            await _nse_client.get("https://www.nseindia.com/")
        except Exception:  # noqa: BLE001
            pass
        _nse_cookie_at = time.time()
    return _nse_client


def parse_bhav(text: str) -> dict:
    """sec_bhavdata_full CSV -> {SYMBOL: (close, traded qty, delivery %)} for EQ/BE shares."""
    out = {}
    rd = csv.reader(io.StringIO(text))
    head = [h.strip().upper() for h in next(rd, [])]
    try:
        i_s, i_se, i_c, i_q, i_d = (head.index(k) for k in ("SYMBOL", "SERIES", "CLOSE_PRICE", "TTL_TRD_QNTY", "DELIV_PER"))
    except ValueError:
        return out
    for row in rd:
        if len(row) <= max(i_s, i_se, i_c, i_q, i_d):
            continue
        if row[i_se].strip() not in ("EQ", "BE"):
            continue
        try:
            out[row[i_s].strip()] = (float(row[i_c]), float(row[i_q]), float(row[i_d]))
        except ValueError:
            continue
    return out


def delivery_cached() -> list:
    """Whatever delivery data we already have (fetched in the background), never waits."""
    hit = _cache.get("bhav")
    return hit[1] if hit and time.time() - hit[0] < 20 * 3600 else []


async def delivery_history(days_wanted: int = 10) -> list[tuple[str, dict]]:
    """[(date, {SYMBOL: (close, qty, deliv%)})] for the last trading days, newest last. Cached 6 h."""
    hit = _get("bhav", 6 * 3600)
    if hit is not None:
        return hit
    if not nse_ok():
        return delivery_cached()
    c = await _nse()
    got = []
    d = datetime.now(IST).date()
    tries = fails = 0
    while len(got) < days_wanted and tries < days_wanted + 8 and fails < 4:
        tries += 1
        if d.weekday() < 5:
            url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv"
            try:
                r = await c.get(url)
                if r.status_code == 200 and "SYMBOL" in r.text[:200].upper():
                    got.append((d.isoformat(), parse_bhav(r.text)))
                    fails = 0
                elif r.status_code != 404:       # 404 = holiday; anything else = blocked or down
                    fails += 1
            except Exception as e:  # noqa: BLE001
                fails += 1
                log.info("NSE delivery file %s: %s", d, e)
            await asyncio.sleep(0.3)
        d -= timedelta(days=1)
    got.reverse()
    if not got:
        nse_down()
        return delivery_cached()
    return _put("bhav", got)


def delivery_signal(hist: list[tuple[str, dict]], sym: str) -> dict | None:
    """Today's delivery % vs its recent average, read together with the price move."""
    base = sym.rsplit(".", 1)[0].upper()
    rows = [(day, m[base]) for day, m in hist if base in m]
    if len(rows) < 4:
        return None
    today = rows[-1][1]
    prev = rows[-2][1]
    avg = sum(r[1][2] for r in rows[:-1]) / (len(rows) - 1)
    up = today[0] > prev[0]
    ratio = today[2] / avg if avg else 1
    score = 0
    if ratio >= 1.2 and up:
        score = 1
        word = "more real buying than usual on an up day"
    elif ratio >= 1.2 and not up:
        score = -1
        word = "more real selling than usual on a down day"
    elif today[2] >= 60 and up:
        score = 1
        word = "high delivery (most buyers kept the shares)"
    else:
        word = "normal"
    return {"score": score, "pct": round(today[2], 1), "avg": round(avg, 1), "word": word, "day": rows[-1][0]}


async def fii_dii() -> dict | None:
    """Market-wide buying/selling by foreign (FII) and Indian (DII) institutions, latest day. Best effort."""
    hit = _get("fiidii", 3 * 3600)
    if hit is not None or not nse_ok():
        return hit or None
    try:
        c = await _nse()
        r = await c.get("https://www.nseindia.com/api/fiidiiTradeReact", headers={"Referer": "https://www.nseindia.com/"})
        rows = r.json()
        out = {}
        for row in rows:
            cat = str(row.get("category", "")).upper()
            net = float(str(row.get("netValue", "0")).replace(",", ""))
            if "FII" in cat or "FPI" in cat:
                out["fii"] = net
            elif "DII" in cat:
                out["dii"] = net
            out["date"] = row.get("date")
        return _put("fiidii", out if "fii" in out else {}) or None
    except Exception as e:  # noqa: BLE001
        log.info("FII/DII: %s", e)
        nse_down()
        return _put("fiidii", {}) or None


async def announcements(sym: str, limit: int = 5) -> list[dict]:
    """Official company filings on NSE (results, orders, board meetings…) as news items. Best effort."""
    if not sym.endswith(".NS") or not nse_ok():
        return []
    base = sym[:-3]
    key = "ann " + base
    hit = _get(key, 3 * 3600)
    if hit is not None:
        return hit[:limit]
    items = []
    try:
        c = await _nse()
        r = await c.get("https://www.nseindia.com/api/corporate-announcements",
                        params={"index": "equities", "symbol": base},
                        headers={"Referer": "https://www.nseindia.com/companies-listing/corporate-filings-announcements"})
        data = r.json()
        for a in (data if isinstance(data, list) else data.get("data", []))[:15]:
            desc = (a.get("desc") or "").strip()
            text = (a.get("attchmntText") or "").strip().replace("\n", " ")
            when = a.get("an_dt") or a.get("sort_date") or ""
            try:
                ts = datetime.strptime(when[:20].strip(), "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST).timestamp()
            except ValueError:
                ts = 0
            title = f"{base} filing: {desc}" + (f" – {text[:140]}" if text else "")
            items.append({"symbol": sym, "title": title, "link": a.get("attchmntFile") or "https://www.nseindia.com",
                          "source": "NSE filing", "ts": ts, "official": True})
    except Exception as e:  # noqa: BLE001
        log.info("NSE announcements %s: %s", base, e)
        nse_down()
    _put(key, items)
    return items[:limit]


# ---------------------------------------------------------------- company numbers
def quality(fund: dict) -> dict | None:
    """Profit growth, return on equity, debt and valuation -> score -2..+2 with plain reasons."""
    if not fund:
        return None
    g, roe, de, pe = fund.get("earnings_growth"), fund.get("roe"), fund.get("debt_to_equity"), fund.get("pe")
    score, why = 0, []
    if g is not None:
        if g > 0.15:
            score += 1
            why.append(f"profit growing {g * 100:.0f}% a year")
        elif g < -0.1:
            score -= 1
            why.append(f"profit falling {abs(g) * 100:.0f}%")
    if roe is not None:
        if roe > 0.15:
            score += 1
            why.append(f"good return on shareholders' money ({roe * 100:.0f}%)")
        elif roe < 0.05:
            score -= 1
            why.append(f"low return on shareholders' money ({roe * 100:.0f}%)")
    if de is not None and de > 150:
        score -= 1
        why.append(f"high debt (debt is {de / 100:.1f}× its equity)")
    if pe is not None and pe > 0:
        if pe > 60 and not (g and g > 0.3):
            score -= 1
            why.append(f"expensive (P/E {pe:.0f})")
        elif pe < 15 and (g is None or g > 0):
            score += 1
            why.append(f"cheap for its profits (P/E {pe:.0f})")
    if not why:
        return None
    return {"score": max(-2, min(2, score)), "why": why}


# ---------------------------------------------------------------- market fear and global cues (Yahoo, every day)
GLOBAL = [("^GSPC", "US S&P 500"), ("^IXIC", "US Nasdaq"), ("^N225", "Japan"), ("CL=F", "Crude oil"),
          ("INR=X", "Dollar in ₹")]


async def fear(source) -> dict | None:
    """India VIX: the market's fear gauge. High = big swings expected, so fewer and smaller trades."""
    hit = _get("fear", 3600)
    if hit is not None:
        return hit or None
    from . import pool
    try:
        days = await pool.daily(source, "^INDIAVIX")
    except Exception:  # noqa: BLE001
        days = []
    v = [d[1] for d in days if d[1]]
    if len(v) < 120:
        return _put("fear", {}) or None
    now, yr = v[-1], sorted(v[-250:])
    rank = sum(1 for x in yr if x <= now) / len(yr)
    jump = now / v[-6] - 1 if len(v) > 6 else 0
    high = rank >= 0.8 or jump > 0.2
    word = "high (nervous market)" if high else "low (calm market)" if rank <= 0.3 else "normal"
    return _put("fear", {"vix": round(now, 1), "rank": round(rank, 2), "jump": round(jump * 100, 1),
                         "high": high, "word": word})


async def global_cues(source) -> list[dict]:
    """Last day's move of world markets, crude oil and the dollar (before India opens)."""
    hit = _get("global", 1800)
    if hit is not None:
        return hit
    from . import pool
    out = []
    for sym, name in GLOBAL:
        try:
            days = [d for d in await pool.daily(source, sym) if d[1]]
        except Exception:  # noqa: BLE001
            continue
        if len(days) >= 2:
            out.append({"symbol": sym, "name": name, "price": days[-1][1],
                        "pct": round((days[-1][1] / days[-2][1] - 1) * 100, 2)})
    return _put("global", out)


def cues_line(cues: list[dict]) -> str | None:
    if not cues:
        return None
    us = [c["pct"] for c in cues if c["symbol"] in ("^GSPC", "^IXIC")]
    mood = ""
    if us:
        m = sum(us) / len(us)
        mood = " → likely a positive start" if m > 0.7 else " → likely a weak start" if m < -0.7 else ""
    return "🌍 " + " · ".join(f"{c['name']} {c['pct']:+.1f}%" for c in cues) + mood
