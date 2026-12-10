"""Mutual funds, priced from the free MFAPI service (daily NAVs published by AMFI).

Holdings are kept per person in store.data["mf"]: {scheme_code: {"name", "units", "avg"}},
where avg is the average buy NAV (cost per unit).
"""
import logging
import re
import time
from datetime import datetime

import httpx

log = logging.getLogger(__name__)
API = "https://api.mfapi.in/mf"
_nav: dict[str, tuple[float, dict]] = {}
_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=20, headers={"User-Agent": "StockPulse/1.0"})
    return _client


async def search(q: str) -> list[dict]:
    """[{code, name}] best matches first, preferring Direct + Growth plans."""
    try:
        r = await client().get(f"{API}/search", params={"q": q})
        rows = r.json() or []
    except Exception as e:  # noqa: BLE001
        log.warning("MF search failed: %s", e)
        return []
    out = [{"code": str(x["schemeCode"]), "name": x["schemeName"]} for x in rows if x.get("schemeCode")]

    def rank(x):
        n = x["name"].lower()
        return (0 if "direct" in n else 1, 0 if "growth" in n else 1, len(n))
    return sorted(out, key=rank)


async def nav(code: str) -> dict | None:
    """{"name", "nav", "date", "prev_nav"} — cached for an hour (NAVs change once a day)."""
    hit = _nav.get(code)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    try:
        r = await client().get(f"{API}/{code}")
        d = r.json()
        data = d.get("data") or []
        if not data:
            return None
        cur = float(data[0]["nav"])
        prev = float(data[1]["nav"]) if len(data) > 1 else cur
        out = {"name": (d.get("meta") or {}).get("scheme_name") or code, "nav": cur, "prev_nav": prev,
               "date": data[0]["date"],
               "history": [(datetime.strptime(x["date"], "%d-%m-%Y").timestamp(), float(x["nav"]))
                           for x in data[:400]][::-1]}
    except Exception as e:  # noqa: BLE001
        log.warning("MF NAV %s failed: %s", code, e)
        return hit[1] if hit else None
    _nav[code] = (time.time(), out)
    return out


def parse_amounts(text: str) -> tuple[float, float] | None:
    """'120.5 65.30' → (units, avg NAV). Also 'units 120.5 nav 65.3' or '120.5 units at 65.3'."""
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*\.?\d*", text)]
    if len(nums) >= 2 and nums[0] > 0 and nums[1] > 0:
        return nums[0], nums[1]
    return None


async def summary(holdings: dict) -> dict:
    rows, invested, current, day = [], 0.0, 0.0, 0.0
    for code, h in holdings.items():
        n = await nav(code)
        inv = h["units"] * h["avg"]
        cur = h["units"] * n["nav"] if n else inv
        dchg = h["units"] * (n["nav"] - n["prev_nav"]) if n else 0
        invested += inv
        current += cur
        day += dchg
        rows.append({"code": code, "name": h.get("name") or (n or {}).get("name", code), "units": h["units"],
                     "avg": h["avg"], "nav": n["nav"] if n else None, "date": n["date"] if n else "",
                     "invested": inv, "current": cur, "pnl": cur - inv, "day": dchg})
    rows.sort(key=lambda r: -r["current"])
    return {"rows": rows, "invested": invested, "current": current, "pnl": current - invested, "day": day}
