"""Telegram bot (plain Bot API over HTTPS, long polling: no webhook or public server needed)."""
import asyncio
import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import config
from .config import display_symbol, normalize_symbol
from .engine import PriceEngine
from .analysis import analyse
from .importer import parse_file, parse_text
from . import tax
from .news import ago, news_for
from .store import Store, portfolio_summary

log = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
HIGH_MODES = {
    "smart": "52-week and all-time highs instantly; new day highs at most once every 30 min per stock (after 9:45 AM)",
    "every": "every new day high instantly (at most once a minute per stock), plus 52-week and all-time highs",
    "records": "only new 52-week and all-time highs",
    "summary": "no instant high alerts; day highs and their times are listed in your scheduled updates",
    "off": "no high alerts",
}


def ist(ts: float | None = None, fmt: str = "%I:%M:%S %p") -> str:
    """Format a time in Indian time, whatever timezone the server runs in."""
    return datetime.fromtimestamp(ts or time.time(), IST).strftime(fmt).lstrip("0")


UPDATE_MODES = {"off": [], "open-close": ["09:20", "15:35"],
                "hourly": ["09:20", "10:15", "11:15", "12:15", "13:15", "14:15", "15:35"],
                "30m": ["09:20", "09:45", "10:15", "10:45", "11:15", "11:45", "12:15", "12:45",
                        "13:15", "13:45", "14:15", "14:45", "15:35"]}

HELP = """<b>StockPulse</b> — live Indian market tracker

<b>Prices</b>
/p RELIANCE — live quote (any NSE stock; add .BO for BSE)
/live RELIANCE — a quote that keeps updating for 5 minutes
/market — Nifty, Sensex, Bank Nifty + your top movers
/search tata — find a stock's symbol
/status — check the price feed is working
/web — your private link to the live dashboard

<b>Portfolio</b>
/buy INFY 10 1540 — add 10 shares bought at ₹1540 (add a date at the end for older buys)
/sell INFY 5 1650 — record a sale (price optional; date optional at the end)
/pnl — booked profit, short/long-term split and estimated tax this financial year
/trades — your past sells · /buydate INFY 2024-03-15 — set a buy date
/import — add many stocks at once (paste a list or send your broker's holdings file)
/portfolio — holdings, P&amp;L and today's change
/live portfolio — portfolio that keeps updating

<b>Watchlist &amp; alerts</b>
/watch TCS · /unwatch TCS · /watchlist
/alert TCS above 3600 · /alert TCS below 3300
/alerts · /delalert ID

<b>Buy / hold / sell</b>
/advice TCS — should I buy, hold or sell? (analysts + price trend + news)
/advice — quick view on every stock you hold
You also get a morning brief at 8:50 AM on trading days, and a message if the view on a stock you hold changes.

<b>Automatic updates</b>
/updates — portfolio updates: <code>hourly</code> (default), <code>30m</code>, <code>open-close</code> or <code>off</code>
/movealert 1.5 — message me when a stock I hold moves 1.5% more (default 2%)
/highs — today's high for each holding, the exact time it was hit, and distance from all-time high
/highalert — when to alert on new highs: <code>smart</code> (default), <code>every</code>, <code>records</code>, <code>summary</code> or <code>off</code>

<b>News</b>
/news — latest news for stocks you hold
/news HDFCBANK — news for one stock

You also get automatic alerts when a holding moves sharply, when a price alert hits, and when fresh news appears for your holdings."""


def inr(x: float) -> str:
    sign = "-" if x < 0 else ""
    return f"{sign}₹{abs(x):,.2f}"


def arrow(x: float) -> str:
    return "🟢 ▲" if x > 0 else ("🔴 ▼" if x < 0 else "⚪")


def signed(x: float, pct: float | None = None) -> str:
    s = f"{'+' if x >= 0 else '-'}{abs(x):,.2f}"
    if pct is not None:
        s += f" ({'+' if pct >= 0 else '-'}{abs(pct):.2f}%)"
    return s


class Bot:
    def __init__(self, token: str, engine: PriceEngine, store: Store):
        self.api = f"https://api.telegram.org/bot{token}"
        self.engine = engine
        self.store = store
        self.client = httpx.AsyncClient(timeout=40)
        self.live_tasks: dict[int, asyncio.Task] = {}
        self._backup_task: asyncio.Task | None = None
        self._backup_text = ""

    # ---------- Telegram plumbing ----------
    async def call(self, method: str, **params):
        try:
            r = await self.client.post(f"{self.api}/{method}", json=params)
            data = r.json()
            if not data.get("ok") and "not modified" not in str(data.get("description", "")):
                log.warning("telegram %s: %s", method, data.get("description"))
            return data.get("result")
        except Exception as e:  # noqa: BLE001
            log.warning("telegram %s failed: %s", method, e)
            return None

    async def send(self, chat_id: int, text: str):
        # Telegram caps messages at 4096 characters: split on line breaks if needed
        chunks, cur = [], ""
        for line in text.split("\n"):
            if len(cur) + len(line) + 1 > 4000:
                chunks.append(cur)
                cur = ""
            cur += line + "\n"
        chunks.append(cur)
        result = None
        for c in chunks:
            if c.strip():
                result = await self.call("sendMessage", chat_id=chat_id, text=c, parse_mode="HTML",
                                         disable_web_page_preview=True)
        return result

    def owners(self) -> list[int]:
        return sorted(config.TELEGRAM_ALLOWED_CHAT_IDS | set(self.store.data["owner_chat_ids"]))

    def allowed(self, chat_id: int) -> bool:
        owners = self.owners()
        if not owners:   # first person to talk to the bot claims it
            self.store.data["owner_chat_ids"].append(chat_id)
            self.store.save()
            log.info("Chat %s is now the bot owner", chat_id)
            asyncio.create_task(self.call("setMyShortDescription",
                                          short_description=f"Personal stock tracker (StockPulse) · owner {chat_id}"))
            return True
        return chat_id in owners

    async def run(self):
        me = await self.call("getMe")
        if not me:
            log.error("Telegram didn't accept the bot token. Run set-token.bat to enter it again. "
                      "The website keeps running.")
            return
        log.info("Telegram bot @%s running. Open it in Telegram and send /start", me.get("username"))
        await self.restore_backup()
        self.store.on_change = self.schedule_backup
        await self.call("setMyCommands", commands=[
            {"command": c, "description": d} for c, d in [
                ("p", "Live quote: /p RELIANCE"), ("live", "Auto-updating quote or portfolio"),
                ("portfolio", "Holdings and P&L"), ("market", "Indices and movers"),
                ("news", "News for your stocks"), ("buy", "Add holding: /buy INFY 10 1540"),
                ("sell", "Record a sale"), ("pnl", "Profit and tax this year"), ("trades", "Past sells"), ("import", "Add many stocks at once"),
                ("advice", "Buy, hold or sell?"), ("updates", "Automatic portfolio updates"), ("highs", "Day highs with exact times"),
                ("highalert", "When to alert on new highs"), ("movealert", "Up/down alert size"), ("watch", "Add to watchlist"),
                ("watchlist", "Show watchlist"), ("alert", "Price alert"),
                ("alerts", "List alerts"), ("search", "Find a symbol"), ("web", "Open the live dashboard"),
                ("status", "Check the price feed"), ("help", "All commands")]])
        asyncio.create_task(self.watchers())
        asyncio.create_task(self.scheduler())
        offset = 0
        while True:
            upd = await self.call("getUpdates", offset=offset, timeout=30,
                                  allowed_updates=["message"])
            if upd is None:
                await asyncio.sleep(3)
                continue
            for u in upd:
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                text = (msg.get("text") or msg.get("caption") or "").strip()
                chat_id = (msg.get("chat") or {}).get("id")
                doc = msg.get("document")
                if (not text and not doc) or chat_id is None:
                    continue
                if not self.allowed(chat_id):
                    await self.send(chat_id, "Sorry, this is a private bot.")
                    continue
                if doc:
                    asyncio.create_task(self.handle_document(chat_id, doc, text))
                else:
                    asyncio.create_task(self.handle(chat_id, text))

    # ---------- commands ----------
    async def handle(self, chat_id: int, text: str):
        parts = text.split()
        cmd = parts[0].lower().split("@")[0]
        args = parts[1:]
        try:
            if not cmd.startswith("/"):
                if len([ln for ln in text.splitlines() if ln.strip()]) > 1:   # a pasted list -> import
                    return await self.c_import(chat_id, [], text=text)
                cmd, args = "/p", parts          # bare text like "reliance" -> quote
            handler = {
                "/start": self.c_help, "/help": self.c_help,
                "/p": self.c_price, "/price": self.c_price, "/q": self.c_price,
                "/live": self.c_live, "/stop": self.c_stop,
                "/portfolio": self.c_portfolio, "/pf": self.c_portfolio,
                "/buy": self.c_buy, "/add": self.c_buy, "/sell": self.c_sell, "/remove": self.c_sell,
                "/buydate": self.c_buydate, "/pnl": self.c_pnl, "/tax": self.c_pnl, "/trades": self.c_trades,
                "/watch": self.c_watch, "/unwatch": self.c_unwatch, "/watchlist": self.c_watchlist,
                "/alert": self.c_alert, "/alerts": self.c_alerts, "/delalert": self.c_delalert,
                "/news": self.c_news, "/market": self.c_market, "/search": self.c_search,
                "/import": self.c_import, "/bulk": self.c_import, "/clearportfolio": self.c_clear,
                "/advice": self.c_advice, "/signal": self.c_advice, "/analyse": self.c_advice,
                "/analyze": self.c_advice, "/brief": self.c_brief,
                "/updates": self.c_updates, "/highalert": self.c_highalert, "/highs": self.c_highs, "/movealert": self.c_movealert,
                "/status": self.c_status, "/web": self.c_web, "/dashboard": self.c_web,
            }.get(cmd)
            if handler is self.c_import:
                return await self.c_import(chat_id, args, text=text.split(None, 1)[1] if len(parts) > 1 else "")
            if handler is None:
                await self.send(chat_id, "I don't know that command. Send /help to see them all.")
            else:
                await handler(chat_id, args)
        except Exception as e:  # noqa: BLE001
            log.exception("command failed")
            await self.send(chat_id, f"Something went wrong: {html.escape(str(e))}")

    # ---------- bulk import ----------
    IMPORT_HELP = ("<b>Add many stocks at once</b>\n\n"
                   "Send one stock per line: <i>name or symbol, quantity, buy price</i>. For example:\n"
                   "<code>/import\nRELIANCE 10 1250\nINFY 5 1500\nTata Motors 20 760\nHDFCBANK 12</code>\n\n"
                   "Buy price is optional (today's price is used if you leave it out). You can add the buy date "
                   "at the end, e.g. <code>INFY 5 1500 2024-03-15</code>, for tax tracking. "
                   "You can also just paste the list without /import.\n\n"
                   "<b>Or send your broker's holdings file</b> (CSV or Excel) right here in the chat: "
                   "Zerodha Console, Groww, Upstox, Angel One and most others work.\n\n"
                   "Stocks you import are set to exactly the quantity and price in your list. "
                   "Add the word <code>replace</code> (e.g. <code>/import replace</code>, or as the file's caption) "
                   "to also remove stocks that aren't in the list.")

    async def _resolve_row(self, row: dict) -> str | None:
        q = row["query"].strip()
        if row.get("isin"):
            hits = await self.engine.source.search(row["isin"])
            hits = [h for h in hits if h["symbol"].endswith((".NS", ".BO"))]
            if hits:
                return hits[0]["symbol"]
        if re.fullmatch(r"[A-Za-z0-9&\-\.\^]+", q):
            sym = normalize_symbol(q)
            if await self.engine.get(sym):
                return sym
        clean = re.sub(r"(?i)\b(ltd|limited|eq|be|nse|bse)\b\.?", "", q).strip(" .-")
        for query in (clean, q):
            hits = await self.engine.source.search(query)
            hits = [h for h in hits if h["symbol"].endswith((".NS", ".BO"))]
            if hits:
                return hits[0]["symbol"]
        return None

    async def _do_import(self, chat_id, rows, bad, replace_all):
        if not rows:
            return await self.send(chat_id, ("I couldn't read any stocks from that.\n\n" if bad else "") + self.IMPORT_HELP)
        note = await self.send(chat_id, f"⏳ Importing {len(rows)} stocks…")
        sem = asyncio.Semaphore(4)

        async def one(r):
            async with sem:
                try:
                    return await self._resolve_row(r)
                except Exception:  # noqa: BLE001
                    return None
        syms = await asyncio.gather(*(one(r) for r in rows))
        items, missing = {}, list(bad)
        for r, sym in zip(rows, syms):
            if not sym:
                missing.append(r["line"])
                continue
            avg = r["avg"]
            if not avg:
                q = await self.engine.get(sym)
                avg = q.price if q else 0
            if sym in items:                     # same stock twice: combine
                oq, oa, od = items[sym]
                avg = (oq * oa + r["qty"] * avg) / (oq + r["qty"])
                r = r | {"qty": oq + r["qty"], "date": min(filter(None, [od, r.get("date")]), default=None)}
            items[sym] = (r["qty"], avg, r.get("date"))
        if items:
            self.store.set_holdings(items, replace_all=replace_all)
        lines = [f"✅ Imported {len(items)} stock{'s' if len(items) != 1 else ''}"
                 + (" (replaced your old list)" if replace_all and items else "")]
        lines += [f"• {display_symbol(sym)}: {q:g} @ {inr(a)}" + (f" (bought {d})" if d else "")
                  for sym, (q, a, d) in list(items.items())[:40]]
        if len(items) > 40:
            lines.append(f"…and {len(items) - 40} more")
        if missing:
            lines.append("\n⚠️ Couldn't match these, add them with /buy SYMBOL QTY PRICE:")
            lines += [f"• {html.escape(str(m))}" for m in missing[:20]]
        if any(not d for (_, _, d) in items.values()):
            lines.append("\nℹ️ For tax (short vs long term) I need buy dates. Add a date to each line "
                         "(e.g. <code>INFY 5 1500 2024-03-15</code>) or set it later with <code>/buydate INFY 2024-03-15</code>.")
        lines.append("\nSee everything with /portfolio")
        if note:
            await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
        await self.send(chat_id, "\n".join(lines))

    async def c_import(self, chat_id, args, text: str = ""):
        replace_all = bool(re.match(r"(?i)\s*replace\b", text or ""))
        body = re.sub(r"(?i)^\s*replace\b", "", text or "")
        rows, bad = parse_text(body)
        if not rows and not bad:
            return await self.send(chat_id, self.IMPORT_HELP)
        await self._do_import(chat_id, rows, bad, replace_all)

    async def handle_document(self, chat_id, doc, caption):
        name = doc.get("file_name") or "file"
        if not name.lower().endswith((".csv", ".xlsx", ".xlsm", ".txt")):
            return await self.send(chat_id, "Please send the holdings file as CSV or Excel (.xlsx). "
                                            "Older .xls files: open and save as .xlsx or CSV first.")
        if doc.get("file_size", 0) > 5_000_000:
            return await self.send(chat_id, "That file is too big. Send just the holdings export.")
        f = await self.call("getFile", file_id=doc["file_id"])
        if not f:
            return await self.send(chat_id, "Couldn't download that file from Telegram, please try again.")
        try:
            r = await self.client.get(f"{self.api.replace('/bot', '/file/bot')}/{f['file_path']}")
            rows, bad = parse_file(r.content, name)
        except Exception as e:  # noqa: BLE001
            log.exception("import file failed")
            return await self.send(chat_id, f"Couldn't read that file ({html.escape(str(e))}). Try saving it as CSV.")
        await self._do_import(chat_id, rows, bad, replace_all="replace" in (caption or "").lower())

    async def c_clear(self, chat_id, args):
        if not args or args[0].lower() != "yes":
            return await self.send(chat_id, "This removes every stock from your portfolio. "
                                            "To confirm, send <code>/clearportfolio yes</code>")
        self.store.set_holdings({}, replace_all=True)
        await self.send(chat_id, "🗑 Portfolio cleared.")

    # ---------- buy / hold / sell ----------
    VERDICT_ICON = {"BUY": "🟢 BUY", "HOLD": "🟡 HOLD", "SELL": "🔴 SELL"}
    DISCLAIMER = ("<i>Based on analyst ratings, price trend and news tone. Not financial advice: "
                  "check with your own research or adviser before trading.</i>")

    def advice_text(self, a: dict, q) -> str:
        lines = [f"<b>{display_symbol(a['symbol'])}</b> · {html.escape(q.name)}",
                 f"{inr(q.price)}  {signed(q.change, q.change_pct)}",
                 "",
                 f"<b>View: {self.VERDICT_ICON[a['verdict']]}</b> (confidence {a['confidence']}, score {a['score']:+g})"]
        if a["personal"]:
            lines.append("👤 " + html.escape(a["personal"], quote=False))
        lines.append("\n<b>Why</b>")
        lines += ["• " + html.escape(r, quote=False) for r in a["reasons"]] or ["• Not enough data yet"]
        if a["headlines"]:
            lines.append("\n<b>Headlines</b>")
            for h in a["headlines"]:
                icon = "➕" if h["tone"] > 0 else "➖" if h["tone"] < 0 else "▫️"
                lines.append(f"{icon} <a href=\"{html.escape(h['link'])}\">{html.escape(h['title'])}</a> "
                             f"<i>{html.escape(h['source'])} · {ago(h['ts'])}</i>")
        lines.append("\n" + self.DISCLAIMER)
        return "\n".join(lines)

    async def c_advice(self, chat_id, args):
        if args:
            sym, q = await self._resolve(chat_id, args)
            if not q:
                return
            note = await self.send(chat_id, f"🔎 Checking analysts, trend and news for {display_symbol(sym)}…")
            a = await analyse(self.engine.source, q, self.store.holdings.get(sym))
            if note:
                await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
            return await self.send(chat_id, self.advice_text(a, q))
        if not self.store.holdings:
            return await self.send(chat_id, "Send <code>/advice TCS</code> for any stock, or add your holdings "
                                            "(/import) to get a view on all of them.")
        await self.send(chat_id, f"🔎 Checking {len(self.store.holdings)} stocks, this takes a moment…")
        await self.send(chat_id, await self.portfolio_advice("📋 Buy / hold / sell on your holdings"))

    async def portfolio_advice(self, title: str) -> str:
        sem = asyncio.Semaphore(3)

        async def one(sym):
            async with sem:
                q = await self.engine.get(sym)
                if not q:
                    return None
                try:
                    return await analyse(self.engine.source, q, self.store.holdings.get(sym))
                except Exception:  # noqa: BLE001
                    log.exception("analyse %s", sym)
                    return None
        results = [a for a in await asyncio.gather(*(one(s) for s in list(self.store.holdings))) if a]
        order = {"SELL": 0, "BUY": 1, "HOLD": 2}
        results.sort(key=lambda a: (order[a["verdict"]], -abs(a["score"])))
        lines = [f"<b>{title}</b>"]
        def word(v):
            return "👍" if v > 0 else "👎" if v < 0 else "➖"
        for a in results:
            p = a["parts"]
            lines.append(f"{self.VERDICT_ICON[a['verdict']]} <b>{display_symbol(a['symbol'])}</b> · "
                         f"analysts {word(p['analysts'])} trend {word(p['trend'])} news {word(p['news'])}")
        changes = []
        last = self.store.data.setdefault("last_verdicts", {})
        for a in results:
            if last.get(a["symbol"]) and last[a["symbol"]] != a["verdict"]:
                changes.append(f"{display_symbol(a['symbol'])}: {last[a['symbol']]} → {a['verdict']}")
            last[a["symbol"]] = a["verdict"]
        self.store.save()
        if changes:
            lines.append("\n<b>Changed since last check:</b> " + ", ".join(changes))
        lines.append("\nFull reasons for one stock: <code>/advice SYMBOL</code>\n" + self.DISCLAIMER)
        return "\n".join(lines)

    async def c_brief(self, chat_id, args):
        await self.send(chat_id, await self.morning_brief())

    async def morning_brief(self) -> str:
        parts = [await self.portfolio_advice("☀️ Morning brief: your holdings today")]
        heads = []
        for sym in list(self.store.holdings)[:15]:
            name = self.engine.quotes[sym].name if sym in self.engine.quotes else sym
            items = [i for i in await news_for(sym, name, 3) if time.time() - i["ts"] < 86400]
            if items:
                heads.append(f"• <b>{display_symbol(sym)}</b>: <a href=\"{html.escape(items[0]['link'])}\">"
                             f"{html.escape(items[0]['title'])}</a>")
        if heads:
            parts.append("<b>📰 Overnight news</b>\n" + "\n".join(heads))
        return "\n\n".join(parts)

    # ---------- highs ----------
    async def c_highalert(self, chat_id, args):
        st = self.store.settings
        if args and args[0].lower() in HIGH_MODES:
            st["high_alerts"] = args[0].lower()
            self.store.save()
        mode = st.get("high_alerts", "smart")
        opts = "\n".join(f"<code>/highalert {k}</code>: {v}" for k, v in HIGH_MODES.items())
        await self.send(chat_id, f"⬆️ High alerts: <b>{mode}</b> ({HIGH_MODES[mode]})\n\nOptions:\n{opts}")

    async def c_highs(self, chat_id, args):
        syms = [normalize_symbol(a) for a in args] or list(self.store.holdings) or \
            [s for s in self.store.watchlist if not s.startswith("^")]
        if not syms:
            return await self.send(chat_id, "Add stocks first (/import or /buy), or ask for one: <code>/highs TCS</code>")
        lines = ["<b>⬆️ Highs</b>"]
        for sym in syms[:40]:
            q = await self.engine.get(sym)
            if not q:
                continue
            row = f"<b>{display_symbol(sym)}</b> {inr(q.price)} · day high {q.high:,.2f}"
            row += f" at {ist(q.high_time)}" if q.high_time else ""
            if q.ath:
                gap = (q.price / q.ath - 1) * 100
                row += f"\n    ATH {q.ath:,.2f} ({ist(q.ath_date, '%b %Y')}) · " + ("at the high" if gap > -0.05 else f"{abs(gap):.1f}% below")
            lines.append(row)
        lines.append("\n<i>Times are when the price feed first showed the new high.</i>")
        await self.send(chat_id, "\n".join(lines))

    async def check_highs(self):
        events, self.engine.events[:] = list(self.engine.events), []
        mode = self.store.settings.get("high_alerts", "smart")
        if mode in ("off", "summary") or not events:
            return
        watch = set(self.store.holdings) | {s for s in self.store.watchlist if not s.startswith("^")}
        now = time.time()
        sent = self.__dict__.setdefault("_high_sent", {})
        today = ist(fmt="%Y-%m-%d")
        after_open = datetime.now(IST).strftime("%H:%M") >= "09:45"
        out = []
        for ev in events:
            sym = ev["symbol"]
            if sym not in watch:
                continue
            q = self.engine.quotes.get(sym)
            day_pct = f" ({q.change_pct:+.2f}% today)" if q else ""
            if ev["kind"] in ("ath", "52w"):
                key = (today, sym, ev["kind"])
                if key in sent:
                    continue
                sent[key] = now
                label = "🚀 New ALL-TIME HIGH" if ev["kind"] == "ath" else "🔝 New 52-week high"
                out.append(f"{label}: <b>{display_symbol(sym)}</b> {inr(ev['price'])} at {ist(ev['time'])}{day_pct}"
                           f"\n    previous {'all-time' if ev['kind'] == 'ath' else '52-week'} high {inr(ev['prev'])}")
            elif mode in ("smart", "every"):
                gap = 1800 if mode == "smart" else 60
                if mode == "smart" and not after_open:
                    continue
                key = (today, sym, "day")
                if now - sent.get(key, 0) < gap:
                    continue
                sent[key] = now
                out.append(f"⬆️ New day high: <b>{display_symbol(sym)}</b> {inr(ev['price'])} at {ist(ev['time'])}{day_pct}")
        if out:
            for chat in self.owners():
                await self.send(chat, "\n".join(out))

    # ---------- update settings ----------
    async def c_updates(self, chat_id, args):
        st = self.store.settings
        if args and args[0].lower() in UPDATE_MODES:
            st["updates"] = args[0].lower()
            self.store.save()
        mode = st.get("updates", "hourly")
        times = ", ".join(UPDATE_MODES[mode]) or "none"
        await self.send(chat_id, f"🕒 Portfolio updates: <b>{mode}</b>\nTimes (IST, trading days): {times}\n\n"
                                 "Change with <code>/updates hourly</code>, <code>/updates 30m</code>, "
                                 "<code>/updates open-close</code> or <code>/updates off</code>.\n"
                                 f"Big up/down move alerts: every {st.get('move_pct') or config.ALERT_MOVE_PCT:g}% "
                                 "(change with <code>/movealert 1.5</code>)")

    async def c_movealert(self, chat_id, args):
        try:
            pct = float(args[0].rstrip("%"))
            if not 0.2 <= pct <= 20:
                raise ValueError
        except (IndexError, ValueError):
            return await self.send(chat_id, "Usage: <code>/movealert 1.5</code> (any number from 0.2 to 20). "
                                            "I'll message you each time a stock you hold moves that much more.")
        self.store.settings["move_pct"] = pct
        self.store.save()
        await self.send(chat_id, f"✅ I'll alert you every time a holding moves another {pct:g}% up or down today.")

    # ---------- scheduled portfolio updates ----------
    def summary_text(self, title: str) -> str:
        lines = [f"<b>{title}</b>"]
        n = self.engine.quotes.get("^NSEI")
        if n:
            lines.append(f"{arrow(n.change)} NIFTY 50 {n.price:,.2f}  {signed(n.change, n.change_pct)}")
        rows = portfolio_summary(self.store, self.engine.quotes)["rows"]
        movers = sorted([r for r in rows if r["ltp"]], key=lambda r: r["day_pct"], reverse=True)
        if len(movers) >= 4:
            lines.append("\n<b>Best today:</b> " + ", ".join(f"{display_symbol(r['symbol'])} {r['day_pct']:+.2f}%" for r in movers[:3]))
            lines.append("<b>Worst today:</b> " + ", ".join(f"{display_symbol(r['symbol'])} {r['day_pct']:+.2f}%" for r in movers[::-1][:3]))
        highs = []
        for sym in self.store.holdings:
            q = self.engine.quotes.get(sym)
            if q and q.high_time:
                highs.append(f"{display_symbol(sym)} {q.high:,.2f} at {ist(q.high_time, '%I:%M %p').lstrip('0')}")
        if highs:
            lines.append("\n<b>⬆️ Day highs:</b> " + " · ".join(highs))
        return "\n".join(lines) + "\n\n" + self.portfolio_text()

    def market_traded_today(self) -> bool:
        n = self.engine.quotes.get("^NSEI")
        if not n or not n.market_time:
            return False
        return datetime.fromtimestamp(n.market_time, IST).date() == datetime.now(IST).date()

    async def scheduler(self):
        sent: set[str] = set()
        while True:
            await asyncio.sleep(30)
            try:
                now = datetime.now(IST)
                mode = self.store.settings.get("updates", "hourly")
                if now.weekday() >= 5 or not self.store.holdings or mode not in UPDATE_MODES:
                    continue
                bkey = now.strftime("%Y-%m-%d brief")
                bt = now.replace(hour=8, minute=50, second=0, microsecond=0)
                if bkey not in sent and bt <= now < bt + timedelta(minutes=10) and mode != "off":
                    sent.add(bkey)
                    text = await self.morning_brief()
                    for chat in self.owners():
                        await self.send(chat, text)
                for slot in UPDATE_MODES[mode]:
                    h, m = map(int, slot.split(":"))
                    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
                    key = now.strftime("%Y-%m-%d ") + slot
                    if key in sent or not (t <= now < t + timedelta(minutes=5)):
                        continue
                    sent.add(key)
                    for sym in list(self.store.holdings) + ["^NSEI"]:
                        await self.engine.get(sym)
                    if not self.market_traded_today():
                        continue          # holiday: market didn't open
                    title = ("🔔 Market open" if slot == "09:20" else
                             "🏁 Market close summary" if slot == "15:35" else f"🕒 {slot} update")
                    for chat in self.owners():
                        await self.send(chat, self.summary_text(title))
            except Exception:  # noqa: BLE001
                log.exception("scheduler error")

    async def c_web(self, chat_id, args):
        key = config.dashboard_key()
        if config.PUBLIC_URL:
            url = f"{config.PUBLIC_URL}/?key={key}" if key else config.PUBLIC_URL
            await self.send(chat_id, f"📊 Your live dashboard (private, don't share this link):\n{html.escape(url)}")
        else:
            await self.send(chat_id, f"📊 Dashboard: http://localhost:{config.WEB_PORT} (open it on the computer running StockPulse)")

    async def c_status(self, chat_id, args):
        h = self.engine.source.health()
        last = ist(h["last_ok"]) if h.get("last_ok") else "never"
        await self.send(chat_id, f"<b>Status</b>\nPrice source: {h['source']} ({h.get('mode') or '-'})\n"
                                 f"Last good price update: {last}\nTracking {len(self.engine.quotes)} symbols"
                                 + (f"\n⚠️ {html.escape(h['error'])}" if h.get("error") else "\n✅ All good")
                                 + self.angel_settings_text())

    def angel_settings_text(self) -> str:
        import os
        from .sources.angel import _normalise_env
        _normalise_env()
        keys = ["ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"]
        seen = [k for k in keys if os.getenv(k, "").strip()]
        if not seen:
            near = sorted(k for k in os.environ if "ANGEL" in k.upper() and k not in keys)
            return ("\n\nAngel One: no settings found"
                    + (f" (found similar names: {html.escape(', '.join(near))}; check spelling)" if near else ""))
        lines = ["\n\n<b>Angel One settings</b>"] + [f"{'✅' if k in seen else '❌ missing'} {k}" for k in keys]
        tot = os.getenv("ANGEL_TOTP_SECRET", "").replace(" ", "")
        if tot:
            import base64
            try:
                base64.b32decode(tot.upper() + "=" * (-len(tot) % 8))
            except Exception:  # noqa: BLE001
                lines.append("⚠️ ANGEL_TOTP_SECRET doesn't look like a TOTP key (should be letters A-Z and digits 2-7)")
        return "\n".join(lines)

    async def c_help(self, chat_id, args):
        await self.send(chat_id, HELP)

    def quote_text(self, q) -> str:
        holding = self.store.holdings.get(q.symbol)
        lines = [
            f"<b>{html.escape(display_symbol(q.symbol))}</b> · {html.escape(q.name)}",
            f"{arrow(q.change)} <b>{inr(q.price)}</b>  {signed(q.change, q.change_pct)}",
            f"Open {q.open:,.2f} · High {q.high:,.2f} · Low {q.low:,.2f}",
            f"Prev close {q.prev_close:,.2f} · Vol {q.volume:,}",
        ]
        if q.high_time:
            lines.append(f"⬆️ Day high {inr(q.high)} at {ist(q.high_time)}")
        if q.ath:
            gap = (q.price / q.ath - 1) * 100
            lines.append(f"🏔 All-time high {inr(q.ath)} ({ist(q.ath_date, '%b %Y')}) · "
                         + ("at the high now" if gap > -0.05 else f"now {abs(gap):.1f}% below"))
        if q.high52 and abs(q.high52 - q.ath) > 0.01:
            lines.append(f"52-week high {inr(q.high52)} · now {abs(q.price / q.high52 - 1) * 100:.1f}% below")
        if holding:
            pnl = (q.price - holding["avg"]) * holding["qty"]
            pct = (q.price / holding["avg"] - 1) * 100 if holding["avg"] else 0
            lines.append(f"You hold {holding['qty']:g} @ {inr(holding['avg'])} → "
                         f"{arrow(pnl)} {signed(pnl, pct)}")
        if q.market_time:
            lines.append(f"<i>Last trade {ist(q.market_time)}</i>")
        return "\n".join(lines)

    async def _resolve(self, chat_id, args):
        if not args:
            await self.send(chat_id, "Which stock? Example: /p RELIANCE")
            return None, None
        sym = normalize_symbol(args[0])
        q = await self.engine.get(sym)
        if not q:
            hits = await self.engine.source.search(" ".join(args))
            if hits:
                sym = hits[0]["symbol"]
                q = await self.engine.get(sym)
        if not q:
            await self.send(chat_id, f"Couldn't find <b>{html.escape(args[0])}</b>. Try /search {html.escape(args[0])}")
        return sym, q

    async def c_price(self, chat_id, args):
        sym, q = await self._resolve(chat_id, args)
        if q:
            await self.send(chat_id, self.quote_text(q))

    async def c_search(self, chat_id, args):
        if not args:
            return await self.send(chat_id, "Example: /search tata motors")
        hits = await self.engine.source.search(" ".join(args))
        if not hits:
            return await self.send(chat_id, "No matches.")
        lines = [f"<code>{h['symbol']}</code> · {html.escape(h['name'])} ({h['exchange']})" for h in hits[:10]]
        await self.send(chat_id, "\n".join(lines))

    def portfolio_text(self) -> str:
        s = portfolio_summary(self.store, self.engine.quotes)
        if not s["rows"]:
            return "Your portfolio is empty. Add a stock with /buy INFY 10 1540"
        lines = ["<b>Your portfolio</b>"]
        for r in s["rows"]:
            lines.append(f"{arrow(r['day_pct'])} <b>{display_symbol(r['symbol'])}</b> {inr(r['ltp'])} "
                         f"({r['day_pct']:+.2f}%)\n    {r['qty']:g} @ {inr(r['avg'])} · P&amp;L {signed(r['pnl'], r['pnl_pct'])}"
                         + (("\n    🏔 at all-time high" if r["from_ath_pct"] > -0.05 else f"\n    {abs(r['from_ath_pct']):.1f}% below all-time high")
                            if r.get("from_ath_pct") is not None else ""))
        lines += ["",
                  f"Invested {inr(s['invested'])} · Current {inr(s['current'])}",
                  f"Today {arrow(s['day_change'])} {signed(s['day_change'], s['day_pct'])}",
                  f"Total {arrow(s['pnl'])} {signed(s['pnl'], s['pnl_pct'])}",
                  f"<i>Updated {ist()}</i>"]
        return "\n".join(lines)

    async def c_portfolio(self, chat_id, args):
        for sym in self.store.holdings:
            await self.engine.get(sym)
        await self.send(chat_id, self.portfolio_text())

    async def c_live(self, chat_id, args):
        """Edits one message every 2 s for 5 minutes (Telegram limits how fast bots can edit)."""
        target = (args[0].lower() if args else "portfolio")
        if target in ("portfolio", "pf"):
            render = self.portfolio_text
            for sym in self.store.holdings:
                await self.engine.get(sym)
        else:
            sym, q = await self._resolve(chat_id, args)
            if not q:
                return
            render = lambda: self.quote_text(self.engine.quotes[sym])  # noqa: E731
        old = self.live_tasks.pop(chat_id, None)
        if old:
            old.cancel()
        msg = await self.send(chat_id, render() + "\n\n<i>Live for 5 min · /stop to end</i>")
        if not msg:
            return

        async def loop():
            end = time.time() + 300
            last = ""
            while time.time() < end:
                await asyncio.sleep(2)
                if target not in ("portfolio", "pf"):
                    self.engine.touch(sym)
                text = render() + "\n\n<i>🔴 LIVE · /stop to end</i>"
                if text != last:
                    await self.call("editMessageText", chat_id=chat_id, message_id=msg["message_id"],
                                    text=text, parse_mode="HTML")
                    last = text
            await self.call("editMessageText", chat_id=chat_id, message_id=msg["message_id"],
                            text=render() + "\n\n<i>Live updates ended. Send /live again to restart.</i>",
                            parse_mode="HTML")
        self.live_tasks[chat_id] = asyncio.create_task(loop())

    async def c_stop(self, chat_id, args):
        t = self.live_tasks.pop(chat_id, None)
        if t:
            t.cancel()
        await self.send(chat_id, "Stopped live updates.")

    async def c_buy(self, chat_id, args):
        rest, when = tax.pull_date(" ".join(args))
        args = rest.split()
        if len(args) < 2:
            return await self.send(chat_id, "Usage: /buy SYMBOL QTY [PRICE] [DATE]\nExample: <code>/buy INFY 10 1540</code> "
                                            "or <code>/buy INFY 10 1540 2024-03-15</code>\n"
                                            "No price = today's price. No date = today.")
        sym, q = await self._resolve(chat_id, args[:1])
        if not q:
            return
        qty = float(args[1])
        price = float(args[2].replace(",", "")) if len(args) > 2 else q.price
        self.store.buy(sym, qty, price, when)
        h = self.store.holdings[sym]
        await self.send(chat_id, f"✅ Bought {qty:g} × <b>{display_symbol(sym)}</b> @ {inr(price)} on {when or tax.today()}\n"
                                 f"Now holding {h['qty']:g} @ avg {inr(h['avg'])}")

    async def c_sell(self, chat_id, args):
        rest, when = tax.pull_date(" ".join(args))
        args = rest.split()
        if not args:
            return await self.send(chat_id, "Usage: /sell SYMBOL [QTY] [PRICE] [DATE]\n"
                                            "Example: <code>/sell INFY 5 1650</code> (no price = today's price, "
                                            "no quantity = all, no date = today)")
        sym = normalize_symbol(args[0])
        if sym not in self.store.holdings:
            return await self.send(chat_id, "You don't hold that stock. See /portfolio")
        qty = float(args[1]) if len(args) > 1 else None
        if len(args) > 2:
            price = float(args[2].replace(",", ""))
        else:
            q = await self.engine.get(sym)
            price = q.price if q else None
        t = self.store.sell(sym, qty, price, when)
        gain = (t["qty"] * t["price"] - t["cost"]) if t["price"] else 0
        lines = [f"✅ Sold {t['qty']:g} × <b>{display_symbol(sym)}</b> @ {inr(t['price'])} on {t['date']}",
                 f"Realised profit {arrow(gain)} {signed(gain, gain / t['cost'] * 100 if t['cost'] else 0)}"]
        parts = [f"short-term {signed(t['st'])}" if t["st"] else "", f"long-term {signed(t['lt'])}" if t["lt"] else "",
                 f"unknown term {signed(t['unknown'])}" if t["unknown"] else ""]
        if any(parts):
            lines.append("(" + ", ".join(p for p in parts if p) + ")")
        if t["unknown"]:
            lines.append("ℹ️ Buy date unknown for some shares, so I can't tell short- or long-term. "
                         "Next time set it first with /buydate.")
        left = self.store.holdings.get(sym)
        lines.append(f"Still holding {left['qty']:g} @ {inr(left['avg'])}" if left else "Position closed.")
        lines.append("Tax so far this year: /pnl")
        await self.send(chat_id, "\n".join(lines))

    async def c_buydate(self, chat_id, args):
        rest, when = tax.pull_date(" ".join(args))
        if not rest or not when:
            return await self.send(chat_id, "Usage: <code>/buydate INFY 2024-03-15</code> (sets the buy date for "
                                            "shares whose date is unknown)")
        sym = normalize_symbol(rest.split()[0])
        ok = sym in self.store.holdings and self.store.set_buy_date(sym, when)
        await self.send(chat_id, f"✅ {display_symbol(sym)} buy date set to {when}" if ok else "You don't hold that stock.")

    async def c_trades(self, chat_id, args):
        tr = self.store.data.get("trades", [])
        if not tr:
            return await self.send(chat_id, "No sells recorded yet. Record one with <code>/sell INFY 5 1650</code>")
        lines = ["<b>Your sells</b> (latest first)"]
        for t in sorted(tr, key=lambda t: t["date"], reverse=True)[:25]:
            g = t["st"] + t["lt"] + t["unknown"]
            lines.append(f"{t['date']} · {display_symbol(t['symbol'])} {t['qty']:g} @ {inr(t['price'])} → {signed(g)}")
        await self.send(chat_id, "\n".join(lines))

    async def c_pnl(self, chat_id, args):
        fy = args[0] if args and re.fullmatch(r"\d{4}-\d{2}", args[0]) else tax.current_fy()
        trades = [t for t in self.store.data.get("trades", []) if tax.fy_of(t["date"]) == fy]
        st = sum(t["st"] for t in trades)
        lt = sum(t["lt"] for t in trades)
        unk = sum(t["unknown"] for t in trades)
        est = tax.tax_estimate(st + unk, lt)      # unknown holding period counted as short-term (safer)
        all_real = sum(t["st"] + t["lt"] + t["unknown"] for t in self.store.data.get("trades", []))
        # unrealised, split by holding period as if sold today
        ust = ult = uunk = 0.0
        for sym in list(self.store.holdings):
            q = await self.engine.get(sym)
            if not q:
                continue
            for l in self.store.lots(sym):
                g = l["qty"] * (q.price - l["price"])
                term = tax.is_long_term(l["date"], tax.today())
                if term is None:
                    uunk += g
                elif term:
                    ult += g
                else:
                    ust += g
        lines = [f"<b>💰 Profit &amp; tax, FY {fy}</b> (Apr to Mar)",
                 "", "<b>Booked (sold)</b>",
                 f"Short-term: {signed(st)}", f"Long-term: {signed(lt)}"]
        if unk:
            lines.append(f"Unknown term: {signed(unk)} (counted as short-term in the estimate; set buy dates with /buydate before selling)")
        lines += [f"<b>Estimated tax: {inr(est['total_tax'])}</b>",
                  f"  STCG 20%: {inr(est['st_tax'])} · LTCG 12.5% on {inr(est['lt_taxable'])}: {inr(est['lt_tax'])} · +4% cess",
                  f"  Tax-free long-term gain left this year: {inr(est['exempt_left'])} (of ₹1,25,000)",
                  "", "<b>Not sold yet (if you sold today)</b>",
                  f"Short-term: {signed(ust)} · Long-term: {signed(ult)}" + (f" · Unknown: {signed(uunk)}" if uunk else "")]
        if ult > 0 and est["exempt_left"] > 0:
            lines.append(f"💡 You could book up to {inr(min(ult, est['exempt_left']))} of long-term gains tax-free this year.")
        lines += ["", f"All-time booked profit: {signed(all_real)}  ·  /trades for the list",
                  "<i>Estimate only: excludes surcharge, brokerage, STT and pre-2018 grandfathering. "
                  "Check with a CA before filing.</i>"]
        await self.send(chat_id, "\n".join(lines))

    async def c_watch(self, chat_id, args):
        sym, q = await self._resolve(chat_id, args)
        if q:
            self.store.watch(sym)
            await self.send(chat_id, f"👀 Watching <b>{display_symbol(sym)}</b> ({inr(q.price)})")

    async def c_unwatch(self, chat_id, args):
        if args and self.store.unwatch(normalize_symbol(args[0])):
            return await self.send(chat_id, "Removed from watchlist.")
        await self.send(chat_id, "That stock isn't on your watchlist.")

    async def c_watchlist(self, chat_id, args):
        if not self.store.watchlist:
            return await self.send(chat_id, "Watchlist is empty. Add with /watch TCS")
        lines = ["<b>Watchlist</b>"]
        for sym in self.store.watchlist:
            q = await self.engine.get(sym)
            if q:
                lines.append(f"{arrow(q.change)} <b>{display_symbol(sym)}</b> {q.price:,.2f}  {signed(q.change, q.change_pct)}")
        await self.send(chat_id, "\n".join(lines))

    async def c_alert(self, chat_id, args):
        if len(args) != 3 or args[1].lower() not in ("above", "below"):
            return await self.send(chat_id, "Usage: /alert TCS above 3600  or  /alert TCS below 3300")
        sym, q = await self._resolve(chat_id, args[:1])
        if not q:
            return
        a = self.store.add_alert(sym, args[1].lower(), float(args[2]), chat_id)
        await self.send(chat_id, f"🔔 Alert #{a['id']}: {display_symbol(sym)} {a['op']} {inr(a['price'])} "
                                 f"(now {inr(q.price)})")

    async def c_alerts(self, chat_id, args):
        al = self.store.data["alerts"]
        if not al:
            return await self.send(chat_id, "No alerts set.")
        await self.send(chat_id, "\n".join(f"#{a['id']} {display_symbol(a['symbol'])} {a['op']} {inr(a['price'])}" for a in al))

    async def c_delalert(self, chat_id, args):
        ok = bool(args) and args[0].lstrip("#").isdigit() and self.store.remove_alert(int(args[0].lstrip("#")))
        await self.send(chat_id, "Alert removed." if ok else "No alert with that id. See /alerts")

    async def c_news(self, chat_id, args):
        if args:
            sym, q = await self._resolve(chat_id, args)
            if not q:
                return
            syms = [(sym, q.name)]
        else:
            syms = [(s, self.engine.quotes[s].name if s in self.engine.quotes else s) for s in self.store.holdings]
            if not syms:
                return await self.send(chat_id, "You don't hold any stocks yet. Try /news RELIANCE or /buy first.")
        lists = await asyncio.gather(*(news_for(s, n, 5 if len(syms) > 1 else 8) for s, n in syms))
        lines = []
        for (s, _), items in zip(syms, lists):
            if not items:
                continue
            lines.append(f"\n<b>📰 {display_symbol(s)}</b>")
            for it in items:
                lines.append(f"• <a href=\"{html.escape(it['link'])}\">{html.escape(it['title'])}</a> "
                             f"<i>{html.escape(it['source'])} · {ago(it['ts'])}</i>")
        await self.send(chat_id, "\n".join(lines).strip() or "No recent news found.")

    async def c_market(self, chat_id, args):
        lines = ["<b>Market</b>"]
        for sym in config.INDICES:
            q = await self.engine.get(sym)
            if q:
                lines.append(f"{arrow(q.change)} <b>{config.INDICES[sym]}</b> {q.price:,.2f}  {signed(q.change, q.change_pct)}")
        mine = [self.engine.quotes[s] for s in self.engine.symbols()
                if s in self.engine.quotes and not s.startswith("^")]
        if mine:
            mine.sort(key=lambda q: q.change_pct, reverse=True)
            lines.append("\n<b>Top gainers you track</b>")
            lines += [f"🟢 {display_symbol(q.symbol)} {q.change_pct:+.2f}%" for q in mine[:3] if q.change_pct > 0] or ["—"]
            lines.append("<b>Top losers you track</b>")
            lines += [f"🔴 {display_symbol(q.symbol)} {q.change_pct:+.2f}%" for q in mine[::-1][:3] if q.change_pct < 0] or ["—"]
        await self.send(chat_id, "\n".join(lines))

    # ---------- background alerts ----------
    async def watchers(self):
        sub = self.engine.subscribe()
        last_news = 0.0
        while True:
            await sub.get()
            await self.check_price_alerts()
            await self.check_moves()
            await self.check_highs()
            if config.NEWS_PUSH_MINUTES > 0 and time.time() - last_news > config.NEWS_PUSH_MINUTES * 60:
                last_news = time.time()
                asyncio.create_task(self.push_news())

    async def check_price_alerts(self):
        fired = []
        for a in self.store.data["alerts"]:
            q = self.engine.quotes.get(a["symbol"])
            if not q:
                continue
            if (a["op"] == "above" and q.price >= a["price"]) or (a["op"] == "below" and q.price <= a["price"]):
                fired.append(a)
                await self.send(a["chat_id"], f"🔔 <b>{display_symbol(a['symbol'])}</b> is {a['op']} "
                                              f"{inr(a['price'])}\n\n" + self.quote_text(q))
        for a in fired:
            self.store.remove_alert(a["id"])

    async def check_moves(self):
        marks = self.store.data["move_marks"]
        today = ist(fmt="%Y-%m-%d")
        if marks.get("_day") != today:
            marks.clear()
            marks["_day"] = today
        for sym in self.store.holdings:
            q = self.engine.quotes.get(sym)
            if not q or not q.prev_close:
                continue
            last = marks.get(sym, 0.0)
            if abs(q.change_pct - last) >= (self.store.settings.get("move_pct") or config.ALERT_MOVE_PCT):
                marks[sym] = round(q.change_pct, 2)
                self.store.save()
                word = "up" if q.change_pct > last else "down"
                for chat in self.owners():
                    await self.send(chat, f"{'📈' if word == 'up' else '📉'} Big move: <b>{display_symbol(sym)}</b> is {word}, now "
                                          f"{signed(q.change, q.change_pct)} today\n\n" + self.quote_text(q))

    async def push_news(self):
        seen = set(self.store.data["seen_news"])
        first_run = not seen
        fresh = []
        for sym in list(self.store.holdings):
            name = self.engine.quotes[sym].name if sym in self.engine.quotes else sym
            for it in await news_for(sym, name, 5):
                if it["link"] and it["link"] not in seen:
                    seen.add(it["link"])
                    if time.time() - it["ts"] < 6 * 3600:
                        fresh.append(it)
        self.store.data["seen_news"] = list(seen)[-500:]
        self.store.save()
        if first_run or not fresh:
            return   # don't flood on the very first run
        lines = ["<b>📰 New on your stocks</b>"]
        for it in fresh[:8]:
            lines.append(f"• <b>{display_symbol(it['symbol'])}</b>: <a href=\"{html.escape(it['link'])}\">"
                         f"{html.escape(it['title'])}</a> <i>{html.escape(it['source'])}</i>")
        for chat in self.owners():
            await self.send(chat, "\n".join(lines))

    # ---------- portfolio backup inside the owner's Telegram chat ----------
    # Free cloud hosts wipe files on restart, so the portfolio, watchlist and alerts are
    # also kept as a pinned message in the owner's chat and restored from there.
    BACKUP_HEAD = "📌 StockPulse backup: keep this message pinned. It saves your portfolio so nothing is lost when the server restarts."

    async def restore_backup(self):
        owners = self.owners()
        if not owners:
            r = await self.call("getMyShortDescription")
            m = re.search(r"owner (-?\d+)", (r or {}).get("short_description", ""))
            if m:
                owners = [int(m.group(1))]
                self.store.data["owner_chat_ids"] = owners      # keep the owner after a restart
                self.store.save()
        for owner in owners:
            chat = await self.call("getChat", chat_id=owner) or {}
            pm = chat.get("pinned_message") or {}
            text = pm.get("text") or ""
            if (pm.get("document") or {}).get("file_name") == "stockpulse-backup.json":
                f = await self.call("getFile", file_id=pm["document"]["file_id"])
                if f:
                    r = await self.client.get(f"{self.api.replace('/bot', '/file/bot')}/{f['file_path']}")
                    text = "📌 StockPulse backup\n" + r.text
            if not text.startswith("📌 StockPulse backup") or "{" not in text:
                continue
            try:
                data = json.loads(text[text.index("{"):])
            except ValueError:
                continue
            self.store.data["backup_msg_id"] = pm["message_id"]
            self._backup_text = text
            fresh = not self.store.holdings and not self.store.data["alerts"]
            if fresh:
                self.store.data["owner_chat_ids"] = sorted(set(self.store.data["owner_chat_ids"]) | set(data.get("o", [])) | {owner})
                self.store.data["holdings"] = data.get("h", {})
                self.store.data["watchlist"] = data.get("w", self.store.watchlist)
                self.store.data["alerts"] = data.get("a", [])
                for short, key in (("s", "settings"), ("l", "lots"), ("t", "trades"), ("k", "angel_tokens")):
                    if data.get(short):
                        self.store.data[key] = data[short]
                self.store.save()
                log.info("Restored %d holdings from the Telegram backup", len(self.store.holdings))
            return

    def schedule_backup(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._backup_dirty = True
        if self._backup_task and not self._backup_task.done():
            return
        self._backup_task = loop.create_task(self._backup_loop())

    async def _backup_loop(self):
        while getattr(self, "_backup_dirty", False):
            self._backup_dirty = False
            await asyncio.sleep(3)      # group quick changes into one edit
            try:
                await self._write_backup()
            except Exception:  # noqa: BLE001
                log.exception("backup failed")

    async def _write_backup(self):
        owners = self.owners()
        if not owners:
            return
        d = self.store.data
        body = json.dumps({"o": owners, "h": d["holdings"], "w": d["watchlist"], "a": d["alerts"],
                           "s": d.get("settings", {}), "l": d.get("lots", {}), "t": d.get("trades", []),
                           "k": d.get("angel_tokens", {})}, separators=(",", ":"))
        text = self.BACKUP_HEAD + "\n\n" + body
        if text == self._backup_text:
            return
        if len(text) > 4000:
            return await self._write_backup_file(owners[0], body, text)
        mid = d.get("backup_msg_id")
        if mid:
            r = await self.client.post(f"{self.api}/editMessageText",
                                       json={"chat_id": owners[0], "message_id": mid, "text": text})
            res = r.json()
            if res.get("ok") or "not modified" in str(res.get("description")):
                self._backup_text = text
                return
        msg = await self.call("sendMessage", chat_id=owners[0], text=text, disable_notification=True)
        if msg:
            d["backup_msg_id"] = msg["message_id"]
            self._backup_text = text
            await self.call("pinChatMessage", chat_id=owners[0], message_id=msg["message_id"],
                            disable_notification=True)

    async def _write_backup_file(self, chat_id, body, text):
        """Big portfolios don't fit in one message, so the backup becomes a pinned JSON file."""
        files = {"document": ("stockpulse-backup.json", body.encode(), "application/json")}
        data = {"chat_id": str(chat_id), "disable_notification": "true",
                "caption": "📌 StockPulse backup: keep this file pinned. It saves your portfolio."}
        try:
            r = await self.client.post(f"{self.api}/sendDocument", data=data, files=files)
            msg = r.json().get("result")
        except Exception as e:  # noqa: BLE001
            log.warning("backup file failed: %s", e)
            return
        if not msg:
            return
        old = self.store.data.get("backup_msg_id")
        self.store.data["backup_msg_id"] = msg["message_id"]
        self._backup_text = text
        await self.call("pinChatMessage", chat_id=chat_id, message_id=msg["message_id"], disable_notification=True)
        if old:
            await self.call("deleteMessage", chat_id=chat_id, message_id=old)
