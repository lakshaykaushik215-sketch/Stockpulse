"""Website: live dashboard pushed over a WebSocket every refresh."""
import asyncio
import time
from pathlib import Path

import hmac

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from . import config
from .config import display_symbol, normalize_symbol
from .engine import PriceEngine
from .analysis import analyse
from .news import news_for
from .store import Store, portfolio_summary

STATIC = Path(__file__).parent / "static"


class Holding(BaseModel):
    symbol: str
    qty: float
    price: float | None = None


def create_app(engine: PriceEngine, store: Store) -> FastAPI:
    app = FastAPI(title="StockPulse", docs_url=None, redoc_url=None, openapi_url=None)
    key = config.dashboard_key()
    LOCKED = """<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>StockPulse</title></head><body style="font:17px system-ui;padding:32px;max-width:520px;margin:auto">
    <h2>StockPulse is running</h2><p>This dashboard is private. Open your Telegram bot and send
    <b>/web</b> to get your personal link.</p></body></html>"""

    def authorised(query_key: str | None, cookie_key: str | None) -> bool:
        if not key:
            return True
        return any(k and hmac.compare_digest(k, key) for k in (query_key, cookie_key))

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.url.path == "/healthz" or authorised(request.query_params.get("key"), request.cookies.get("sp_key")):
            resp = await call_next(request)
            if key and request.query_params.get("key") == key:
                resp.set_cookie("sp_key", key, max_age=365 * 86400, httponly=True, samesite="lax",
                                secure=request.url.scheme == "https" or bool(config.PUBLIC_URL))
            return resp
        if request.url.path == "/":
            return HTMLResponse(LOCKED, status_code=401)
        return JSONResponse({"detail": "Open the dashboard link from your bot (/web)"}, status_code=401)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    def snapshot() -> dict:
        quotes = {s: q.to_dict() | {"label": display_symbol(s)} for s, q in engine.quotes.items()}
        return {"type": "tick", "ts": time.time(), "source": engine.source.name,
                "interval": engine.interval, "cycle_ms": engine.last_cycle_ms,
                "health": engine.source.health(),
                "quotes": quotes, "portfolio": portfolio_summary(store, engine.quotes),
                "watchlist": store.watchlist, "indices": list(config.INDICES)}

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/snapshot")
    async def api_snapshot():
        return snapshot()

    @app.get("/api/quote/{raw}")
    async def api_quote(raw: str):
        sym = normalize_symbol(raw)
        q = await engine.get(sym)
        if not q:
            raise HTTPException(404, "Symbol not found")
        return q.to_dict() | {"label": display_symbol(sym)}

    @app.get("/api/search")
    async def api_search(q: str):
        return await engine.source.search(q)

    @app.get("/api/chart/{raw}")
    async def api_chart(raw: str):
        return await engine.source.intraday(normalize_symbol(raw))

    @app.get("/api/advice/{raw}")
    async def api_advice(raw: str):
        sym = normalize_symbol(raw)
        q = await engine.get(sym)
        if not q:
            raise HTTPException(404, "Symbol not found")
        a = await analyse(engine.source, q, store.holdings.get(sym))
        return {k: v for k, v in a.items() if k != "rsi"}

    @app.get("/api/news")
    async def api_news(symbol: str | None = None):
        syms = [normalize_symbol(symbol)] if symbol else list(store.holdings)
        lists = await asyncio.gather(*(news_for(s, engine.quotes[s].name if s in engine.quotes else s, 6)
                                       for s in syms))
        items = [it | {"label": display_symbol(it["symbol"])} for lst in lists for it in lst]
        items.sort(key=lambda x: -x["ts"])
        return items[:40]

    @app.post("/api/holdings")
    async def add_holding(h: Holding):
        sym = normalize_symbol(h.symbol)
        q = await engine.get(sym)
        if not q:
            raise HTTPException(404, "Symbol not found")
        store.buy(sym, h.qty, h.price if h.price else q.price)
        return {"ok": True}

    @app.delete("/api/holdings/{raw}")
    async def del_holding(raw: str):
        return {"ok": store.sell(normalize_symbol(raw)) is not None}

    @app.post("/api/watchlist/{raw}")
    async def add_watch(raw: str):
        sym = normalize_symbol(raw)
        if not await engine.get(sym):
            raise HTTPException(404, "Symbol not found")
        store.watch(sym)
        return {"ok": True}

    @app.delete("/api/watchlist/{raw}")
    async def del_watch(raw: str):
        return {"ok": store.unwatch(normalize_symbol(raw))}

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        if not authorised(sock.query_params.get("key"), sock.cookies.get("sp_key")):
            await sock.close(code=4401)
            return
        await sock.accept()
        sub = engine.subscribe()
        try:
            await sock.send_json(snapshot())
            while True:
                await sub.get()
                await sock.send_json(snapshot())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            engine.unsubscribe(sub)

    return app
