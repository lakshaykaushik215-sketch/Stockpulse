"""Self-check: tests each online service StockPulse needs and says what's wrong.

    Windows: double-click check.bat      Mac/Linux: ./run.sh check
"""
import asyncio
import re
import sys

import httpx

from app import config
from app.sources.yahoo import YahooSource

OK, BAD = "[ OK ]", "[FAIL]"


async def main():
    print(f"\nStockPulse self-check (Python {sys.version.split()[0]})\n")
    problems = 0

    y = YahooSource()
    q = await y.fetch_quotes(["RELIANCE.NS", "^NSEI"])
    if "RELIANCE.NS" in q:
        r = q["RELIANCE.NS"]
        print(f"{OK} Yahoo prices ({y.mode}): RELIANCE {r.price:,.2f} ({r.change_pct:+.2f}%)")
    else:
        problems += 1
        print(f"{BAD} Yahoo prices: {y.last_error or 'no data returned'}")
    hits = await y.search("tata motors")
    print(f"{OK if hits else BAD} Stock search: {len(hits)} results")
    problems += not hits
    await y.close()

    from app.news import news_for
    items = await news_for("RELIANCE.NS", "Reliance Industries")
    print(f"{OK if items else BAD} News: {len(items)} headlines" + (f", e.g. {items[0]['title'][:60]}" if items else ""))
    problems += not items

    tok = config.TELEGRAM_BOT_TOKEN
    if not tok:
        print("[SKIP] Telegram: no TELEGRAM_BOT_TOKEN in .env (website-only mode)")
    elif not re.fullmatch(r"\d{6,}:[\w-]{30,}", tok):
        problems += 1
        print(f"{BAD} Telegram: the token in .env doesn't look like a BotFather token (123456789:AAH...)")
    else:
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                d = (await c.get(f"https://api.telegram.org/bot{tok}/getMe")).json()
            if d.get("ok"):
                print(f"{OK} Telegram: bot @{d['result']['username']} is reachable")
            else:
                problems += 1
                print(f"{BAD} Telegram rejected the token: {d.get('description')}")
        except Exception as e:  # noqa: BLE001
            problems += 1
            print(f"{BAD} Telegram unreachable: {e!r}")

    print("\nAll good! Start StockPulse with run.bat.\n" if not problems else
          f"\n{problems} problem(s) found. Send this window's text over and it can be fixed.\n")


asyncio.run(main())
