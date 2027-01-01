"""Telegram bot (plain Bot API over HTTPS, long polling: no webhook or public server needed)."""
import asyncio
import base64
import contextvars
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
from .importer import parse_file_report, parse_text
from . import tax, levels, tracker
from .news import ago, news_for
from .store import Store, portfolio_summary, keep_dates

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
<i>Easiest: use the buttons at the bottom (send /menu if you don't see them). Tap ⚙️ More for everything else. The full list is below.</i>

<b>Prices</b>
/p RELIANCE — live quote (any NSE stock; add .BO for BSE)
/live RELIANCE — a quote that keeps updating for 5 minutes
/market — Nifty, Sensex, Bank Nifty + your top movers
/search tata — find a stock's symbol
/status — check the price feed is working
/web — your private link to the live dashboard

<b>Your broker account</b>
/connect — link Angel One, Zerodha, Upstox or Groww: your portfolio syncs by itself
/sync — update your portfolio from your broker now
/login — Zerodha's daily login link · /disconnect — unlink

<b>Portfolio</b>
/buy INFY 10 1540 — add 10 shares bought at ₹1540 (add a date at the end for older buys)
/sell INFY 5 1650 — record a sale (price optional; date optional at the end)
/sellnow — what you'd really take home if you sold now, after broker charges and tax (/sellnow INFY for one stock)
/mybroker — which app you sell with (Zerodha, Groww, Angel One, Upstox), for the right charges
/pnl — booked profit, short/long-term split and estimated tax this financial year
/taxsaver — ways to pay less tax before 31 March (₹1.25 lakh tax-free long-term profit, booking losses)
/sectors — how your money is spread across banks, IT, pharma and so on
/trades — your past sells · /buydate INFY 2024-03-15 — set a buy date
/journey — your whole journey: stocks held now, stocks sold, profit by year, lessons, and a full report
<i>Send your broker's Excel (tradebook, P&amp;L statement or holdings) and the bot reads buys, sells and current shares from it. The file replaces your current list; write <code>add</code> with the file to add instead. /clearhistory wipes past sells.</i>
/mf — mutual funds (add yours, see value and profit). ETFs like NIFTYBEES work like stocks
/sip — set a monthly SIP so its units add up by themselves
/events — results dates, dividends, bonus issues and splits for your stocks (a warning 3 days before results; splits and bonus issues update your shares, stop loss and target by themselves)
/export — download all your data as an Excel file
/growth — chart of your portfolio vs the Nifty 50
/import — add many stocks at once (paste a list or send your broker's holdings file)
/lastimport — how your last file or list was read: sheets, columns, each row and what was skipped
/portfolio — holdings, P&amp;L and today's change
/live portfolio — portfolio that keeps updating

<b>Stop loss &amp; targets</b> (alerts only, nothing is traded for you)
/stoploss INFY 1450 — tell me when it falls to ₹1450 (or <code>5%</code> below today)
/target INFY 1800 — tell me when it reaches ₹1800, so you can sell
/buyat TCS 3200 — tell me when it drops to a price you'd buy at
/trail INFY 5% — a stop loss that moves up with the price
/plans — see and remove them

<b>Watchlist &amp; alerts</b>
/watch TCS · /unwatch TCS · /watchlist (stocks you follow, with buy/hold/sell and buy-at prices)
/alert TCS above 3600 · /alert TCS below 3300
/alerts · /delalert ID

<b>Buy / hold / sell</b>
/advice TCS — should I buy, hold or sell? Plus the likely high and low
/why TCS — the full reasoning behind it (technical details)
/advice — quick view on every stock you hold (a sell is only suggested when it's a real profit after charges and tax)
/adviceupdates — on/off: messages at 10:30, 12:30 and 2:30 when the advice on a stock you hold changes
/aimodels — how the AI team (RNN, LSTM and GRU together) did in testing
/scorecard — was the advice right? Each piece of advice is checked a week later (also sent every Sunday at 10 AM)
/practice — try the morning picks with pretend money first (₹1,00,000, nothing real is traded)
/buynow — "Buy now?": a trade only when the signals agree, with entry, stop loss and target (reward at least 2× the risk), or "no trade today"
/longterm — 🌱 long-term picks: the best ~12 of about 170 stocks (with low-price ones) on profits, fair price and steady strength (ranked daily)
/doctor — 🩺 portfolio check-up: too much in one stock or sector, weak stocks, what to trim, keep or add (tax-smart)
/build 500000 balanced — 🏗 a full portfolio plan for your money: index fund + quality stocks + trading money, with share counts (safe / balanced / aggressive; add a monthly SIP amount at the end)
/vsnifty — are you beating the Nifty? Your yearly return vs the same money in the Nifty on the same days
/rebalance off — stop the monthly rebalance message (on the first trading day of each month)
/backtest — how the "Buy now?" rules did on the last 2 years of real prices
/capital 200000 — your trading money, so "Buy now?" says how many shares to buy (about 1% risk per trade)
/practice buy ICICIBANK — buy a stock with pretend money (add a number for shares); /practice sell ICICIBANK or /practice hold ICICIBANK. Your calls are checked against the bot's a week later
/picks — today's buy ideas (strong for the last 5 days, checked by the AI team) and your weak stocks. Sent every trading day at 8:45 AM; <code>/picks off</code> to stop
You also get a morning brief at 8:50 AM on trading days (yesterday's result, today's events, stop losses that are close, SIPs, news), and a message if the view on a stock you hold changes.

<b>Automatic updates</b>
/updates — portfolio updates: <code>hourly</code> (default), <code>30m</code>, <code>open-close</code> or <code>off</code>
/crashalert — on/off: one message if the Nifty falls 2%, 3.5% or 5% in a day
/movealert 1.5 — message me when a stock I hold moves 1.5% more (default 2%)
/highs — today's high for each holding, the exact time it was hit, and distance from all-time high
/highalert — when to alert on new highs: <code>smart</code> (default), <code>every</code>, <code>records</code>, <code>summary</code> or <code>off</code>

<b>News</b>
/news — news on your stocks: only headlines really about them, sorted into good and bad, with the reason
/news HDFCBANK — news for one stock
/newstime — when news comes: 8:30 AM, 12:30 PM and 4 PM by default (or morning only, evening only, your own times, off)

You also get automatic alerts when a holding moves sharply, when a price alert hits, and news on your stocks at the times you choose (/newstime).

Your portfolio is private: other people using this bot can't see it."""


MENU_ROWS = [["📊 Portfolio", "🩺 Check-up"], ["🌱 Long-term picks", "🏗 Build portfolio"],
             ["💡 Advice", "🆚 vs Nifty"], ["🔍 Find stock", "➕ Add stock"], ["🎯 Short trades", "⚙️ More"]]
# When the dashboard runs a command, replies go into this list instead of Telegram.
CAPTURE: contextvars.ContextVar = contextvars.ContextVar("capture", default=None)
# Telegram only sends alerts now; everything else is done on the dashboard. These still work
# in Telegram: getting the dashboard link, linking a broker (keys never go through the web page)
# and the owner's user management.
DASHBOARD_ONLY = __import__("os").environ.get("STOCKPULSE_TELEGRAM_FULL") != "1"
TELEGRAM_KEEP = {"/web", "/dashboard", "/connect", "/link", "/broker", "/linkangel", "/disconnect", "/unlinkangel",
                 "/login", "/sync", "/cancel", "/status", "/invite", "/users", "/removeuser"}
WEB_BLOCKED = {"/connect", "/link", "/broker", "/linkangel", "/login", "/disconnect", "/unlinkangel",
               "/invite", "/removeuser", "/users", "/web", "/dashboard", "/live", "/stop"}


def _captured(chat_id):
    cap = CAPTURE.get()
    return cap if cap is not None and str(chat_id) == str(cap[0]) else None


MENU_ACTIONS = {"📊 Portfolio": "/portfolio", "💡 Advice": "/advice", "📈 Market": "/market", "📰 News": "/news",
                "🔍 Find stock": "ask:find", "➕ Add stock": "ask:add", "📅 Events": "/events",
                "📉 Growth": "/growth", "🔔 Alerts": "/alerts", "⚙️ More": "/more",
                "👁 Watchlist": "/watchlist", "💸 Sell now?": "/sellnow", "🛑 Stop loss": "/plans",
                "🌅 Today's picks": "/picks", "🎯 Buy now?": "/buynow",
                "🌱 Long-term picks": "/longterm", "🩺 Check-up": "/doctor", "🏗 Build portfolio": "/build",
                "🆚 vs Nifty": "/vsnifty", "🎯 Short trades": "/short"}
ASK_PROMPTS = {
    "find": ("🔍 Type a stock name or symbol, like <code>Reliance</code> or <code>TCS</code>", "/p "),
    "add": ("➕ Send the stock, quantity and buy price, like <code>INFY 10 1500</code>.\n"
            "Several at once: one per line. A mutual fund: <code>/mf add</code>", "/import\n"),
}


def rupees(x: float) -> str:
    """Simple rupee amount: ₹1,612 (no paise) above ₹100, ₹84.5 below."""
    return f"₹{x:,.0f}" if abs(x) >= 100 else f"₹{x:,.1f}".replace(".0", "")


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
        self._backup_text: dict[str, str] = {}
        self._price_watch: dict[str, dict] = {}
        self._backup_dirty: set[str] = set()
        self.convo: dict[int, dict] = {}          # chat -> in-progress /connect answers
        self._pa_order: dict = {}                 # user -> stock order of their last advice list
        self._pa_group: dict = {}                 # user -> {stock: sell / grow / loss}
        self._file_backup_at: dict[str, float] = {}
        self._backup_later: set[str] = set()
        self.username = ""
        self.brokers = engine.brokers             # everyone's own broker accounts (BrokerPool)
        if self.brokers:
            self.brokers.on_login = self.on_broker_login

    # ---------- Telegram plumbing ----------
    async def call(self, method: str, **params):
        cap = _captured(params.get("chat_id"))
        if cap is not None:
            if method in ("sendMessage", "editMessageText") and params.get("text"):
                kb = (params.get("reply_markup") or {}).get("inline_keyboard") or []
                cap[1].append({"text": params["text"], "buttons": [[(b["text"], b.get("callback_data", "")) for b in row] for row in kb]})
            return {"message_id": 0, "chat": {"id": params.get("chat_id")}}
        try:
            r = await self.client.post(f"{self.api}/{method}", json=params)
            data = r.json()
            if not data.get("ok") and "not modified" not in str(data.get("description", "")):
                log.warning("telegram %s: %s", method, data.get("description"))
            return data.get("result")
        except Exception as e:  # noqa: BLE001
            log.warning("telegram %s failed: %s", method, e)
            return None

    async def send(self, chat_id: int, text: str, buttons: list | None = None, menu: bool = False):
        """buttons: [(label, data), ...] for one row, or [[...], [...]] for several rows.
        data starting with "/" runs that command when tapped. menu=True shows the main menu keyboard."""
        # Telegram caps messages at 4096 characters: split on line breaks if needed
        chunks, cur = [], ""
        for line in text.split("\n"):
            if len(cur) + len(line) + 1 > 4000:
                chunks.append(cur)
                cur = ""
            cur += line + "\n"
        chunks.append(cur)
        result = None
        if _captured(chat_id) is None and not getattr(self, "_no_push", False):
            asyncio.create_task(self._push(chat_id, text))
        if DASHBOARD_ONLY and _captured(chat_id) is None and (buttons or menu):
            url = self.dash_url(chat_id)
            buttons = [[("📊 Open dashboard", url)]] if url else None
            menu = False
        chunks = [c for c in chunks if c.strip()]
        for i, c in enumerate(chunks):
            extra = {}
            if buttons and i == len(chunks) - 1:
                rows = buttons if isinstance(buttons[0], list) else [buttons]
                extra["reply_markup"] = {"inline_keyboard": [[{"text": t, "url": d} if d.startswith("https://")
                                                              else {"text": t, "callback_data": d[:64]} for t, d in row]
                                                             for row in rows if row]}
            elif menu and i == len(chunks) - 1:
                extra["reply_markup"] = {"keyboard": [[{"text": t} for t in row] for row in MENU_ROWS],
                                         "resize_keyboard": True, "is_persistent": True}
            result = await self.call("sendMessage", chat_id=chat_id, text=c, parse_mode="HTML",
                                     disable_web_page_preview=True, **extra)
        return result

    async def _push(self, chat_id, text):
        try:
            from . import push
            await push.notify(self.store, str(chat_id), text)
        except Exception:  # noqa: BLE001
            log.exception("phone notification failed")

    def dash_url(self, chat_id) -> str | None:
        if not config.PUBLIC_URL or not config.PUBLIC_URL.startswith("https://"):
            return None
        key = config.dashboard_key(str(chat_id))
        return f"{config.PUBLIC_URL}/?key={key}" if key else config.PUBLIC_URL

    async def to_dashboard(self, chat_id):
        """Telegram is for alerts now: point every other message to the dashboard, and take the
        old button keyboard away."""
        url = self.dash_url(chat_id)
        link = (f'<a href="{html.escape(url)}">open your dashboard</a>' if url
                else f"open the dashboard (http://localhost:{config.WEB_PORT})")
        await self.call("sendMessage", chat_id=chat_id, parse_mode="HTML", disable_web_page_preview=True,
                        text=f"📊 Everything is on your dashboard now: {link}.\n\nType or tap there just like here. "
                             "I'll keep sending your alerts (stop loss, targets, price alerts, morning brief) in this chat.\n\n"
                             "Here you can still use /web (your dashboard link), /connect (link your broker) and /status.",
                        reply_markup={"remove_keyboard": True})

    async def data_meter_job(self):
        """Keep the monthly data count across restarts, and warn the owner before the free 5 GB runs out."""
        root = self.store.root
        config.count_data(0)
        root["data_meter"] = {"month": config.DATA["month"], "bytes": config.DATA["bytes"],
                              "warned": config.DATA.get("warned", 0)}
        gb, lim = config.data_gb(), config.DATA_LIMIT_GB
        level = 2 if gb > lim * 0.8 else 1 if gb > lim * 0.6 else 0
        if level > config.DATA.get("warned", 0) and self.owners():
            config.DATA["warned"] = root["data_meter"]["warned"] = level
            await self.send(self.owners()[0],
                            f"📶 <b>Server data this month: about {gb:.1f} of {lim:.0f} GB</b> (Render's free limit).\n"
                            + ("Prices now update every 5 minutes to stay under the limit until the 1st."
                               if level == 2 else "All fine for now. If it reaches 4 GB, prices will update less often."))
        self.store.save()

    PRICE_DAY = (9 * 60 + 35, 15 * 60 + 30)

    async def price_watch_job(self, now: float | None = None):
        """Tell the person when prices are missing, stuck or look wrong during market hours."""
        t = datetime.fromtimestamp(now or time.time(), IST)
        mins, uid, day = t.hour * 60 + t.minute, self.store.uid, t.strftime("%Y-%m-%d")
        if t.weekday() >= 5 or not self.PRICE_DAY[0] <= mins <= self.PRICE_DAY[1] or not uid.lstrip("-").isdigit() \
                or not self.store.holdings or time.time() - config.PROCESS_START < 600:
            return
        w = self._price_watch.setdefault(uid, {"since": 0.0, "told": False, "day": "", "count": 0, "odd": set()})
        if w["day"] != day:
            w.update(day=day, count=0, odd=set())
        ts = t.timestamp()
        bad = self.engine.stuck(uid, ts)
        if bad:
            w["since"] = w["since"] or ts
            if not w["told"] and ts - w["since"] >= 120 and w["count"] < 3:
                w["told"], w["count"] = True, w["count"] + 1
                n = len(self.store.holdings)
                names = ", ".join(display_symbol(s) for s in bad[:5]) + ("…" if len(bad) > 5 else "")
                await self.send(int(uid), f"⚠️ <b>Prices aren't updating for {len(bad)} of your {n} stocks</b>\n{html.escape(names)}\n\n"
                                          "Until they do, the dashboard shows old prices and stop-loss alerts for these stocks can't "
                                          "warn you. Check your broker's app if you need to act. I keep retrying and will tell you when it's fixed.")
        else:
            if w["told"]:
                await self.send(int(uid), "✅ Prices are updating again. Your dashboard and alerts are back to normal.")
            w.update(since=0.0, told=False)
        for s in self.store.holdings:                # a one-day jump this big is nearly always a split or a bad price
            q = self.engine.quotes.get(s)
            if q and q.prev_close and abs(q.change_pct) > 25 and s not in w["odd"]:
                w["odd"].add(s)
                await self.send(int(uid), f"❓ <b>{html.escape(display_symbol(s))} shows {q.change_pct:+.0f}% today</b> "
                                          f"({rupees(q.prev_close)} → {rupees(q.price)}). That's unusual: it may be a split, a bonus issue "
                                          "or a wrong price. Check it in your broker's app before you act.")

    def remember_prices(self):
        """Once a day after the market closes, keep the last prices in the backup, so a restart never shows none."""
        t = datetime.now(IST)
        day = t.strftime("%Y-%m-%d")
        px = self.store.root.get("px") or {}
        if t.hour * 60 + t.minute < 15 * 60 + 50 or px.get("day") == day:
            return
        got = self.engine.remember()
        if got:
            self.store.root["px"] = {"day": day, "p": got}
            self.engine.recall(got)
            self.store.save()
            if self.owners():
                self.schedule_backup(str(self.owners()[0]))

    async def clear_old_keyboards(self):
        """Once per person: take away the old button keyboard (Telegram keeps it on the phone
        until the bot says so) and send the dashboard link."""
        done = self.store.root.setdefault("kb_cleared", [])
        for u in list(self.store.all_users()):
            if str(u) in done or not str(u).lstrip("-").isdigit():
                continue
            try:
                await self.to_dashboard(int(u))
                done.append(str(u))
            except Exception:  # noqa: BLE001
                log.exception("couldn't clear the old keyboard for %s", u)
        self.store.save()

    def owners(self) -> list[int]:
        """Admins (the owner). Everyone else is a member with their own portfolio."""
        return sorted(set(config.TELEGRAM_ALLOWED_CHAT_IDS) | set(self.store.root["admins"]))

    async def admit(self, chat_id: int, text: str, name: str) -> bool:
        """Owner, members, or someone arriving with a valid invite link."""
        root = self.store.root
        for a in config.TELEGRAM_ALLOWED_CHAT_IDS:
            if a not in root["admins"]:
                root["admins"].append(a)
        if not self.owners():    # first person to talk to the bot claims it
            self.store.add_member(chat_id, name, admin=True)
            log.info("Chat %s is now the bot owner", chat_id)
            asyncio.create_task(self.call("setMyShortDescription",
                                          short_description=f"Personal stock tracker (StockPulse) · owner {chat_id}"))
            return True
        if self.store.is_member(chat_id):
            return True
        m = re.match(r"/start\s+(\S+)", text or "")
        inv = root["invites"].get(m.group(1)) if m else None
        if inv and inv.get("exp", 0) > time.time():
            del root["invites"][m.group(1)]
            self.store.add_member(chat_id, name)
            log.info("New member %s joined", chat_id)
            for admin in self.owners():
                await self.send(admin, f"👋 {html.escape(name or str(chat_id))} joined StockPulse with your invite.")
            await self.send(chat_id, f"👋 Welcome{', ' + html.escape(name) if name else ''}! You have your own private "
                                     "portfolio here: nobody else can see it.\n\n"
                                     "Start by adding your stocks: paste a list (one per line, e.g. <code>INFY 10 1500</code>) "
                                     "or send your broker's holdings file. Or link your own Angel One, Zerodha, Upstox or Groww "
                                     "account with /connect and your portfolio comes in by itself.\n\nAll commands: /help")
            return False          # welcome already sent
        await self.send(chat_id, "🔒 This is a private bot. Ask its owner for an invite link."
                        + (" That invite link has expired or was already used." if m else ""))
        return False

    async def run(self):
        me, wait = None, 5
        while not me:
            me = await self.call("getMe")
            if not me:
                # a network blip at start-up used to stop the bot for good; keep trying instead
                log.error("Telegram didn't answer or didn't accept the bot token; trying again in %ss. "
                          "If this keeps happening, check TELEGRAM_BOT_TOKEN in Render's Environment settings.", wait)
                config.BOT_HEARTBEAT["error"] = "Telegram didn't accept the bot token or didn't answer"
                await asyncio.sleep(wait)
                wait = min(wait * 2, 300)
        config.BOT_HEARTBEAT.pop("error", None)
        self.username = me.get("username", "")
        log.info("Telegram bot @%s running. Open it in Telegram and send /start", self.username)
        await self.restore_backup()
        from . import analysis
        analysis.WEIGHTS.update(self.store.root.get("signal_weights") or {})
        self.store.on_change = self.schedule_backup
        await self.call("setMyCommands", commands=[
            {"command": c, "description": d} for c, d in [
                ("web", "Open my dashboard (everything is there)"), ("connect", "Link my broker"),
                ("status", "Is the bot working?")]])
        if DASHBOARD_ONLY:
            asyncio.create_task(self.clear_old_keyboards())
        asyncio.create_task(self.watchers())
        asyncio.create_task(self.scheduler())
        asyncio.create_task(self.ai_warmup())
        offset = 0
        config.BOT_HEARTBEAT["started"] = time.time()
        while True:
            config.BOT_HEARTBEAT["t"] = time.time()
            upd = await self.call("getUpdates", offset=offset, timeout=30,
                                  allowed_updates=["message", "callback_query"])
            if upd is None:
                await asyncio.sleep(3)
                continue
            for u in upd:
                offset = u["update_id"] + 1
                try:
                    await self._dispatch(u)
                except Exception:  # noqa: BLE001
                    log.exception("couldn't handle a Telegram update")

    async def _dispatch(self, u: dict):
        """One incoming update: a button tap or a message. Never lets one bad update stop the bot."""
        cq = u.get("callback_query")
        if cq:
            cid = ((cq.get("message") or {}).get("chat") or {}).get("id")
            asyncio.create_task(self.call("answerCallbackQuery", callback_query_id=cq["id"]))
            data = cq.get("data") or ""
            if cid and self.store.is_member(cid):
                if data.startswith("why:"):
                    data = "/why " + data[4:]
                if data.startswith("/"):
                    asyncio.create_task(self._as(cid, self.handle(cid, data)))
            return
        msg = u.get("message") or {}
        text = (msg.get("text") or msg.get("caption") or "").strip()
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        doc = msg.get("document")
        if (not text and not doc) or chat_id is None:
            return
        if chat.get("type", "private") != "private":
            return            # personal data: private chats only
        name = " ".join(filter(None, [(msg.get("from") or {}).get("first_name"),
                                      (msg.get("from") or {}).get("last_name")]))
        if not await self.admit(chat_id, text, name):
            return
        if name and self.store.root["names"].get(str(chat_id)) != name:
            self.store.root["names"][str(chat_id)] = name
        if doc:
            asyncio.create_task(self._as(chat_id, self.handle_document(chat_id, doc, text)))
        else:
            asyncio.create_task(self._as(chat_id, self.handle(chat_id, text, msg.get("message_id"))))

    async def run_for_web(self, uid: int, text: str = "", upload: tuple | None = None) -> list[dict]:
        """Run what the person typed or tapped on the dashboard, and return the replies
        instead of sending them to Telegram."""
        out: list[dict] = []
        token = CAPTURE.set((uid, out))
        try:
            self.store.use(uid)
            first = (text.split() or [""])[0].lower().split("@")[0]
            st = self.convo.get(uid)
            if first in WEB_BLOCKED:
                out.append({"text": "🔒 For safety, linking a broker, sharing access and live prices stay in the Telegram bot."})
            elif st and st.get("step") != "ask" and not text.startswith("/"):
                out.append({"text": "You have a broker link half done in Telegram. Finish it there, or tap Cancel.",
                            "buttons": [[("✖️ Cancel", "/cancel")]]})
            elif upload:
                await asyncio.wait_for(self.import_bytes(uid, upload[1], upload[0], text), 120)
            else:
                await asyncio.wait_for(self.handle(uid, text), 120)
        except asyncio.TimeoutError:
            out.append({"text": "⏳ That's taking long. Try again in a minute."})
        except Exception:  # noqa: BLE001
            log.exception("dashboard command failed")
            out.append({"text": "⚠️ Sorry, something went wrong with that. Please try again in a minute."})
        finally:
            CAPTURE.reset(token)
        return out

    async def _as(self, chat_id, coro):
        """Run a handler as this user (their own portfolio and settings). If it fails, say so
        instead of staying silent."""
        self.store.use(chat_id)
        try:
            return await coro
        except Exception:  # noqa: BLE001
            log.exception("command failed for %s", chat_id)
            await self.send(chat_id, "⚠️ Sorry, something went wrong with that. Please try again in a minute, "
                                     "or tap /menu.")

    # ---------- commands ----------
    async def handle(self, chat_id: int, text: str, msg_id: int | None = None):
        self.store.use(chat_id)
        if DASHBOARD_ONLY and _captured(chat_id) is None:
            first = (text.split() or [""])[0].lower().split("@")[0]
            st = self.convo.get(chat_id)
            if first not in TELEGRAM_KEEP and not (st and st.get("step") != "ask" and not text.startswith("/")):
                self.convo.pop(chat_id, None)
                return await self.to_dashboard(chat_id)
        if text in MENU_ACTIONS:                  # a tap on the menu keyboard
            self.convo.pop(chat_id, None)
            action = MENU_ACTIONS[text]
            if action.startswith("ask:"):
                prompt, prefix = ASK_PROMPTS[action[4:]]
                self.convo[chat_id] = {"step": "ask", "prefix": prefix}
                return await self.send(chat_id, prompt)
            text = action
        st = self.convo.get(chat_id)
        if st and st.get("step") == "ask" and not text.startswith("/"):
            self.convo.pop(chat_id, None)
            text = st["prefix"] + text
            if text.startswith("/import\n"):
                return await self.c_import(chat_id, [], text=text.split("\n", 1)[1])
        elif chat_id in self.convo and not text.startswith("/"):
            return await self.connect_step(chat_id, text, msg_id)
        if text.lower().startswith("/start ") and self.store.is_member(chat_id):
            text = "/start"
        parts = text.split()
        cmd = parts[0].lower().split("@")[0]
        args = parts[1:]
        try:
            if not cmd.startswith("/"):
                if len([ln for ln in text.splitlines() if ln.strip()]) > 1:   # a pasted list -> import
                    return await self.c_import(chat_id, [], text=text)
                from . import intent
                got = intent.parse(text)
                if got:                          # plain words like "should i sell infy" -> /advice INFY
                    cmd, args = got
                else:
                    t = intent._clean(text)
                    if len(intent._numbers(t)) >= 2 and len(parts) <= 6:   # "infy 10 1500" -> add a holding
                        return await self.c_import(chat_id, [], text=text)
                    name = intent.stock_words(t)
                    if not name:
                        return await self.send(chat_id, self.TYPE_HINT, buttons=[[("❓ All commands", "/help")]])
                    cmd, args = "/p", name.split()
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
                "/analyze": self.c_advice, "/brief": self.c_brief, "/aimodels": self.c_aimodels, "/ai": self.c_aimodels,
                "/why": self.c_why, "/reason": self.c_why, "/reasoning": self.c_why,
                "/stoploss": self.c_stoploss, "/sl": self.c_stoploss, "/target": self.c_target,
                "/buyat": self.c_buyat, "/trail": self.c_trail, "/plans": self.c_plans, "/levels": self.c_plans,
                "/setlevel": self.c_setlevel, "/clearlevel": self.c_clearlevel, "/rearm": self.c_rearm, "/askbuy": self.c_askbuy, "/asksell": self.c_asksell,
                "/sellnow": self.c_sellnow, "/takehome": self.c_sellnow, "/mybroker": self.c_mybroker,
                "/taxsaver": self.c_taxsaver, "/brokermenu": self.c_brokermenu, "/lastimport": self.c_lastimport, "/journey": self.c_journey, "/picks": self.c_picks, "/buynow": self.c_buynow, "/longterm": self.c_longterm, "/lt": self.c_longterm, "/doctor": self.c_doctor,
                "/checkup": self.c_doctor, "/todo": self.c_todo, "/monthly": self.c_todo, "/goal": self.c_goal, "/harvest": self.c_harvest, "/build": self.c_build, "/vsnifty": self.c_vsnifty, "/rebalance": self.c_rebalance, "/short": self.c_short, "/backtest": self.c_backtest, "/capital": self.c_capital,  "/adviceupdates": self.c_adviceupdates, "/scorecard": self.c_scorecard, "/practice": self.c_practice, "/export": self.c_export, "/crashalert": self.c_crashalert, "/newstime": self.c_newstime, "/report": self.c_journey,
                "/clearhistory": self.c_clearhistory, "/settings": self.c_settings, "/sectors": self.c_sectors, "/sip": self.c_sip,
                "/events": self.c_events, "/growth": self.c_growth, "/chart": self.c_growth,
                "/mf": self.c_mf, "/funds": self.c_mf,
                "/updates": self.c_updates, "/highalert": self.c_highalert, "/highs": self.c_highs, "/movealert": self.c_movealert,
                "/menu": self.c_menu, "/type": self.c_type, "/examples": self.c_type, "/more": self.c_more, "/askalert": self.c_askalert,
                "/status": self.c_status, "/connect": self.c_connect, "/link": self.c_connect, "/broker": self.c_connect,
                "/linkangel": self.c_connect, "/disconnect": self.c_disconnect, "/unlinkangel": self.c_disconnect,
                "/sync": self.c_sync, "/login": self.c_login,
                "/cancel": self.c_cancel, "/invite": self.c_invite, "/users": self.c_users,
                "/removeuser": self.c_removeuser, "/web": self.c_web, "/dashboard": self.c_web,
            }
            self.COMMANDS = list(handler)
            handler = handler.get(cmd)
            if cmd == "/linkangel":
                args = ["angel"]
            if handler is self.c_import:
                return await self.c_import(chat_id, args, text=text.split(None, 1)[1] if len(parts) > 1 else "")
            if handler is None:
                import difflib
                near = difflib.get_close_matches(cmd, [c for c in self.COMMANDS], n=3, cutoff=0.6)
                await self.send(chat_id, "I don't know that command." + (" Did you mean one of these?" if near else
                                                                          " You can also just type what you want.\n\n" + self.TYPE_HINT),
                                buttons=[[(c, (c + " " + " ".join(args)).strip()) for c in near]] if near else
                                [[("❓ All commands", "/help")]])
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

    # Broker names for ETFs that aren't their trading symbol
    ETF_ALIASES = {"NETFSILVER": "SILVERBEES", "NETFGOLD": "GOLDBEES", "NETFNIF100": "NIF100BEES",
                   "HDFC GOLD ETF": "HDFCGOLD", "HDFC SILVER ETF": "HDFCSILVER", "SBI GOLD ETF": "SETFGOLD",
                   "ICICI GOLD ETF": "GOLDIETF", "NIPPON GOLD ETF": "GOLDBEES", "NIPPON SILVER ETF": "SILVERBEES"}

    async def _resolve_row(self, row: dict) -> str | None:
        """File row -> stock symbol. The ISIN (the share's ID, the same on NSE and BSE) finds the company.
        NSE is used unless the file says the stock is on BSE: it's the same share either way, and NSE
        has more trading and better price data. A match whose price is nowhere near the file's buy
        price (more than 10x off) is the wrong company, so the next way of finding it is tried."""
        q = row["query"].strip()
        want_bse = str(row.get("exch") or "").upper().startswith("BSE") or bool(re.search(r"(?i)\bbse\b|\.bo$", q))
        avg = row.get("avg")

        async def sane(sym):
            if not sym:
                return None
            sym = await self._prefer_nse(sym, want_bse)
            if avg:
                qt = await self.engine.get(sym)
                if qt and qt.price and not (avg / 10 <= qt.price <= avg * 10):
                    return None
            return sym

        async def best(hits):
            """Search results, preferred exchange first; the first that passes the price check."""
            hits = [h["symbol"] for h in hits if h["symbol"].endswith((".NS", ".BO"))]
            end = ".BO" if want_bse else ".NS"
            for sym in [x for x in hits if x.endswith(end)] + [x for x in hits if not x.endswith(end)]:
                got = await sane(sym)
                if got:
                    return got
            return None
        up = q.upper()
        alias = self.ETF_ALIASES.get(up)
        m = re.match(r"^[A-Z]+(?:AMC|AML|MF)\s*-\s*([A-Z0-9&]+)$", up)      # "MIRAEAMC - SMALL250" -> SMALL250
        cand = alias or (self.ETF_ALIASES.get(m.group(1), m.group(1)) if m else None)
        if cand:
            sym = normalize_symbol(cand + (".BO" if want_bse else ""))
            if await self.engine.get(sym) and (got := await sane(sym)):
                return got
        if row.get("isin"):
            got = await best(await self.engine.source.search(row["isin"]))
            if got:
                return got
        if re.fullmatch(r"[A-Za-z0-9&\-\.\^]+", q):
            sym = normalize_symbol(q)
            if await self.engine.get(sym) and (got := await sane(sym)):
                return got
        clean = re.sub(r"(?i)\b(ltd|limited|eq|be|nse|bse)\b\.?", "", q).strip(" .-")
        for query in (clean, q):
            got = await best(await self.engine.source.search(query))
            if got:
                return got
        return None

    async def _prefer_nse(self, sym: str, want_bse: bool = False) -> str:
        """A BSE result becomes its NSE twin when that exists (INFY.BO -> INFY.NS; 500209.BO -> INFY.NS by name)."""
        if want_bse or not sym.endswith(".BO"):
            return sym
        from . import longterm
        twin = longterm.twin(sym)
        if twin != sym:
            bq, nq = await self.engine.get(sym), await self.engine.get(twin)
            ok = nq and (not bq or not bq.price or abs(nq.price / bq.price - 1) < 0.03)
            return twin if ok else sym
        q = await self.engine.get(sym)                  # a BSE number code: look the company up by name
        if q and q.name and q.name != sym:
            try:
                hits = [h["symbol"] for h in await self.engine.source.search(q.name) if h["symbol"].endswith(".NS")]
            except Exception:  # noqa: BLE001
                hits = []
            nq = await self.engine.get(hits[0]) if hits else None
            if nq and q.price and abs(nq.price / q.price - 1) < 0.03:     # same share: prices match
                return hits[0]
        return sym

    async def _do_import(self, chat_id, rows, bad, replace_all, report=None):
        report = report or {"file": "pasted list", "used": [], "skipped": [f"{b} (couldn't read)" for b in bad]}
        if not rows:
            self.store.data["last_import"] = {"ts": time.time(), "report": report, "matched": [], "missing": list(bad)}
            self.store.save()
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
        self.store.data["last_import"] = {
            "ts": time.time(), "report": report, "replace": replace_all,
            "matched": [[r["line"][:60], sym, r["qty"], r["avg"], r.get("date")] for r, sym in zip(rows, syms) if sym][:80],
            "final": {s_: [q, round(a, 2), d] for s_, (q, a, d) in list(items.items())[:80]},
            "missing": [str(m)[:60] for m in missing][:40]}
        self.store.save()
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
        lines.append("\nSee everything with /portfolio · how the file was read: /lastimport")
        if note:
            await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
        await self.send(chat_id, "\n".join(lines))

    async def _import_statement(self, chat_id, st: dict, add_only: bool = False):
        """A broker file is the truth: current shares become the portfolio, sold shares become past trades."""
        from . import statement
        kind = statement.kind_of(st)
        note = await self.send(chat_id, "⏳ Reading your file…")
        keys, price_hint = {}, {}
        for group in ("buys_sells", "closed", "open", "summary"):
            for r in st[group]:
                keys.setdefault((r["label"], r.get("isin", "")), None)
                p = r.get("avg") or r.get("price") or r.get("buy_price")
                if p:
                    price_hint.setdefault((r["label"], r.get("isin", "")), p)
        sem = asyncio.Semaphore(4)

        async def one(k):
            async with sem:
                try:
                    return k, await self._resolve_row({"query": k[0], "isin": k[1], "avg": price_hint.get(k)})
                except Exception:  # noqa: BLE001
                    return k, None
        for k, sym in await asyncio.gather(*(one(k) for k in keys)):
            keys[k] = sym

        def sym_of(label, isin):
            sym = keys.get((label, isin or ""))
            if sym:
                return sym, True
            base = re.sub(r"(?i)[-\s](eq|be)$", "", label.strip()).upper()
            return (normalize_symbol(base) if re.fullmatch(r"[A-Z0-9&\-]+", base) else base), False

        warn = []
        trades = []
        open_lots: dict = {}
        if st["buys_sells"]:
            lots, tb_trades, warn = statement.replay(st["buys_sells"])
            for t in tb_trades:
                trades.append(t)
            if not st["open"]:
                for key, book in lots.items():
                    for l in book:
                        if l["qty"] > 1e-9:
                            sym, _ = sym_of(l["label"], l["isin"])
                            open_lots.setdefault(sym, []).append({"qty": round(l["qty"], 6), "price": l["price"], "date": l["date"]})
        trades += statement.closed_to_trades(st["closed"])
        for r in st["summary"]:
            qty = r.get("qty") or 0
            trades.append({"label": r["label"], "isin": r["isin"], "qty": qty,
                           "price": round(r["sell_value"] / qty, 4) if r.get("sell_value") and qty else 0,
                           "date": "", "cost": round(r.get("buy_value") or 0, 2), "st": 0.0, "lt": 0.0,
                           "unknown": round(r["profit"], 2), "buy_date": None,
                           "buy_price": round(r["buy_value"] / qty, 4) if r.get("buy_value") and qty else None,
                           "summary_only": True})
        missing = []
        for r in st["open"]:
            sym, ok = sym_of(r["label"], r["isin"])
            if not ok:
                missing.append(f"{r['label']} (current holding, couldn't find its live price)")
                continue
            avg = r["avg"]
            if not avg:
                q = await self.engine.get(sym)
                avg = q.price if q else 0
                warn.append(f"{r['label']}: no buy price in the file, used today's price")
            open_lots.setdefault(sym, []).append({"qty": r["qty"], "price": round(avg, 4), "date": r.get("date")})
        # trades: give each a symbol, then merge with what's saved (no duplicates)
        for t in trades:
            t["symbol"], t["matched"] = sym_of(t.pop("label"), t.pop("isin", ""))
            t["source"] = "file"
        old = self.store.data.get("trades", [])
        sig = lambda t: (t["symbol"], t.get("date"), round(float(t.get("qty") or 0), 4), round(float(t.get("price") or 0), 2))  # noqa: E731
        have = {sig(t) for t in old}
        new_trades = [t for t in trades if sig(t) not in have]
        self.store.data["trades"] = old + new_trades
        # current holdings: the file decides (unless "add" was written with the file)
        replaced = False
        if open_lots or kind == "tradebook":
            keep_dates(self.store.data.get("lots") or {}, open_lots)
            if not add_only:
                self.store.holdings.clear()
                self.store.data["lots"] = {}
                replaced = True
            for sym, book in open_lots.items():
                book.sort(key=lambda l: l["date"] or "0000")
                self.store.data.setdefault("lots", {})[sym] = book
                self.store._sync_holding(sym)
        dates = sorted(d for d in [t.get("date") for t in trades] + [t.get("buy_date") for t in trades]
                       + [l["date"] for b in open_lots.values() for l in b] if d)
        self.store.data["journey_meta"] = {"file": st["file"], "ts": time.time(), "kind": kind,
                                           "first": dates[0] if dates else None, "last": dates[-1] if dates else None}
        report = {"file": st["file"], "sheets": st["sheets"], "skipped": st["skipped"] + warn,
                  "used": [{"sheet": u["sheet"], "header_row": u["header_row"], "rows": u["rows"], "kind": u["kind"],
                            "columns": u["columns"]} for u in st["used"]]}
        self.store.data["last_import"] = {
            "ts": time.time(), "report": report, "replace": replaced,
            "matched": [[l_, s_, sum(x["qty"] for x in open_lots.get(s_, [])), None, None]
                        for (l_, _), s_ in keys.items() if s_ and s_ in open_lots][:80],
            "missing": missing[:40]}
        self.store.save()
        if note:
            await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
        names = {"tradebook": "your full trade history (every buy and sell)",
                 "history": "your profit and loss statement", "holdings": "your holdings"}
        realised = sum(t["st"] + t["lt"] + t["unknown"] for t in trades)
        lines = [f"✅ Read {names.get(kind, 'your file')} from <b>{html.escape(st['file'])}</b>"]
        if open_lots or replaced:
            lines.append(f"📊 Stocks you hold now: <b>{len(self.store.holdings)}</b>"
                         + (" (your old list was replaced by the file)" if replaced else ""))
        if trades:
            lines.append(f"📜 Sold trades: <b>{len(trades)}</b> ({len(new_trades)} new), booked profit "
                         f"<b>{'+' if realised >= 0 else '-'}{rupees(abs(realised))}</b>")
        if self.store.data["journey_meta"]["first"]:
            lines.append(f"🗓 From {self.store.data['journey_meta']['first']} to {self.store.data['journey_meta']['last']}")
        if missing:
            lines.append("\n⚠️ Not added:\n" + "\n".join(f"• {html.escape(m)}" for m in missing[:10]))
        if warn:
            lines.append("\nℹ️ " + "\nℹ️ ".join(html.escape(w) for w in warn[:6]))
        lines.append("\nSee the whole story: /journey · how the file was read: /lastimport")
        await self.send(chat_id, "\n".join(lines), buttons=[("📈 My journey", "/journey"), ("📊 Portfolio", "/portfolio")])

    def _link(self, chat_id, path="/") -> str | None:
        if not config.PUBLIC_URL:
            return None
        key = config.dashboard_key(str(chat_id))
        return f"{config.PUBLIC_URL}{path}" + (f"?key={key}" if key else "")

    async def c_journey(self, chat_id, args):
        from . import journey
        for sym in list(self.store.holdings):
            await self.engine.get(sym)
        for t in self.store.data.get("trades", [])[-40:]:
            if t["symbol"].endswith((".NS", ".BO")) and t["symbol"] not in self.engine.quotes:
                try:
                    await self.engine.get(t["symbol"])
                except Exception:  # noqa: BLE001
                    pass
        j = journey.build(self.store, self.engine.quotes, divs=await journey.dividend_data(self.engine.source, self.store))
        t = j["totals"]
        if not j["held"] and not j["sold"]:
            return await self.send(chat_id, "📈 Nothing to show yet. Send your broker's Excel file here: a tradebook "
                                            "(every buy and sell), a profit and loss statement, or your holdings.")
        sg = lambda x: ("+" if x >= 0 else "-") + rupees(abs(x))  # noqa: E731
        lines = ["<b>📈 Your investing journey</b>"]
        m = j["meta"]
        if m.get("first"):
            lines.append(f"<i>{m['first']} to today · from {html.escape(m.get('file', ''))}</i>")
        lines += ["", f"<b>Now holding</b> {len(j['held'])} stocks: invested {rupees(t['invested_now'])}, worth "
                      f"{rupees(t['value_now'])} → <b>{sg(t['unrealised'])}</b> (not sold yet)",
                  f"<b>Already sold</b> {t['sells']} times → booked <b>{sg(t['realised'])}</b>"
                  + (f", won {t['wins']} of {t['sells']} ({t['win_rate']}%)" if t["sells"] else ""),
                  *([f"<b>Dividends received</b> → <b>{sg(t['dividends'])}</b> (last 2 years)"] if t.get("dividends") else []),
                  f"<b>Whole journey</b>: {sg(t['total'])}" + (f" ({t['total_pct']:+.1f}% on {rupees(t['invested_ever'])} put in)"
                                                                if t["total_pct"] is not None else "")]
        if t["yearly_return"] is not None:
            lines.append(f"Yearly return (like a bank's interest rate): <b>{t['yearly_return']:+.1f}% a year</b>")
        if t["best_sell"]:
            b, w = t["best_sell"], t["worst_sell"]
            lines.append(f"\n🏆 Best sell: {display_symbol(b['symbol'])} {sg(b['profit'])}"
                         + (f" ({b['pct']:+.0f}%)" if b["pct"] is not None else ""))
            if w["profit"] < 0:
                lines.append(f"💔 Worst sell: {display_symbol(w['symbol'])} {sg(w['profit'])}"
                             + (f" ({w['pct']:+.0f}%)" if w["pct"] is not None else ""))
        if j["years"]:
            lines.append("\n<b>By tax year</b>")
            for y in j["years"]:
                lines.append(f"• {('FY ' + y['fy']) if y['fy'] != 'unknown' else 'No date'}: {sg(y['profit'])} from {y['trades']} sells"
                             + (f", tax about {rupees(y['tax'])}" if y.get("tax") else ""))
        if j["tips"]:
            lines.append("\n<b>💡 What your history shows</b>")
            lines += [f"• {html.escape(x)}" for x in j["tips"][:6]]
        link = self._link(chat_id, "/report")
        if link:
            lines.append(f"\n📄 Full report (every stock, charts, save as PDF):\n{html.escape(link)}")
        await self.send(chat_id, "\n".join(lines),
                        buttons=[[("📜 Sold stocks", "/trades"), ("📊 Holding now", "/portfolio")],
                                 [("💰 Profit & tax", "/pnl"), ("🔎 How the file was read", "/lastimport")]])

    async def c_clearhistory(self, chat_id, args):
        if not args or args[0].lower() != "yes":
            return await self.send(chat_id, "This deletes all your past sells (booked profit history). Your current "
                                            "stocks stay. To confirm, send <code>/clearhistory yes</code>")
        self.store.data["trades"] = []
        self.store.data.pop("journey_meta", None)
        self.store.save()
        await self.send(chat_id, "🗑 Past sells cleared. Send your broker's file again to rebuild them.")

    async def c_lastimport(self, chat_id, args):
        li = self.store.data.get("last_import")
        if not li:
            return await self.send(chat_id, "No import saved yet. Send your holdings Excel or CSV file here "
                                            "(or paste a list) and then use /lastimport to see how I read it.")
        rep = li.get("report") or {}
        lines = [f"<b>📋 Last import</b>: {html.escape(str(rep.get('file', '')))} · {ist(li['ts'], '%d %b %Y, %I:%M %p')}"]
        if rep.get("error"):
            lines.append(f"❌ Couldn't open the file: {html.escape(rep['error'])}")
            return await self.send(chat_id, "\n".join(lines))
        if rep.get("sheets"):
            lines.append("Sheets in the file: " + html.escape(", ".join(rep["sheets"])))
        for u in rep.get("used", []):
            if u.get("columns"):
                cols = [f"{k.replace('_', ' ')} = “{html.escape(v)}”" for k, v in u["columns"].items()]
                missing_cols = []
                kinds = {"tradebook": "buys and sells", "closed": "sold shares", "summary": "profit per stock",
                         "holdings": "current holdings"}
                u = dict(u, sheet=f"{u['sheet']} ({kinds.get(u.get('kind'), u.get('kind'))})")
            else:
                cols = [f"{k.replace('_', ' ')} = “{html.escape(str(u[k]))}”" for k in ("symbol", "quantity", "avg_price", "isin", "buy_date") if u.get(k)]
                missing_cols = [k.replace("_", " ") for k in ("avg_price", "buy_date") if not u.get(k)]
            lines.append(f"\n<b>Sheet {html.escape(str(u['sheet']))}</b>" + (f", headings on row {u['header_row']}" if u.get("header_row") else "")
                         + f": read {u['rows']} row{'s' if u['rows'] != 1 else ''}\n    Columns used: " + "; ".join(cols)
                         + (f"\n    Not found: {', '.join(missing_cols)}" + (" (used today's price as the buy price)" if "avg price" in missing_cols else "")
                            if missing_cols else ""))
        m = li.get("matched") or []
        if m:
            lines.append("\n<b>How each row was matched</b>")
            for line, sym, q, a, d in m[:40]:
                lines.append(f"• {html.escape(line)} → <b>{display_symbol(sym)}</b> {q:g}" + (f" @ {rupees(a)}" if a else " @ today's price")
                             + (f", bought {d}" if d else ""))
            if len(m) > 40:
                lines.append(f"…and {len(m) - 40} more")
        if li.get("missing"):
            lines.append("\n<b>⚠️ Not imported</b>")
            lines += [f"• {html.escape(x)}" for x in li["missing"][:20]]
        for sk in (rep.get("skipped") or [])[:15]:
            if sk not in (li.get("missing") or []):
                lines.append(f"  ↳ {html.escape(sk)}")
        if li.get("replace"):
            lines.append("\nThis import replaced your whole old list.")
        await self.send(chat_id, "\n".join(lines)[:4000])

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
        except Exception:  # noqa: BLE001
            return await self.send(chat_id, "Couldn't download that file from Telegram, please try again.")
        await self.import_bytes(chat_id, r.content, name, caption)

    async def import_bytes(self, chat_id, content: bytes, name: str, caption: str = ""):
        """Import a holdings or statement file (from Telegram or the dashboard)."""
        if not name.lower().endswith((".csv", ".xlsx", ".xlsm", ".txt")):
            return await self.send(chat_id, "Please send the holdings file as CSV or Excel (.xlsx).")
        try:
            from . import statement
            st = statement.parse(content, name)
            if statement.kind_of(st) != "empty":
                return await self._import_statement(chat_id, st, add_only="add" in (caption or "").lower().split())
            rows, bad, report = parse_file_report(content, name)
        except Exception as e:  # noqa: BLE001
            log.exception("import file failed")
            self.store.data["last_import"] = {"ts": time.time(), "report": {"file": name, "error": str(e)[:200]}}
            self.store.save()
            return await self.send(chat_id, f"Couldn't read that file ({html.escape(str(e))}). Try saving it as CSV.")
        log.info("import %s: %s", name, json.dumps({k: v for k, v in report.items() if k != "skipped"}, default=str))
        await self._do_import(chat_id, rows, bad, replace_all="replace" in (caption or "").lower(), report=report)

    async def c_clear(self, chat_id, args):
        if not args or args[0].lower() != "yes":
            return await self.send(chat_id, "This removes every stock from your portfolio. "
                                            "To confirm, send <code>/clearportfolio yes</code>")
        self.store.set_holdings({}, replace_all=True)
        await self.send(chat_id, "🗑 Portfolio cleared.")

    # ---------- buy / hold / sell ----------
    VERDICT_ICON = {"BUY": "🟢 BUY", "HOLD": "🟡 HOLD", "SELL": "🔴 SELL"}
    DISCLAIMER = ("<i>Combines analyst ratings, price trend, news and AI price models. "
                  "Not financial advice: check with your own research or adviser before trading.</i>")

    async def sell_check(self, sym, price):
        from . import charges
        try:
            return await charges.sell_check(self.store, sym, price, self.my_broker(), self._broker_client())
        except Exception:  # noqa: BLE001
            log.exception("sell check %s", sym)
            return None

    def holder_action(self, a: dict, chk: dict | None, price: float) -> tuple[str, str]:
        """(label, what to do) for a stock you hold. A sell is only suggested when it makes a real
        profit after charges and tax; otherwise the advice is to protect it with a stop loss."""
        v = a["verdict"]
        o = a.get("outlook") or {}
        if not chk:
            todo = {"BUY": "Keep holding. Fine to add more on dips.", "HOLD": "Keep holding.",
                    "SELL": "Signals are weak. Check your profit with /sellnow before selling."}[v]
            return self.VERDICT_ICON[v], todo
        net, be = chk["net"], chk["breakeven"]
        if v == "SELL" and chk["profitable"]:
            return ("🔴 SELL (in profit)", f"Book the profit: selling all {chk['qty']:g} now gives you about "
                    f"{rupees(net)} real profit after {rupees(chk['charges'])} charges and {rupees(chk['tax'])} tax.")
        if v == "SELL":
            stop = o["watch"][0] if o.get("watch") and o["watch"][0] < price else price * 0.95
            stop = max(stop, price * 0.92)
            cs = (a.get("chart") or {}).get("stop")
            if cs and price * 0.9 <= cs < price:
                stop = cs                                   # just under real support on the chart
            return ("🟠 WEAK, BUT DON'T SELL AT A LOSS",
                    f"Signals are weak, but selling now would be a loss of {rupees(-net)} after charges and tax. "
                    f"Don't rush: set a stop loss near {rupees(stop)} to limit the damage, and the break-even "
                    f"price is {rupees(be)}.")
        if v == "BUY":
            return (self.VERDICT_ICON[v], "Keep holding. Fine to add more on dips."
                    + (f" You're {rupees(net)} in real profit now." if chk["profitable"] else
                       f" Break-even after charges: {rupees(be)}."))
        return (self.VERDICT_ICON[v], "Keep holding."
                + (f" Real profit if sold now: {rupees(net)}." if chk["profitable"] else
                   f" Not in profit yet after charges: break-even {rupees(be)}."))

    @staticmethod
    def suggested_levels(a: dict, price: float) -> tuple[float | None, float | None]:
        from .analysis import suggested_levels
        return suggested_levels(a, price)

    def simple_text(self, a: dict, q, chk: dict | None = None) -> str:
        """The short, clean answer: what to do, the likely range, stop and target, and one line each
        from the chart check and the AI team. The details are behind the Why? button."""
        o = a.get("outlook") or {}
        sym = display_symbol(a["symbol"])
        h = self.store.holdings.get(a["symbol"])
        v = a["verdict"]
        if h:
            label, todo = self.holder_action(a, chk, q.price)
        else:
            label = self.VERDICT_ICON[v]
            todo = {"BUY": "Looks like a good time to buy.", "HOLD": "Wait. Not a clear buy right now.",
                    "SELL": "Avoid buying now."}[v]
        lines = [f"<b>{label}</b>", f"<b>{html.escape(sym)}</b> {rupees(q.price)}  {signed(q.change, q.change_pct)}"]
        if h:
            gain = round((q.price / h["avg"] - 1) * 100) if h.get("avg") else 0
            lines.append(f"You own {h['qty']:g} at {rupees(h['avg'])} ("
                         + (f"up {gain}%" if gain > 0 else f"down {abs(gain)}%" if gain < 0 else "flat") + ")")
        lines += ["", f"👉 <b>{html.escape(todo, quote=False)}</b>", ""]
        from . import longterm
        lv = longterm.view(a["symbol"])
        if lv:
            lines.append(f"🌱 Long term: <b>{lv['word']}</b> (rank {lv['rank']} of {lv['of']})"
                         + (f": {', '.join(lv['why'][:2])}" if lv["why"] else ""))
        if o.get("week"):
            lines.append(f"📅 Next week: {rupees(o['week'][0])} to {rupees(o['week'][1])}"
                         + ((" (AI team expects a bigger move than usual)" if o["ai_range"] > 1.1 else
                             " (AI team expects a calmer week than usual)" if o["ai_range"] < 0.9 else "")
                            if o.get("ai_range") else ""))
        stop, target = self.suggested_levels(a, q.price)
        if target:
            lines.append(f"📈 Chart target: {rupees(target)} ({(target / q.price - 1) * 100:+.0f}%)")
        elif o.get("week"):
            lines.append("🎯 Near its 52-week high: room to rise is unclear")
        if stop:
            lines.append(f"🛑 Stop loss: {rupees(stop)} ({(stop / q.price - 1) * 100:+.0f}%)")
        if a.get("targets"):
            from . import targets as tgm
            lines.append(tgm.line(a["targets"], rupees) + "\n    <i>(in the last 3 years it rose this much at some point, half the time)</i>")
        ch = a.get("chart")
        if ch:
            bad = next((x for x in ch["checks"] if not x["ok"]), None)
            lines.append(f"📚 Chart: {ch['trend']} trend · " + (f"⚠️ {html.escape(bad['text'], quote=False)}" if bad
                                                                 else "✅ fits this advice"))
        ai = a.get("ai") or {}
        if ai.get("team") and ai.get("call_prob") is not None:
            w = ai.get("weight") or 0
            lines.append(f"🤖 AI team: {round(ai['call_prob'] * 100)}% chance it's higher in {ai.get('horizon', 5)} days"
                         + (" (counts fully)" if w >= 0.99 else " (counts a little)" if w > 0 else " (just for info)"))
        lines.append("\n<i>Tap Why? for the full reasoning. Not financial advice.</i>")
        return "\n".join(lines)

    def advice_buttons(self, a: dict, q, chk: dict | None) -> list:
        """The advice as buttons: one tap sets the suggested stop loss or target, or shows the sale."""
        sym = a["symbol"]
        ds = display_symbol(sym)
        stop, target = self.suggested_levels(a, q.price)
        rows = []
        if sym in self.store.holdings:
            if chk and a["verdict"] == "SELL" and chk["profitable"]:
                rows.append([(f"✅ I sold {ds}"[:30], f"/asksell {sym}"), ("💸 What I'd get", f"/sellnow {sym}")])
            r = []
            if stop:
                r.append((f"🛑 Set stop {rupees(stop)}", f"/stoploss {sym} {stop:.2f}"))
            if target:
                r.append((f"🎯 Set target {rupees(target)}", f"/target {sym} {target:.2f}"))
            t3 = (a.get("targets") or {}).get("3m")
            if t3 and (not target or abs(t3["price"] / target - 1) > 0.02):
                r.append((f"🎯 3-month target {rupees(t3['price'])}", f"/target {sym} {t3['price']:.2f}"))
            if r:
                rows.append(r)
            if not (chk and a["verdict"] == "SELL" and chk["profitable"]):
                rows.append([("💸 If I sell now", f"/sellnow {sym}"), ("🛠 Other price", f"/setlevel sl {sym}")])
        else:
            o = a.get("outlook") or {}
            r = []
            if o.get("week") and o["week"][0] < q.price:
                r.append((f"🛒 Alert me at {rupees(o['week'][0])}", f"/buyat {sym} {o['week'][0]:.2f}"))
            r.append(("👁 Watch", f"/watch {sym}"))
            rows.append(r)
        pr = self.store.data.get("practice") or {}
        if sym in pr.get("open", {}):
            rows.append([("🎮 Practice: sell", f"/practice sell {sym}"), ("🎮 Practice: hold", f"/practice hold {sym}")])
        else:
            rows.append([("🎮 Practice buy (pretend money)", f"/practice buy {sym}")])
        rows.append([("🔍 Why?", f"why:{sym}"[:64]), ("🔄 Refresh", f"/advice {sym}")])
        return rows

    def advice_text(self, a: dict, q) -> str:
        lines = [f"<b>{display_symbol(a['symbol'])}</b> · {html.escape(q.name)}",
                 f"{inr(q.price)}  {signed(q.change, q.change_pct)}",
                 "",
                 f"<b>View: {self.VERDICT_ICON[a['verdict']]}</b> (confidence {a['confidence']}, score {a['score']:+g})"]
        if a["personal"]:
            lines.append("👤 " + html.escape(a["personal"], quote=False))
        lines.append("\n<b>🧮 How this answer was reached</b>")
        lines += ["• " + html.escape(w, quote=False) for w in a.get("why", [])]
        c = a.get("claude")
        if c and not c.get("error"):
            lines.append(f"\n<b>🧠 Claude's view: {self.VERDICT_ICON[c['verdict']]}</b> ({html.escape(c['confidence'])} confidence)")
            lines.append(html.escape(c["summary"], quote=False))
            lines += ["• " + html.escape(r, quote=False) for r in c.get("reasons", [])]
            if c.get("risks"):
                lines.append("<i>Risks:</i> " + html.escape("; ".join(c["risks"]), quote=False))
        lines.append("\n<b>📈 AI price models</b>")
        lines += ["• " + html.escape(x, quote=False) for x in a.get("ai_lines", [])]
        from . import ml
        lines.append("• Live track record: the best model's call each day is checked 5 trading days later. "
                     f"On this stock it was {ml.track_text(a['symbol'])}")
        ch = a.get("chart")
        if ch:
            lines.append(f"\n<b>📚 Chart check</b> (read from the price chart up to {ch['as_of']}, "
                         "each fact with where it came from)")
            for f in ch["facts"]:
                lines.append(f"• {html.escape(f['text'], quote=False)} <i>({html.escape(f['source'], quote=False)})</i>")
            for x in ch["checks"]:
                lines.append(("✅ " if x["ok"] else "⚠️ ") + html.escape(x["text"], quote=False))
        lines.append("\n<b>📊 The data</b>")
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
            from . import llm, ml
            slow = ml.cached(sym) is None
            note = await self.send(chat_id, "🔎 Checking analysts, trend, news, AI models, the chart"
                                            + (" and Claude" if llm.enabled() else "")
                                            + f" for {display_symbol(sym)}…"
                                            + ("\n(The AI models train on this stock's price history first, "
                                               "this can take a minute.)" if slow else ""))
            a = await analyse(self.engine.source, q, self.store.holdings.get(sym), deep=True)
            if note:
                await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
            chk = await self.sell_check(sym, q.price) if sym in self.store.holdings else None
            label = self.holder_action(a, chk, q.price)[0] if sym in self.store.holdings else self.VERDICT_ICON[a["verdict"]]
            self._log_advice(sym, label, q.price, a)
            if sym in self.store.holdings:
                self.store.data.setdefault("advice_state", {})[sym] = label
                self.store.save()
            return await self.send(chat_id, self.simple_text(a, q, chk), buttons=self.advice_buttons(a, q, chk))
        if not self.store.holdings:
            return await self.send(chat_id, "Send <code>/advice TCS</code> for any stock, or add your holdings "
                                            "(/import) to get a view on all of them.")
        await self.send(chat_id, f"🔎 Checking {len(self.store.holdings)} stocks, this takes a moment…")
        text = await self.portfolio_advice("💡 Advice on your stocks")
        await self.send(chat_id, text, buttons=self.advice_list_buttons(
            self._pa_order.get(self.store.uid) or list(self.store.holdings)))

    async def c_why(self, chat_id, args):
        """The full technical reasoning behind /advice."""
        if not args:
            return await self.send(chat_id, "Send <code>/why TCS</code> to see how the view on a stock was reached.")
        sym, q = await self._resolve(chat_id, args)
        if not q:
            return
        a = await analyse(self.engine.source, q, self.store.holdings.get(sym), deep=True)
        o = a.get("outlook") or {}
        text = self.advice_text(a, q)
        if o.get("week"):
            text += ("\n\n<b>📐 How the price ranges are worked out</b>\n"
                     "From how much this stock moved each day over the last 3 months (its volatility), "
                     "scaled to 5 and 21 trading days. About 2 times out of 3 the price stays inside. "
                     "When the AI model is trusted, the range is shifted a little in the direction it expects. "
                     "'Can go up to' is the nearest of the 52-week high and the analysts' target; "
                     "'careful below' is the lowest close of the last 20 days.")
        await self.send(chat_id, text)

    # ---------- stop loss / target / buy-at ----------
    LEVEL_NAMES = {"sl": "🛑 Stop loss", "target": "🎯 Target", "buy": "🛒 Buy at", "trail": "🪜 Trailing stop"}

    def plans(self) -> dict:
        return self.store.data.setdefault("plans", {})

    async def _set_level(self, chat_id, kind: str, args):
        usage = {"sl": "<code>/stoploss INFY 1450</code> or <code>/stoploss INFY 5%</code> (5% below today's price)",
                 "target": "<code>/target INFY 1800</code> or <code>/target INFY 10%</code> (10% above today's price)",
                 "buy": "<code>/buyat INFY 1400</code> or <code>/buyat INFY 5%</code> (when it falls 5%)",
                 "trail": "<code>/trail INFY 5%</code>: stop loss that follows the price up, always 5% below its highest point"}[kind]
        if len(args) < 2:
            return await self.send(chat_id, "Usage: " + usage)
        sym, q = await self._resolve(chat_id, args[:1])
        if not q:
            return
        if args[1].lower() in ("off", "remove", "delete", "0"):
            return await self.c_clearlevel(chat_id, [kind, sym])
        level, err = levels.apply(self.plans(), sym, kind, args[1], q.price, rupees)
        if err:
            return await self.send(chat_id, err + " Example: " + usage)
        p = self.plans()[sym]
        self.store.save()
        gap = (level / q.price - 1) * 100
        name = self.LEVEL_NAMES["trail" if kind == "trail" else kind]
        extra = ""
        h = self.store.holdings.get(sym)
        if h and kind in ("sl", "trail", "target"):
            pl = (level - h["avg"]) * h["qty"]
            extra = (f"\nIf it gets there, selling all {h['qty']:g} would be a "
                     + (f"profit of {rupees(pl)}" if pl >= 0 else f"loss of {rupees(-pl)}") + ".")
        if kind == "trail":
            extra += f"\nIt moves up as the price rises, always {p['trail']:g}% below the highest price."
        await self.send(chat_id, f"✅ {name} for <b>{display_symbol(sym)}</b> set at <b>{rupees(level)}</b> "
                                 f"({gap:+.0f}% from today's {rupees(q.price)}).{extra}\n"
                                 "I'll message you the moment the price gets there.",
                        buttons=[("📋 All my levels", "/plans")])

    async def c_stoploss(self, chat_id, args):
        await self._set_level(chat_id, "sl", args)

    async def c_target(self, chat_id, args):
        await self._set_level(chat_id, "target", args)

    async def c_buyat(self, chat_id, args):
        await self._set_level(chat_id, "buy", args)

    async def c_trail(self, chat_id, args):
        await self._set_level(chat_id, "trail", args)

    async def c_setlevel(self, chat_id, args):
        """Button flow: ask for the price, with a suggestion."""
        if len(args) < 2 or args[0] not in ("sl", "target", "buy", "trail"):
            return
        kind, sym = args[0], normalize_symbol(args[1])
        q = await self.engine.get(sym)
        if not q:
            return await self.send(chat_id, "Couldn't get a price for that stock right now.")
        cmd = {"sl": "/stoploss", "target": "/target", "buy": "/buyat", "trail": "/trail"}[kind]
        self.convo[chat_id] = {"step": "ask", "prefix": f"{cmd} {sym} "}
        hint = {"sl": "a price below today's, like", "target": "a price above today's, like",
                "buy": "the lower price you'd buy at, like", "trail": "how far below the highest price, like"}[kind]
        ex = {"sl": rupees(q.price * 0.95).lstrip("₹"), "target": rupees(q.price * 1.1).lstrip("₹"),
              "buy": rupees(q.price * 0.95).lstrip("₹"), "trail": "5%"}[kind]
        lines = [f"{self.LEVEL_NAMES[kind]} for <b>{display_symbol(sym)}</b> (now {rupees(q.price)})",
                 f"Send {hint} <code>{ex}</code>" + ("" if kind == "trail" else ", or a percentage like <code>5%</code>")]
        try:
            a = await analyse(self.engine.source, q, self.store.holdings.get(sym))
            o = a.get("outlook") or {}
            if kind == "sl" and o.get("watch") and o["watch"][1] >= -15:
                lines.append(f"💡 Suggestion: {rupees(o['watch'][0])} ({o['watch'][1]:+d}%), the recent low: "
                             "below it the trend is getting weak")
            if kind == "target" and o.get("up_to"):
                lines.append(f"💡 Suggestion: {rupees(o['up_to'][0])} ({o['up_to'][1]}, {o['up_to'][2]:+d}%)")
            if kind == "buy" and o.get("week"):
                lines.append(f"💡 This week it usually stays above {rupees(o['week'][0])}")
        except Exception:  # noqa: BLE001
            pass
        await self.send(chat_id, "\n".join(lines))

    async def c_clearlevel(self, chat_id, args):
        if len(args) < 2:
            return
        kind, sym = args[0], normalize_symbol(args[1])
        if not levels.clear(self.plans(), sym, kind):
            return await self.send(chat_id, "Nothing set for that stock.")
        self.store.save()
        await self.send(chat_id, f"Removed {'all levels' if kind == 'all' else self.LEVEL_NAMES.get(kind, kind)} "
                                 f"for <b>{display_symbol(sym)}</b>.")

    async def c_rearm(self, chat_id, args):
        """'Keep watching' button: alert again next time it crosses."""
        if len(args) < 2:
            return
        p = self.plans().get(normalize_symbol(args[1]))
        if p:
            p.pop(args[0] + "_hit", None)
            self.store.save()
        await self.send(chat_id, "👍 OK, I'll keep watching and tell you again if it crosses that level.")

    async def c_plans(self, chat_id, args):
        plans = self.plans()
        if not plans:
            return await self.send(chat_id, "<b>🛑 Stop losses, targets and buy-at prices</b>\nNone set yet.\n\n"
                                            "Set one from any stock's buttons, or type:\n"
                                            "<code>/stoploss INFY 1450</code> · <code>/target INFY 1800</code>\n"
                                            "<code>/buyat TCS 3200</code> · <code>/trail INFY 5%</code> (follows the price up)")
        lines = ["<b>🛑 Your stop losses, targets and buy-at prices</b>"]
        rows = []
        for sym, p in sorted(plans.items()):
            q = self.engine.quotes.get(sym) or await self.engine.get(sym)
            now = q.price if q else None
            bits = []
            for kind in ("buy", "sl", "target"):
                if kind not in p:
                    continue
                label = self.LEVEL_NAMES["trail" if kind == "sl" and p.get("trail") else kind]
                gap = f" ({(p[kind] / now - 1) * 100:+.0f}%)" if now else ""
                hit = " ✅ reached" if p.get(kind + "_hit") else ""
                trail = f" (trails {p['trail']:g}% below the high)" if kind == "sl" and p.get("trail") else ""
                bits.append(f"{label} {rupees(p[kind])}{gap}{trail}{hit}")
            lines.append(f"\n<b>{display_symbol(sym)}</b>" + (f" now {rupees(now)}" if now else "") + "\n    "
                         + "\n    ".join(bits))
            rows.append([(f"🗑 {display_symbol(sym)}"[:30], f"/clearlevel all {sym}")])
        lines.append("\n<i>Alerts only: nothing is sold or bought automatically. Tap to remove a stock's levels.</i>")
        await self.send(chat_id, "\n".join(lines), buttons=rows[:10] or None)

    async def check_plans(self):
        plans = self.store.data.get("plans") or {}
        if not plans:
            return
        changed = False
        for sym, p in list(plans.items()):
            q = self.engine.quotes.get(sym)
            if not q or not q.price:
                continue
            price = q.price
            h = self.store.holdings.get(sym)
            # trailing stop follows the highest price
            if p.get("trail") and not p.get("sl_hit") and price > p.get("trail_high", 0):
                p["trail_high"] = price
                new_sl = round(price * (1 - p["trail"] / 100), 2)
                if new_sl > p.get("sl", 0):
                    p["sl"] = new_sl
                    changed = True
            msg, buttons = None, None
            if "sl" in p and not p.get("sl_hit") and price <= p["sl"]:
                p["sl_hit"] = time.time()
                changed = True
                name = "trailing stop" if p.get("trail") else "stop loss"
                msg = (f"🛑 <b>{display_symbol(sym)} hit your {name}</b>\nNow {rupees(price)}, your {name} was "
                       f"{rupees(p['sl'])}.")
                if h:
                    pl = (price - h["avg"]) * h["qty"]
                    msg += (f"\nYou hold {h['qty']:g} (bought at {rupees(h['avg'])}). Selling now: "
                            + (f"profit {rupees(pl)}" if pl >= 0 else f"loss {rupees(-pl)}")
                            + f" ({(price / h['avg'] - 1) * 100:+.0f}%).")
                msg += "\n👉 <b>Consider selling now</b>, as you planned."
                buttons = [[("✅ I sold", f"/asksell {sym}"), ("💡 Advice", f"/advice {sym}")],
                           [("🔁 Keep watching", f"/rearm sl {sym}"), ("🗑 Remove", f"/clearlevel sl {sym}")]]
            elif "target" in p and not p.get("target_hit") and price >= p["target"]:
                p["target_hit"] = time.time()
                changed = True
                msg = (f"🎯 <b>{display_symbol(sym)} reached your target</b>\nNow {rupees(price)}, target was "
                       f"{rupees(p['target'])}.")
                if h:
                    pl = (price - h["avg"]) * h["qty"]
                    msg += (f"\nYou hold {h['qty']:g} (bought at {rupees(h['avg'])}). Selling now: "
                            + (f"profit {rupees(pl)}" if pl >= 0 else f"loss {rupees(-pl)}")
                            + f" ({(price / h['avg'] - 1) * 100:+.0f}%).")
                msg += "\n👉 <b>You can sell now</b>, or keep it and protect the profit with a trailing stop."
                buttons = [[("✅ I sold", f"/asksell {sym}"), ("🪜 Trailing stop 5%", f"/trail {sym} 5%")],
                           [("🔁 Keep watching", f"/rearm target {sym}"), ("💡 Advice", f"/advice {sym}")]]
            elif "buy" in p and not p.get("buy_hit") and price <= p["buy"]:
                p["buy_hit"] = time.time()
                changed = True
                msg = (f"🛒 <b>{display_symbol(sym)} is at your buy price</b>\nNow {rupees(price)}, you wanted "
                       f"{rupees(p['buy'])}.\n👉 <b>You can buy now</b> if you still like it.")
                buttons = [[("✅ I bought", f"/askbuy {sym}"), ("💡 Advice", f"/advice {sym}")],
                           [("🔁 Keep watching", f"/rearm buy {sym}"), ("🗑 Remove", f"/clearlevel buy {sym}")]]
            if msg and h and not msg.startswith("🛒"):
                try:
                    r = await self.take_home(sym, price)
                    if r:
                        msg += (f"\n💸 After broker charges ({rupees(r['charges']['total'])}) and tax "
                                f"({rupees(r['tax'])}): real {'profit' if r['net'] >= 0 else 'loss'} "
                                f"<b>{rupees(abs(r['net']))}</b>")
                except Exception:  # noqa: BLE001
                    log.exception("take-home failed")
            if msg:
                await self.send(self.store.chat_id, msg + f"\n<i>{ist()}. Alert only, nothing was sold or bought.</i>",
                                buttons=buttons)
        if changed:
            self.store.save()

    async def c_asksell(self, chat_id, args):
        if not args:
            return
        sym = normalize_symbol(args[0])
        h = self.store.holdings.get(sym)
        if not h:
            return await self.send(chat_id, "You don't hold that stock. See /portfolio")
        self.convo[chat_id] = {"step": "ask", "prefix": f"/sell {sym} "}
        q = self.engine.quotes.get(sym)
        now = rupees(q.price).lstrip("₹") if q else "1500"
        await self.send(chat_id, f"How many <b>{display_symbol(sym)}</b> did you sell, and at what price? "
                                 f"Like <code>{h['qty']:g} {now}</code>\nOr tap below to record all {h['qty']:g} at "
                                 "today's price.", buttons=[("✅ All at today's price", f"/sell {sym}")])

    async def c_askbuy(self, chat_id, args):
        if not args:
            return
        sym = normalize_symbol(args[0])
        self.convo[chat_id] = {"step": "ask", "prefix": f"/buy {sym} "}
        q = self.engine.quotes.get(sym)
        await self.send(chat_id, f"How many <b>{display_symbol(sym)}</b> did you buy, and at what price? "
                                 f"Like <code>10 {rupees(q.price).lstrip('₹') if q else '1500'}</code>")

    # ---------- what you take home if you sell ----------
    BROKER_CHOICES = [("Zerodha", "zerodha"), ("Groww", "groww"), ("Angel One", "angel"), ("Upstox", "upstox"),
                      ("Other", "other")]

    def my_broker(self) -> str:
        from . import charges
        b = self.store.settings.get("broker")
        if not b and self.brokers:
            b = (self.brokers.creds_for(self.store.uid) or {}).get("broker")
        return charges.broker_key(b)

    def _broker_client(self):
        if not self.brokers:
            return None
        try:
            c = self.brokers.client_for(self.store.uid)
        except Exception:  # noqa: BLE001
            return None
        return c if c and getattr(c, "broker", "") == self.my_broker() else None

    async def take_home(self, sym, price, qty=None):
        from . import charges
        return await charges.take_home(self.store, sym, price, qty, self.my_broker(), self._broker_client())

    @staticmethod
    def take_home_line(r) -> str:
        if not r:
            return ""
        word = "profit" if r["net"] >= 0 else "loss"
        return (f"💸 Sell all {r['qty']:g} now: you get {rupees(r['cash'])} in your account. "
                f"After {rupees(r['charges']['total'])} charges and {rupees(r['tax'])} tax, "
                f"real {word} {rupees(abs(r['net']))}")

    def take_home_text(self, r, title=True) -> str:
        from . import charges
        ch = r["charges"]
        src = (f"from {charges.name_of(ch['broker'])}'s own calculator" if ch["source"] == "broker"
               else f"{charges.name_of(ch['broker'])} rates")
        word = "profit" if r["net"] >= 0 else "loss"
        lines = [f"<b>💸 If you sell {r['qty']:g} {display_symbol(r['symbol'])} now at {rupees(r['price'])}</b>"] if title else []
        lines += [f"Sale value: {rupees(r['value'])}",
                  f"You paid: {rupees(r['cost'])}",
                  f"Profit before costs: {'+' if r['gross'] >= 0 else '-'}{rupees(abs(r['gross']))}",
                  f"➖ Broker and govt charges: {rupees(ch['total'])} ({src})"]
        if ch["source"] != "broker":
            lines.append(f"    STT {rupees(ch['stt'])} · brokerage {rupees(ch['brokerage'])} · DP {rupees(ch['dp'])} · "
                         f"GST and exchange {rupees(ch['gst'] + ch['govt'])}")
        terms = []
        if r["st"]:
            terms.append("short-term (under 1 year) 20%")
        if r["lt"]:
            terms.append("long-term 12.5% after ₹1.25 lakh tax-free")
        if r["unknown"]:
            terms.append("buy date unknown, counted as short-term")
        lines.append(f"➖ Tax: {rupees(r['tax'])}" + (f" ({'; '.join(terms)})" if terms else ""))
        lines.append(f"<b>= Real {word}: {rupees(abs(r['net']))}</b>")
        lines.append(f"Money in your account after the sale: {rupees(r['cash'])} (tax is paid later, when you file)")
        return "\n".join(lines)

    async def c_mybroker(self, chat_id, args):
        from . import charges
        if args:
            k = charges.broker_key(" ".join(args))
            self.store.settings["broker"] = k
            self.store.save()
            return await self.send(chat_id, f"✅ I'll use <b>{charges.name_of(k)}</b> charges when I work out what you "
                                            "take home after selling.")
        await self.send(chat_id, f"Which app do you sell with? Now using: <b>{charges.name_of(self.my_broker())}</b>",
                        buttons=[[(n, f"/mybroker {k}") for n, k in self.BROKER_CHOICES[:3]],
                                 [(n, f"/mybroker {k}") for n, k in self.BROKER_CHOICES[3:]]])

    async def c_sellnow(self, chat_id, args):
        from . import charges
        if args:
            sym = normalize_symbol(args[0])
            if sym not in self.store.holdings:
                return await self.send(chat_id, "You don't hold that stock. See /portfolio")
            q = await self.engine.get(sym)
            if not q:
                return await self.send(chat_id, "Couldn't get a price right now, try again in a minute.")
            qty = None
            if len(args) > 1:
                try:
                    qty = float(args[1])
                except ValueError:
                    pass
            r = await self.take_home(sym, q.price, qty)
            return await self.send(chat_id, self.take_home_text(r) + "\n<i>Estimate. Your broker's contract note "
                                   "has the exact charges.</i>",
                                   buttons=[[("✅ I sold", f"/asksell {sym}"), ("🛑 Stop loss", f"/setlevel sl {sym}")],
                                            [("🏦 Change broker", "/mybroker")]])
        if not self.store.holdings:
            return await self.send(chat_id, "Add stocks first, then I can show what you'd take home.")
        lines = [f"<b>💸 If you sold everything now</b> ({charges.name_of(self.my_broker())} charges)"]
        tot = {"value": 0.0, "charges": 0.0, "gross": 0.0}
        st = lt = costs = 0.0
        rows = []
        for sym in list(self.store.holdings):
            q = await self.engine.get(sym)
            if not q:
                continue
            r = await self.take_home(sym, q.price)
            if not r:
                continue
            tot["value"] += r["value"]
            tot["charges"] += r["charges"]["total"]
            tot["gross"] += r["gross"]
            st += r["st"] + r["unknown"]
            lt += r["lt"]
            costs += r["charges"]["total"] - r["charges"]["stt"]
            lines.append(f"{arrow(r['gross'])} <b>{display_symbol(sym)}</b>: {'+' if r['gross'] >= 0 else '-'}"
                         f"{rupees(abs(r['gross']))} − charges {rupees(r['charges']['total'])}")
            rows.append((f"{display_symbol(sym)}"[:20], f"/sellnow {sym}"))
        if lt >= st:
            lt -= costs
        else:
            st -= costs
        all_tax = charges.extra_tax(self.store, st, lt)
        net = tot["gross"] - tot["charges"] - all_tax
        lines += ["", f"Sale value {rupees(tot['value'])}",
                  f"➖ Charges {rupees(tot['charges'])} · ➖ Tax {rupees(all_tax)}",
                  f"<b>= Real {'profit' if net >= 0 else 'loss'}: {rupees(abs(net))}</b>",
                  "<i>Tap a stock for its full breakdown. Estimate only.</i>"]
        btns = [rows[i:i + 3] for i in range(0, min(len(rows), 12), 3)] + [[("🏦 Change broker", "/mybroker")]]
        await self.send(chat_id, "\n".join(lines), buttons=btns)

    # ---------- tax saver ----------
    def tax_saver_data(self) -> dict:
        from . import charges
        bst, blt = charges.booked_this_year(self.store)
        est = tax.tax_estimate(bst, blt)
        left = est["exempt_left"]
        today = tax.today()
        harvest, losses, room = [], [], left
        for sym in list(self.store.holdings):
            q = self.engine.quotes.get(sym)
            if not q:
                continue
            n = gain = 0.0
            for l in self.store.lots(sym):          # FIFO: oldest shares are sold first
                if not tax.is_long_term(l.get("date"), today):
                    break
                per = q.price - l["price"]
                if per <= 0:
                    break
                take = min(l["qty"], int(room // per)) if room > 0 else 0
                n += take
                gain += take * per
                room -= take * per
                if take < l["qty"]:
                    break
            if n >= 1:
                harvest.append((sym, n, gain, q.price))
            loss = (q.price - self.store.holdings[sym]["avg"]) * self.store.holdings[sym]["qty"]
            if loss < 0:
                losses.append((sym, loss))
        booked_gain = max(0.0, bst) + max(0.0, blt - tax.LTCG_EXEMPT)
        losses.sort(key=lambda r: r[1])
        d = datetime.now(IST).date()
        fy_end = d.replace(month=3, day=31) if d.month <= 3 else d.replace(year=d.year + 1, month=3, day=31)
        return {"est": est, "left": left, "harvest": harvest, "losses": losses, "booked_st": bst,
                "booked_gain": booked_gain, "days_left": (fy_end - d).days, "fy_end": fy_end}

    async def c_taxsaver(self, chat_id, args):
        for sym in self.store.holdings:
            await self.engine.get(sym)
        t = self.tax_saver_data()
        lines = [f"<b>🧾 Tax saver, FY {tax.current_fy()}</b> ({t['days_left']} days left, ends 31 March)",
                 f"Tax-free long-term profit left this year: <b>{rupees(t['left'])}</b> of ₹1.25 lakh"]
        h_total = sum(g for _, _, g, _ in t["harvest"])
        if t["harvest"]:
            save = h_total * tax.LTCG_RATE * (1 + tax.CESS)
            lines += ["", f"<b>1. Book tax-free profit</b> (saves about {rupees(save)} of future tax)",
                      "Sell these and buy them back the next day. Your shares stay the same, but the buy price "
                      "goes up, so less profit is taxed later:"]
            for sym, n, g, p in t["harvest"]:
                lines.append(f"• Sell {n:g} <b>{display_symbol(sym)}</b> (about {rupees(n * p)}) → books {rupees(g)} tax-free")
            lines.append("<i>Costs about 0.25% of the amount in charges, so it's worth it when the saving is bigger.</i>")
        elif t["left"] > 0:
            lines += ["", "1. No shares held over a year with a profit to book right now."]
        if t["booked_gain"] > 0 and t["losses"]:
            use = min(t["booked_gain"], -sum(l for _, l in t["losses"]))
            lines += ["", f"<b>2. Cut tax with losses</b> (saves up to {rupees(use * tax.STCG_RATE * (1 + tax.CESS))})",
                      f"You've booked {rupees(t['booked_gain'])} of taxable profit this year. Selling a losing stock "
                      "books the loss and lowers that tax. You can buy it back the next day if you still like it:"]
            for sym, loss in t["losses"][:5]:
                lines.append(f"• <b>{display_symbol(sym)}</b>: loss {rupees(-loss)}")
        elif t["losses"] and t["booked_gain"] <= 0:
            lines += ["", "2. No taxable profit booked this year, so selling losers wouldn't save tax now."]
        lines += ["", f"Estimated tax on what you've sold this year: {rupees(t['est']['total_tax'])} · details /pnl",
                  "<i>Estimate only, check with a CA. Short-term tax 20%, long-term 12.5% above ₹1.25 lakh, plus 4% cess.</i>"]
        await self.send(chat_id, "\n".join(lines), buttons=[("💰 Profit & tax", "/pnl"), ("💸 If I sell now", "/sellnow")])

    # ---------- sectors ----------
    async def c_sectors(self, chat_id, args):
        from . import sectors
        if not self.store.holdings:
            return await self.send(chat_id, "Add stocks first, then I can check how spread out they are.")
        for sym in self.store.holdings:
            await self.engine.get(sym)
        rows = await sectors.breakdown(self.engine.source, self.store.holdings, self.engine.quotes)
        lines = ["<b>🧩 Where your money is</b>"]
        for sec, v, pct, syms in rows:
            bar = "▓" * max(1, round(pct / 10)) if pct >= 1 else "·"
            names = ", ".join(display_symbol(x) for x in syms[:4]) + ("…" if len(syms) > 4 else "")
            lines.append(f"{bar} <b>{html.escape(sec)}</b> {pct:.0f}% ({rupees(v)})\n    {html.escape(names)}")
        warn = self.sector_warnings(rows)
        lines += [""] + (warn or ["✅ Nicely spread out: no area over 40% and no single stock over 25%."])
        await self.send(chat_id, "\n".join(lines))

    def sector_warnings(self, rows) -> list[str]:
        out = []
        for sec, v, pct, syms in rows:
            if pct > 40 and sec != "Other":
                out.append(f"⚠️ <b>{pct:.0f}% is in {html.escape(sec)}</b>. If that area has a bad patch, most of your "
                           "money falls together. Think about adding stocks from other areas.")
        total = sum(r[1] for r in rows)
        for sym, h in self.store.holdings.items():
            q = self.engine.quotes.get(sym)
            v = h["qty"] * (q.price if q else h["avg"])
            if total and len(self.store.holdings) > 2 and v / total > 0.25:
                out.append(f"⚠️ <b>{display_symbol(sym)} alone is {v / total * 100:.0f}%</b> of your stocks. "
                           "One bad day for it hits your whole portfolio.")
        return out[:4]

    # ---------- SIP ----------
    async def sip_jobs(self, sent: set):
        from . import mf
        now = datetime.now(IST)
        key = now.strftime(f"{self.store.uid} %Y-%m-%d sip")
        funds = self.store.data.get("mf") or {}
        if key in sent or not (now.hour == 10 and now.minute < 30) or not any(f.get("sip") for f in funds.values()):
            return
        sent.add(key)
        month = now.strftime("%Y-%m")
        done = []
        for code, f in funds.items():
            sip = f.get("sip")
            if not sip or sip.get("last") == month or now.day < min(sip["day"], 28):
                continue
            n = await mf.nav(code)
            if not n or not n.get("nav"):
                continue
            units = round(sip["amount"] * (1 - 0.00005) / n["nav"], 3)     # 0.005% stamp duty
            cost = f["units"] * f["avg"] + sip["amount"]
            f["units"] = round(f["units"] + units, 3)
            f["avg"] = round(cost / f["units"], 4)
            sip["last"] = month
            done.append(f"• {html.escape(f['name'][:45])}: {rupees(sip['amount'])} → +{units:g} units at NAV {n['nav']:,.2f}")
        if done:
            self.store.save()
            await self.send(self.store.chat_id, "<b>🔁 SIP added</b>\n" + "\n".join(done) +
                            "\n<i>Worked out from the latest NAV. Your fund statement has the exact units.</i>")

    @staticmethod
    def _nth(d: int) -> str:
        return "th" if 10 <= d % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(d % 10, "th")

    async def c_sip(self, chat_id, args):
        funds = self.store.data.get("mf") or {}
        if not funds:
            return await self.send(chat_id, "Add your fund first, then set its SIP.", buttons=[("➕ Add a fund", "/mf add")])
        await self.send(chat_id, "🔁 Which fund has the SIP?",
                        buttons=[[(f["name"][:50], f"/mf sip {c}")] for c, f in list(funds.items())[:10]])

    # ---------- watchlist ----------
    async def watchlist_text(self) -> tuple[str, list]:
        syms = [s for s in self.store.watchlist if not s.startswith("^")]
        plans = self.plans()
        sem = asyncio.Semaphore(3)

        async def one(sym):
            async with sem:
                q = await self.engine.get(sym)
                if not q:
                    return sym, None, None
                try:
                    return sym, q, await analyse(self.engine.source, q, None)
                except Exception:  # noqa: BLE001
                    return sym, q, None
        res = await asyncio.gather(*(one(s) for s in syms[:20]))
        lines = ["<b>👁 Watchlist</b>"]
        rows = []
        for sym, q, a in res:
            if not q:
                continue
            row = f"{arrow(q.change)} <b>{display_symbol(sym)}</b> {rupees(q.price)} ({q.change_pct:+.1f}%)"
            if a:
                row += f" · {self.VERDICT_ICON[a['verdict']]}"
                o = a.get("outlook") or {}
                if o.get("week"):
                    row += f"\n    next week {rupees(o['week'][0])} to {rupees(o['week'][1])}"
            p = plans.get(sym) or {}
            if p.get("buy"):
                row += f"\n    🛒 buy-at {rupees(p['buy'])} ({(p['buy'] / q.price - 1) * 100:+.0f}%)"
            lines.append(row)
            rows.append([(f"{display_symbol(sym)}"[:18], f"/p {sym}"),
                         ("🛒 Buy at", f"/setlevel buy {sym}"), ("✖", f"/unwatch {sym}")])
        lines.append("\n<i>Tap a stock for details. Add with /watch TCS or the 👁 button on any stock.</i>")
        return "\n".join(lines), rows[:10]

    # ---------- company events ----------
    async def c_events(self, chat_id, args):
        from . import events
        if args:
            sym, q = await self._resolve(chat_id, args)
            if not q:
                return
            syms = [sym]
        else:
            syms = [x for x in self.store.holdings if not x.startswith("^")]
        if not syms:
            return await self.send(chat_id, "Add stocks first, or ask about one: <code>/events TCS</code>")
        evs = await events.many(self.engine.source, syms)
        items, past = [], []
        for sym, ev in evs.items():
            for msg in events.apply_splits(self.store, sym, ev):
                await self.send(chat_id, msg)
            for t, label in events.upcoming(ev):
                items.append((t, f"{events.day(t)} · {label} · <b>{display_symbol(sym)}</b>"))
            for ts, num, den in ev.get("splits") or []:
                if time.time() - ts < 365 * 86400:
                    past.append((ts, f"{events.day(ts)} {datetime.fromtimestamp(ts, IST).year} · ✂️ "
                                     f"{events.bonus_word(num, den)} · <b>{display_symbol(sym)}</b>"))
        lines = ["<b>📅 Coming up for your stocks</b>" if not args else f"<b>📅 Events: {display_symbol(syms[0])}</b>"]
        lines += [t for _, t in sorted(items)] or ["Nothing announced for the next 2 months yet."]
        if past:
            lines.append("\n<b>Splits and bonus issues in the last year</b>")
            lines += [t for _, t in sorted(past)]
        lines.append("\nI'll remind you the day before results and ex-dividend dates. "
                     "To get a dividend you must hold the shares <b>before</b> the ex-dividend date.\n"
                     "<i>Dates come from Yahoo Finance and can change; companies confirm them on NSE/BSE.</i>")
        await self.send(chat_id, "\n".join(lines))

    async def event_reminders(self, sent: set):
        """Each morning: adjust for splits/bonus, and remind about tomorrow's results / ex-dividend."""
        from . import events
        now = datetime.now(IST)
        uid = self.store.uid
        key = now.strftime(f"{uid} %Y-%m-%d events")
        if key in sent or not (now.hour == 8 and 40 <= now.minute < 55) or not self.store.holdings:
            return
        sent.add(key)
        syms = [x for x in self.store.holdings if not x.startswith("^")]
        evs = await events.many(self.engine.source, syms)
        out = []
        for sym, ev in evs.items():
            out += events.apply_splits(self.store, sym, ev)
            for t, label in events.upcoming(ev, horizon_days=3):
                days_left = (events.ist_date(t) - now.date()).days
                if days_left not in (0, 1, 3) or (days_left == 3 and "Results" not in label):
                    continue
                when = "today" if days_left == 0 else "tomorrow" if days_left == 1 else "in 3 days"
                extra = ""
                if "Results" in label:
                    q = self.engine.quotes.get(sym) or await self.engine.get(sym)
                    pl = (self.store.data.get("plans") or {}).get(sym) or {}
                    extra = " Prices often jump or fall sharply around results."
                    h = self.store.holdings[sym]
                    if q and q.price and h.get("avg") and q.price > h["avg"]:
                        extra += f" You're up {(q.price / h['avg'] - 1) * 100:.0f}% on it"
                        extra += (f"; your stop loss is {rupees(pl['sl'])}." if pl.get("sl") else
                                  f"; a stop loss near {rupees(q.price * 0.95)} (5% below) protects the profit.")
                    elif not pl.get("sl"):
                        extra += " Decide now what you'd do if it falls, rather than on the day."
                if "Ex-dividend" in label:
                    extra = (" Hold the shares at the start of that day to get the dividend." if days_left == 0
                             else " To get it you must own the shares by today's close.")
                    amt = events.last_dividend(ev)
                    if amt:
                        extra += f" Last time it paid ₹{amt:g} per share (≈ {rupees(amt * self.store.holdings[sym]['qty'])} for you)."
                out.append(f"{label} for <b>{display_symbol(sym)}</b> {when} ({events.day(t)}).{extra}")
        if out:
            await self.send(self.store.chat_id, "<b>📅 Heads-up</b>\n" + "\n".join(out))

    # ---------- growth chart ----------
    async def send_photo(self, chat_id, png: bytes, caption: str):
        cap = _captured(chat_id)
        if cap is not None:
            cap[1].append({"text": caption, "image": "data:image/png;base64," + base64.b64encode(png).decode()})
            return {"message_id": 0}
        files = {"photo": ("growth.png", png, "image/png")}
        data = {"chat_id": str(chat_id), "caption": caption[:1000], "parse_mode": "HTML"}
        try:
            r = await self.client.post(f"{self.api}/sendPhoto", data=data, files=files)
            return r.json().get("result")
        except Exception as e:  # noqa: BLE001
            log.warning("sendPhoto failed: %s", e)
            return None

    async def total_value(self) -> tuple[float, float]:
        from . import mf
        s = portfolio_summary(self.store, self.engine.quotes)
        value, invested = s["current"], s["invested"]
        funds = self.store.data.get("mf") or {}
        if funds:
            sm = await mf.summary(funds)
            value += sm["current"]
            invested += sm["invested"]
        return value, invested

    async def c_growth(self, chat_id, args):
        from . import growth
        hist = [r for r in self.store.data.get("history") or [] if r[1]]
        real = len(hist) >= 5
        if real:
            rows = hist[-250:]
            title = "Your portfolio vs Nifty 50"
        else:
            if not self.store.holdings:
                return await self.send(chat_id, "Add stocks first, then I can draw your growth chart.")
            note = await self.send(chat_id, "📉 Drawing your chart…")
            rows = await growth.backfill(self.engine.source, self.store.holdings, 90)
            if note:
                await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
            title = "Your current stocks vs Nifty 50, last 3 months"
        if len(rows) < 2:
            return await self.send(chat_id, "Not enough price history yet to draw a chart. Try again later.")
        png = await asyncio.to_thread(growth.chart_png, rows, title)
        cap = "<b>📉 " + title + "</b>\n" + "\n".join(growth.summary_lines(rows, real))
        if not real:
            cap += ("\n\n<i>This shows how the stocks you hold now moved. From today I save your real value every "
                    "trading day, so in about a week this becomes your actual growth.</i>")
        if not await self.send_photo(chat_id, png, cap):
            await self.send(chat_id, cap)

    async def growth_snapshot(self, sent: set):
        from . import growth
        now = datetime.now(IST)
        key = now.strftime(f"{self.store.uid} %Y-%m-%d growth")
        if key in sent or now.weekday() >= 5 or not (now.hour == 15 and 40 <= now.minute < 55):
            return
        if not (self.store.holdings or self.store.data.get("mf")) or not self.market_traded_today():
            return
        sent.add(key)
        for sym in self.store.holdings:
            await self.engine.get(sym)
        value, invested = await self.total_value()
        n = self.engine.quotes.get("^NSEI")
        growth.snapshot(self.store, value, invested, n.price if n else None)
        self.store.save()

    # ---------- mutual funds ----------
    async def c_mf(self, chat_id, args):
        from . import mf
        funds = self.store.data.setdefault("mf", {})
        sub = args[0].lower() if args else ""
        if sub == "add":
            q = " ".join(args[1:]).strip()
            if not q:
                self.convo[chat_id] = {"step": "ask", "prefix": "/mf add "}
                return await self.send(chat_id, "🏛 Type the fund's name, like <code>Parag Parikh Flexi Cap</code>")
            if q.isdigit():
                hits = [{"code": q, "name": (await mf.nav(q) or {}).get("name", q)}]
            else:
                hits = (await mf.search(q))[:6]
            if not hits:
                return await self.send(chat_id, "Couldn't find that fund. Try a shorter name, like <code>Parag Flexi</code>")
            if len(hits) == 1:
                return await self.c_mf(chat_id, ["pick", hits[0]["code"]])
            rows = [[(h["name"][:60], f"/mf pick {h['code']}")] for h in hits]
            return await self.send(chat_id, "Which one? (Direct and Growth plans are listed first)", buttons=rows)
        if sub == "pick" and len(args) > 1:
            code = args[1]
            n = await mf.nav(code)
            if not n:
                return await self.send(chat_id, "Couldn't load that fund right now, try again later.")
            self.convo[chat_id] = {"step": "ask", "prefix": f"/mf set {code} "}
            return await self.send(chat_id, f"<b>{html.escape(n['name'])}</b>\nToday's NAV ₹{n['nav']:,.2f} ({n['date']})\n\n"
                                            "Send <b>units</b> and your <b>average buy NAV</b>, like <code>120.5 65.30</code>\n"
                                            "(both are on your fund statement or app)")
        if sub == "set" and len(args) > 2:
            code = args[1]
            amounts = mf.parse_amounts(" ".join(args[2:]))
            if not amounts:
                return await self.send(chat_id, "Send two numbers: units and average buy NAV, like <code>120.5 65.30</code>")
            n = await mf.nav(code)
            funds[code] = {"name": (n or {}).get("name", code), "units": amounts[0], "avg": amounts[1]}
            self.store.save()
            return await self.send(chat_id, f"✅ Added {amounts[0]:g} units of <b>{html.escape(funds[code]['name'])}</b>. "
                                            "See it in 📊 Portfolio.")
        if sub == "sip" and len(args) > 1:
            code = args[1]
            f = funds.get(code)
            if not f:
                return await self.send(chat_id, "Add the fund first with /mf add, then set its SIP.")
            rest = " ".join(args[2:]).lower()
            if rest in ("off", "stop", "remove", "0"):
                f.pop("sip", None)
                self.store.save()
                return await self.send(chat_id, f"Stopped the SIP for <b>{html.escape(f['name'])}</b>.")
            nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", rest.replace(",", ""))]
            if len(nums) < 2 or not (1 <= nums[1] <= 31) or nums[0] < 100:
                self.convo[chat_id] = {"step": "ask", "prefix": f"/mf sip {code} "}
                return await self.send(chat_id, f"🔁 SIP for <b>{html.escape(f['name'])}</b>\nSend the monthly "
                                                "<b>amount</b> and the <b>date</b> it's taken, like <code>5000 5</code> "
                                                "(₹5,000 on the 5th).")
            amount, day = nums[0], int(nums[1])
            now = datetime.now(IST)
            # if this month's date has passed, assume it's already in the units you entered
            f["sip"] = {"amount": amount, "day": day, "last": now.strftime("%Y-%m") if now.day >= day else ""}
            self.store.save()
            return await self.send(chat_id, f"✅ SIP set: {rupees(amount)} on the {day}{self._nth(day)} of every month "
                                            f"for <b>{html.escape(f['name'])}</b>.\nI'll add the new units on that day "
                                            "using the day's NAV and tell you.")
        if sub in ("remove", "delete", "del") and len(args) > 1:
            gone = funds.pop(args[1], None)
            self.store.save()
            return await self.send(chat_id, f"Removed {html.escape(gone['name'])}." if gone else "No such fund in your list.")
        if not funds:
            return await self.send(chat_id, "🏛 <b>Mutual funds</b>\nTrack your funds next to your stocks (prices are the daily NAV).",
                                   buttons=[("➕ Add a fund", "/mf add")])
        text = await self.mf_text()
        rows = [[("➕ Add a fund", "/mf add")]] + [[(f"🔁 SIP {f['name'][:22]}", f"/mf sip {c}"),
                                                   (f"🗑 {f['name'][:18]}", f"/mf remove {c}")]
                                                  for c, f in list(funds.items())[:8]]
        await self.send(chat_id, text.strip() + "\n\n<i>NAVs update once a day, in the evening.</i>", buttons=rows)

    async def c_aimodels(self, chat_id, args):
        """Show how RNN, LSTM and GRU did in testing, per stock."""
        from . import llm, ml
        if args:
            sym, q = await self._resolve(chat_id, args)
            if not q:
                return
            syms = [sym]
        else:
            syms = [s for s in self.store.holdings if not s.startswith("^")]
        if not syms:
            return await self.send(chat_id, "Send <code>/aimodels TCS</code>, or add holdings first.")
        from . import pool, picks
        if not pool.ready():
            await self.send(chat_id, "⏳ Training the AI team (RNN, LSTM and GRU) on about 60 stocks… "
                                     "this takes a few minutes once a day.")
        rep = await pool.ensure(self.engine.source, list(dict.fromkeys(picks.UNIVERSE + self._universe_extra())))
        if rep:
            t = rep["models"]
            w = rep["weight"]
            lines = ["<b>🤖 AI team: test results</b>",
                     f"RNN, LSTM and GRU learned together from {rep['stocks']} stocks' daily prices, then were tested on "
                     f"{rep['test_windows']:,} recent 5-day periods they had never seen.\n",
                     "Right about the 5-day direction:",
                     "  " + " · ".join(f"{k} {t[k]['accuracy'] * 100:.1f}%" for k in ml.MODELS)
                     + f" · <b>team {t['TEAM']['accuracy'] * 100:.1f}%</b> (always guessing the usual direction: {rep['baseline'] * 100:.1f}%)",
                     f"Picking days: its most bullish 30% of calls beat its most bearish 30% by "
                     f"<b>{t['TEAM'].get('top_vs_bottom', 0):+.2f}%</b> per 5 days.",
                     f"So it counts with <b>{'full' if w >= 0.99 else str(round(w * 100)) + '%' if w > 0 else 'no'} weight</b> in the advice"
                     + (" (clearly better than luck)." if w >= 0.99 else " (only a little better than luck)." if w > 0
                        else " right now (not clearly better than luck); you still see its view.")]
            mv = rep.get("move")
            if mv:
                lines += ["", "<b>Second job: how BIG the next 5 days' move will be</b> (bigger or smaller than usual)",
                          f"  Right {mv['accuracy'] * 100:.1f}% of the time (always guessing: {mv['baseline'] * 100:.1f}%) · "
                          f"move-size error {mv['better'] * 100:+.1f}% better than using the usual move",
                          ("  ✅ Good enough: it now widens or narrows your next-week ranges and stop losses."
                           if mv["trusted"] else
                           "  Not clearly better yet, so ranges still come from each stock's usual move. Retested every morning.")]
            from . import trees
            tr = trees.report()
            if tr:
                lines += ["", "<b>🌳 Trade-setup model</b> (decision trees: will the target be hit before the stop loss?)",
                          f"  Tested on {tr['test']:,} past setups it never saw. Its favourite 20% hit the target first "
                          f"<b>{tr['top_hit'] * 100:.0f}%</b> of the time vs {tr['base_hit'] * 100:.0f}% for all setups.",
                          ("  ✅ Clearly better than chance, so it counts in the advice and in /buynow."
                           if tr["trusted"] else
                           "  Not clearly better than chance yet, so it doesn't count. Retested every day."),
                          "  Looks most at: " + ", ".join(tr.get("top_features", [])[:4])]
            from . import backtest
            bt = backtest.report()
            if bt:
                ch = bt["variants"][bt["chosen"]]
                lines += ["", "<b>🧪 \"Buy now?\" rules on the last 2 years</b>",
                          f"  {ch['trades']} trades, {ch['win'] * 100:.0f}% made money, {ch['avg'] * 100:+.2f}% per trade "
                          "after charges. Details: /backtest"]
            rows = []
            for s in syms[:20]:
                v = await pool.view_for(self.engine.source, s)
                if not v:
                    rows.append(f"<b>{display_symbol(s)}</b>: not enough price history")
                    continue
                st = v.get("stock_test")
                rows.append(f"<b>{display_symbol(s)}</b>: {ml.lean(v).replace('flat', 'no clear direction').replace('up', 'leaning up').replace('down', 'leaning down')}, "
                            f"{round(v['call_prob'] * 100)}% chance higher in 5 days"
                            + (f" · on its own test days right {st['accuracy'] * 100:.0f}%" if st else ""))
            if rows:
                lines += ["", "<b>Your stocks now</b>"] + rows
            ra, ta = ml.track()
            if ta >= 5:
                lines.append(f"\n📒 Live record so far: right {ra} of {ta} calls ({round(ra / ta * 100)}%)")
            lines.append("\n<i>Stock prices are mostly noise, so even a good model is right only a bit more than half "
                         "the time. That's why it is one vote among analysts, trend and news.</i>")
            return await self.send(chat_id, "\n".join(lines))
        if any(ml.cached(s) is None for s in syms):
            await self.send(chat_id, f"⏳ Training RNN, LSTM and GRU on {len(syms)} stock{'s' if len(syms) > 1 else ''} "
                                     "(about 30 seconds each the first time today)…")
        lines = ["<b>📈 AI price models: test results</b>",
                 f"Each model learns from ~5 years of daily prices and is then tested on the last ~20% of days "
                 f"it never saw. Score = how often it was right about the {ml.HORIZON}-day direction.\n"]
        wins = {k: 0 for k in ml.MODELS}
        for s in syms:
            r = await ml.run_for(self.engine.source, s)
            if not r.get("ok"):
                lines.append(f"<b>{display_symbol(s)}</b>: skipped ({html.escape(r.get('reason', ''))})")
                continue
            m = r["models"]
            wins[r["best"]] += 1
            cells = " · ".join(("✅ " if k == r["best"] else "") + f"{k} {m[k]['accuracy'] * 100:.0f}%" for k in ml.MODELS)
            tail = (f" → using {r['best']}, {r['prob_up'] * 100:.0f}% chance up" if r.get("trusted")
                    else " → not trusted (didn't beat the guess)")
            rt, tt = ml.track(s)
            live = f"\n    live record: right {rt} of {tt}" if tt >= 5 else "\n    live record: building"
            lines.append(f"<b>{display_symbol(s)}</b>: {cells} (guess {r['baseline'] * 100:.0f}%){tail}{live}")
        if len(syms) > 1:
            lines.append("\nBest model count: " + ", ".join(f"{k} {v}" for k, v in wins.items()))
        ra, ta = ml.track()
        rtr, ttr = ml.track(trusted_only=True)
        if ta >= 5:
            lines.append(f"\n📒 <b>Live track record, all stocks:</b> right {ra} of {ta} calls ({round(ra / ta * 100)}%)"
                         + (f"; when trusted: {rtr} of {ttr} ({round(rtr / ttr * 100)}%)" if ttr >= 5 else ""))
        else:
            lines.append("\n📒 Live track record: each day's call is checked 5 trading days later, so the first "
                         "results show up after about a week.")
        lines.append("\nℹ️ Only the best model for each stock is used, and only when it clearly beat a no-skill guess. "
                     "Stock prices are mostly noise, so 55-60% right is already good.")
        if llm.enabled():
            lines.append(f"\n🧠 Claude: on, model {html.escape(llm.model())}")
        await self.send(chat_id, "\n".join(lines))

    async def save_ai_log(self):
        """Keep the AI track record safe across restarts: a JSON file in the owner's chat."""
        owners = self.owners()
        log_ = self.store.root.get("ai_log")
        if not owners or not log_:
            return
        body = json.dumps(log_, separators=(",", ":"))
        if body == getattr(self, "_ai_log_sent", None):
            return
        files = {"document": ("stockpulse-ai-record.json", body.encode(), "application/json")}
        data = {"chat_id": str(owners[0]), "disable_notification": "true",
                "caption": "🤖 AI track record (kept for the bot, no need to open)"}
        try:
            r = await self.client.post(f"{self.api}/sendDocument", data=data, files=files)
            msg = r.json().get("result")
        except Exception as e:  # noqa: BLE001
            log.warning("AI record upload failed: %s", e)
            return
        if not msg:
            return
        old = self.store.root.get("ai_log_msg")
        self.store.root["ai_log_file"] = msg["document"]["file_id"]
        self.store.root["ai_log_msg"] = msg["message_id"]
        self._ai_log_sent = body
        self.store.save(str(owners[0]))
        if old:
            await self.call("deleteMessage", chat_id=owners[0], message_id=old)

    async def ai_warmup(self):
        """Train the AI models for everyone's holdings once a day, one stock at a time."""
        from . import ml
        await asyncio.sleep(60)
        from . import pool, picks
        while True:
            syms = sorted({s for u in self.store.root["users"].values() for s in u.get("holdings", {})
                           if not s.startswith("^")})
            try:
                await pool.ensure(self.engine.source, list(dict.fromkeys(picks.UNIVERSE + self._universe_extra())))
            except Exception:  # noqa: BLE001
                log.exception("team AI training")
            config.trim_memory()
            from . import signals, trees
            try:
                await trees.ensure(self.engine.source, list(dict.fromkeys(picks.UNIVERSE + self._universe_extra())))
            except Exception:  # noqa: BLE001
                log.exception("tree model training")
            config.trim_memory()
            from . import backtest
            try:
                await backtest.ensure(self.engine.source, list(dict.fromkeys(picks.UNIVERSE + self._universe_extra())))
            except Exception:  # noqa: BLE001
                log.exception("backtest")
            config.trim_memory()
            from . import longterm
            try:
                await longterm.ensure(self.engine.source, self._universe_extra())
            except Exception:  # noqa: BLE001
                log.exception("long-term ranks")
            config.trim_memory()
            try:
                await asyncio.wait_for(signals.delivery_history(), 300)
            except Exception:  # noqa: BLE001
                log.info("NSE delivery data not available right now")
            for s in syms:
                if pool.ready():
                    break                    # the team AI covers every stock; no need for one model per stock
                if ml.cached(s) is None:
                    try:
                        await ml.run_for(self.engine.source, s)
                    except Exception:  # noqa: BLE001
                        log.exception("AI warm-up %s", s)
                    await asyncio.sleep(5)
            await self.save_ai_log()
            await asyncio.sleep(1800)

    # ---------- advice updates during the day ----------
    # ---------- scorecard: was the advice right? ----------
    async def _prices(self, syms) -> dict[str, float]:
        out = {}
        for s in dict.fromkeys(syms):
            q = await self.engine.get(s)
            if q and q.price:
                out[s] = q.price
        return out

    async def scorecard_text(self) -> str:
        d = self.store.data
        due = tracker.due(d)
        prices = await self._prices([e["sym"] for e in due] + [s for day in self._picks_log().values() for s, _ in day][-80:])
        judged = tracker.judge(due, prices)
        self.store.save()
        lines = ["<b>📊 Scorecard: was the advice right?</b>",
                 "<i>Each piece of advice is checked about a week later against the real price.</i>"]
        if judged:
            ok = sum(1 for e in judged if e["ok"])
            lines.append(f"\n<b>Newly checked: {ok} of {len(judged)} right</b>")
            word = {"BUY": "BUY", "SELL": "SELL", "HOLD": "HOLD", "KEEP": "DON'T SELL"}
            for e in sorted(judged, key=lambda e: e["day"])[:15]:
                lines.append(f"{'✅' if e['ok'] else '❌'} {display_symbol(e['sym'])} {word[e['kind']]} on "
                             f"{datetime.strptime(e['day'], '%Y-%m-%d').strftime('%d %b')} at {rupees(e['price'])} "
                             f"→ {rupees(e['now'])} ({e['result'] * 100:+.1f}%)")
        t = tracker.totals(d)
        if t["all"]:
            lines.append(f"\n<b>All time: {t['right']} of {t['all']} right ({round(t['right'] / t['all'] * 100)}%)</b>")
            names = {"BUY": "BUY", "HOLD": "HOLD", "SELL": "SELL", "KEEP": "DON'T SELL"}
            parts = [f"{names[k]} {t[k][0]}/{t[k][1]}" for k in names if t[k][1]]
            lines.append(" · ".join(parts))
            ri, rn = t.get("range", (0, 0))
            if rn:
                lines.append(f"📅 Next-week range held {ri} of {rn} times ({round(ri / rn * 100)}%; it aims for about 2 in 3)")
            if t["all"] >= 10 and t["right"] / t["all"] < 0.5:
                lines.append("⚠️ Right less than half the time so far: treat the advice as one opinion only.")
        elif not judged:
            pend = len([e for e in d.get("advice_log", []) if "result" not in e])
            lines.append(f"\nNothing to check yet. {pend} piece{'s' if pend != 1 else ''} of advice waiting: "
                         "each is checked a week after it was given.")
        pw = tracker.picks_week(self._picks_log(), prices)
        if pw:
            n = self.engine.quotes.get("^NSEI")
            lines.append(f"\n<b>🌅 Last week's morning picks</b>: {pw['up']} of {len(pw['rows'])} went up, "
                         f"average {pw['avg'] * 100:+.1f}%")
            for r in pw["rows"][:6]:
                lines.append(f"{'🟢' if r['move'] > 0 else '🔴'} {display_symbol(r['sym'])} {rupees(r['price'])} → "
                             f"{rupees(r['now'])} ({r['move'] * 100:+.1f}%)")
            if n:
                lines.append(f"<i>Nifty today {n.change_pct:+.2f}%</i>")
        hits = tracker.signal_hits([e for u in self.store.root["users"].values() for e in u.get("advice_log", [])])
        if hits:
            from . import analysis
            names = {"analysts": "Analysts", "trend": "Price trend", "news": "News", "market": "Market & sector",
                     "strength": "Strength vs others", "quality": "Company numbers", "delivery": "Delivery %", "setup": "Trade-setup model",
                     "ai": "AI team", "claude": "Claude"}
            rows = [f"{names.get(k, k)} {r}/{n}" + (f" (now ×{analysis.WEIGHTS[k]:.2f})" if k in analysis.WEIGHTS else "")
                    for k, (r, n) in sorted(hits.items(), key=lambda x: -x[1][1])]
            lines.append("\n<b>🧠 Which signals were right</b> (all users' advice, direction a week later)")
            lines.append(" · ".join(rows))
            lines.append(f"<i>After {tracker.MIN_JUDGED} checked calls, a signal that is right more often counts more "
                         "(up to 1.5×) and one that is often wrong counts less (down to 0.5×).</i>")
        pr = d.get("practice") or {}
        if pr.get("on"):
            sm = tracker.summary(pr, await self._prices(list(pr.get("open", {}))))
            lines.append(f"\n<b>🎮 Practice account</b>: {rupees(sm['value'])} ({sm['pct']:+.1f}% since start)")
        lines.append("\n<i>Past results don't promise future ones.</i>")
        return "\n".join(lines)

    async def c_scorecard(self, chat_id, args):
        await self.send(chat_id, await self.scorecard_text(),
                        buttons=[[("🎮 Practice mode", "/practice"), ("🌅 Today's picks", "/picks")]])

    async def scorecard_job(self, sent: set):
        """Sunday 10 AM: the weekly scorecard."""
        now = datetime.now(IST)
        if now.weekday() != 6 or now.hour != 10 or now.minute >= 15:
            return
        key = f"{self.store.uid} {now:%Y-%m-%d} scorecard"
        d = self.store.data
        if key in sent or d.get("scorecard_sent") == f"{now:%Y-%m-%d}":
            return
        sent.add(key)
        if not d.get("advice_log") and not (d.get("practice") or {}).get("on"):
            return
        d["scorecard_sent"] = f"{now:%Y-%m-%d}"
        self.learn_weights()
        await self.send(self.store.chat_id, await self.scorecard_text(),
                        buttons=[[("🎮 Practice mode", "/practice"), ("💡 Advice", "/advice")]])

    # ---------- practice mode ----------
    def _fees(self, buy: bool):
        from . import charges
        b = self.my_broker()

        def fn(value):
            c = charges.sell_charges(b, value)
            return c["total"] - (c.get("dp", 0) + c.get("dp", 0) * 0.18 if buy else 0)
        return fn

    async def practice_text(self) -> tuple[str, list]:
        pr = tracker.practice(self.store.data)
        if not pr.get("on"):
            return ("<b>🎮 Practice mode</b>\nTry the \"Buy now?\" trade ideas with pretend money before using real money.\n\n"
                    f"• You start with {rupees(tracker.START_CASH)} of pretend money.\n"
                    f"• Each morning at about 9:20 AM it buys each trade idea for up to {rupees(tracker.PER_PICK)}.\n"
                    "• It sells at the idea's stop loss, at its target, or after 10 trading days (about 2 weeks).\n"
                    "• Broker charges are taken off, like a real trade. Nothing real is bought or sold.",
                    [[("▶️ Start practice", "/practice on")]])
        dsyms = [d["sym"] for d in pr.get("decisions", []) if "move" not in d]
        prices = await self._prices(list(dict.fromkeys(list(pr["open"]) + dsyms)))
        tracker.judge_decisions(pr, prices)
        self.store.save()
        sm = tracker.summary(pr, prices)
        lines = [f"<b>🎮 Practice account</b> (since {datetime.strptime(pr['start'], '%Y-%m-%d').strftime('%d %b')})",
                 f"Worth <b>{rupees(sm['value'])}</b>: {'+' if sm['pnl'] >= 0 else '−'}{rupees(abs(sm['pnl']))} "
                 f"({sm['pct']:+.1f}%) · cash {rupees(sm['cash'])}"]
        if sm["closed"]:
            lines.append(f"Closed trades: {sm['wins']} of {sm['closed']} made money")
        btns = []
        if pr["open"]:
            from . import analysis
            lines.append("\n<b>Open now</b> (tap Sell or Hold to test your call against the bot's)")
            for s, t in pr["open"].items():
                p = prices.get(s) or t["price"]
                bot = ""
                q = self.engine.quotes.get(s)
                if q:
                    try:
                        a = await analysis.analyse(self.engine.source, q, {"qty": t["qty"], "avg": t["price"]})
                        bot = f" · 🤖 bot says {a['verdict']}"
                    except Exception:  # noqa: BLE001
                        bot = ""
                lines.append(f"• {display_symbol(s)} {t['qty']} at {rupees(t['price'])} → {rupees(p)} "
                             f"({(p / t['price'] - 1) * 100:+.1f}%) · stop {rupees(t['stop'])} · sell at {rupees(t['target'])}"
                             + (" · holding" if t.get("hold") else "") + bot)
                btns.append([(f"💰 Sell {display_symbol(s)}"[:24], f"/practice sell {s}"),
                             (f"✋ Hold {display_symbol(s)}"[:24], f"/practice hold {s}")])
        dt = tracker.decision_totals(pr)
        if dt["you"][1]:
            yr, yn = dt["you"]
            br, bn = dt["bot"]
            lines.append(f"\n<b>🧠 Your calls vs the bot's</b> (checked a week later)\n"
                         f"You: {yr} of {yn} right ({round(yr / yn * 100)}%)"
                         + (f" · Bot: {br} of {bn} right ({round(br / bn * 100)}%)" if bn else "")
                         + (f" · you disagreed {dt['differ']} times" if dt["differ"] else ""))
            for d in [d for d in pr["decisions"] if "move" in d][-4:][::-1]:
                lines.append(f"{'✅' if d['you_ok'] else '❌'} You {d['act']} {display_symbol(d['sym'])} at {rupees(d['price'])}"
                             + (f" (bot {d['bot']} {'✅' if d.get('bot_ok') else '❌'})" if d.get("bot") else "")
                             + f" → {rupees(d['now'])} ({d['move'] * 100:+.1f}%)")
        elif dt["pending"]:
            lines.append(f"\n🧠 {dt['pending']} of your buy/sell/hold calls are waiting: each is checked against the bot's a week later.")
        if pr["closed"]:
            lines.append("\n<b>Last closed</b>")
            for c in pr["closed"][-6:][::-1]:
                lines.append(f"{'🟢' if c['pnl'] > 0 else '🔴'} {display_symbol(c['sym'])} {rupees(c['buy'])} → {rupees(c['sell'])}: "
                             f"{'+' if c['pnl'] >= 0 else '−'}{rupees(abs(c['pnl']))} ({c['reason']})")
        if not pr["open"] and not pr["closed"]:
            lines.append("\nThe bot's own pretend buys happen at about 9:20 AM on trading days.")
        lines.append("\nBuy any stock yourself: <code>/practice buy ICICIBANK</code> (add a number for shares)")
        lines.append("<i>Pretend money only. Results are before tax.</i>")
        return "\n".join(lines), btns[:6] + [[("🔄 Refresh", "/practice"), ("📊 Scorecard", "/scorecard")],
                                             [("⏹ Stop", "/practice off"), ("♻️ Start again", "/practice reset")]]

    async def c_practice(self, chat_id, args):
        a = args[0].lower() if args else ""
        pr = tracker.practice(self.store.data)
        if a in ("on", "start", "reset") and (a == "reset" or not pr.get("on")):
            tracker.start(self.store.data)
            self.store.save()
        elif a in ("off", "stop"):
            pr["on"] = False
            self.store.save()
            return await self.send(chat_id, "⏹ Practice mode stopped. /practice on to start again.")
        elif a in ("buy", "sell", "hold"):
            return await self.practice_trade(chat_id, a, args[1:])
        text, btns = await self.practice_text()
        await self.send(chat_id, text, buttons=btns)

    async def practice_trade(self, chat_id, action, args):
        """/practice buy ICICIBANK [qty] · /practice sell ICICIBANK · /practice hold ICICIBANK (pretend money only).
        Each choice is kept with the bot's advice at that moment, and both are checked a week later."""
        pr = tracker.practice(self.store.data)
        if not pr.get("on"):
            tracker.start(self.store.data)
            pr = tracker.practice(self.store.data)
        if not args:
            return await self.send(chat_id, f"Send like this: <code>/practice {action} ICICIBANK</code>"
                                            + (" (add a number for the shares, like <code>/practice buy ICICIBANK 5</code>)"
                                               if action == "buy" else ""))
        qty = None
        if action == "buy" and len(args) > 1 and args[-1].isdigit():
            qty, args = int(args[-1]), args[:-1]
        sym, q = await self._resolve(chat_id, args)
        if not q:
            return
        from . import analysis
        if action in ("sell", "hold"):
            if sym not in pr.get("open", {}):
                return await self.send(chat_id, f"You don't hold {display_symbol(sym)} in practice. "
                                                f"Buy it first: <code>/practice buy {display_symbol(sym)}</code>")
            try:
                a = await analysis.analyse(self.engine.source, q, {"qty": pr["open"][sym]["qty"], "avg": pr["open"][sym]["price"]})
            except Exception:  # noqa: BLE001
                a = {}
            bot = a.get("verdict")
            tracker.record_decision(pr, sym, action.upper(), q.price, bot)
            same = bot and bot == action.upper()
            note = (f"\n🤖 The bot says {bot} too." if same else
                    f"\n🤖 The bot says <b>{bot}</b>. Your call and its call will both be checked in a week." if bot else "")
            if action == "hold":
                pr["open"][sym]["hold"] = True
                self.store.save()
                t = pr["open"][sym]
                return await self.send(chat_id, f"🎮 Holding {display_symbol(sym)} at {rupees(q.price)} "
                                                f"({(q.price / t['price'] - 1) * 100:+.1f}% since you bought). It now stays until "
                                                f"the stop loss {rupees(t['stop'])}, the target {rupees(t['target'])}, or you sell." + note,
                                       buttons=[[("💰 Sell it", f"/practice sell {sym}"), ("🎮 Practice account", "/practice")]])
            c = tracker.sell(pr, sym, q.price, "sold by you", self._fees(False))
            self.store.save()
            return await self.send(chat_id, f"🎮 Sold {c['qty']} {display_symbol(sym)} at {rupees(c['sell'])}: "
                                            f"{'+' if c['pnl'] >= 0 else '−'}{rupees(abs(c['pnl']))} ({c['pct']:+.1f}%) after charges"
                                            + note, buttons=[[("🎮 Practice account", "/practice")]])
        if sym in pr.get("open", {}):
            return await self.send(chat_id, f"You already hold {display_symbol(sym)} in practice.",
                                   buttons=[[("💰 Sell", f"/practice sell {sym}"), ("✋ Hold", f"/practice hold {sym}")]])
        from . import tradefinder
        try:
            a = await analysis.analyse(self.engine.source, q)
        except Exception:  # noqa: BLE001
            a = {}
        pl = tradefinder.plan(q.price, a.get("chart"), a.get("setup"), 0.015) or {}
        if pl.get("rejected") or not pl:
            stop, target = q.price * 0.95, q.price * 1.10
        else:
            stop, target = pl["stop"], pl["target"]
        if qty is None:
            sz = tradefinder.size(q.price, stop, tracker.START_CASH, bool((a.get("fear") or {}).get("high")))
            qty = (sz or {}).get("qty") or int(tracker.PER_PICK // q.price)
        old = tracker.PER_PICK
        tracker.PER_PICK = qty * q.price + 1
        try:
            t = tracker.buy(pr, sym, q.price, stop, target, self._fees(True))
        finally:
            tracker.PER_PICK = old
        if not t:
            return await self.send(chat_id, f"Not enough pretend cash for that ({rupees(pr.get('cash', 0))} left).")
        verdict = a.get("verdict")
        tracker.record_decision(pr, sym, "BUY", q.price, verdict)
        self.store.save()
        await self.send(chat_id, f"🎮 <b>Practice buy:</b> {t['qty']} {display_symbol(sym)} at {rupees(t['price'])} "
                                 f"({rupees(t['qty'] * t['price'])}, charges {rupees(t['fees'])})\n"
                                 f"🛑 Stop loss {rupees(t['stop'])} · 🎯 Target {rupees(t['target'])}\n"
                                 "It sells by itself at the stop loss, the target, or after 10 trading days (about 2 weeks). "
                                 f"Sell earlier: <code>/practice sell {display_symbol(sym)}</code>"
                                 + (f"\n💡 The bot's advice on it right now: {verdict}" if verdict else "")
                                 + "\n<i>Pretend money only: nothing real is bought.</i>",
                        buttons=[[("💰 Sell", f"/practice sell {sym}"), ("✋ Hold", f"/practice hold {sym}")],
                                 [("🎮 Practice account", "/practice"), ("💡 Why", f"why:{sym}")]])

    # ---------- long-term portfolio ----------
    async def _lt_ranks(self, chat_id=None):
        from . import longterm
        if not longterm.ranks() and chat_id is not None:
            await self.send(chat_id, "🌱 Ranking about 170 stocks on profits, price and strength… about a minute the first time today.")
        return await longterm.ensure(self.engine.source, self._universe_extra())

    async def c_longterm(self, chat_id, args):
        from . import longterm
        rk = await self._lt_ranks(chat_id)
        if not rk:
            return await self.send(chat_id, "Couldn't rank the stocks right now (no price data). Try again in a while.")
        held = longterm.twins(self.store.holdings)
        top = longterm.select(rk, 12)
        lines = ["<b>🌱 Long-term picks</b> (to hold for a year or more)",
                 f"<i>About {len(rk)} NSE stocks ranked on strong profits (35%), fair price (20%), steady strength "
                 "over 12 months (30%) and calm price (15%). Stocks in a long fall are left out; at most 3 per sector.</i>", ""]
        for i, r in enumerate(top, 1):
            lines.append(f"{i}. <b>{display_symbol(r['symbol'])}</b> {rupees(r['price'])} · {r['sector']}"
                         + (" · ✅ you own it" if r["symbol"] in held else "")
                         + (f"\n    {', '.join(r['why'])}" if r["why"] else ""))
        low = longterm.low_picks(rk, 5)
        if low:
            lines.append(f"\n<b>💰 Low-price stocks (under ₹{longterm.LOW_PRICE})</b>: same ranking, plus a safety check "
                         "(making a profit, not deep in debt, not in a long fall). Riskier: keep them under 10% of your money.")
            for r in low:
                lines.append(f"• <b>{display_symbol(r['symbol'])}</b> {rupees(r['price'])} · {r['sector']}"
                             + (" · ✅ you own it" if r["symbol"] in held else "")
                             + (f"\n    {', '.join(r['why'])}" if r["why"] else ""))
        bt = longterm.backtest_report()
        if bt:
            lines.append(f"\n🧪 <b>Tested on {bt['years']} years</b> (price part only: strength + calm, top 15, monthly): "
                         f"{bt['cagr'] * 100:+.1f}% a year vs Nifty {bt['nifty_cagr'] * 100:+.1f}%; worst fall "
                         f"{bt['max_dd'] * 100:.0f}% vs Nifty {bt['nifty_max_dd'] * 100:.0f}%.")
        lines.append("\n<i>Buy slowly (for example over 3 months) and hold. Ideas, not guarantees.</i>")
        btns = [[(f"💡 {display_symbol(r['symbol'])}"[:20], f"/advice {r['symbol']}") for r in top[i:i + 3]]
                for i in range(0, min(6, len(top)), 3)]
        btns.append([("🏗 Build my portfolio", "/build"), ("🩺 Check my portfolio", "/doctor")])
        await self.send(chat_id, "\n".join(lines), buttons=btns)

    async def doctor_report(self) -> dict:
        from . import longterm, sectors
        rk = await self._lt_ranks()
        hold = {s: h for s, h in self.store.holdings.items() if not s.startswith("^")}
        prices, secmap = {}, {}
        for s in hold:
            q = await self.engine.get(s)
            if q and q.price:
                prices[s] = q.price
            try:
                secmap[s] = await sectors.sector_of(self.engine.source, s)
            except Exception:  # noqa: BLE001
                secmap[s] = "Other"
        lots = {s: self.store.lots(s) for s in hold}
        return longterm.doctor(hold, prices, lots, rk, secmap)

    async def c_doctor(self, chat_id, args):
        if not self.store.holdings:
            return await self.send(chat_id, "🩺 Add your stocks first (➕ Add stock, or send your broker's file), "
                                            "or build a new portfolio with /build.", buttons=[[("🏗 Build portfolio", "/build")]])
        await self.send(chat_id, "🩺 Checking your portfolio…")
        d = await self.doctor_report()
        if d["score"] is None:
            return await self.send(chat_id, "Couldn't value your stocks right now. Try again in a minute.")
        face = "🟢" if d["score"] >= 75 else "🟠" if d["score"] >= 50 else "🔴"
        lines = [f"<b>🩺 Portfolio check-up: {face} {d['score']}/100</b>",
                 f"{d['stocks']} stocks · {rupees(d['total'])} · index fund {d['index_weight'] * 100:.0f}%"]
        top_secs = sorted(d["sectors"].items(), key=lambda x: -x[1])[:4]
        lines.append("Sectors: " + ", ".join(f"{k} {v * 100:.0f}%" for k, v in top_secs))
        if not (args and args[0].lower().startswith("detail")):
            lines.append("\n<b>✅ Your simple plan</b>")
            lines += [f"{i}. {html.escape(t, quote=False)}" for i, t in enumerate(d["plan"], 1)]
            lines.append("\n📅 <b>Every month:</b> add money on the same day, check here once, and don't sell in a panic on a bad day.")
            btns = [[("📋 Why? Show details", "/doctor details")],
                    [("🌱 Long-term picks", "/longterm"), ("🏗 Build plan", "/build")]]
            return await self.send(chat_id, "\n".join(lines), buttons=btns)
        if d["flags"]:
            lines.append("\n<b>What to watch</b>")
            lines += [f"⚠️ {f}" for f in d["flags"][:8]]
        else:
            lines.append("\n✅ Nicely spread out, and no weak stocks found.")
        if d["actions"]:
            lines.append("\n<b>What to do</b>")
            lines += [f"{'✂️' if a['do'] == 'trim' else '🔁' if a['do'] == 'review' else '➕' if a['do'] == 'add' else '✅'} {a['text']}"
                      for a in d["actions"][:8]]
        lines.append("\n<i>Rules used: under 20% in one stock, under 35% in one sector, 8–15 stocks, a Nifty index fund "
                     "as the base, weak = bottom 30% of the long-term ranking. Selling after 1 year is taxed 12.5% instead of 20%.</i>")
        btns = []
        for a in d["actions"]:
            if a["do"] == "review" and a.get("alt"):
                btns.append([(f"💡 {display_symbol(a['symbol'])}"[:20], f"/advice {a['symbol']}"),
                             (f"🌱 {display_symbol(a['alt'])}"[:20], f"/advice {a['alt']}")])
        btns = btns[:3] + [[("🌱 Long-term picks", "/longterm"), ("🆚 vs Nifty", "/vsnifty")]]
        await self.send(chat_id, "\n".join(lines), buttons=btns)

    async def c_build(self, chat_id, args):
        from . import intent, longterm
        txt = " ".join(args).lower()
        nums = [float(x) for x in intent._numbers(intent._clean(txt))]
        risk = next((r for r in longterm.PROFILES if r in txt), None) or \
            ("safe" if "low" in txt else "aggressive" if "high" in txt else "balanced")
        capital = nums[0] if nums else float(self.store.settings.get("capital") or 0)
        monthly = nums[1] if len(nums) > 1 else 0.0
        if capital < 5000:
            return await self.send(chat_id, "<b>🏗 Build a long-term portfolio</b>\nTell me how much money and how much risk:\n"
                                            "• <code>/build 500000 safe</code>\n• <code>/build 5l balanced</code>\n"
                                            "• <code>/build 300000 aggressive 10000</code> (last number = monthly SIP)\n\n"
                                            "Safe: 70% index fund, 25% in 8 stocks, 5% trading\n"
                                            "Balanced: 55% index fund, 35% in 10 stocks, 10% trading\n"
                                            "Aggressive: 40% index fund, 45% in 12 stocks, 15% trading",
                                   buttons=[[("🛡 ₹5 lakh safe", "/build 500000 safe"), ("⚖️ ₹5 lakh balanced", "/build 500000 balanced")],
                                            [("🚀 ₹5 lakh aggressive", "/build 500000 aggressive")]])
        rk = await self._lt_ranks(chat_id)
        if not rk:
            return await self.send(chat_id, "Couldn't rank the stocks right now. Try again in a while.")
        prices = {}
        for s in [longterm.INDEX_ETF] + [r["symbol"] for r in longterm.select(rk, 12) + longterm.low_picks(rk, 6)]:
            q = await self.engine.get(s)
            if q and q.price:
                prices[s] = q.price
        b = longterm.build_plan(capital, risk, rk, prices, set(self.store.holdings), monthly)
        iw, sw, tw = b["split"]
        lines = [f"<b>🏗 Your {risk} portfolio plan for {rupees(capital)}</b>", "",
                 f"<b>1. Nifty 50 index fund: {rupees(b['index']['amount'])} ({iw * 100:.0f}%)</b>",
                 (f"   Buy {b['index']['units']} units of NIFTYBEES at about {rupees(b['index']['price'])}"
                  if b["index"]["units"] else "   NIFTYBEES (an ETF) or any Nifty 50 index mutual fund"),
                 "   The steady base: the 50 biggest companies, low cost.", "",
                 f"<b>2. Quality stocks: {rupees(b['stock_amount'])} ({sw * 100:.0f}%), about equal in each</b>"]
        for r in b["stocks"]:
            lines.append(f"   • <b>{display_symbol(r['symbol'])}</b>: {r['qty']} shares × {rupees(r['price'])} = {rupees(r['cost'])}"
                         f" · {r['sector']}" + (" (you own it)" if r["held"] else ""))
        if b["low"]["stocks"]:
            lines.append(f"   <b>Low-price stocks (under ₹{longterm.LOW_PRICE}): {rupees(b['low']['amount'])}</b>, a small risky part")
            for r in b["low"]["stocks"]:
                lines.append(f"   • <b>{display_symbol(r['symbol'])}</b>: {r['qty']} shares × {rupees(r['price'])} = {rupees(r['cost'])}"
                             f" · {r['sector']}" + (" (you own it)" if r["held"] else ""))
        lines += ["", f"<b>3. Trading money: {rupees(b['trade_amount'])} ({tw * 100:.0f}%)</b>",
                  "   Only for 🎯 Buy now? trades, with a stop loss on every trade (saved as your trading money, so "
                  "Buy now? sizes trades from it; change with /capital)."]
        if b["sip"]:
            lines += ["", f"<b>Monthly SIP {rupees(monthly)}</b>: {rupees(b['sip']['index'])} into the index fund, "
                          f"{rupees(b['sip']['stocks'])} into the stock with the smallest share that month"]
        lines += ["", "<b>How to do it</b>",
                  "• Buy over 2–3 months (a third each month), not all on one day.",
                  "• Hold stocks a year or more: lower tax (12.5% instead of 20%).",
                  "• Each month the bot checks it and tells you if a stock should be swapped (/rebalance).",
                  "<i>Ideas, not guarantees. Stocks can fall; the index part keeps the ride smoother.</i>"]
        self.store.settings["capital"] = round(capital * tw)
        self.store.data["lt_plan"] = {"day": datetime.now(IST).strftime("%Y-%m-%d"), "risk": risk, "capital": capital,
                                      "stocks": [r["symbol"] for r in b["stocks"]]}
        self.store.save()
        await self.send(chat_id, "\n".join(lines),
                        buttons=[[("🎮 Try it in practice first", "/practice"), ("🌱 Why these?", "/longterm")]])

    async def c_vsnifty(self, chat_id, args):
        from . import journey, longterm, pool
        for s in list(self.store.holdings):
            await self.engine.get(s)
        j = journey.build(self.store, self.engine.quotes)
        t = j["totals"]
        nd = await pool.daily(self.engine.source, "^NSEI")
        r = longterm.vs_nifty(j.get("flows") or [], j.get("flows_today"), t["value_now"], nd)
        if not r:
            return await self.send(chat_id, "🆚 I need buy dates for all your stocks to compare fairly. "
                                            "Send your broker's tradebook file, or set dates with <code>/buydate INFY 2024-03-15</code>.")
        diff = r["you"] - r["nifty"]
        lines = [f"<b>🆚 You vs the Nifty</b> (since {datetime.strptime(r['since'], '%Y-%m-%d').strftime('%b %Y')})",
                 f"Your yearly return: <b>{r['you']:+.1f}%</b>",
                 f"Same money in the Nifty on the same days: <b>{r['nifty']:+.1f}%</b>",
                 f"Your stocks are worth {rupees(r['value'])}; in the Nifty it would be {rupees(r['nifty_value'])}.", ""]
        if diff >= 2:
            lines.append(f"✅ You're beating the Nifty by {diff:.1f}% a year. Keep the winners, keep spreading out.")
        elif diff > -2:
            lines.append("➖ About the same as the Nifty. A Nifty index fund would give this with less work and risk.")
        else:
            lines.append(f"⚠️ You're behind the Nifty by {-diff:.1f}% a year. Putting more into a Nifty index fund and "
                         "fewer, stronger stocks usually helps. See /doctor.")
        lines.append("<i>Dividends are not included on either side.</i>")
        await self.send(chat_id, "\n".join(lines), buttons=[[("🩺 Check-up", "/doctor"), ("🏗 Build portfolio", "/build")]])

    async def c_rebalance(self, chat_id, args):
        st = self.store.settings
        if args and args[0].lower() in ("on", "off"):
            st["rebalance"] = args[0].lower()
            self.store.save()
        on = st.get("rebalance", "on") != "off"
        await self.send(chat_id, f"🔁 Monthly rebalance check is <b>{'on' if on else 'off'}</b>. "
                                 "On the first trading day of each month at 9:30 AM it checks your portfolio and tells you "
                                 "what to trim, swap or add.", buttons=[[("Turn off" if on else "Turn on",
                                                                         "/rebalance off" if on else "/rebalance on"),
                                                                        ("🩺 Check now", "/doctor")]])

    async def rebalance_job(self, sent: set):
        """First trading day of the month, 9:30 AM: the check-up, only if something should change."""
        now = datetime.now(IST)
        if now.weekday() >= 5 or now.day > 7 or not (now.hour == 9 and 30 <= now.minute < 45):
            return
        if not self.store.holdings or self.store.settings.get("rebalance", "on") == "off":
            return
        month = now.strftime("%Y-%m")
        key = f"{self.store.uid} {month} rebalance"
        if key in sent or self.store.data.get("rebalance_sent") == month:
            return
        sent.add(key)
        if not self.market_traded_today():
            return
        self.store.data["rebalance_sent"] = month
        d = await self.doctor_report()
        acts = [a for a in d.get("actions", []) if a["do"] != "keep"]
        if not acts:
            return await self.send(self.store.chat_id, f"🔁 Monthly check: your portfolio looks fine ({d['score']}/100). Nothing to change.")
        await self.send(self.store.chat_id, f"<b>🔁 Monthly rebalance check: {d['score']}/100</b>\n"
                                            + "\n".join(f"• {a['text']}" for a in acts[:5]),
                        buttons=[[("🩺 Full check-up", "/doctor"), ("🌱 Long-term picks", "/longterm")]])

    # ---------- long-term habits: monthly to-do, goal, March tax-free booking, picks record ----------
    def _risk(self) -> str:
        d = self.store.data
        return (d.get("goal") or {}).get("risk") or (d.get("lt_plan") or {}).get("risk") or "balanced"

    async def _values(self, extra=()) -> tuple[dict, dict]:
        values, prices = {}, {}
        for s in list(self.store.holdings) + list(extra):
            q = await self.engine.get(s)
            if q and q.price:
                prices[s] = q.price
                if s in self.store.holdings:
                    values[s] = self.store.holdings[s]["qty"] * q.price
        return values, prices

    async def todo_now(self, make: bool = True) -> dict | None:
        """This month's buys. Made once a month from the monthly amount (goal SIP or set by hand)."""
        from . import longterm, plan
        d = self.store.data
        amt = float(self.store.settings.get("monthly") or 0)
        month = plan.month_now()
        cur = d.get("todo")
        if cur and cur.get("month") == month and cur.get("amount") == amt:
            return cur
        if not make or amt < 1000:
            return cur if cur and cur.get("month") == month else None
        rk = await self._lt_ranks()
        plan_stocks = (d.get("lt_plan") or {}).get("stocks") or []
        cands = [longterm.INDEX_ETF] + plan_stocks + ([r["symbol"] for r in longterm.select(rk, 12)] if rk else [])
        values, prices = await self._values(cands)
        items = plan.monthly_todo(amt, self._risk(), values, prices, plan_stocks, rk)
        d["todo"] = {"month": month, "amount": amt, "items": items}
        self.store.save()
        return d["todo"]

    def todo_text(self, t: dict) -> str:
        done = sum(1 for i in t["items"] if i["done"])
        lines = [f"<b>🗓 This month's to-do: {rupees(t['amount'])}</b> ({done} of {len(t['items'])} done)"]
        for n, i in enumerate(t["items"], 1):
            lines.append(f"{'✅' if i['done'] else '⬜'} {n}. Buy <b>{i['label']}</b>: "
                         + (f"{i['qty']} × {rupees(i['price'])} = {rupees(i['amount'])}" if i.get("qty") else rupees(i["amount"]))
                         + f"\n     <i>{i['why']}</i>")
        lines.append("\nBuy on the same day each month. Tap ✅ when done (the buy is added to your portfolio).")
        return "\n".join(lines)

    async def c_todo(self, chat_id, args):
        from . import intent
        nums = intent._numbers(intent._clean(" ".join(args))) if args else []
        if args and args[0].lower() == "done" and len(args) > 1 and args[1].isdigit():
            return await self.todo_done(chat_id, int(args[1]) - 1)
        if nums:
            self.store.settings["monthly"] = float(nums[0])
            self.store.save()
        t = await self.todo_now()
        if not t:
            return await self.send(chat_id, "<b>🗓 Monthly to-do</b>\nHow much do you invest each month? Type it like "
                                            "<code>monthly 10000</code>, or set a goal and I'll work it out: <code>goal 2000000 10 years</code>")
        btns = [[(f"✅ Done: {i['label']}", f"/todo done {n}")] for n, i in enumerate(t["items"], 1) if not i["done"]]
        await self.send(chat_id, self.todo_text(t), buttons=btns or None)

    async def todo_done(self, chat_id, i: int):
        t = await self.todo_now(make=False)
        if not t or not (0 <= i < len(t["items"])) or t["items"][i]["done"]:
            return await self.c_todo(chat_id, [])
        it = t["items"][i]
        it["done"] = True
        if it.get("qty") and it.get("price"):
            self.store.buy(it["symbol"], it["qty"], it["price"], datetime.now(IST).strftime("%Y-%m-%d"))
        self.store.save()
        await self.send(chat_id, f"✅ Added {it.get('qty') or ''} {it['label']} to your portfolio.\n\n" + self.todo_text(t))

    async def c_goal(self, chat_id, args):
        from . import intent, plan
        t = intent._clean(" ".join(args))
        nums = [float(x) for x in intent._numbers(t)]
        g = self.store.data.get("goal")
        if len(nums) >= 2:
            risk = next((r for r in plan.RETURNS if r in t), self._risk())
            g = {"amount": nums[0], "years": nums[1], "risk": risk, "set": datetime.now(IST).strftime("%Y-%m-%d")}
            self.store.data["goal"] = g
        if not g:
            return await self.send(chat_id, "<b>🎯 Goal planner</b>\nTell me how much and in how many years, like "
                                            "<code>goal 2000000 10 years</code> (₹20 lakh in 10 years). Add safe or aggressive if you like.")
        values, _ = await self._values()
        gp = plan.goal_plan(g["amount"], g["years"], sum(values.values()), g["risk"], float(self.store.settings.get("monthly") or 0))
        if len(nums) >= 2 and gp["sip_needed"]:
            self.store.settings["monthly"] = gp["sip_needed"]
        self.store.save()
        bar = "🟩" * round(gp["progress"] * 10) + "⬜" * (10 - round(gp["progress"] * 10))
        big = (lambda x: f"₹{x / 1e7:g} crore" if x >= 1e7 else f"₹{x / 1e5:g} lakh" if x >= 1e5 else rupees(x))
        lines = [f"<b>🎯 Goal: {big(round(g['amount'], -3))} in {g['years']:g} years</b> ({g['risk']}, about {gp['rate'] * 100:.0f}% a year)",
                 f"{bar} {gp['progress'] * 100:.0f}%  (you have {rupees(gp['now'])})", "",
                 f"👉 Invest <b>{rupees(gp['sip_needed'])} a month</b> to get there." if gp["sip_needed"] else
                 "👉 What you have should get there by itself. Keep holding!",
                 "That amount is now your monthly to-do."]
        await self.send(chat_id, "\n".join(lines), buttons=[[("🗓 This month's to-do", "/todo")]])

    async def harvest_now(self):
        from . import plan
        values, prices = await self._values()
        return plan.harvest(self.store.holdings, self.store.lots, prices, self.store.data.get("trades", []))

    def harvest_text(self, h: dict) -> str:
        lines = [f"<b>🧾 Book tax-free profit (FY {h['fy']})</b>",
                 f"Long-term profit up to ₹1.25 lakh a year is tax-free. You can still book {rupees(h['room'])} this year.",
                 "Sell these, and buy the same shares back the next day:"]
        lines += [f"• {i['label']}: sell {i['qty']:g} at about {rupees(i['price'])} (profit {rupees(i['gain'])})" for i in h["sells"]]
        lines.append(f"\nThis books {rupees(h['booked'])} profit tax-free and saves about {rupees(h['saves'])} tax later. "
                     "You keep the same shares. Best done in March, before the year ends on 31 March.")
        return "\n".join(lines)

    async def c_harvest(self, chat_id, args):
        h = await self.harvest_now()
        if not h:
            return await self.send(chat_id, "🧾 Nothing to book right now: no shares held over a year with a profit, "
                                            "or this year's tax-free ₹1.25 lakh is already used.")
        await self.send(chat_id, self.harvest_text(h))

    async def habits_job(self, sent: set):
        """1st trading day of the month: the to-do. 10 March: the tax-free booking reminder."""
        from . import plan
        now = datetime.now(IST)
        if now.weekday() >= 5 or not (now.hour == 9 and 35 <= now.minute < 50):
            return
        uid, month = self.store.uid, now.strftime("%Y-%m")
        d = self.store.data
        if now.day <= 7 and self.store.settings.get("monthly") and d.get("todo_sent") != month and f"{uid} {month} todo" not in sent:
            sent.add(f"{uid} {month} todo")
            if self.market_traded_today():
                d["todo_sent"] = month
                t = await self.todo_now()
                if t and t["items"]:
                    await self.send(self.store.chat_id, self.todo_text(t), buttons=[[("🗓 Open to-do", "/todo")]])
        if plan.is_march() and now.day >= 10 and d.get("harvest_sent") != now.year and f"{uid} harvest" not in sent:
            sent.add(f"{uid} harvest")
            d["harvest_sent"] = now.year
            self.store.save()
            h = await self.harvest_now()
            if h:
                await self.send(self.store.chat_id, self.harvest_text(h))

    async def lt_track_job(self):
        """Once a month: save the long-term picks and the Nifty, to show later how they really did."""
        from . import longterm, plan, pool
        month = plan.month_now()
        track = self.store.root.setdefault("lt_track", [])
        if any(t["month"] == month for t in track) or not longterm.ranks():
            return
        try:
            nd = await pool.daily(self.engine.source, "^NSEI")
            nifty = nd[-1][1] if nd else None
        except Exception:  # noqa: BLE001
            nifty = None
        if plan.track_add(track, month, longterm.select(longterm.ranks(), 12), nifty):
            self.store.save()

    async def practice_job(self, sent: set):
        """Pretend buys of the morning picks at about 9:20, and pretend sells during the day."""
        pr = (self.store.data.get("practice") or {})
        if not pr.get("on"):
            return
        now = datetime.now(IST)
        if now.weekday() >= 5 or not (9 * 60 + 20 <= now.hour * 60 + now.minute <= 15 * 60 + 25):
            return
        slot = f"{now.hour}:{now.minute // 30}"
        key = f"{self.store.uid} {now:%Y-%m-%d} practice {slot}"
        if key in sent:
            return
        sent.add(key)
        await self.engine.get("^NSEI")
        if not self.market_traded_today():
            return
        msgs = []
        prices = await self._prices(list(pr.get("open", {})))
        for sym, reason in tracker.exits(pr, prices):
            c = tracker.sell(pr, sym, prices[sym], reason, self._fees(False))
            if c:
                msgs.append(f"{'🟢' if c['pnl'] > 0 else '🔴'} Sold {display_symbol(sym)} at {rupees(c['sell'])} ({reason}): "
                            f"{'+' if c['pnl'] >= 0 else '−'}{rupees(abs(c['pnl']))}")
        bkey = f"{now:%Y-%m-%d}"
        if pr.get("bought_day") != bkey:
            pr["bought_day"] = bkey
            try:
                tf = await self.trade_ideas()
            except Exception:  # noqa: BLE001
                log.exception("practice trade ideas")
                tf = {"ideas": []}
            if not tf.get("ideas"):
                msgs.append("🎯 No trade today: no stock passed every check, so nothing was bought.")
            for idea in tf.get("ideas", []):
                q = await self.engine.get(idea["symbol"])
                if not q or not q.price:
                    continue
                p = idea["plan"]
                base = p["entry"] or q.price             # plan levels as % of the plan's price, applied to today's price
                stop = q.price * p["stop"] / base
                target = q.price * p["target"] / base
                t = tracker.buy(pr, idea["symbol"], q.price, stop, target, self._fees(True))
                if t:
                    msgs.append(f"🛒 Bought {t['qty']} {display_symbol(idea['symbol'])} at {rupees(t['price'])} "
                                f"(stop {rupees(t['stop'])}, sell at {rupees(t['target'])})")
        self.store.save()
        if msgs:
            await self.send(self.store.chat_id, "<b>🎮 Practice trades</b> (pretend money)\n" + "\n".join(msgs),
                            buttons=[[("🎮 See practice account", "/practice")]])

    # ---------- market crash alert ----------
    CRASH_LEVELS = (-2.0, -3.5, -5.0)

    async def crash_job(self, sent: set):
        now = datetime.now(IST)
        if now.weekday() >= 5 or not (9 * 60 + 20 <= now.hour * 60 + now.minute <= 15 * 60 + 30) or not self.store.holdings:
            return
        if self.store.settings.get("crash", "on") == "off":
            return
        n = await self.engine.get("^NSEI")
        if not n or not self.market_traded_today() or n.change_pct > self.CRASH_LEVELS[0]:
            return
        lvl = min(x for x in self.CRASH_LEVELS if n.change_pct <= x)
        key = f"{self.store.uid} {now:%Y-%m-%d} crash {lvl}"
        if key in sent or self.store.data.get("crash_sent") == key:
            return
        sent.add(key)
        self.store.data["crash_sent"] = key
        rows = portfolio_summary(self.store, self.engine.quotes)
        hit = sorted([r for r in rows["rows"] if r["ltp"] and r["day_pct"] < 0], key=lambda r: r["day_pct"])[:4]
        lines = [f"<b>🚨 Market falling: Nifty {n.change_pct:+.1f}% today</b> ({n.price:,.0f})"]
        dc = rows.get("day_change") or 0
        lines.append(f"Your stocks today: {'−' if dc < 0 else '+'}{rupees(abs(dc))} ({rows.get('day_pct', 0):+.1f}%)")
        if hit:
            lines.append("Hit hardest: " + ", ".join(f"{display_symbol(r['symbol'])} {r['day_pct']:+.1f}%" for r in hit))
        near = []
        for sym, p in (self.store.data.get("plans") or {}).items():
            q = self.engine.quotes.get(sym)
            if p.get("sl") and q and q.price and q.price <= p["sl"] * 1.03:
                near.append(f"{display_symbol(sym)} {rupees(q.price)} (stop {rupees(p['sl'])})")
        if near:
            lines.append("🛑 Close to your stop loss: " + ", ".join(near))
        lines.append("\n👉 <b>Don't panic-sell.</b> When the whole market falls, good stocks fall too and often come back. "
                     "Sell only if a stop loss you set is hit, or the reason you bought has changed.")
        await self.send(self.store.chat_id, "\n".join(lines),
                        buttons=[[("💡 Advice on my stocks", "/advice"), ("🛑 Stop losses", "/plans")]])

    async def c_crashalert(self, chat_id, args):
        if args and args[0].lower() in ("on", "off"):
            self.store.settings["crash"] = args[0].lower()
            self.store.save()
        st = self.store.settings.get("crash", "on")
        await self.send(chat_id, f"🚨 Market crash alert is <b>{st}</b>. When on, you get one message if the Nifty falls "
                                 "2%, 3.5% or 5% in a day, with your hardest-hit stocks and stop losses close by.\n"
                                 "<code>/crashalert on</code> · <code>/crashalert off</code>")

    # ---------- download your data ----------
    def export_xlsx(self) -> bytes:
        from . import export
        return export.xlsx(self.store, self.engine.quotes)

    async def c_export(self, chat_id, args):
        for sym in self.store.holdings:
            await self.engine.get(sym)
        body = self.export_xlsx()
        name = f"stockpulse-{datetime.now(IST):%Y-%m-%d}.xlsx"
        cap = _captured(chat_id)
        if cap is not None:
            cap[1].append({"text": "📥 Your StockPulse data in Excel: holdings, buy lots, sells, stop losses, advice log and practice trades.",
                           "link": "/api/export.xlsx", "link_text": "Download Excel"})
            return
        files = {"document": (name, body, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        data = {"chat_id": str(chat_id), "caption": "📥 Your StockPulse data: holdings, buy lots, sells, stop losses, "
                                                    "advice log and practice trades. Keep it as your own backup."}
        try:
            await self.client.post(f"{self.api}/sendDocument", data=data, files=files)
        except Exception as e:  # noqa: BLE001
            log.warning("export failed: %s", e)
            await self.send(chat_id, "Couldn't send the file right now. Try again in a minute.")

    ADVICE_SLOTS = ("10:30", "12:30", "14:30")

    @staticmethod
    def _chart_note(a: dict) -> str:
        ch = a.get("chart")
        if not ch or not ch.get("checks"):
            return ""
        x = next((c for c in ch["checks"] if not c["ok"]), ch["checks"][0])
        return "\n📚 " + ("✅ " if x["ok"] else "⚠️ ") + html.escape(x["text"], quote=False)

    async def advice_updates(self, sent: set):
        """Three times a trading day: re-check every stock you hold and tell you when the advice changes
        (a sell is only suggested when it's a real profit after charges and tax)."""
        now = datetime.now(IST)
        if now.weekday() >= 5 or not self.store.holdings or self.store.settings.get("advice_updates", "on") == "off":
            return
        slot = next((sl for sl in self.ADVICE_SLOTS
                     if 0 <= (now - now.replace(hour=int(sl[:2]), minute=int(sl[3:]), second=0, microsecond=0)).total_seconds() < 600),
                    None)
        key = f"{self.store.uid} {now:%Y-%m-%d} advice {slot}"
        if not slot or key in sent:
            return
        sent.add(key)
        if not self.market_traded_today():
            return
        state = self.store.data.setdefault("advice_state", {})
        msgs, btns = [], []
        for sym in list(self.store.holdings):
            q = await self.engine.get(sym)
            if not q:
                continue
            try:
                a = await analyse(self.engine.source, q, self.store.holdings.get(sym))
            except Exception:  # noqa: BLE001
                continue
            chk = await self.sell_check(sym, q.price)
            label, todo = self.holder_action(a, chk, q.price)
            self._log_advice(sym, label, q.price, a)
            before = state.get(sym)
            state[sym] = label
            if before and before != label:
                why = [w for w in a.get("why", [])[:-1] if not w.endswith(": 0")][:3]
                msgs.append(f"<b>{display_symbol(sym)}</b> {rupees(q.price)}: {html.escape(before)} → <b>{html.escape(label)}</b>\n"
                            f"👉 {html.escape(todo)}" + ("\n<i>" + html.escape("; ".join(why)) + "</i>" if why else "")
                            + self._chart_note(a))
                row = [(f"💡 {display_symbol(sym)}"[:20], f"/advice {sym}")]
                row.append(("✅ I sold", f"/asksell {sym}") if "SELL" in label else ("🛑 Stop loss", f"/setlevel sl {sym}"))
                btns.append(row)
        self.store.save()
        if msgs:
            await self.send(self.store.chat_id, "<b>🔔 Advice update</b>\n\n" + "\n\n".join(msgs)
                            + "\n\n<i>Sell is only suggested when you'd make a real profit after charges and tax. "
                              "Turn these off with /adviceupdates off</i>", buttons=btns[:8] or None)

    async def c_adviceupdates(self, chat_id, args):
        if args and args[0].lower() in ("on", "off"):
            self.store.settings["advice_updates"] = args[0].lower()
            self.store.save()
        st = self.store.settings.get("advice_updates", "on")
        await self.send(chat_id, f"🔔 Advice updates are <b>{st}</b>. When on, I re-check your stocks at "
                                 "10:30 AM, 12:30 PM and 2:30 PM and message you only if the advice changes.\n"
                                 "<code>/adviceupdates on</code> · <code>/adviceupdates off</code>")

    # ---------- morning picks ----------
    def _picks_log(self) -> dict:
        owners = self.owners()
        if not owners:
            return {}
        u = self.store.root["users"].setdefault(str(owners[0]), {})
        return u.setdefault("picks_log", {})

    def _universe_extra(self) -> list[str]:
        out = set()
        for u in self.store.root["users"].values():
            out |= set(u.get("holdings", {})) | set(u.get("watchlist", []))
        return sorted(x for x in out if not x.startswith("^"))

    @staticmethod
    def _pick_chart_line(w: dict, p: dict) -> str:
        cc = w.get("chart")
        if not cc:
            return ""
        bits = [f"{cc['trend']} trend"]
        if cc.get("resistance"):
            room = (cc["resistance"] / w["price"] - 1) * 100
            bits.append(f"resistance {rupees(cc['resistance'])} ({room:+.1f}%)"
                        + (", little room" if room < 3 else "")
                        + (", before the top of the range" if cc["resistance"] < p["hi"] else ""))
        if cc.get("support"):
            bits.append(f"support {rupees(cc['support'])}")
        return "\n    📚 Chart: " + ", ".join(bits)

    # ---------- "Buy now?" trade finder ----------
    async def trade_ideas(self) -> dict:
        from . import picks, tradefinder
        syms = list(dict.fromkeys(picks.UNIVERSE + self._universe_extra()
                                  + [s for s in self.store.watchlist if s.endswith((".NS", ".BO"))]))
        held = set(self.store.holdings)
        tf = await tradefinder.find(self.engine.source, self.engine.get, syms, held)
        for idea in tf["ideas"]:                    # every idea goes on the scorecard
            try:
                tracker.log_advice(self.store.data, idea["symbol"], "BUY", idea["plan"]["entry"],
                                   rng=(idea["plan"]["stop"], idea["plan"]["target"]))
            except Exception:  # noqa: BLE001
                log.exception("log trade idea")
        return tf

    def trade_lines(self, tf: dict, full: bool = True) -> tuple[list[str], list]:
        lines, btns = [], []
        from . import tradefinder
        mk, fr = tf.get("market"), tf.get("fear")
        if mk and full:
            lines.append(f"Market (Nifty 50): {mk['word']}, {mk['r20']:+.1f}% in a month")
        if fr and full:
            lines.append(f"Market fear (India VIX {fr['vix']:.1f}): {fr['word']}"
                         + (" → at most 1 trade, half size" if fr["high"] else ""))
        cap = float(self.store.settings.get("capital") or 100000)
        nervous = bool(fr and fr.get("high"))
        if not tf["ideas"]:
            lines.append(f"\n⏸ <b>No trade today.</b> {tf.get('why_none') or ''}")
            if full and tf.get("rejected"):
                lines.append("Closest ones and why they were skipped:")
                for r in tf["rejected"][:4]:
                    lines.append(f"• {display_symbol(r['symbol'])}: {r['why']}")
            return lines, btns
        for i, idea in enumerate(tf["ideas"], 1):
            p, sym = idea["plan"], idea["symbol"]
            lines.append(f"\n{i}. <b>{display_symbol(sym)}</b>" + (" (you own it)" if idea["held"] else "")
                         + f"\n   🛒 Buy near {rupees(p['entry'])}"
                         + f"\n   🛑 Stop loss {rupees(p['stop'])} (−{p['risk_pct']:.1f}%)"
                         + f"\n   🎯 Target {rupees(p['target'])} (+{p['reward_pct']:.1f}%) · reward {p['rr']:.1f}× the risk"
                         + self._size_line(tradefinder.size(p["entry"], p["stop"], cap, nervous))
                         + ("\n   ⏱ Usually within 2 weeks; if neither is hit by then, review it" if full else ""))
            if full:
                lines.append(f"   ✅ Agree: {', '.join(idea['pro'])}"
                             + (f"\n   ⚠️ Against: {', '.join(idea['con'])}" if idea["con"] else ""))
                if idea.get("hit") is not None:
                    lines.append(f"   📊 Past setups like this hit the target first {idea['hit'] * 100:.0f}% of the time")
            btns.append([(f"🛑 Plan {display_symbol(sym)}"[:24], f"/stoploss {sym} {p['stop']:.2f}"),
                         (f"🎯 Target {rupees(p['target'])}"[:24], f"/target {sym} {p['target']:.2f}"),
                         ("💡 Why", f"why:{sym}")])
        return lines, btns

    def _size_line(self, sz) -> str:
        if not sz:
            return ""
        if not sz["qty"]:
            return "\n   💼 Too costly for a 1% risk with your trading money"
        own = "" if self.store.settings.get("capital") else " (for ₹1 lakh; set yours with /capital)"
        return (f"\n   💼 Buy <b>{sz['qty']} shares</b> ({rupees(sz['cost'])}){own}: if the stop loss hits you lose about "
                f"{rupees(sz['loss_at_stop'])}" + (" (half size: nervous market)" if sz.get("nervous") else ""))

    async def c_capital(self, chat_id, args):
        st = self.store.settings
        if args:
            try:
                amt = float(args[0].replace(",", "").replace("₹", "").lower().replace("k", "e3").replace("l", "e5"))
            except ValueError:
                amt = 0
            if amt < 1000:
                return await self.send(chat_id, "Send an amount, like <code>/capital 200000</code> or <code>/capital 2l</code>.")
            st["capital"] = round(amt)
            self.store.save()
            return await self.send(chat_id, f"💼 Trading money set to {rupees(amt)}. \"Buy now?\" will size each trade so that "
                                            f"a stop loss costs about {rupees(amt * 0.01)} (1%), and never puts more than "
                                            f"{rupees(amt * 0.2)} (20%) in one stock.",
                                   buttons=[[("🎯 Buy now?", "/buynow")]])
        cur = st.get("capital")
        await self.send(chat_id, "<b>💼 Your trading money</b>\n"
                                 + (f"Now: {rupees(cur)}\n" if cur else "Not set yet (sizes are shown for ₹1 lakh).\n")
                                 + "\nThe money you're happy to use for short trades. Each trade is sized so that hitting "
                                   "the stop loss costs about 1% of it, so a few losses in a row never hurt much.\n\n"
                                   "Send like this: <code>/capital 200000</code> (or <code>/capital 2l</code>)")

    async def c_backtest(self, chat_id, args):
        from . import backtest, picks
        if not backtest.report():
            await self.send(chat_id, "🧪 Replaying the last 2 years… about a minute.")
        rep = await backtest.ensure(self.engine.source, list(dict.fromkeys(picks.UNIVERSE + self._universe_extra())))
        if not rep:
            return await self.send(chat_id, "Not enough price history to run the backtest right now. Try again later.")
        await self.send(chat_id, self.backtest_text(rep), buttons=[[("🎯 Buy now?", "/buynow"), ("🤖 AI models", "/aimodels")]])

    @staticmethod
    def backtest_text(rep: dict) -> str:
        v = rep["variants"]
        names = {"basic": "Basic rules only", "market": "+ skip falling markets", "market+strength": "+ only strong stocks",
                 "market+fear": "+ skip nervous days", "market+strength+fear": "+ strong stocks + skip nervous days",
                 "any stock, any day": "Buying any stock on any day (for comparison)"}

        def row(k):
            x = v[k]
            if not x["trades"]:
                return f"{names[k]}: no trades"
            return (f"{names[k]}: {x['trades']} trades · {x['win'] * 100:.0f}% made money · "
                    f"{x['avg'] * 100:+.2f}% per trade after charges · worst run {x['worst_streak']} losses")
        ch = v[rep["chosen"]]
        lines = ["<b>🧪 Backtest: \"Buy now?\" on the last 2 years</b>",
                 f"<i>Replayed day by day on {rep['stocks']} stocks, {datetime.strptime(rep['from'], '%Y-%m-%d').strftime('%b %Y')} "
                 f"to {datetime.strptime(rep['to'], '%Y-%m-%d').strftime('%b %Y')}, as if the bot was running then. Each trade: "
                 "stop loss about 2 normal days' moves below, target 2× as far above, closed after 10 trading days.</i>",
                 "", f"<b>Rules in use now: {names[rep['chosen']].lstrip('+ ')}</b>"]
        if ch["trades"]:
            lines += [f"• {ch['trades']} trades, <b>{ch['win'] * 100:.0f}% made money</b>",
                      f"• Hit the target {ch['target'] * 100:.0f}% · hit the stop {ch['stop'] * 100:.0f}% · rest closed after 10 days",
                      f"• <b>{ch['avg'] * 100:+.2f}% per trade</b> on average after charges "
                      f"(money made ÷ money lost: {ch['pf']:.2f})",
                      f"• Worst losing run: {ch['worst_streak']} trades in a row"]
        lines += ["", "<b>Each rule tested</b>"] + [row(k) for k in v]
        r = rep["rules"]
        on = [n for n, k in (("skip falling markets", "market"), ("only strong stocks", "strength"),
                             ("skip nervous days", "fear")) if r.get(k)]
        off = [n for n, k in (("only strong stocks", "strength"), ("skip nervous days", "fear")) if not r.get(k)]
        lines.append("\n✅ Switched on because they helped: " + (", ".join(on) or "none"))
        if off:
            lines.append("⏸ Left off because they didn't help: " + ", ".join(off) + (
                "" if rep.get("have_fear") or "skip nervous days" not in off else " (no India VIX data)"))
        good = ch["trades"] >= 30 and ch["avg"] > 0 and ch["pf"] > 1.1
        lines.append("\n" + ("👍 The rules made money in the replay. Past results don't promise future ones."
                              if good else
                              "⚠️ The rules did not clearly make money in the replay, so treat ideas with extra care. "
                              "The live version also checks news, analysts and company numbers, which can't be replayed."))
        lines.append("<i>Re-run every morning with the newest prices.</i>")
        return "\n".join(lines)

    async def c_buynow(self, chat_id, args):
        from . import tradefinder
        if args:
            sym, q = await self._resolve(chat_id, args)
            if not q:
                return
            from . import analysis
            a = await analysis.analyse(self.engine.source, q, self.store.holdings.get(sym))
            pro, con = tradefinder.agreement(a)
            ch = a.get("chart") or {}
            pl = tradefinder.plan(q.price, ch, a.get("setup"), 0.02)
            lines = [f"<b>🎯 Buy {display_symbol(sym)} now?</b> {rupees(q.price)}"]
            ok = (a["verdict"] == "BUY" and len(pro) >= 3 and len(con) <= 1 and pl and not pl.get("rejected"))
            if a.get("gate"):
                lines.append("⏸ <b>Wait.</b> " + a["gate"])
            elif ok:
                lines.append(f"✅ <b>Yes, signals agree.</b>\n🛒 Buy near {rupees(pl['entry'])}\n"
                             f"🛑 Stop loss {rupees(pl['stop'])} (−{pl['risk_pct']:.1f}%)\n"
                             f"🎯 Target {rupees(pl['target'])} (+{pl['reward_pct']:.1f}%), reward {pl['rr']:.1f}× the risk"
                             + self._size_line(tradefinder.size(pl["entry"], pl["stop"],
                                                                float(self.store.settings.get("capital") or 100000),
                                                                bool((a.get("fear") or {}).get("high")))).replace("\n   ", "\n"))
            else:
                why = (pl or {}).get("rejected") or (f"only {len(pro)} signals for it and {len(con)} against"
                                                     if len(pro) < 3 or len(con) > 1 else f"advice is {a['verdict']}")
                lines.append(f"⏸ <b>Not now.</b> {why}.")
            lines.append(f"For: {', '.join(pro) or 'none'}" + (f"\nAgainst: {', '.join(con)}" if con else ""))
            btns = [[("💡 Full reasons", f"why:{sym}"), ("🔔 Watch", f"/watch {sym}")]]
            if ok:
                btns.insert(0, [(f"🛑 Stop {rupees(pl['stop'])}", f"/stoploss {sym} {pl['stop']:.2f}"),
                                (f"🎯 Target {rupees(pl['target'])}", f"/target {sym} {pl['target']:.2f}")])
            return await self.send(chat_id, "\n".join(lines), buttons=btns)
        note = await self.send(chat_id, "🎯 Checking about 90 stocks: chart, trade-setup model, market, sector, news, "
                                        "company numbers and results dates… this can take a minute.")
        tf = await self.trade_ideas()
        self.store.save()
        lines, btns = self.trade_lines(tf)
        head = [f"<b>🎯 Buy now?</b> · {datetime.now(IST).strftime('%a %d %b, %I:%M %p')}",
                f"<i>Checked {tf['checked']} stocks. A trade is shown only when the signals agree and the "
                "target is at least 2× as far as the stop loss.</i>"]
        if note:
            await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
        foot = ["\n<i>Ideas, not guarantees: always place the stop loss. Check one stock: /buynow TCS</i>"]
        btns.append([("🎮 Practice with pretend money", "/practice"), ("📊 Scorecard", "/scorecard")])
        await self.send(chat_id, "\n".join(head + lines + foot), buttons=btns[:8])

    def learn_weights(self):
        """Signals that were right more often on the scorecard count a bit more (0.5× to 1.5×)."""
        from . import analysis
        entries = [e for u in self.store.root["users"].values() for e in u.get("advice_log", [])]
        w = tracker.signal_weights(entries)
        if w:
            self.store.root["signal_weights"] = w
            analysis.WEIGHTS.clear()
            analysis.WEIGHTS.update(w)

    async def picks_text(self, uid=None) -> tuple[str, list]:
        from . import picks
        pk = await picks.compute(self.engine.source, self._universe_extra())
        log_ = self._picks_log()
        hist_days = sorted(log_)
        lines = [f"<b>🌅 Morning picks</b> · {datetime.now(IST).strftime('%a %d %b')}",
                 f"<i>Checked {pk['checked']} stocks. {pk['strong']} were strong for the last 5 trading days "
                 f"(Nifty {pk['nifty_r5'] * 100:+.1f}% in that time).</i>"]
        btns = []
        if pk["buys"]:
            lines.append("\n<b>🟢 Worth a look to buy</b>")
            for i, w in enumerate(pk["buys"], 1):
                sym = w["symbol"]
                p = picks.plan(w)
                streak = sum(1 for d in hist_days[-5:] if any(x[0] == sym for x in log_.get(d, [])))
                ai = w.get("ai")
                ai_txt = ""
                if ai and ai.get("calib_up") is not None:
                    ai_txt = (f"\n    🤖 AI team: {round(ai['calib_up'] * 100)}% chance higher in 5 days"
                              + ("" if ai["weight"] > 0 else " (for information only)"))
                lines.append(f"{i}. <b>{display_symbol(sym)}</b> {rupees(w['price'])} · last 5 days {w['r5'] * 100:+.1f}% "
                             f"({w['up_days']} of 5 days up)"
                             + (f" · on the list {streak + 1} days" if streak else " · new today")
                             + f"\n    Next week likely {rupees(p['lo'])} to {rupees(p['hi'])} · stop loss {rupees(p['stop'])}"
                             + ai_txt
                             + self._pick_chart_line(w, p))
                btns.append([(f"💡 {display_symbol(sym)}"[:20], f"/advice {sym}"),
                             (f"🛒 Alert at {rupees(p['lo'])}", f"/buyat {sym} {p['lo']:.2f}"), ("👁 Watch", f"/watch {sym}")])
        else:
            lines.append("\nNo stock passed every 5-day check today. Waiting is a fine choice on days like this.")
        if uid is not None:
            weak = await picks.weak_holdings(self.engine.source, self.store.holdings)
            if weak:
                lines.append("\n<b>🔴 Your stocks looking weak (last 5 days)</b>")
                for w in weak[:5]:
                    h = self.store.holdings[w["symbol"]]
                    lq = self.engine.quotes.get(w["symbol"])
                    now_p = lq.price if lq else w["price"]
                    gain = (now_p / h["avg"] - 1) * 100 if h.get("avg") else 0
                    chk = await self.sell_check(w["symbol"], now_p)
                    stop_at = now_p * (0.97 if not chk or chk["profitable"] else 0.95)
                    if chk and chk["profitable"]:
                        todo = (f"👉 You're in profit: selling now books about {rupees(chk['net'])} after charges and tax. "
                                f"Or keep it with a stop loss near {rupees(now_p * 0.97)}")
                    elif chk:
                        todo = (f"👉 Selling now would be a loss of {rupees(-chk['net'])} after charges, so don't rush. "
                                f"Set a stop loss near {rupees(now_p * 0.95)}; break-even is {rupees(chk['breakeven'])}")
                    else:
                        todo = f"👉 Set a stop loss near {rupees(now_p * 0.97)}"
                    lines.append(f"• <b>{display_symbol(w['symbol'])}</b> {w['r5'] * 100:+.1f}% in 5 days, "
                                 f"{w['down_days']} of 5 days down · you're {gain:+.0f}%\n    " + todo)
                    btns.append([(f"🛑 Stop {display_symbol(w['symbol'])} at {rupees(stop_at)}"[:30],
                                  f"/stoploss {w['symbol']} {stop_at:.2f}"),
                                 ("💸 If I sell now", f"/sellnow {w['symbol']}")])
        try:
            tf = await self.trade_ideas()
            tl, tb = self.trade_lines(tf, full=False)
            lines.append("\n<b>🎯 Trade plan for today</b> (only when the signals agree)")
            lines += tl
            btns = tb + btns
        except Exception:  # noqa: BLE001
            log.exception("trade ideas in picks")
        res = await picks.results(self.engine.source, log_, picks._today())
        if res:
            lines.append(f"\n📊 Picks from {res['day']}: {res['avg'] * 100:+.1f}% on average, {res['up']} of {res['n']} up"
                         + (f" (Nifty {res['nifty'] * 100:+.1f}%)" if res.get("nifty") is not None else ""))
        lines.append("\n<i>How: only stocks up over the last 5 days, beating the Nifty, up on 3+ of the 5 days and above "
                     "their 20-day average every day, then checked by the AI team. Ideas, not advice: use a stop loss.</i>")
        btns = btns[:8]
        if uid is not None and not (self.store.data.get("practice") or {}).get("on"):
            btns.append([("🎮 Try these with pretend money", "/practice")])
        return "\n".join(lines), btns

    async def c_picks(self, chat_id, args):
        from . import picks
        if args and args[0].lower() in ("on", "off"):
            self.store.settings["picks"] = args[0].lower()
            self.store.save()
            return await self.send(chat_id, "🌅 Morning picks " + ("on: every trading day at 8:45 AM." if args[0].lower() == "on"
                                                                  else "off. Turn back on with /picks on"))
        note = None
        if picks._today_picks.get("day") != picks._today():
            note = await self.send(chat_id, "🌅 Checking about 60 stocks' last 5 days and asking the AI team… "
                                            "this can take a few minutes the first time today.")
        text, btns = await self.picks_text(uid=chat_id)
        if note:
            await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
        await self.send(chat_id, text, buttons=btns or None)

    async def picks_job(self, sent: set):
        """Work out the picks from 8:00, send them at 8:45 (market opens 9:15)."""
        from . import picks
        now = datetime.now(IST)
        if now.weekday() >= 5:
            return
        day = now.strftime("%Y-%m-%d")
        if now.hour == 8 and now.minute < 40 and f"{day} picks-compute" not in sent:
            sent.add(f"{day} picks-compute")
            try:
                pk = await picks.compute(self.engine.source, self._universe_extra())
                picks.record(self._picks_log(), pk)
                owners = self.owners()
                if owners:
                    self.store.save(str(owners[0]))
            except Exception:  # noqa: BLE001
                log.exception("morning picks")
        key = f"{self.store.uid} {day} picks"
        if (now.hour == 8 and 45 <= now.minute < 58 and key not in sent
                and self.store.settings.get("picks", "on") != "off"):
            sent.add(key)
            text, btns = await self.picks_text(uid=self.store.uid)
            await self.send(self.store.chat_id, text, buttons=btns or None)

    def advice_list_buttons(self, syms: list[str], cols: int = 2, limit: int = 16) -> list:
        """One button per stock, showing its latest advice, e.g. "🟢 INFY · BUY"."""
        labels = self.store.data.get("advice_state") or {}
        grp = self._pa_group.get(self.store.uid) or {}
        tags = {"sell": "🔴 {} · SELL", "grow": "🟢 {} · PROFIT", "loss": "🟠 {} · LOSS"}
        out = []
        for x in syms[:limit]:
            if grp.get(x) in tags:
                out.append((tags[grp[x]].format(display_symbol(x))[:30], f"/advice {x}"))
                continue
            lab = labels.get(x)
            word = ""
            if lab:
                k = tracker.kind_of(lab)
                word = {"KEEP": "WAIT"}.get(k, k)
            btn = (f"{lab.split(' ', 1)[0]} {display_symbol(x)} · {word}" if lab else f"💡 {display_symbol(x)}")
            out.append((btn[:30], f"/advice {x}"))
        return [out[i:i + cols] for i in range(0, len(out), cols)]

    def _log_advice(self, sym: str, label: str, price: float, a: dict | None = None):
        try:
            wk = ((a or {}).get("outlook") or {}).get("week")
            tracker.log_advice(self.store.data, sym, label, price, rng=wk, parts=(a or {}).get("parts"))
        except Exception:  # noqa: BLE001
            log.exception("advice log")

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
        changes = []
        last = self.store.data.setdefault("last_verdicts", {})
        groups = {"sell": [], "grow": [], "loss": [], "na": []}
        for a in results:
            sym = a["symbol"]
            q = self.engine.quotes.get(sym)
            chk = await self.sell_check(sym, q.price) if q else None
            label, _ = self.holder_action(a, chk, q.price if q else 0)
            self.store.data.setdefault("advice_state", {})[sym] = label
            if q:
                self._log_advice(sym, label, q.price, a)
            name = f"<b>{display_symbol(sym)}</b>" + (f" {rupees(q.price)}" if q else "")
            if not chk or not q:
                groups["na"].append((sym, f"• {name}: {label}"))
            elif chk["profitable"] and a["verdict"] == "SELL":
                groups["sell"].append((sym, f"• {name}: profit {rupees(chk['net'])} after charges and tax"))
            elif chk["profitable"]:
                stop, target = self.suggested_levels(a, q.price)
                more = ""
                if target:
                    more = (f"\n    could reach {rupees(target)} ({(target / q.price - 1) * 100:+.0f}%), "
                            f"about {rupees(chk['qty'] * (target - q.price))} more before tax")
                guard = f"\n    protect it: stop loss {rupees(stop)}" if stop else ""
                groups["grow"].append((sym, f"• {name}: profit now {rupees(chk['net'])}{more}{guard}"))
            else:
                weak = a["verdict"] == "SELL"
                groups["loss"].append((sym, f"• {name}: loss {rupees(-chk['net'])} if sold now · break-even "
                                            f"{rupees(chk['breakeven'])}" + (" · weak, set a stop loss" if weak else " · hold")))
            act = label.split(" ", 1)[1] if " " in label else label
            if last.get(sym) and last[sym] != act:
                changes.append(f"{display_symbol(sym)}: {last[sym]} → {act}")
            last[sym] = act
        self.store.save()
        heads = {"sell": "🔴 SELL NOW: in profit and signals are weak",
                 "grow": "🟢 IN PROFIT, BUT CAN GO HIGHER: you can sell, but holding may pay more",
                 "loss": "🟠 SELLING NOW = A LOSS: don't sell yet",
                 "na": "⚪ No price right now"}
        order = []
        for k in ("sell", "grow", "loss", "na"):
            if groups[k]:
                lines.append(f"\n<b>{heads[k]}</b> ({len(groups[k])})")
                lines += [t for _, t in groups[k]]
                order += [x for x, _ in groups[k]]
        self._pa_order[self.store.uid] = order
        self._pa_group[self.store.uid] = {x: k for k in groups for x, _ in groups[k]}
        if changes:
            lines.append("\n<b>Changed since last check:</b> " + ", ".join(changes))
        lines.append("\n<i>Profit and loss are after your broker's charges and tax. Tap a stock for its stop loss, "
                     "target and reasons. Not financial advice.</i>")
        return "\n".join(lines)

    async def c_brief(self, chat_id, args):
        await self.send(chat_id, await self.morning_brief())

    async def morning_extras(self) -> list[str]:
        """Yesterday's result, today's events, levels close by, SIPs due, tax and spread tips."""
        from . import events, sectors, signals
        now = datetime.now(IST)
        parts = []
        try:
            cl = signals.cues_line(await signals.global_cues(self.engine.source))
            fr = await signals.fear(self.engine.source)
            g = [x for x in (cl, f"😨 Market fear (India VIX {fr['vix']:.1f}): {fr['word']}" if fr else None) if x]
            if g:
                parts.append("<b>🌍 Before the market opens</b>\n" + "\n".join(g))
        except Exception:  # noqa: BLE001
            log.exception("brief global cues")
        try:
            for sym in self.store.holdings:
                await self.engine.get(sym)
            sm = portfolio_summary(self.store, self.engine.quotes)
            if sm["rows"]:
                parts.append(f"<b>📊 Last trading day</b>: {arrow(sm['day_change'])} {signed(sm['day_change'], sm['day_pct'])}"
                             f"\nValue {rupees(sm['current'])} · total profit {signed(sm['pnl'], sm['pnl_pct'])}")
        except Exception:  # noqa: BLE001
            log.exception("brief summary")
        try:
            syms = [x for x in self.store.holdings if not x.startswith("^")]
            evs = await events.many(self.engine.source, syms) if syms else {}
            today = [f"• {label}: <b>{display_symbol(sym)}</b>" for sym, ev in evs.items()
                     for t, label in events.upcoming(ev, horizon_days=1) if events.ist_date(t) == now.date()]
            if today:
                parts.append("<b>📅 Today</b>\n" + "\n".join(today))
        except Exception:  # noqa: BLE001
            log.exception("brief events")
        near = []
        for sym, p in self.plans().items():
            q = self.engine.quotes.get(sym)
            if not q:
                continue
            for kind in ("sl", "target", "buy"):
                if kind in p and not p.get(kind + "_hit") and abs(p[kind] / q.price - 1) <= 0.03:
                    near.append(f"• <b>{display_symbol(sym)}</b> {rupees(q.price)} is close to your "
                                f"{self.LEVEL_NAMES[kind].split(' ', 1)[1].lower()} {rupees(p[kind])}")
        if near:
            parts.append("<b>🛑 Close to your levels</b>\n" + "\n".join(near))
        due = [f"• {html.escape(f['name'][:40])}: {rupees(f['sip']['amount'])}"
               for f in (self.store.data.get("mf") or {}).values()
               if f.get("sip") and f["sip"]["day"] == now.day]
        if due:
            parts.append("<b>🔁 SIP today</b>\n" + "\n".join(due))
        if now.weekday() == 0:       # Mondays: tips
            try:
                t = self.tax_saver_data()
                if now.month in (1, 2, 3) and (t["harvest"] or (t["booked_gain"] > 0 and t["losses"])):
                    parts.append(f"<b>🧾 Tax tip</b>: {t['days_left']} days left in this tax year and you can still save "
                                 "tax by booking profits or losses. See /taxsaver")
                if self.store.holdings:
                    warn = self.sector_warnings(await sectors.breakdown(self.engine.source, self.store.holdings,
                                                                        self.engine.quotes))
                    if warn:
                        parts.append(warn[0] + " See /sectors")
            except Exception:  # noqa: BLE001
                log.exception("brief tips")
        return parts

    async def morning_brief(self) -> str:
        parts = [await self.portfolio_advice("☀️ Morning brief: your holdings today")]
        heads = []
        morning_news = any(t < "09:00" for t in self.store.settings.get("news_times", self.NEWS_TIMES["3x"]))
        for sym in ([] if morning_news else list(self.store.holdings)[:15]):
            name = self.engine.quotes[sym].name if sym in self.engine.quotes else sym
            items = [i for i in await news_for(sym, name, 3) if time.time() - i["ts"] < 86400]
            if items:
                heads.append(f"• <b>{display_symbol(sym)}</b>: <a href=\"{html.escape(items[0]['link'])}\">"
                             f"{html.escape(items[0]['title'])}</a>")
        if heads:
            parts.append("<b>📰 Overnight news</b>\n" + "\n".join(heads))
        try:
            parts[1:1] = await self.morning_extras()
        except Exception:  # noqa: BLE001
            log.exception("morning extras")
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

    async def check_highs(self, events: list[dict]):
        uid = self.store.uid
        events = [e for e in events if e.get("src", "yahoo") == self.engine.source_for(uid, e["symbol"])]
        mode = self.store.settings.get("high_alerts", "smart")
        if mode in ("off", "summary") or not events:
            return
        watch = set(self.store.holdings) | {s for s in self.store.watchlist if not s.startswith("^")}
        now = time.time()
        sent = self.__dict__.setdefault("_high_sent", {}).setdefault(uid, {})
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
            await self.send(self.store.chat_id, "\n".join(out))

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
            if int(time.time()) % 900 < 30:
                config.trim_memory()
                await self.data_meter_job()
                self.remember_prices()
            try:
                await self.lt_track_job()
            except Exception:  # noqa: BLE001
                log.exception("long-term picks record")
            for uid in self.store.all_users():
                with self.store.as_user(uid):
                    try:
                        await self.price_watch_job()
                        await self.daily_broker_jobs(sent)
                        await self.event_reminders(sent)
                        await self.growth_snapshot(sent)
                        await self.sip_jobs(sent)
                        await self.picks_job(sent)
                        await self.advice_updates(sent)
                        await self.practice_job(sent)
                        await self.rebalance_job(sent)
                        await self.habits_job(sent)
                        await self.crash_job(sent)
                        await self.scorecard_job(sent)
                        await self.news_job(sent)
                        await self._schedule_user(sent)
                    except Exception:  # noqa: BLE001
                        log.exception("scheduler error")

    async def _schedule_user(self, sent: set):
        now = datetime.now(IST)
        uid = self.store.uid
        mode = self.store.settings.get("updates", "hourly")
        if now.weekday() >= 5 or not self.store.holdings or mode not in UPDATE_MODES:
            return
        bkey = now.strftime(f"{uid} %Y-%m-%d brief")
        bt = now.replace(hour=8, minute=50, second=0, microsecond=0)
        if bkey not in sent and bt <= now < bt + timedelta(minutes=10) and mode != "off":
            sent.add(bkey)
            await self.send(self.store.chat_id, await self.morning_brief())
        for slot in UPDATE_MODES[mode]:
            h, m = map(int, slot.split(":"))
            t = now.replace(hour=h, minute=m, second=0, microsecond=0)
            key = now.strftime(f"{uid} %Y-%m-%d ") + slot
            if key in sent or not (t <= now < t + timedelta(minutes=5)):
                continue
            sent.add(key)
            for sym in list(self.store.holdings) + ["^NSEI"]:
                await self.engine.get(sym)
            if not self.market_traded_today():
                continue          # holiday: market didn't open
            title = ("🔔 Market open" if slot == "09:20" else
                     "🏁 Market close summary" if slot == "15:35" else f"🕒 {slot} update")
            await self.send(self.store.chat_id, self.summary_text(title))

    async def c_web(self, chat_id, args):
        key = config.dashboard_key(str(chat_id))
        if config.PUBLIC_URL:
            url = f"{config.PUBLIC_URL}/?key={key}" if key else config.PUBLIC_URL
            await self.send(chat_id, f"📊 Your live dashboard (private to you, don't share this link):\n{html.escape(url)}")
        else:
            await self.send(chat_id, f"📊 Dashboard: http://localhost:{config.WEB_PORT} (open it on the computer running StockPulse)")

    async def c_status(self, chat_id, args):
        h = self.engine.health()
        last = ist(h["last_ok"]) if h.get("last_ok") else "never"
        linked = self.engine.is_linked()
        lines = [f"<b>Status</b>\nPrice source: {h['source']} ({h.get('mode') or '-'})",
                 f"Last good price update: {last}",
                 f"Tracking {len(self.store.holdings)} holdings, {len(self.engine.symbols())} symbols in total",
                 f"⚠️ {html.escape(h['error'])}" if h.get("error") else "✅ All good",
                 "", self.broker_status(chat_id)]
        if self.store.is_admin(chat_id):
            from . import pool
            mem = config.memory_mb()
            up = time.time() - (config.BOT_HEARTBEAT.get("started") or time.time())
            rep = pool.report() or {}
            lines.append(f"\n🖥 Server: running {up / 3600:.1f} h since last restart"
                         + (f", memory {mem:.0f} of 512 MB" if mem else "")
                         + (f"\n🤖 AI team trained on {rep.get('stocks')} stocks today" if pool.ready() else
                            "\n🤖 AI team: not trained yet today"))
            lines.append(f"\n👥 Users: {len(self.store.all_users())} · /users · /invite")
            if not linked:
                lines.append(self.angel_settings_text().strip())
        await self.send(chat_id, "\n".join(lines))

    async def c_help(self, chat_id, args):
        await self.send(chat_id, HELP, menu=True)
        await self.send(chat_id, "👇 Use the buttons below, no need to remember commands.\n\n" + self.TYPE_HINT,
                        menu=True)

    async def c_menu(self, chat_id, args):
        await self.send(chat_id, "👇 Tap a button, or just type what you want, like <code>should I sell infy</code>. "
                                 "Send /type for more examples.", menu=True)

    async def c_type(self, chat_id, args):
        await self.send(chat_id, self.TYPE_HINT, buttons=[[("🎯 Buy now?", "/buynow"), ("💡 Advice", "/advice")],
                                                          [("🎮 Practice", "/practice"), ("❓ All commands", "/help")]])

    async def c_short(self, chat_id, args):
        await self.send(chat_id, "<b>🎯 Short trades</b> (the small part: at most about 10% of your money)\n"
                                 "Trades of about 2 weeks, each with a stop loss and a target. Best tried in practice mode "
                                 "first, until the scorecard shows they make money after charges.",
                        buttons=[[("🎯 Buy now?", "/buynow"), ("🌅 Today's picks", "/picks")],
                                 [("🎮 Practice mode", "/practice"), ("📊 Scorecard", "/scorecard")],
                                 [("🧪 Backtest", "/backtest"), ("💼 Trading money", "/capital")]])

    async def c_more(self, chat_id, args):
        rows = [[("💸 If I sell now", "/sellnow"), ("🛑 Stop loss & targets", "/plans")],
                [("📊 Scorecard", "/scorecard"), ("🎮 Practice mode", "/practice")],
                [("📈 Market", "/market"), ("📈 My journey", "/journey")],
                [("🧪 Backtest (2 years)", "/backtest"), ("💼 My trading money", "/capital")],
                [("🆚 Am I beating the Nifty?", "/vsnifty"), ("🏗 Build portfolio", "/build")],
                [("👁 Watchlist", "/watchlist"), ("📰 News", "/news")],
                [("📅 Events", "/events"), ("📉 Growth chart", "/growth")],
                [("🔔 Price alerts", "/alerts"), ("💰 Profit & tax", "/pnl")],
                [("🧾 Tax saver", "/taxsaver"), ("🧩 Sectors", "/sectors")],
                [("🏛 Mutual funds & SIP", "/mf"), ("🏦 My broker", "/brokermenu")],
                [("📥 Download Excel", "/export"), ("⚙️ Settings", "/settings")],
                [("❓ All commands", "/help")]]
        if self.store.is_admin(chat_id):
            rows.append([("🎟 Invite a friend", "/invite"), ("👥 Users", "/users")])
        await self.send(chat_id, "<b>⚙️ More</b>", buttons=rows)

    async def c_brokermenu(self, chat_id, args):
        await self.send(chat_id, "<b>🏦 My broker</b>",
                        buttons=[[("🔗 Link broker", "/connect"), ("🔄 Sync now", "/sync")],
                                 [("💸 Charges: which app I use", "/mybroker"), ("📜 Past sells", "/trades")],
                                 [("📋 Add a list of stocks", "/import"), ("🔎 Last import", "/lastimport")],
                                 [("⬅️ Back", "/more")]])

    async def c_settings(self, chat_id, args):
        await self.send(chat_id, "<b>⚙️ Settings</b>",
                        buttons=[[("🕒 Update times", "/updates"), ("📈 Big-move alert", "/movealert")],
                                 [("⬆️ High alerts", "/highalert"), ("🔔 Advice updates", "/adviceupdates")],
                                 [("🤖 AI models", "/aimodels"), ("🖥 Dashboard link", "/web")],
                                 [("🚨 Crash alert", "/crashalert"), ("🕒 News times", "/newstime")],
                                 [("✅ Status", "/status")],
                                 [("⬅️ Back", "/more")]])

    async def c_askalert(self, chat_id, args):
        if not args:
            return
        sym = normalize_symbol(args[0])
        self.convo[chat_id] = {"step": "ask", "prefix": f"/alert {sym} "}
        await self.send(chat_id, f"🔔 Alert for <b>{html.escape(display_symbol(sym))}</b>: send the price, like "
                                 "<code>above 3600</code> or <code>below 3300</code>")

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

    TYPE_HINT = ("💬 <b>Just type what you want</b>, no commands needed. For example:\n"
                 "• <code>should I sell infy</code>\n"
                 "• <code>icici kharidu?</code> or <code>should I buy tcs</code>\n"
                 "• <code>what should I buy today</code>\n"
                 "• <code>practice buy icici 10</code> · <code>practice sell icici</code>\n"
                 "• <code>stop loss tcs 3500</code> · <code>target infy 1800</code>\n"
                 "• <code>how much will I get for itc</code>\n"
                 "• <code>news reliance</code> · <code>my portfolio</code>\n"
                 "• a stock name alone, like <code>tata motors</code>, for its price and buttons\n"
                 "• <code>infy 10 1500</code> to add 10 shares bought at ₹1,500")

    def stock_buttons(self, sym: str) -> list:
        held = sym in self.store.holdings
        pr = self.store.data.get("practice") or {}
        return [[("💡 Buy/hold/sell?", f"/advice {sym}"), ("🎯 Buy now?", f"/buynow {sym}")],
                [("🎮 Practice buy", f"/practice buy {sym}") if sym not in pr.get("open", {}) else
                 ("🎮 Practice sell", f"/practice sell {sym}"), ("📰 News", f"/news {sym}")],
                [("🛑 Stop loss", f"/setlevel sl {sym}"), ("🎯 Target", f"/setlevel target {sym}")] if held else
                [("🛒 Buy at price", f"/setlevel buy {sym}"), ("🛑 Stop loss", f"/setlevel sl {sym}")],
                [("👁 Watch", f"/watch {sym}") if not held and sym not in self.store.watchlist else
                 ("📅 Events", f"/events {sym}"), ("🔔 Price alert", f"/askalert {sym}")]]

    async def c_price(self, chat_id, args):
        sym, q = await self._resolve(chat_id, args)
        if q:
            text = self.quote_text(q)
            if sym in self.store.holdings:
                try:
                    text += "\n" + self.take_home_line(await self.take_home(sym, q.price))
                except Exception:  # noqa: BLE001
                    log.exception("take-home failed")
            await self.send(chat_id, text, buttons=self.stock_buttons(sym))

    async def c_search(self, chat_id, args):
        if not args:
            return await self.send(chat_id, "Example: /search tata motors")
        hits = await self.engine.source.search(" ".join(args))
        if not hits:
            return await self.send(chat_id, "No matches.")
        lines = [f"<code>{h['symbol']}</code> · {html.escape(h['name'])} ({h['exchange']})" for h in hits[:10]]
        await self.send(chat_id, "\n".join(lines))

    def portfolio_text(self) -> str:
        s = portfolio_summary(self.store, self.engine.shown)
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
        if s["no_price"]:
            lines.append(f"⏳ {s['no_price']} of {len(s['rows'])} stocks have no price yet, so these totals aren't final.")
        return "\n".join(lines)

    async def mf_text(self) -> str:
        from . import mf
        funds = self.store.data.get("mf") or {}
        if not funds:
            return ""
        sm = await mf.summary(funds)
        lines = ["\n<b>🏛 Mutual funds</b>"]
        for r in sm["rows"]:
            pct = (r["pnl"] / r["invested"] * 100) if r["invested"] else 0
            lines.append(f"{arrow(r['day'])} <b>{html.escape(r['name'][:45])}</b>\n    {r['units']:g} units · "
                         f"value {rupees(r['current'])} · P&amp;L {signed(r['pnl'], pct)}"
                         + (f" · NAV {r['nav']:,.2f} ({r['date']})" if r["nav"] else "")
                         + (f"\n    🔁 SIP {rupees(funds[r['code']]['sip']['amount'])} on the "
                            f"{funds[r['code']]['sip']['day']}{self._nth(funds[r['code']]['sip']['day'])}"
                            if r.get("code") in funds and funds[r["code"]].get("sip") else ""))
        pct = (sm["pnl"] / sm["invested"] * 100) if sm["invested"] else 0
        lines.append(f"Funds total: {rupees(sm['current'])} · P&amp;L {signed(sm['pnl'], pct)}")
        return "\n".join(lines)

    async def c_portfolio(self, chat_id, args):
        for sym in self.store.holdings:
            await self.engine.get(sym)
        text = self.portfolio_text()
        mft = await self.mf_text()
        if mft:
            if not self.store.holdings:
                text = "<b>Your portfolio</b>"
            text += "\n" + mft
        from . import longterm
        if self.store.holdings and longterm.ranks():
            try:
                d = await self.doctor_report()
                if d["score"] is not None:
                    face = "🟢" if d["score"] >= 75 else "🟠" if d["score"] >= 50 else "🔴"
                    text += (f"\n\n🩺 <b>Long-term check-up: {face} {d['score']}/100</b>"
                             + (f"\n👉 Next step: {html.escape(d['plan'][0], quote=False)}" if d.get("plan") else ""))
            except Exception:  # noqa: BLE001
                log.exception("portfolio check-up line")
        await self.send(chat_id, text,
                        buttons=(self.advice_list_buttons(list(self.store.holdings), cols=3, limit=12)
                                 + [[("🩺 Check-up", "/doctor"), ("🆚 vs Nifty", "/vsnifty")],
                                    [("🔄 Refresh", "/portfolio"), ("💡 Advice on all", "/advice")],
                                    [("💸 If I sell now", "/sellnow"), ("🛑 Stop losses", "/plans")],
                                    [("📈 My journey", "/journey"), ("📊 Scorecard", "/scorecard")]])
                        if self.store.holdings else None)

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
        from . import charges
        ch = None
        if price:
            q_all = min(qty or self.store.holdings[sym]["qty"], self.store.holdings[sym]["qty"])
            try:
                ch = await charges.for_sell(sym, q_all, price, self.my_broker(), self._broker_client())
            except Exception:  # noqa: BLE001
                log.exception("charges failed")
        t = self.store.sell(sym, qty, price, when)
        if ch and t in self.store.data.get("trades", []):
            t["charges"] = ch["total"]
            self.store.save()
        gain = (t["qty"] * t["price"] - t["cost"]) if t["price"] else 0
        lines = [f"✅ Sold {t['qty']:g} × <b>{display_symbol(sym)}</b> @ {inr(t['price'])} on {t['date']}",
                 f"Realised profit {arrow(gain)} {signed(gain, gain / t['cost'] * 100 if t['cost'] else 0)}"]
        parts = [f"short-term {signed(t['st'])}" if t["st"] else "", f"long-term {signed(t['lt'])}" if t["lt"] else "",
                 f"unknown term {signed(t['unknown'])}" if t["unknown"] else ""]
        if any(parts):
            lines.append("(" + ", ".join(p for p in parts if p) + ")")
        if ch:
            lines.append(f"➖ Broker and govt charges about {rupees(ch['total'])} "
                         f"({charges.name_of(ch['broker'])}{', from its own calculator' if ch['source'] == 'broker' else ''}) → "
                         f"{rupees(t['qty'] * t['price'] - ch['total'])} reaches your account, "
                         f"profit after charges {signed(gain - ch['total'])}")
        if t["unknown"]:
            lines.append("ℹ️ Buy date unknown for some shares, so I can't tell short- or long-term. "
                         "Next time set it first with /buydate.")
        left = self.store.holdings.get(sym)
        lines.append(f"Still holding {left['qty']:g} @ {inr(left['avg'])}" if left else "Position closed.")
        if not left and sym in (self.store.data.get("plans") or {}):
            p = self.plans()[sym]
            for k in ("sl", "sl_hit", "trail", "trail_high", "target", "target_hit"):
                p.pop(k, None)
            if "buy" not in p:
                self.plans().pop(sym, None)
            self.store.save()
            lines.append("Its stop loss and target were removed.")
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
            return await self.send(chat_id, "No sells recorded yet. Send your broker's profit and loss Excel, or record one "
                                            "with <code>/sell INFY 5 1650</code>")
        lines = [f"<b>📜 Stocks you sold</b> ({len(tr)}, latest first)"]
        for t in sorted(tr, key=lambda t: t.get("date") or "", reverse=True)[:30]:
            g = t["st"] + t["lt"] + t["unknown"]
            pct = f" ({g / t['cost'] * 100:+.0f}%)" if t.get("cost") else ""
            bought = f"bought {t['buy_date']} @ {rupees(t['buy_price'])}, " if t.get("buy_date") and t.get("buy_price") else ""
            lines.append(f"{arrow(g)} <b>{display_symbol(t['symbol'])}</b> {t['qty']:g}: {bought}"
                         f"sold {t.get('date') or '(no date)'} @ {rupees(t['price']) if t.get('price') else '?'} → "
                         f"{'+' if g >= 0 else '-'}{rupees(abs(g))}{pct}")
        if len(tr) > 30:
            lines.append(f"…and {len(tr) - 30} more: see the full report with /journey")
        await self.send(chat_id, "\n".join(lines)[:4000])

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
        if not [x for x in self.store.watchlist if not x.startswith("^")]:
            return await self.send(chat_id, "👁 Your watchlist is empty.\nAdd stocks you don't own yet but want to follow: "
                                            "<code>/watch TCS</code>, or tap 👁 Watch on any stock.")
        text, rows = await self.watchlist_text()
        await self.send(chat_id, text, buttons=rows or None)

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
            syms = [sym]
        else:
            syms = self._news_symbols()
            if not syms:
                return await self.send(chat_id, "You don't hold any stocks yet. Try /news RELIANCE or /buy first.")
        note = await self.send(chat_id, "📰 Reading the latest headlines and keeping only the ones about your stocks…") \
            if len(syms) > 3 else None
        text, _ = await self.news_digest(syms, hours=72, per_stock=4, title="📰 News on " +
                                         (display_symbol(syms[0]) if len(syms) == 1 else "your stocks") + " (last 3 days)")
        if note:
            await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
        await self.send(chat_id, text, buttons=[[("🕒 News times", "/newstime")]])

    NEWS_TIMES = {"3x": ["08:30", "12:30", "16:00"], "2x": ["08:30", "16:00"], "morning": ["08:30"],
                  "evening": ["16:00"], "off": []}

    def _news_symbols(self) -> list[str]:
        """Stocks you hold first, then your watchlist (no indices)."""
        return [s for s in dict.fromkeys(list(self.store.holdings) + list(self.store.watchlist)) if not s.startswith("^")]

    async def news_digest(self, syms: list[str], hours: float = 24, per_stock: int = 3, title: str = "📰 News",
                          only_new: bool = False) -> tuple[str, int]:
        """Only headlines really about each stock, sorted into good / bad / just information."""
        from . import newsfilter
        sem = asyncio.Semaphore(4)

        async def one(sym):
            async with sem:
                name = self.engine.quotes[sym].name if sym in self.engine.quotes else sym
                return sym, name, await news_for(sym, name, 12)
        got = await asyncio.gather(*(one(x) for x in syms[:25]))
        seen = set(self.store.data.get("seen_news") or [])
        cut = time.time() - hours * 3600
        groups, skipped = {1: [], -1: [], 0: []}, 0
        for sym, name, items in got:
            kept, dropped = newsfilter.filter_items(items, sym, name)
            skipped += dropped
            n = 0
            for it in kept:
                if (it.get("ts") or 0) < cut or (only_new and it["link"] in seen):
                    continue
                if n >= per_stock:
                    break
                n += 1
                groups[it["effect"]].append(it)
                seen.add(it["link"])
        if only_new:
            self.store.data["seen_news"] = list(seen)[-500:]
        total = sum(len(v) for v in groups.values())
        held = set(self.store.holdings)

        def line(it):
            tag = "" if it["symbol"] in held else " 👁"
            why = f"{it['reason']} · " if it.get("reason") else ""
            return (f"• <b>{display_symbol(it['symbol'])}</b>{tag}: <a href=\"{html.escape(it['link'])}\">"
                    f"{html.escape(it['title'])}</a>\n   <i>{html.escape(why)}{html.escape(it['source'])} · {ago(it['ts'])}</i>")
        lines = [f"<b>{title}</b>"]
        heads = {1: "🟢 Good for the stock", -1: "🔴 Bad for the stock", 0: "⚪ Just information"}
        for eff in (-1, 1, 0):
            items = sorted(groups[eff], key=lambda x: (-x.get("strength", 0), -(x.get("ts") or 0)))
            if not items:
                continue
            lines.append(f"\n<b>{heads[eff]}</b> ({len(items)})")
            lines += [line(it) for it in items[:8 if eff else 5]]
            if eff == 0 and len(items) > 5:
                lines.append(f"   …and {len(items) - 5} more")
        if not total:
            lines.append("\nNothing important about your stocks" + (" since the last update." if only_new else " right now."))
        if skipped:
            lines.append(f"\n<i>Skipped {skipped} headline{'s' if skipped != 1 else ''} that weren't really about your "
                         "stocks (market round-ups, other companies, repeats). 👁 = watchlist. Not financial advice.</i>")
        return "\n".join(lines), total

    async def c_newstime(self, chat_id, args):
        st = self.store.settings
        if args:
            a = args[0].lower()
            if a in self.NEWS_TIMES:
                st["news_times"] = self.NEWS_TIMES[a]
            else:
                times = []
                for x in args:
                    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", x.lower())
                    if not m:
                        return await self.send(chat_id, "Send times like <code>/newstime 8:30 16:00</code>, or tap an option.")
                    h, mi = int(m.group(1)), int(m.group(2) or 0)
                    if m.group(3) == "pm" and h < 12:
                        h += 12
                    if m.group(3) == "am" and h == 12:
                        h = 0
                    if h > 23 or mi > 59:
                        return await self.send(chat_id, "That time doesn't look right.")
                    times.append(f"{h:02d}:{mi:02d}")
                st["news_times"] = sorted(set(times))[:6]
            self.store.save()
        cur = st.get("news_times", self.NEWS_TIMES["3x"])
        nice = ", ".join(datetime.strptime(t, "%H:%M").strftime("%I:%M %p").lstrip("0") for t in cur) or "off"
        await self.send(chat_id, f"🕒 News on your stocks comes at: <b>{nice}</b>\n"
                                 "Only headlines really about your stocks, sorted into good and bad. Nothing in between.\n"
                                 "Your own times: <code>/newstime 9:00 18:00</code>",
                        buttons=[[("3 times a day", "/newstime 3x"), ("Morning + evening", "/newstime 2x")],
                                 [("Morning only", "/newstime morning"), ("Evening only", "/newstime evening")],
                                 [("🔕 Off", "/newstime off")]])

    async def news_job(self, sent: set):
        """News digest at the person's chosen times (default 8:30 AM, 12:30 PM, 4 PM)."""
        now = datetime.now(IST)
        times = self.store.settings.get("news_times", self.NEWS_TIMES["3x"])
        slot = next((t for t in times
                     if 0 <= (now - now.replace(hour=int(t[:2]), minute=int(t[3:]), second=0, microsecond=0)).total_seconds() < 600),
                    None)
        if not slot:
            return
        key = f"{self.store.uid} {now:%Y-%m-%d} news {slot}"
        if key in sent or self.store.data.get("news_sent") == key:
            return
        sent.add(key)
        self.store.data["news_sent"] = key
        syms = self._news_symbols()
        if not syms:
            return
        first = not self.store.data.get("seen_news")
        text, n = await self.news_digest(syms, hours=24 if first else 18, title=f"📰 News on your stocks · "
                                         f"{now.strftime('%I:%M %p').lstrip('0')}", only_new=True)
        self.store.save()
        if n:
            await self.send(self.store.chat_id, text, buttons=[[("🕒 Change news times", "/newstime")]])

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
        while True:
            await sub.get()
            events, self.engine.events[:] = list(self.engine.events), []
            for uid in self.store.all_users():
                with self.store.as_user(uid):
                    try:
                        await self.check_price_alerts()
                        await self.check_plans()
                        await self.check_moves()
                        await self.check_highs(events)
                    except Exception:  # noqa: BLE001
                        log.exception("alert check failed")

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
                await self.send(self.store.chat_id, f"{'📈' if word == 'up' else '📉'} Big move: <b>{display_symbol(sym)}</b> is {word}, now "
                                                    f"{signed(q.change, q.change_pct)} today\n\n" + self.quote_text(q))

    # ---------- linking your own broker account ----------
    CONNECT_MENU = ("<b>Link your broker account</b>\n\n"
                    "Your portfolio is pulled from your own account and kept in sync, and where the broker allows it "
                    "you get its live prices. Your login details are stored encrypted and only used for you.\n\n"
                    "Reply with a number:\n"
                    "1. Angel One: portfolio + live prices, fully automatic (free)\n"
                    "2. Zerodha: portfolio (free Kite Connect Personal app). You tap a login link each morning. "
                    "Live prices only with Zerodha's paid Connect plan, otherwise the free feed\n"
                    "3. Upstox: portfolio + live prices with a 1-year token, no daily login (free)\n"
                    "4. Groww: portfolio + live prices, automatic (needs Groww's paid Trading API subscription)\n"
                    "5. Any other broker (Dhan, Kotak, ICICI, Fyers, 5paisa…)\n\n"
                    "/cancel to stop")
    BROKER_ALIASES = {"1": "angel", "angel": "angel", "angelone": "angel", "2": "zerodha", "zerodha": "zerodha",
                      "kite": "zerodha", "3": "upstox", "upstox": "upstox", "upstocks": "upstox", "4": "groww",
                      "groww": "groww", "grow": "groww", "5": "other", "other": "other"}

    def broker_steps(self, broker: str) -> tuple[str, list[tuple[str, str, bool]]]:
        from .brokers import SERVER_IPS, callback_url
        if broker == "angel":
            return ("<b>Angel One</b> (about 5 minutes, one time)\n\n"
                    "1. Open https://smartapi.angelbroking.com and log in with your Angel One client ID.\n"
                    "2. Tap <b>My Apps → Create an app</b>. Type: <b>Trading API</b>. Any app name. "
                    "Redirect URL: <code>https://www.google.com</code>. "
                    "Primary static IP: <code>74.220.52.173</code>, secondary: <code>74.220.60.219</code>.\n"
                    "3. Open https://smartapi.angelbroking.com/enable-totp, log in, and copy the long key shown "
                    "under the QR code.\n\nEach message with a secret is deleted from this chat after I read it.",
                    [("api_key", "Send the <b>API key</b> of the app you created.", True),
                     ("client_code", "Send your Angel One <b>client ID</b> (like A123456).", False),
                     ("pin", "Send your Angel One <b>PIN</b> (the 4-digit login PIN).", True),
                     ("totp_secret", "Send the <b>TOTP key</b>: the long code of letters and numbers under the QR code.", True)])
        if broker == "zerodha":
            return ("<b>Zerodha</b> (about 5 minutes, one time)\n\n"
                    "1. Open https://developers.kite.trade and sign up / log in.\n"
                    "2. Tap <b>Create new app</b> and pick <b>Personal</b> (free). Any app name, your Zerodha client ID, "
                    f"and this as the <b>Redirect URL</b>:\n<code>{html.escape(callback_url('zerodha'))}</code>\n"
                    "Leave Postback URL empty.\n"
                    "3. Open the app you made and copy its <b>API key</b> and <b>API secret</b>.\n\n"
                    "Zerodha needs you to log in once a day: I'll send you a login link each trading morning.",
                    [("api_key", "Send the <b>API key</b>.", True),
                     ("api_secret", "Send the <b>API secret</b>.", True)])
        if broker == "upstox":
            return ("<b>Upstox</b> (about 3 minutes, one time)\n\n"
                    "1. Open https://account.upstox.com/developer/apps and log in.\n"
                    "2. If you have no app yet, create one (any name, redirect URL <code>https://www.google.com</code>). "
                    f"In the app's settings add these allowed (static) IPs: <code>{SERVER_IPS}</code>. "
                    "Upstox needs this for portfolio sync.\n"
                    "3. Open the <b>Analytics</b> tab, tap <b>Generate token</b> and copy it (it's very long, use the copy icon).\n\n"
                    "The token works for a year, so there's no daily login.",
                    [("token", "Send the <b>Analytics token</b>.", True)])
        if broker == "groww":
            return ("<b>Groww</b>\n\n"
                    "Groww only allows this with its <b>Trading API subscription</b> (paid), which you can buy on the Groww "
                    "website under Profile → Trading APIs.\n\n"
                    "1. On the Groww website, open <b>Trading APIs → API keys</b>.\n"
                    "2. Generate a key of type <b>TOTP</b>. Groww shows the API key and a QR code with a secret "
                    "key next to it: copy both.",
                    [("api_key", "Send the <b>API key</b> (TOTP type).", True),
                     ("totp_secret", "Send the <b>TOTP secret</b> (the long code of letters and numbers shown with the QR code).", True)])
        return "", []

    async def c_connect(self, chat_id, args, msg_id=None):
        choice = self.BROKER_ALIASES.get((args[0] if args else "").lower().replace(" ", ""))
        if not choice:
            self.convo[chat_id] = {"step": "choose"}
            return await self.send(chat_id, self.CONNECT_MENU)
        if choice == "other":
            self.convo.pop(chat_id, None)
            return await self.send(chat_id, "Other brokers can't be linked directly yet, but your portfolio still works:\n\n"
                                            "Download your <b>holdings</b> file (CSV or Excel) from your broker's app or website "
                                            "and send it here. Send it again whenever you buy or sell to update. "
                                            "Prices come from the free feed.\n\nSee /import for more.")
        if choice == "zerodha" and not config.PUBLIC_URL:
            return await self.send(chat_id, "Zerodha needs StockPulse to be online (like on Render) for its login page.")
        intro, steps = self.broker_steps(choice)
        self.convo[chat_id] = {"step": 0, "broker": choice, "answers": {}, "steps": steps}
        await self.send(chat_id, intro)
        await self.send(chat_id, steps[0][1] + "\n\n/cancel to stop")

    async def connect_step(self, chat_id, text, msg_id=None):
        st = self.convo.get(chat_id)
        if not st:
            return
        if st["step"] == "choose":
            choice = self.BROKER_ALIASES.get(text.strip().lower().replace(" ", ""))
            if not choice:
                return await self.send(chat_id, "Reply with a number from 1 to 5, or /cancel.")
            return await self.c_connect(chat_id, [choice])
        field, _, secret = st["steps"][st["step"]]
        if secret and msg_id:
            await self.call("deleteMessage", chat_id=chat_id, message_id=msg_id)
        value = text.strip()
        if field in ("totp_secret", "api_key", "token", "api_secret", "pin"):
            value = value.replace(" ", "")
        st["answers"][field] = value
        st["step"] += 1
        if st["step"] < len(st["steps"]):
            return await self.send(chat_id, ("🔒 Got it, and deleted your message.\n\n" if secret else "")
                                   + st["steps"][st["step"]][1])
        self.convo.pop(chat_id, None)
        await self.finish_connect(chat_id, st["broker"], st["answers"])

    async def finish_connect(self, chat_id, broker, answers):
        from .brokers import NAMES, BrokerError
        pool = self.brokers
        if not pool:
            return await self.send(chat_id, "Broker linking isn't available in demo mode.")
        creds = {"broker": broker, **answers}
        client = pool.make(creds)
        note = await self.send(chat_id, f"⏳ Checking your {NAMES[broker]} details…")
        try:
            await client.check()
        except BrokerError as e:
            await client.close()
            return await self.send(chat_id, f"❌ {html.escape(str(e))}\n\nNothing was saved. Try again with /connect")
        except Exception as e:  # noqa: BLE001
            await client.close()
            return await self.send(chat_id, f"❌ Couldn't reach {NAMES[broker]} ({html.escape(e.__class__.__name__)}). "
                                            "Nothing was saved. Try again in a few minutes with /connect")
        await client.close()
        if note:
            await self.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
        pool.save_creds(chat_id, creds)
        self.store.data["synced"] = []
        self.store.save()
        if broker == "zerodha":
            link = pool.login_link(chat_id)
            return await self.send(chat_id, "✅ Zerodha linked and saved (encrypted).\n\n"
                                            f"Now log in for today: <a href=\"{html.escape(link)}\">tap here to log in to Zerodha</a>. "
                                            "After you log in, I'll pull in your portfolio.\n\n"
                                            "Each trading morning I'll send a fresh login link (Zerodha requires a daily login). "
                                            "Get one any time with /login")
        await self.send(chat_id, f"✅ {NAMES[broker]} linked and saved (encrypted). Getting your portfolio…")
        await self.do_sync(chat_id, announce=True)

    async def c_cancel(self, chat_id, args):
        if self.convo.pop(chat_id, None):
            return await self.send(chat_id, "Cancelled. Nothing was saved.")
        await self.send(chat_id, "Nothing to cancel.")

    async def c_disconnect(self, chat_id, args):
        from .brokers import NAMES
        creds = self.brokers.creds_for(chat_id) if self.brokers else None
        if not creds:
            return await self.send(chat_id, "You haven't linked a broker. Send /connect to link one.")
        if creds.get("from_env"):
            return await self.send(chat_id, "Your Angel One account is set in the server's settings (Render → Environment). "
                                            "Remove the ANGEL_ variables there to unlink it.")
        self.brokers.save_creds(chat_id, None)
        self.store.data["synced"] = []
        self.store.save()
        await self.send(chat_id, f"🔓 {NAMES.get(creds['broker'], 'Broker')} unlinked and your saved details deleted. "
                                 "Your portfolio here stays as it is. You can also delete the app/token on the broker's website.")

    async def c_login(self, chat_id, args):
        creds = self.brokers.creds_for(chat_id) if self.brokers else None
        if not creds:
            return await self.send(chat_id, "You haven't linked a broker. Send /connect to link one.")
        if creds["broker"] != "zerodha":
            return await self.send(chat_id, "Your broker logs in by itself, nothing to do. Check with /status")
        link = self.brokers.login_link(chat_id)
        await self.send(chat_id, f"🔑 <a href=\"{html.escape(link)}\">Tap here to log in to Zerodha for today</a>. "
                                 "The link works for 3 hours.")

    async def on_broker_login(self, uid):
        with self.store.as_user(uid):
            await self.send(int(uid), "✅ Logged in to Zerodha for today. Syncing your portfolio…")
            await self.do_sync(int(uid), announce=True)

    async def c_sync(self, chat_id, args):
        if not (self.brokers and self.brokers.creds_for(chat_id)):
            return await self.send(chat_id, "Link your broker first with /connect, or send your holdings file to update your portfolio.")
        await self.do_sync(chat_id, announce=True)

    async def do_sync(self, chat_id, announce: bool = False) -> bool:
        """Pull holdings from the person's broker and update their portfolio here."""
        from .brokers import NAMES, BrokerError
        client = self.brokers.client_for(chat_id) if self.brokers else None
        if not client:
            return False
        if client.daily_login and not client.logged_in():
            if announce:
                await self.c_login(chat_id, [])
            return False
        try:
            rows = await client.holdings()
        except BrokerError as e:
            if announce:
                await self.send(chat_id, f"⚠️ {html.escape(str(e))}")
            return False
        except Exception as e:  # noqa: BLE001
            log.exception("sync failed")
            if announce:
                await self.send(chat_id, f"⚠️ Couldn't get your holdings from {client.label} ({html.escape(e.__class__.__name__)}). Try /sync later.")
            return False
        self.brokers.persist(chat_id, client)
        lines = self.apply_sync(rows)
        name = NAMES.get(client.broker, client.broker)
        if lines:
            await self.send(chat_id, f"🔄 <b>Synced with {name}</b>\n" + "\n".join(lines) + "\n\nSee everything with /portfolio")
        elif announce:
            await self.send(chat_id, f"🔄 Synced with {name}: {len(rows)} holdings, no changes. /portfolio")
        return True

    def apply_sync(self, rows: list[dict]) -> list[str]:
        from .tax import today
        d = self.store.data
        first = "synced" not in d or not d["synced"]
        prev = set(d.get("synced") or [])
        isins = self.store.root.setdefault("isins", {})
        new: dict[str, dict] = {}
        for r in rows:
            if r.get("isin"):
                isins[r["symbol"]] = r["isin"]
            if r["symbol"] in new:          # same stock on NSE and BSE lines
                o = new[r["symbol"]]
                tot = o["qty"] + r["qty"]
                o["avg"] = (o["qty"] * o["avg"] + r["qty"] * r["avg"]) / tot if tot else 0
                o["qty"] = tot
            else:
                new[r["symbol"]] = dict(r)
        out = []
        for sym, r in new.items():
            cur = self.store.holdings.get(sym)
            qty, avg = r["qty"], r["avg"]
            if not cur:
                self.store.data.setdefault("lots", {})[sym] = [{"qty": qty, "price": round(avg, 4), "date": None if first else today()}]
                self.store._sync_holding(sym)
                out.append(f"➕ {display_symbol(sym)}: {qty:g} @ {inr(avg)}")
            elif qty > cur["qty"] + 1e-6:
                diff = qty - cur["qty"]
                price = (avg * qty - cur["avg"] * cur["qty"]) / diff if avg else 0
                if price <= 0:
                    price = avg
                self.store.buy(sym, diff, round(price, 2))
                out.append(f"🟢 {display_symbol(sym)}: bought {diff:g} more (now {qty:g})")
            elif qty < cur["qty"] - 1e-6:
                diff = cur["qty"] - qty
                q = self.engine.quotes.get(sym)
                self.store.sell(sym, diff, q.price if q else None)
                out.append(f"🔴 {display_symbol(sym)}: sold {diff:g}" + (f" (recorded at today's price {inr(q.price)})" if q else "")
                           + f", {qty:g} left")
        gone = [s for s in self.store.holdings if s not in new and (s in prev)]
        for sym in gone:
            q = self.engine.quotes.get(sym)
            qty = self.store.holdings[sym]["qty"]
            self.store.sell(sym, qty, q.price if q else None)
            out.append(f"🔴 {display_symbol(sym)}: sold all {qty:g}" + (f" (recorded at today's price {inr(q.price)})" if q else ""))
        if first:
            extra = [s for s in self.store.holdings if s not in new]
            if extra:
                out.append("\nℹ️ Kept these, which aren't in your broker account (added by you here): "
                           + ", ".join(display_symbol(s) for s in extra) + ". Remove with /sell if you don't hold them.")
            if new and any(l.get("date") is None for s in new for l in self.store.lots(s)):
                out.append("\nℹ️ Brokers don't share buy dates, so for tax (short vs long term) set them with "
                           "<code>/buydate INFY 2024-03-15</code>.")
        d["synced"] = sorted(new)
        self.store.save()
        return out

    def broker_status(self, chat_id) -> str:
        from .brokers import NAMES
        creds = self.brokers.creds_for(chat_id) if self.brokers else None
        if not creds:
            return "Your broker: not linked. Send /connect to link Angel One, Zerodha, Upstox or Groww"
        c = self.brokers.client_for(chat_id)
        name = NAMES.get(creds["broker"], creds["broker"])
        bits = [f"Your broker: {name} linked ✅"]
        if c.daily_login:
            bits.append("logged in for today" if c.logged_in() else "needs today's login: /login")
        if not c.live_prices:
            bits.append("portfolio sync only (prices from the free feed)")
        elif self.engine.is_linked(str(chat_id)):
            bits.append("live prices from your account")
        return " · ".join(bits) + "\n/sync to update portfolio · /disconnect to unlink"

    async def daily_broker_jobs(self, sent: set):
        """8:35 AM: sync automatic brokers, send Zerodha login links. 3:45 PM: sync again."""
        now = datetime.now(IST)
        if now.weekday() >= 5 or not self.brokers:
            return
        uid = self.store.uid
        client = self.brokers.client_for(uid)
        if not client:
            return
        for slot in ("08:35", "15:45"):
            h, m = map(int, slot.split(":"))
            t = now.replace(hour=h, minute=m, second=0, microsecond=0)
            key = now.strftime(f"{uid} %Y-%m-%d sync ") + slot
            if key in sent or not (t <= now < t + timedelta(minutes=10)):
                continue
            sent.add(key)
            if client.daily_login and not client.logged_in():
                if slot == "08:35" and self.store.settings.get("login_reminder", True):
                    link = self.brokers.login_link(uid)
                    await self.send(int(uid), f"☀️ Good morning! <a href=\"{html.escape(link)}\">Tap here to log in to Zerodha</a> "
                                              "so I can keep your portfolio in sync today.")
                continue
            await self.do_sync(int(uid))

    # ---------- inviting other people ----------
    async def c_invite(self, chat_id, args):
        import secrets
        if not self.store.is_admin(chat_id):
            return await self.send(chat_id, "Only the bot's owner can invite people.")
        code = secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
        self.store.root["invites"][code] = {"exp": time.time() + 7 * 86400, "by": chat_id}
        self.store.save()
        link = f"https://t.me/{self.username}?start={code}" if self.username else f"/start {code}"
        await self.send(chat_id, "🎟 <b>Invite link</b> (works once, for 7 days):\n"
                                 f"{html.escape(link)}\n\nSend it to your friend. When they open it and tap Start, they get "
                                 "their own private portfolio here, and can link their own Angel One, Zerodha, Upstox or "
                                 "Groww account with /connect. They can't see yours.")

    async def c_users(self, chat_id, args):
        if not self.store.is_admin(chat_id):
            return await self.send(chat_id, "Only the bot's owner can see this.")
        from .brokers import NAMES
        lines = ["<b>👥 People using your bot</b>"]
        for u in self.store.all_users():
            name = self.store.root["names"].get(str(u)) or str(u)
            ud = self.store.root["users"].get(str(u), {})
            creds = self.brokers.creds_for(u) if self.brokers else None
            lines.append(f"• {html.escape(name)} ({'owner' if self.store.is_admin(u) else 'member'}) · "
                         f"{len(ud.get('holdings', {}))} stocks · "
                         + (NAMES.get(creds['broker'], '?') if creds else "no broker")
                         + ("" if self.store.is_admin(u) else f" · remove: <code>/removeuser {u}</code>"))
        lines.append("\nInvite someone with /invite")
        await self.send(chat_id, "\n".join(lines))

    async def c_removeuser(self, chat_id, args):
        if not self.store.is_admin(chat_id):
            return await self.send(chat_id, "Only the bot's owner can remove people.")
        if not args or not args[0].lstrip("-").isdigit():
            return await self.send(chat_id, "Usage: <code>/removeuser ID</code> (see the IDs with /users)")
        uid = int(args[0])
        if not self.store.remove_member(uid):
            return await self.send(chat_id, "That person isn't a member (or is the owner).")
        name = self.store.root["names"].pop(str(uid), str(uid))
        self.store.root["users"].pop(str(uid), None)
        if self.brokers:
            self.brokers.save_creds(uid, None)
        self.store.save()
        await self.send(chat_id, f"Removed {html.escape(name)} and deleted their portfolio and saved broker details.")

    # ---------- backup in Telegram (survives server restarts) ----------
    BACKUP_HEAD = "📌 StockPulse backup: keep this message pinned. It saves your portfolio so nothing is lost when the server restarts."

    def _backup_body(self, uid: str) -> str:
        ud = {k: v for k, v in self.store.root["users"].get(uid, {}).items() if k not in ("backup_msg_id", "seen_news")}
        body = {"v": 2, "u": ud}
        enc = self.store.root.get("broker_creds", {}).get(uid)
        if enc:
            body["b"] = enc                      # encrypted with the server's key
        if self.store.is_admin(uid):
            r = self.store.root
            body["r"] = {"admins": r["admins"], "members": r["members"], "names": r["names"],
                         "invites": {k: v for k, v in r["invites"].items() if v.get("exp", 0) > time.time()}}
            if r.get("master_key"):
                body["r"]["mk"] = r["master_key"]        # key for everyone's saved broker logins
            if r.get("ai_log_file"):
                body["r"]["aif"] = r["ai_log_file"]      # AI track record file
            dm = r.get("data_meter")
            if dm:                                       # this month's data use (rounded, so it rarely changes)
                body["r"]["dm"] = {"month": dm["month"], "bytes": round(dm["bytes"] / 5e7) * 5e7, "warned": dm.get("warned", 0)}
            if r.get("lt_track"):
                body["r"]["ltt"] = r["lt_track"]         # record of past long-term picks
            if r.get("vapid"):
                body["r"]["vk"] = r["vapid"]             # phone-notification keys
            if r.get("px"):
                body["r"]["px"] = r["px"]                # last closing prices, changes once a day
        return json.dumps(body, separators=(",", ":"))

    async def _read_pinned(self, chat_id) -> tuple[dict | None, int | None, str]:
        chat = await self.call("getChat", chat_id=chat_id) or {}
        pm = chat.get("pinned_message") or {}
        text = pm.get("text") or ""
        if (pm.get("document") or {}).get("file_name") == "stockpulse-backup.json":
            f = await self.call("getFile", file_id=pm["document"]["file_id"])
            if f:
                r = await self.client.get(f"{self.api.replace('/bot', '/file/bot')}/{f['file_path']}")
                text = "📌 StockPulse backup\n" + r.text
        if not text.startswith("📌 StockPulse backup") or "{" not in text:
            return None, None, ""
        try:
            return json.loads(text[text.index("{"):]), pm.get("message_id"), text
        except ValueError:
            return None, None, ""

    def _restore_user(self, uid: str, data: dict):
        users = self.store.root["users"]
        cur = users.get(uid) or {}
        if cur.get("holdings") or cur.get("alerts"):
            return False                        # local data is newer
        if data.get("v") == 2:
            ud = data.get("u") or {}
            if data.get("b"):
                self.store.root.setdefault("broker_creds", {}).setdefault(uid, data["b"])
        else:                                   # first version: one person's data
            ud = {"holdings": data.get("h", {}), "watchlist": data.get("w"), "alerts": data.get("a", []),
                  "settings": data.get("s"), "lots": data.get("l"), "trades": data.get("t")}
            if data.get("k"):
                self.store.root.setdefault("angel_tokens", {}).update(data["k"])
        users.setdefault(uid, {}).update({k: v for k, v in ud.items() if v is not None})
        return True

    async def restore_backup(self):
        root = self.store.root
        owners = self.owners()
        if not owners:
            r = await self.call("getMyShortDescription")
            m = re.search(r"owner (-?\d+)", (r or {}).get("short_description", ""))
            if m:
                owners = [int(m.group(1))]
                root["admins"] = sorted(set(root["admins"]) | set(owners))
                root["members"] = sorted(set(root["members"]) | set(owners))
        done = set()
        queue = list(owners) + list(self.store.all_users())
        while queue:
            uid = queue.pop(0)
            if uid in done:
                continue
            done.add(uid)
            data, mid, text = await self._read_pinned(uid)
            if not data:
                continue
            restored = self._restore_user(str(uid), data)
            root["users"].setdefault(str(uid), {})["backup_msg_id"] = mid
            self._backup_text[str(uid)] = text
            if data.get("o"):                   # old backup: list of owners
                root["admins"] = sorted(set(root["admins"]) | {int(x) for x in data["o"]})
                root["members"] = sorted(set(root["members"]) | {int(x) for x in data["o"]})
            if data.get("r") and int(uid) in owners:
                rr = data["r"]
                root["admins"] = sorted(set(root["admins"]) | set(rr.get("admins", [])))
                root["members"] = sorted(set(root["members"]) | set(rr.get("members", [])))
                for k, v in (rr.get("names") or {}).items():
                    root["names"].setdefault(k, v)
                for k, v in (rr.get("invites") or {}).items():
                    root["invites"].setdefault(k, v)
                if rr.get("mk"):
                    root.setdefault("master_key", rr["mk"])
                if rr.get("dm") and not root.get("data_meter"):
                    root["data_meter"] = rr["dm"]
                if rr.get("ltt") and not root.get("lt_track"):
                    root["lt_track"] = rr["ltt"]
                if rr.get("vk") and not root.get("vapid"):
                    root["vapid"] = rr["vk"]
                if rr.get("px") and not root.get("px"):
                    root["px"] = rr["px"]
                    self.engine.recall(rr["px"].get("p"))
                if rr.get("aif") and not root.get("ai_log"):
                    root["ai_log_file"] = rr["aif"]
                    try:
                        f = await self.call("getFile", file_id=rr["aif"])
                        if f:
                            resp = await self.client.get(f"{self.api.replace('/bot', '/file/bot')}/{f['file_path']}")
                            root["ai_log"] = resp.json()
                    except Exception:  # noqa: BLE001
                        log.warning("Couldn't restore the AI track record")
                queue += [m for m in root["members"] if m not in done]
            if restored:
                log.info("Restored a portfolio from the Telegram backup (%d holdings)",
                         len(root["users"][str(uid)].get("holdings", {})))
        if self.brokers:
            self.brokers._migrate()
            crypto = self.brokers.crypto
            if hasattr(crypto, "ensure_master_key"):
                crypto.ensure_master_key()
                n = crypto.rotate_all()
                if n:
                    log.info("Moved %d saved broker logins to the new encryption key", n)
        dm = self.store.root.get("data_meter") or {}
        config.count_data(0)
        if dm.get("month") == config.DATA["month"]:          # carry this month's count over a restart
            config.DATA["bytes"] = max(config.DATA["bytes"], 0) + float(dm.get("bytes") or 0)
            config.DATA["warned"] = dm.get("warned", 0)
        self.store.save()
        self._backup_dirty.clear()
        if self.store.root.get("master_key") and self.owners():
            self.schedule_backup(str(self.owners()[0]))

    def schedule_backup(self, uid=None):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        uid = str(uid or self.store.uid)
        self._backup_dirty.add(uid)
        admins = self.store.root.get("admins") or []
        if admins:
            self._backup_dirty.add(str(admins[0]))      # membership lives in the owner's backup
        if self._backup_task and not self._backup_task.done():
            return
        self._backup_task = loop.create_task(self._backup_loop())

    async def _backup_loop(self):
        while self._backup_dirty:
            await asyncio.sleep(3)      # group quick changes into one edit
            todo, self._backup_dirty = set(self._backup_dirty), set()
            for uid in todo:
                try:
                    await self._write_backup(uid)
                except Exception:  # noqa: BLE001
                    log.exception("backup failed")

    async def _write_backup(self, uid: str):
        try:
            chat_id = int(uid)
        except ValueError:
            return
        if not self.store.is_member(chat_id) or uid not in self.store.root["users"]:
            return
        body = self._backup_body(uid)
        text = self.BACKUP_HEAD + "\n\n" + body
        if text == self._backup_text.get(uid):
            return
        ud = self.store.root["users"][uid]
        if len(text) > 4000:
            # a big backup is a file: send it at most every 30 minutes, not on every small change
            last = self._file_backup_at.get(uid, 0)
            if time.time() - last < 1800:
                if uid not in self._backup_later:
                    self._backup_later.add(uid)

                    async def later():
                        await asyncio.sleep(1800 - (time.time() - last) + 1)
                        self._backup_later.discard(uid)
                        self.schedule_backup(uid)
                    asyncio.get_running_loop().create_task(later())
                return
            self._file_backup_at[uid] = time.time()
            return await self._write_backup_file(uid, chat_id, body, text)
        mid = ud.get("backup_msg_id")
        if mid:
            r = await self.client.post(f"{self.api}/editMessageText",
                                       json={"chat_id": chat_id, "message_id": mid, "text": text})
            res = r.json()
            if res.get("ok") or "not modified" in str(res.get("description")):
                self._backup_text[uid] = text
                return
        msg = await self.call("sendMessage", chat_id=chat_id, text=text, disable_notification=True)
        if msg:
            ud["backup_msg_id"] = msg["message_id"]
            self._backup_text[uid] = text
            await self.call("pinChatMessage", chat_id=chat_id, message_id=msg["message_id"],
                            disable_notification=True)

    async def _write_backup_file(self, uid, chat_id, body, text):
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
        ud = self.store.root["users"][uid]
        old = ud.get("backup_msg_id")
        ud["backup_msg_id"] = msg["message_id"]
        self._backup_text[uid] = text
        await self.call("pinChatMessage", chat_id=chat_id, message_id=msg["message_id"], disable_notification=True)
        if old:
            await self.call("deleteMessage", chat_id=chat_id, message_id=old)

    def angel_settings_text(self) -> str:
        import os
        from .sources.angel import _normalise_env
        _normalise_env()
        keys = ["ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"]
        seen = [k for k in keys if os.getenv(k, "").strip()]
        if not seen:
            return ""
        lines = ["\n<b>Angel One server settings</b>"] + [f"{'✅' if k in seen else '❌ missing'} {k}" for k in keys]
        return "\n".join(lines)
