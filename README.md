# StockPulse

A personal, Tickertape-style tracker for Indian stocks (NSE/BSE): a **live website** and a **Telegram bot**, both fed by one price engine that refreshes every second.

## What it does

**Website** (http://localhost:8000)
- Scrolling ticker tape with Nifty 50, Sensex, Bank Nifty, your holdings and watchlist
- Portfolio summary: current value, invested, today's P&L, total P&L
- Holdings table that flashes green/red on every up or down tick
- Search any NSE/BSE stock and see its live price, day range and intraday chart
- Add or remove holdings and watchlist stocks right from the page
- News feed for the stocks you hold, or for any selected stock

**Telegram bot**

| Command | What it does |
|---|---|
| `/p RELIANCE` (or just type `reliance`) | Live quote, with your P&L if you hold it |
| `/live RELIANCE` · `/live portfolio` | A message that keeps updating for 5 minutes (`/stop` to end) |
| `/portfolio` | Holdings, today's change and total P&L |
| `/import` + a list, or send a CSV/Excel file | Add many stocks at once (pasted list or broker holdings export) |
| `/advice TCS` · `/advice` | Buy / hold / sell view for one stock or all your holdings |
| `/updates hourly` · `30m` · `open-close` · `off` | How often you get portfolio updates |
| `/movealert 1.5` | Alert size for up/down moves on your holdings |
| `/highs` | Today's high for each holding with the exact time, plus distance from all-time high |
| `/highalert smart` · `every` · `records` · `summary` · `off` | When to message you about new highs |
| `/buy INFY 10 1540` · `/sell INFY 5` | Add or remove shares (price is optional on buy) |
| `/watch TCS` · `/unwatch TCS` · `/watchlist` | Watchlist |
| `/alert TCS above 3600` · `/alerts` · `/delalert ID` | Price alerts |
| `/news` · `/news HDFCBANK` | Latest news for your holdings or for one stock |
| `/market` | Indices plus top gainers and losers you track |
| `/search tata motors` | Find a symbol |
| `/status` | Check the price feed is working |

### Bulk import

Paste one stock per line (name or symbol, quantity, buy price; price optional):

```
RELIANCE 10 1250
INFY, 5, 1,500.50
Tata Motors 20 760
HDFCBANK 12
```

Or send your broker's holdings file (CSV or Excel from Zerodha Console, Groww, Upstox, Angel One, ...) to the bot. Add the word `replace` (as `/import replace` or the file's caption) to also remove stocks that aren't in the list.

### Buy / hold / sell view

`/advice SYMBOL` combines three signals into one view (BUY, HOLD or SELL, with a confidence level and every reason listed):
- **Analysts**: Yahoo's consensus rating and average target price
- **Price trend**: 50/200-day averages, RSI, 3-month return, 52-week range
- **News mood**: tone of recent headlines

For stocks you own it also adds a personal note based on your buy price. This is a summary of public data, **not financial advice**.

It also messages you on its own when:
- a price alert is hit,
- a holding moves sharply (every 2% by default, set with `ALERT_MOVE_PCT`),
- fresh news appears for a stock you hold (checked every 15 minutes),
- a stock you hold makes a new day high, 52-week high or all-time high, with the exact time (see `/highalert`),
- at 8:50 AM on trading days: a morning brief with the buy/hold/sell view on every holding and overnight news,
- through the trading day: portfolio updates (market open, hourly, and a close summary at 3:35 PM; change with `/updates`).

The bot and website share the same portfolio (`data/state.json`), so a stock you add in one shows up in the other.

## Run it online (phone only, free)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/lakshaykaushik215-sketch/Stockpulse)

1. Tap **Deploy to Render** above and sign in (Sign in with GitHub is easiest).
2. Render shows a form. Paste your BotFather token into **TELEGRAM_BOT_TOKEN** and tap **Deploy Blueprint** (or **Apply**). The first build takes 3 to 5 minutes.
3. In Telegram, open your bot and send `/start`, then `/web` for your private dashboard link.

Online notes:
- Runs on Render's free plan in Singapore. The app visits itself every 10 minutes so the free server doesn't fall asleep.
- Free servers lose their files on restart, so your portfolio, watchlist and alerts are also saved as a pinned message in your bot chat and restored automatically. Don't delete or unpin that message.
- The dashboard is locked. Only the link from `/web` opens it.

## Real-time prices with Angel One (free)

With an Angel One account the bot gets live exchange prices instead of Yahoo's delayed ones, and logs in by itself every day.

1. Open **smartapi.angelone.in**, sign up with your Angel One client ID, then **Create an App**: type **Market Feeds API**, any name, redirect URL `https://example.com`. Copy the **API Key**.
2. Open **smartapi.angelbroking.com/enable-totp**, enter your client ID and PIN, then the OTP. Copy the **TOTP key** text shown with the QR code. If only a QR shows, scan it with Google Lens: the key is the part after `secret=`.
3. In Render, open your **stockpulse** service, then **Environment**, and add `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE` (your client ID), `ANGEL_PIN` and `ANGEL_TOTP_SECRET`. Tap **Save, rebuild and deploy**.
4. Send `/status` to the bot. It should say **Angel One live**.

Charts, search, analyst data and news still come from Yahoo and Google News.

## Friends and family: everyone gets their own portfolio

The first person to message the bot is its owner. The owner sends `/invite` to get a one-time
link (valid 7 days) for a friend. Each person has their own private portfolio, alerts, settings,
dashboard link (`/web`) and backup (pinned in their own chat). `/users` lists everyone and
`/removeuser ID` removes someone.

## Link your own broker: Angel One, Zerodha, Upstox or Groww

Send `/connect` and pick your broker. The bot walks you through it, deletes every message that
holds a secret, and stores the details encrypted. Your holdings come into your portfolio, and are
synced again at 8:35 AM and 3:45 PM on trading days (or any time with `/sync`). Buys and sells
it spots are recorded for the tax report.

| Broker | Portfolio sync | Live prices | Daily login | Cost |
|---|---|---|---|---|
| Angel One | yes | yes | no (automatic with TOTP) | free SmartAPI app |
| Upstox | yes | yes | no (Analytics Token lasts 1 year) | free |
| Zerodha | yes | only with the paid Kite Connect plan | yes, tap the link the bot sends each morning (`/login`) | Personal app is free |
| Groww | yes | yes | no (automatic with TOTP) | needs Groww's paid Trading API subscription |
| Others | send your holdings file (CSV/Excel) | free feed | no | free |

Zerodha's redirect URL is `https://<your-app>.onrender.com/broker/zerodha/callback`. Upstox and
Angel One need the server IPs `74.220.52.173` and `74.220.60.219` in the app's allowed IPs.
People without a linked broker get the free Yahoo prices. NSE's and BSE's own sites refuse Render's
servers (HTTP 403, tested January 2027), so they can't be a second source there; a linked Upstox or
Angel One account is. The last closing prices are kept in the backup and shown until live ones arrive.

## AI models and Claude in the buy / hold / sell view

`/advice TCS` gives a simple answer (buy / hold / sell, what to do, likely range next week and next month, how high it can go, where to be careful) with a "Why?" button. `/why TCS` shows the full reasoning, built from these inputs:

1. Analyst ratings and target price
2. Price trend (averages, RSI, 3-month return)
3. News mood
4. **AI price models: RNN, LSTM and GRU** (app/ml.py, plain numpy so they run on the free
   server). For each stock all three learn from ~5 years of daily prices, then are tested on the
   last ~20% of days they never saw. The best one is used, and only if it beat a no-skill guess by
   more than luck would explain. `/aimodels` shows the test scores.
5. **Claude** (app/llm.py) reads the numbers and headlines and gives its own view with reasons and
   risks. Switch it on by adding `ANTHROPIC_API_KEY` in Render → Environment (paid per use, cached
   6 hours per stock). `CLAUDE_MODEL` picks another model (default `claude-opus-5-5`).

## Buttons, events, growth chart, mutual funds

- **Button menu:** /start shows a keyboard (Portfolio, Advice, Market, News, Find stock, Add stock,
  Events, Growth, Alerts, More), and messages carry tap buttons, so nobody needs to type commands.
- **AI track record:** every day the best model's call for each stock is saved and checked 5 trading
  days later. /advice and /aimodels show how often it was right. The record is kept as a file in the
  owner's chat so it survives restarts.
- **/events:** results dates, ex-dividend dates (with the last dividend), and splits / bonus issues.
  A reminder comes the day before. Splits and bonus issues after a stock was added adjust its quantity
  and buy price automatically.
- **/growth:** a chart of your portfolio against the Nifty 50. A snapshot is saved at each market
  close; until there are a few, it shows how your current stocks moved over 3 months.
- **/mf:** mutual funds by name, priced from the daily NAV (api.mfapi.in). ETFs like NIFTYBEES work like stocks.
- **Saved broker logins** are encrypted with a random master key kept in the owner's backup (or
  `SECRET_KEY` if set on Render), so changing the bot token no longer loses them.

## Sells, profit and tax

- `/buy INFY 10 1540 2024-03-15`: buy with a date (needed to know short vs long term)
- `/sell INFY 5 1650`: records the sale (first-in, first-out) and shows realised profit split into short- and long-term
- `/pnl`: booked profit this financial year, estimated tax (STCG 20%, LTCG 12.5% above ₹1.25 lakh, +4% cess, loss set-off), and how much long-term gain you can still book tax-free
- `/trades`: list of sells · `/buydate INFY 2024-03-15`: fill in a missing buy date

Estimates only: surcharge, brokerage, STT and pre-2018 grandfathering are not included.

## Run it on a Windows/Mac/Linux computer instead

You need Python 3.10 or newer from https://www.python.org/downloads/ (on Windows, tick **"Add python.exe to PATH"** in the installer).

1. **Unzip** the folder somewhere, for example your Desktop.
2. **Start it**
   - Windows: double-click `run.bat`
   - Mac/Linux: `./run.sh`

   The first run installs the packages (about a minute), then opens **http://localhost:8000** in your browser. The website works without Telegram.
3. **Check it** (optional): double-click `check.bat` (or `./run.sh check`). It tests Yahoo prices, news and your Telegram token, and says exactly what's wrong if something fails.
4. **Add the Telegram bot**: the first time `run.bat` starts, it asks for your bot token right in the window. Right-click to paste the token from BotFather and press Enter (or just press Enter to skip). To change it later, double-click `set-token.bat`. Then open your bot in Telegram and send `/start`. The first chat that does this becomes the owner; everyone else is refused.

   To get a token: in Telegram open the verified **@BotFather** (blue tick), tap **Start**, send `/newbot`, send any name, then a username ending in `bot`. It replies with a token like `7123456789:AAH4x...`.

If BotFather doesn't reply: make sure you tapped **Start**, that you're on the verified `@BotFather`, and wait a minute; it sometimes lags. Telegram also limits how many bots one account can make in a short time.

Market closed? Run `run.bat --demo` or `./run.sh --demo` to see everything moving with simulated prices.

The bot uses long polling, so it works from your own PC with no public server. It only runs while the program is running. To keep it on 24/7, run it on an always-on machine or a small cloud VM.

## About "per second" prices

The engine refreshes every second (`POLL_INTERVAL=1`). The current source is **Yahoo Finance's free feed**: no account needed, but NSE/BSE prices there can lag the exchange by a few seconds up to a few minutes, and Yahoo sometimes rate-limits (the app pauses for 15 seconds and carries on). The website shows a red banner and `/status` explains if prices stop updating. The website shows each stock's last trade time so you can see how fresh it is.

For true tick-by-tick data, plug in a broker API. Every price source implements the small interface in `app/sources/base.py` (`fetch_quotes`, `search`, `intraday`). Add a file such as `app/sources/upstox.py`, register it in `app/sources/__init__.py`, and set `DATA_SOURCE=upstox`. Good options:
- **Upstox API**: free for Upstox account holders
- **Angel One SmartAPI**: free for Angel One account holders
- **Zerodha Kite Connect**: paid monthly plan

## Project layout

```
main.py               starts the price engine, website and bot
app/config.py         settings from .env, symbol helpers (RELIANCE -> RELIANCE.NS)
app/engine.py         1-second refresh loop, up/down tick detection, fan-out
app/sources/          yahoo.py (free), mock.py (demo), base.py (broker interface)
app/store.py          portfolio, watchlist, alerts -> data/state.json
app/news.py           stock news from Google News (India edition)
app/bot.py            Telegram bot
app/web.py            FastAPI website + WebSocket
app/static/index.html dashboard
```

Symbols: plain names mean NSE (`INFY` becomes `INFY.NS`). Add `.BO` for BSE. `NIFTY`, `SENSEX` and `BANKNIFTY` work as shortcuts.

*Not investment advice. Prices from free sources may be delayed or wrong, so check with your broker before trading.*

## Staying inside Render's free data allowance

Render's free plan includes 5 GB of outbound data a month. StockPulse fetches prices every 15 seconds in
market hours (5 seconds while a dashboard is open) and every 30 minutes when the market is closed, and the
dashboard pauses when it isn't on screen. A built-in meter counts the month's data (`data_mb_month` on
`/healthz`), warns the owner in Telegram at 3 GB and slows price updates to every 5 minutes at 4 GB.
