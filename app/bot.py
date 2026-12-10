"""Telegram bot (plain Bot API over HTTPS, long polling: no webhook or public server needed)."""
import asyncio
import html
import json
import logging
import re
import time

import httpx

from . import config
from .config import display_symbol, normalize_symbol
from .engine import PriceEngine
from .news import ago, news_for
from .store import Store, portfolio_summary

log = logging.getLogger(__name__)

HELP = """<b>StockPulse</b> — live Indian market tracker

<b>Prices</b>
/p RELIANCE — live quote (any NSE stock; add .BO for BSE)
/live RELIANCE — a quote that keeps updating for 5 minutes
/market — Nifty, Sensex, Bank Nifty + your top movers
/search tata — find a stock's symbol
/status — check the price feed is working
/web — your private link to the live dashboard

<b>Portfolio</b>
/buy INFY 10 1540 — add 10 shares bought at ₹1540
/sell INFY 5 — remove 5 shares (no number = all)
/portfolio — holdings, P&amp;L and today's change
/live portfolio — portfolio that keeps updating

<b>Watchlist &amp; alerts</b>
/watch TCS · /unwatch TCS · /watchlist
/alert TCS above 3600 · /alert TCS below 3300
/alerts · /delalert ID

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
                ("sell", "Remove holding"), ("watch", "Add to watchlist"),
                ("watchlist", "Show watchlist"), ("alert", "Price alert"),
                ("alerts", "List alerts"), ("search", "Find a symbol"), ("web", "Open the live dashboard"),
                ("status", "Check the price feed"), ("help", "All commands")]])
        asyncio.create_task(self.watchers())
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
                text = (msg.get("text") or "").strip()
                chat_id = (msg.get("chat") or {}).get("id")
                if not text or chat_id is None:
                    continue
                if not self.allowed(chat_id):
                    await self.send(chat_id, "Sorry, this is a private bot.")
                    continue
                asyncio.create_task(self.handle(chat_id, text))

    # ---------- commands ----------
    async def handle(self, chat_id: int, text: str):
        parts = text.split()
        cmd = parts[0].lower().split("@")[0]
        args = parts[1:]
        try:
            if not cmd.startswith("/"):          # bare text like "reliance" -> quote
                cmd, args = "/p", parts
            handler = {
                "/start": self.c_help, "/help": self.c_help,
                "/p": self.c_price, "/price": self.c_price, "/q": self.c_price,
                "/live": self.c_live, "/stop": self.c_stop,
                "/portfolio": self.c_portfolio, "/pf": self.c_portfolio,
                "/buy": self.c_buy, "/add": self.c_buy, "/sell": self.c_sell, "/remove": self.c_sell,
                "/watch": self.c_watch, "/unwatch": self.c_unwatch, "/watchlist": self.c_watchlist,
                "/alert": self.c_alert, "/alerts": self.c_alerts, "/delalert": self.c_delalert,
                "/news": self.c_news, "/market": self.c_market, "/search": self.c_search,
                "/status": self.c_status, "/web": self.c_web, "/dashboard": self.c_web,
            }.get(cmd)
            if handler is None:
                await self.send(chat_id, "I don't know that command. Send /help to see them all.")
            else:
                await handler(chat_id, args)
        except Exception as e:  # noqa: BLE001
            log.exception("command failed")
            await self.send(chat_id, f"Something went wrong: {html.escape(str(e))}")

    async def c_web(self, chat_id, args):
        key = config.dashboard_key()
        if config.PUBLIC_URL:
            url = f"{config.PUBLIC_URL}/?key={key}" if key else config.PUBLIC_URL
            await self.send(chat_id, f"📊 Your live dashboard (private, don't share this link):\n{html.escape(url)}")
        else:
            await self.send(chat_id, f"📊 Dashboard: http://localhost:{config.WEB_PORT} (open it on the computer running StockPulse)")

    async def c_status(self, chat_id, args):
        h = self.engine.source.health()
        last = time.strftime("%H:%M:%S", time.localtime(h["last_ok"])) if h.get("last_ok") else "never"
        await self.send(chat_id, f"<b>Status</b>\nPrice source: {h['source']} ({h.get('mode') or '-'})\n"
                                 f"Last good price update: {last}\nTracking {len(self.engine.quotes)} symbols"
                                 + (f"\n⚠️ {html.escape(h['error'])}" if h.get("error") else "\n✅ All good"))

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
        if holding:
            pnl = (q.price - holding["avg"]) * holding["qty"]
            pct = (q.price / holding["avg"] - 1) * 100 if holding["avg"] else 0
            lines.append(f"You hold {holding['qty']:g} @ {inr(holding['avg'])} → "
                         f"{arrow(pnl)} {signed(pnl, pct)}")
        if q.market_time:
            lines.append(f"<i>Last trade {time.strftime('%H:%M:%S', time.localtime(q.market_time))}</i>")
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
                         f"({r['day_pct']:+.2f}%)\n    {r['qty']:g} @ {inr(r['avg'])} · P&amp;L {signed(r['pnl'], r['pnl_pct'])}")
        lines += ["",
                  f"Invested {inr(s['invested'])} · Current {inr(s['current'])}",
                  f"Today {arrow(s['day_change'])} {signed(s['day_change'], s['day_pct'])}",
                  f"Total {arrow(s['pnl'])} {signed(s['pnl'], s['pnl_pct'])}",
                  f"<i>Updated {time.strftime('%H:%M:%S')}</i>"]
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
        if len(args) < 2:
            return await self.send(chat_id, "Usage: /buy SYMBOL QTY [PRICE]\nExample: /buy INFY 10 1540\n"
                                            "If you leave out the price, today's price is used.")
        sym, q = await self._resolve(chat_id, args[:1])
        if not q:
            return
        qty = float(args[1])
        price = float(args[2]) if len(args) > 2 else q.price
        self.store.buy(sym, qty, price)
        h = self.store.holdings[sym]
        await self.send(chat_id, f"✅ Added {qty:g} × <b>{display_symbol(sym)}</b> @ {inr(price)}\n"
                                 f"Now holding {h['qty']:g} @ avg {inr(h['avg'])}")

    async def c_sell(self, chat_id, args):
        if not args:
            return await self.send(chat_id, "Usage: /sell SYMBOL [QTY]")
        sym = normalize_symbol(args[0])
        qty = float(args[1]) if len(args) > 1 else None
        ok = self.store.sell(sym, qty)
        await self.send(chat_id, f"✅ Updated {display_symbol(sym)}" if ok else "You don't hold that stock.")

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
        today = time.strftime("%Y-%m-%d")
        if marks.get("_day") != today:
            marks.clear()
            marks["_day"] = today
        for sym in self.store.holdings:
            q = self.engine.quotes.get(sym)
            if not q or not q.prev_close:
                continue
            last = marks.get(sym, 0.0)
            if abs(q.change_pct - last) >= config.ALERT_MOVE_PCT:
                marks[sym] = round(q.change_pct, 2)
                self.store.save()
                word = "up" if q.change_pct > last else "down"
                for chat in self.owners():
                    await self.send(chat, f"📈 Big move: <b>{display_symbol(sym)}</b> is {word}, now "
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
                self.store.save()
                log.info("Restored %d holdings from the Telegram backup", len(self.store.holdings))
            return

    def schedule_backup(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._backup_task and not self._backup_task.done():
            return
        self._backup_task = loop.create_task(self._write_backup())

    async def _write_backup(self):
        await asyncio.sleep(3)          # group quick changes into one edit
        owners = self.owners()
        if not owners:
            return
        d = self.store.data
        body = json.dumps({"o": owners, "h": d["holdings"], "w": d["watchlist"], "a": d["alerts"]},
                          separators=(",", ":"))
        text = self.BACKUP_HEAD + "\n\n" + body
        if text == self._backup_text:
            return
        if len(text) > 4096:
            log.warning("Portfolio too large for the Telegram backup message; backup skipped")
            return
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
