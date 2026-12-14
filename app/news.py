"""Stock news from Google News RSS (India edition), cached for 10 minutes."""
import email.utils
import logging
import time
import xml.etree.ElementTree as ET

import httpx

log = logging.getLogger(__name__)
RSS = "https://news.google.com/rss/search"
_cache: dict[str, tuple[float, list]] = {}
_client = httpx.AsyncClient(timeout=10, headers={"User-Agent": "Mozilla/5.0"})


def _query_for(sym: str, name: str) -> str:
    base = sym.split(".")[0].lstrip("^")
    clean = name.replace("Limited", "").replace("Ltd.", "").replace("Ltd", "").strip() if name else ""
    term = f'"{clean}"' if clean and clean.upper() != sym.upper() else base
    return f"{term} share OR stock when:3d"


async def news_for(sym: str, name: str = "", limit: int = 8) -> list[dict]:
    key = sym
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1][:limit]
    try:
        r = await _client.get(RSS, params={"q": _query_for(sym, name), "hl": "en-IN",
                                           "gl": "IN", "ceid": "IN:en"})
        root = ET.fromstring(r.content)
    except Exception as e:  # noqa: BLE001
        log.warning("news %s failed: %s", sym, e)
        if hit:
            return hit[1][:limit]
        root = None
    items = await _filings(sym)
    for it in (root.iter("item") if root is not None else []):
        title = (it.findtext("title") or "").strip()
        src = it.findtext("source") or ""
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        pub = it.findtext("pubDate") or ""
        try:
            ts = email.utils.parsedate_to_datetime(pub).timestamp()
        except Exception:  # noqa: BLE001
            ts = 0
        items.append({"symbol": sym, "title": title, "link": it.findtext("link") or "",
                      "source": src, "ts": ts})
    items.sort(key=lambda x: -x["ts"])
    _cache[key] = (time.time(), items)
    return items[:limit]


async def _filings(sym: str) -> list[dict]:
    """Official NSE company announcements, added to the news when NSE answers (best effort)."""
    import asyncio
    from . import signals
    try:
        return list(await asyncio.wait_for(signals.announcements(sym), 10))
    except Exception:  # noqa: BLE001
        signals.nse_down()
        return []


def ago(ts: float) -> str:
    if not ts:
        return ""
    m = int((time.time() - ts) / 60)
    if m < 60:
        return f"{m}m ago"
    if m < 1440:
        return f"{m // 60}h ago"
    return f"{m // 1440}d ago"
