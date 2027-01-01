"""Website: live dashboard pushed over a WebSocket every refresh."""
import asyncio
import json
import re
import time
from pathlib import Path

import hmac
import html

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


class Level(BaseModel):
    symbol: str
    kind: str
    value: str


class Holding(BaseModel):
    symbol: str
    qty: float
    price: float | None = None


PUBLIC_FILES = {"/manifest.json", "/sw.js", "/icon-192.png", "/icon-512.png"}
MANIFEST = {"name": "StockPulse", "short_name": "StockPulse", "start_url": "/", "display": "standalone",
            "background_color": "#f5f7fa", "theme_color": "#2563eb", "description": "Your long-term stock portfolio",
            "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]}
SW = """self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
self.addEventListener("push", (e) => {
  let d = {}; try { d = e.data.json(); } catch { d = { title: "StockPulse", body: e.data ? e.data.text() : "" }; }
  e.waitUntil(self.registration.showNotification(d.title || "StockPulse", { body: d.body || "", icon: "/icon-192.png",
    badge: "/icon-192.png", data: { url: d.url || "/" } }));
});
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({ type: "window" }).then((cs) => {
    for (const c of cs) { if ("focus" in c) return c.focus(); }
    return self.clients.openWindow(e.notification.data.url || "/");
  }));
});
"""


def create_app(engine: PriceEngine, store: Store) -> FastAPI:
    app = FastAPI(title="StockPulse", docs_url=None, redoc_url=None, openapi_url=None)
    legacy = config.dashboard_key()
    LOCKED = """<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>StockPulse</title></head><body style="font:17px system-ui;padding:32px;max-width:520px;margin:auto">
    <h2>StockPulse is running</h2><p>This dashboard is private. Open your Telegram bot and send
    <b>/web</b> to get your personal link.</p></body></html>"""

    def who(*keys) -> str | None:
        """The user a dashboard key belongs to ("" = no lock, None = not allowed)."""
        if not legacy:
            return ""
        for k in keys:
            if not k:
                continue
            if hmac.compare_digest(k, legacy):
                return str(store.root["admins"][0]) if store.root.get("admins") else ""
            for u in store.all_users():
                if hmac.compare_digest(k, config.dashboard_key(str(u))):
                    return str(u)
        return None

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        resp = await _guarded(request, call_next, path)
        config.count_data(400 + int(resp.headers.get("content-length") or 2000))
        return resp

    async def _guarded(request, call_next, path):
        if path in PUBLIC_FILES or path == "/healthz" or path.startswith("/broker/"):
            return await call_next(request)
        qk = request.query_params.get("key")
        uid = who(qk, request.cookies.get("sp_key"))
        if uid is not None:
            if uid:
                store.use(uid)
            resp = await call_next(request)
            if legacy and qk and who(qk) is not None:
                resp.set_cookie("sp_key", qk, max_age=365 * 86400, httponly=True, samesite="lax",
                                secure=request.url.scheme == "https" or bool(config.PUBLIC_URL))
            return resp
        if path == "/":
            return HTMLResponse(LOCKED, status_code=401)
        return JSONResponse({"detail": "Open the dashboard link from your bot (/web)"}, status_code=401)

    def page(title, msg):
        return HTMLResponse(f"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>StockPulse</title></head><body style="font:18px system-ui;padding:32px;max-width:520px;margin:auto">
        <h2>{title}</h2><p>{msg}</p></body></html>""")

    @app.get("/broker/zerodha/callback")
    async def zerodha_callback(request: Request):
        from .brokers import BrokerError
        p = request.query_params
        if not engine.brokers:
            return page("Not available", "Broker linking is off.")
        if p.get("status") != "success" or not p.get("request_token"):
            return page("Login cancelled", "Zerodha didn't finish the login. Send /login in the bot to try again.")
        try:
            await engine.brokers.finish_zerodha(p.get("state", ""), p["request_token"])
        except BrokerError as e:
            return page("Couldn't log in", html.escape(str(e)))
        except Exception as e:  # noqa: BLE001
            return page("Couldn't log in", "Zerodha didn't respond (" + html.escape(e.__class__.__name__)
                        + "). Send /login in the bot to try again.")
        return page("✅ Logged in to Zerodha", "All set for today. You can close this page and go back to Telegram.")

    @app.get("/healthz")
    async def healthz():
        """Render checks this. If the Telegram bot's loop has stopped for 10 minutes, report it,
        so Render restarts the server by itself."""
        hb = config.BOT_HEARTBEAT
        if hb.get("started") and hb.get("t") and time.time() - hb["t"] > 600:
            from fastapi.responses import JSONResponse
            return JSONResponse({"ok": False, "bot": "stopped"}, status_code=503)
        return {"ok": True, "bot": "running" if hb.get("t") else hb.get("error", "starting"),
                "memory_mb": round(config.memory_mb() or 0),
                "uptime_min": round((time.time() - config.PROCESS_START) / 60),
                "data_mb_month": round(config.data_gb() * 1000), "prices": price_check()}

    def price_check() -> dict:
        """Counts only (no stock names, the page is public): how many tracked stocks have a live price."""
        syms = [s for s in engine.symbols() if not s.startswith("^")]
        view = engine.quotes
        have = [view[s] for s in syms if s in view and view[s].price]
        ages = [time.time() - q.market_time for q in have if q.market_time]
        src = engine.source.health() if hasattr(engine.source, "health") else {}
        held = {h for u in store.root["users"].values() for h in u.get("holdings", {})}
        return {"held": len(held), "held_missing": sum(1 for h in held if h not in view),
                "tracked": len(syms), "with_price": len(have), "missing": len(syms) - len(have),
                "newest_trade_min": round(min(ages) / 60) if ages else None,
                "oldest_trade_hours": round(max(ages) / 3600, 1) if ages else None,
                "source_error": re.sub(r"[?&](crumb|key|token)=[^&\s'\"]*", "", str(src.get("error") or ""))[:160] or None,
                "source_mode": src.get("mode")}

    def stale() -> dict | None:
        """Held stocks shown with a saved (old) price because no live one has arrived yet."""
        old = [s for s in store.holdings if s not in engine.quotes and s in engine.saved]
        return {"n": len(old), "since": min(engine.saved[s].market_time for s in old)} if old else None

    def snapshot() -> dict:
        view = engine.shown
        mine = engine.user_symbols(store.uid) | set(config.INDICES)
        quotes = {s: view[s].to_dict() | {"label": display_symbol(s)} for s in mine if s in view}
        return {"type": "tick", "ts": time.time(), "source": engine.source.name,
                "interval": round(getattr(engine, "current_pace", engine.interval)), "cycle_ms": engine.last_cycle_ms,
                "health": engine.health(),
                "quotes": quotes, "portfolio": portfolio_summary(store, engine.shown), "stale": stale(),
                "watchlist": store.watchlist, "indices": list(config.INDICES),
                "plans": store.data.get("plans") or {}, "advice": store.data.get("advice_state") or {}}

    @app.get("/manifest.json")
    async def manifest():
        return JSONResponse(MANIFEST, media_type="application/manifest+json")

    @app.get("/sw.js")
    async def sw():
        from fastapi.responses import Response
        return Response(SW, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/icon-{size}.png")
    async def icon(size: int):
        if size not in (192, 512):
            raise HTTPException(404)
        return FileResponse(STATIC / f"icon-{size}.png", media_type="image/png")

    @app.get("/api/push/key")
    async def push_key():
        from . import push
        return {"key": await asyncio.to_thread(push.public_key, store)}

    @app.post("/api/push/subscribe")
    async def push_subscribe(body: dict):
        from . import push
        if not push.subscribe(store, body.get("subscription") or {}):
            raise HTTPException(400, "Bad subscription")
        n = await push.notify(store, store.uid, "🔔 Notifications are on\nYour alerts will show up on this phone.")
        return {"ok": True, "sent": n}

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
        a = await analyse(engine.source, q, store.holdings.get(sym), deep=True)
        out = {k: v for k, v in a.items() if k != "rsi"}
        from .analysis import suggested_levels
        out["stop"], out["target"] = suggested_levels(a, q.price)
        out["held"] = sym in store.holdings
        from . import longterm
        out["longterm"] = longterm.view(sym)
        if sym in store.holdings:
            from . import charges
            pool_ = getattr(engine, "brokers", None)
            b = store.settings.get("broker") or ((pool_.creds_for(store.uid) or {}).get("broker") if pool_ else None)
            chk = await charges.sell_check(store, sym, q.price, charges.broker_key(b))
            if chk:
                out["sell_check"] = chk
                if a["verdict"] == "SELL" and not chk["profitable"]:
                    out["verdict"] = "HOLD"
                    out["personal"] = (f"Signals are weak, but selling now would be a loss of ₹{-chk['net']:,.0f} after charges "
                                       f"and tax. Don't rush: set a stop loss, and the break-even price is ₹{chk['breakeven']:,.0f}.")
                elif a["verdict"] == "SELL":
                    out["personal"] = f"Book the profit: selling now gives about ₹{chk['net']:,.0f} real profit after charges and tax."
                else:
                    out["personal"] = ((a.get("personal") or "") + (f" Real profit if sold now: ₹{chk['net']:,.0f}." if chk["profitable"]
                                       else f" Break-even after charges: ₹{chk['breakeven']:,.0f}.")).strip()
        return out

    def _bot():
        b = getattr(app.state, "bot", None)
        if not b:
            raise HTTPException(503, "Not ready yet")
        uid = store.uid
        return b, (int(uid) if uid.lstrip("-").isdigit() else uid)

    @app.post("/api/do")
    async def api_do(body: dict):
        text = str(body.get("text") or "").strip()[:500]
        if not text:
            raise HTTPException(400, "Type something")
        b, uid = _bot()
        return {"replies": await b.run_for_web(uid, text)}

    @app.get("/api/buydates")
    async def get_dates():
        """Each stock's buy date. Stocks bought in several dated parts are left alone."""
        out = []
        for s in store.holdings:
            lots = store.lots(s)
            undated = [l for l in lots if not l.get("date")]
            if undated or len(lots) == 1:
                out.append({"symbol": s, "label": display_symbol(s), "qty": round(sum(l["qty"] for l in (undated or lots)), 4),
                            "avg": store.holdings[s]["avg"], "date": None if undated else lots[0]["date"][:10]})
        out.sort(key=lambda x: (x["date"] is not None, x["label"]))
        return {"stocks": out, "missing": sum(1 for x in out if not x["date"])}

    @app.post("/api/buydates")
    async def set_dates(body: dict):
        from datetime import date, datetime, timedelta, timezone
        today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        good = {}
        for raw, v in (body.get("dates") or {}).items():
            sym = normalize_symbol(str(raw))
            if sym not in store.holdings:
                continue
            try:
                d = date.fromisoformat(str(v))
            except ValueError:
                raise HTTPException(400, f"{display_symbol(sym)}: that date isn't valid")
            if d > today or d.year < 1990:
                raise HTTPException(400, f"{display_symbol(sym)}: the date can't be in the future" if d > today
                                    else f"{display_symbol(sym)}: that date is too old")
            good[sym] = d.isoformat()
        n = 0
        for sym, d in good.items():
            lots = store.lots(sym)
            if [l for l in lots if not l.get("date")] or len(lots) == 1:
                n += bool(store.set_buy_date(sym, d))
        return {"ok": True, "saved": n}

    @app.get("/api/habits")
    async def api_habits():
        """The monthly to-do, the goal and the tax-free booking, for the dashboard card."""
        from . import plan
        b, uid = _bot()
        store.use(uid)
        t = await b.todo_now()
        g = store.data.get("goal")
        gp = None
        if g:
            values, _ = await b._values()
            gp = plan.goal_plan(g["amount"], g["years"], sum(values.values()), g["risk"], float(store.settings.get("monthly") or 0))
        h = await b.harvest_now()
        return {"monthly": store.settings.get("monthly") or 0, "todo": t, "goal": g, "goal_plan": gp, "harvest": h,
                "march": plan.is_march()}

    @app.post("/api/upload")
    async def api_upload(request: Request, name: str, mode: str = ""):
        data = await request.body()
        if len(data) > 5_000_000:
            raise HTTPException(413, "That file is too big")
        b, uid = _bot()
        return {"replies": await b.run_for_web(uid, mode, upload=(name, data))}

    @app.get("/api/scorecard")
    async def api_scorecard():
        from . import tracker
        d = store.data
        judged = [e for e in d.get("advice_log", []) if "result" in e][-12:][::-1]
        pending = sum(1 for e in d.get("advice_log", []) if "result" not in e)
        pr = d.get("practice") or {}
        prices = {s: engine.quotes[s].price for s in pr.get("open", {}) if s in engine.quotes}
        return {"totals": tracker.totals(d), "recent": judged, "pending": pending,
                "practice": (tracker.summary(pr, prices) | {"on": True, "open_list": pr.get("open", {}),
                                                            "closed_list": pr.get("closed", [])[-8:][::-1],
                                                            "start": pr.get("start")}) if pr.get("on") else {"on": False}}

    @app.post("/api/practice/{action}")
    async def api_practice(action: str):
        from . import tracker
        pr = tracker.practice(store.data)
        if action in ("on", "reset") and (action == "reset" or not pr.get("on")):
            tracker.start(store.data)
        elif action == "off":
            pr["on"] = False
        else:
            raise HTTPException(400, "on, off or reset")
        store.save()
        return {"ok": True}

    @app.get("/api/picks")
    async def api_picks():
        from . import picks
        pk = picks._today_picks
        if pk.get("day") != picks._today():
            return {"ready": False}
        out = []
        for w in pk.get("buys", []):
            p = picks.plan(w)
            cc = w.get("chart") or {}
            out.append({"symbol": w["symbol"], "label": display_symbol(w["symbol"]), "price": w["price"],
                        "r5": w["r5"], "up_days": w["up_days"], "stop": p["stop"], "lo": p["lo"], "hi": p["hi"],
                        "ai": (w.get("ai") or {}).get("calib_up"), "trend": cc.get("trend"),
                        "resistance": cc.get("resistance"), "support": cc.get("support")})
        return {"ready": True, "day": pk["day"], "checked": pk.get("checked"), "buys": out}

    @app.get("/api/buynow")
    async def api_buynow(run: int = 0):
        """'Buy now?' trade ideas. Without run=1 it only returns the last result (no waiting)."""
        from . import picks, tradefinder
        hit = tradefinder._cache.get("last")
        if run:
            syms = list(dict.fromkeys(picks.UNIVERSE + [s for s in store.watchlist if s.endswith((".NS", ".BO"))]
                                      + [s for s in store.holdings if s.endswith((".NS", ".BO"))]))
            tf = await tradefinder.find(engine.source, engine.get, syms, set(store.holdings))
            at = time.time()
        elif hit:
            at, tf = hit[0], hit[2]
        else:
            return {"ready": False}
        ideas = [{"symbol": i["symbol"], "label": display_symbol(i["symbol"]), "plan": i["plan"], "pro": i["pro"],
                  "con": i["con"], "hit": i["hit"], "held": i["held"]} for i in tf["ideas"]]
        cap = float(store.settings.get("capital") or 100000)
        nervous = bool((tf.get("fear") or {}).get("high"))
        for i in ideas:
            i["size"] = tradefinder.size(i["plan"]["entry"], i["plan"]["stop"], cap, nervous)
        return {"ready": True, "at": at, "checked": tf["checked"], "ideas": ideas, "why_none": tf.get("why_none"),
                "capital": cap, "capital_set": bool(store.settings.get("capital")), "fear": tf.get("fear"),
                "rejected": tf.get("rejected", [])[:4], "market": tf.get("market")}

    async def _track():
        from . import plan, pool
        tr = store.root.get("lt_track") or []
        if not tr:
            return []
        syms = {x for t in tr for x in t["picks"]}
        prices = {}
        for x in syms:
            q = engine.quotes.get(x) or await engine.get(x)
            if q and q.price:
                prices[x] = q.price
        try:
            nd = await pool.daily(engine.source, "^NSEI")
            nn = (engine.quotes.get("^NSEI").price if engine.quotes.get("^NSEI") else None) or (nd[-1][1] if nd else None)
        except Exception:  # noqa: BLE001
            nn = None
        return plan.track_report(tr, prices, nn)

    @app.get("/api/longterm")
    async def api_longterm(run: int = 0):
        """Long-term picks and the portfolio check-up. Without run=1 only what is already worked out."""
        from . import longterm, sectors
        rk = longterm.ranks()
        if run and not rk:
            rk = await longterm.ensure(engine.source)
        if not rk:
            return {"ready": False}
        hold = {s: h for s, h in store.holdings.items() if not s.startswith("^")}
        prices = {s: engine.quotes[s].price for s in hold if s in engine.quotes and engine.quotes[s].price}
        secmap = {}
        for s in hold:
            try:
                secmap[s] = await sectors.sector_of(engine.source, s)
            except Exception:  # noqa: BLE001
                secmap[s] = "Other"
        d = longterm.doctor(hold, prices, {s: store.lots(s) for s in hold}, rk, secmap) if hold else None
        top = longterm.select(rk, 12)
        return {"ready": True, "picks": [{"symbol": r["symbol"], "label": display_symbol(r["symbol"]), "price": r["price"],
                                          "sector": r["sector"], "why": r["why"], "rank": r["rank"],
                                          "held": r["symbol"] in longterm.twins(hold)} for r in top],
                "backtest": longterm.backtest_report(), "ranked": len(rk), "track": await _track(),
                "low": [{"symbol": r["symbol"], "label": display_symbol(r["symbol"]), "price": r["price"], "sector": r["sector"],
                         "why": r["why"], "held": r["symbol"] in longterm.twins(hold)} for r in longterm.low_picks(rk, 5)], "low_price": longterm.LOW_PRICE,
                "doctor": {"score": d["score"], "flags": d["flags"], "actions": [a["text"] for a in d["actions"]], "plan": d["plan"],
                           "index_weight": d["index_weight"]} if d and d["score"] is not None else None}

    @app.get("/api/build")
    async def api_build(amount: float, risk: str = "balanced", sip: float = 0):
        from . import longterm
        rk = longterm.ranks() or await longterm.ensure(engine.source)
        if not rk:
            return {"ready": False}
        prices = {}
        for s in [longterm.INDEX_ETF] + [r["symbol"] for r in longterm.select(rk, 12) + longterm.low_picks(rk, 6)]:
            q = await engine.get(s)
            if q and q.price:
                prices[s] = q.price
        b = longterm.build_plan(amount, risk, rk, prices, set(store.holdings), sip)
        for r in b["stocks"] + b["low"]["stocks"]:
            r["label"] = display_symbol(r["symbol"])
        return {"ready": True, **b}

    @app.get("/api/vsnifty")
    async def api_vsnifty():
        from . import journey, longterm, pool
        j = journey.build(store, engine.quotes)
        nd = await pool.daily(engine.source, "^NSEI")
        r = longterm.vs_nifty(j.get("flows") or [], j.get("flows_today"), j["totals"]["value_now"], nd)
        return r or {"you": None}

    @app.get("/api/backtest")
    async def api_backtest():
        from . import backtest
        return {"report": backtest.report()}

    @app.get("/api/export.xlsx")
    async def api_export():
        from fastapi import Response
        from . import export
        body = export.xlsx(store, engine.quotes)
        return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="stockpulse-{time.strftime("%Y-%m-%d")}.xlsx"'})

    @app.get("/api/news")
    async def api_news(symbol: str | None = None):
        syms = [normalize_symbol(symbol)] if symbol else list(store.holdings)
        lists = await asyncio.gather(*(news_for(s, engine.quotes[s].name if s in engine.quotes else s, 10)
                                       for s in syms))
        from . import newsfilter
        items = []
        for s_, lst in zip(syms, lists):
            kept, _ = newsfilter.filter_items(lst, s_, engine.quotes[s_].name if s_ in engine.quotes else s_)
            items += [it | {"label": display_symbol(it["symbol"])} for it in kept]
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

    async def _journey():
        from . import journey
        for sym in list(store.holdings):
            await engine.get(sym)
        sold = {t["symbol"] for t in store.data.get("trades", [])[-60:] if t["symbol"].endswith((".NS", ".BO"))}
        sem = asyncio.Semaphore(4)

        async def one(sym):
            async with sem:
                try:
                    await engine.get(sym)
                except Exception:  # noqa: BLE001
                    pass
        await asyncio.gather(*(one(x) for x in sold if x not in engine.quotes))
        divs = await journey.dividend_data(engine.source, store)
        return journey.build(store, engine.quotes, divs=divs)

    @app.get("/api/journey")
    async def api_journey():
        return await _journey()

    @app.get("/report")
    async def report_page():
        from . import report
        name = (store.root.get("names") or {}).get(str(store.uid), "") if store.uid else ""
        return HTMLResponse(report.render(await _journey(), name))

    @app.post("/api/plans")
    async def set_level(lv: Level):
        from . import levels
        sym = normalize_symbol(lv.symbol)
        q = await engine.get(sym)
        if not q:
            raise HTTPException(404, "Symbol not found")
        level, err = levels.apply(store.data.setdefault("plans", {}), sym, lv.kind, lv.value, q.price)
        if err:
            raise HTTPException(400, err)
        store.save()
        return {"ok": True, "symbol": sym, "level": level}

    @app.delete("/api/plans/{raw}")
    async def del_level(raw: str, kind: str = "all"):
        from . import levels
        ok = levels.clear(store.data.setdefault("plans", {}), normalize_symbol(raw), kind)
        store.save()
        return {"ok": ok}

    @app.get("/api/takehome/{raw}")
    async def api_takehome(raw: str):
        from . import charges
        sym = normalize_symbol(raw)
        q = await engine.get(sym)
        if not q or sym not in store.holdings:
            raise HTTPException(404, "Not in your holdings")
        b = store.settings.get("broker")
        pool = getattr(engine, "brokers", None)
        client = None
        if pool:
            if not b:
                b = (pool.creds_for(store.uid) or {}).get("broker")
            try:
                client = pool.client_for(store.uid)
            except Exception:  # noqa: BLE001
                client = None
        b = charges.broker_key(b)
        if client is not None and getattr(client, "broker", "") != b:
            client = None
        r = await charges.take_home(store, sym, q.price, None, b, client)
        return r | {"broker_name": charges.name_of(b)}

    @app.delete("/api/watchlist/{raw}")
    async def del_watch(raw: str):
        return {"ok": store.unwatch(normalize_symbol(raw))}

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        uid = who(sock.query_params.get("key"), sock.cookies.get("sp_key"))
        if uid is None:
            await sock.close(code=4401)
            return
        if uid:
            store.use(uid)
        await sock.accept()
        sub = engine.subscribe()
        try:
            await sock.send_json(snapshot())
            last = None
            while True:
                await sub.get()
                snap = snapshot()
                same = json.dumps({k: v for k, v in snap.items() if k not in ("ts", "cycle_ms")}, sort_keys=True, default=str)
                if same == last:            # nothing changed: send nothing (saves the server's data allowance)
                    continue
                last = same
                body = json.dumps(snap, separators=(",", ":"), default=str)
                config.count_data(len(body) * 0.4 + 60)     # websocket messages are compressed
                await sock.send_text(body)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            engine.unsubscribe(sub)

    return app
