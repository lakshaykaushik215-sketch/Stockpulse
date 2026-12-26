"""Start everything: price engine + website + Telegram bot.

    python main.py            # uses settings from .env
    python main.py --demo     # random demo prices (works when the market is closed)
"""
import asyncio
import logging
import re
import sys

import uvicorn

from app import config
from app.engine import PriceEngine
from app.sources import make_source
from app.store import Store
from app.web import create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("stockpulse")


TOKEN_RE = r"\d{6,}:[\w-]{30,}"


def save_setting(key: str, value: str):
    env = config.ROOT / ".env"
    if not env.exists():
        example = config.ROOT / ".env.example"
        env.write_text(example.read_text() if example.exists() else "")
    lines, found = env.read_text().splitlines(), False
    for i, line in enumerate(lines):
        if line.strip().startswith(key + "="):
            lines[i], found = f"{key}={value}", True
    if not found:
        lines.append(f"{key}={value}")
    env.write_text("\n".join(lines) + "\n")


def ask_for_token():
    """First run: ask for the Telegram token in the window and save it, so nobody has to edit files."""
    if (config.TELEGRAM_BOT_TOKEN and "--set-token" not in sys.argv) or config.CLOUD or not sys.stdin.isatty():
        return
    print("\n=== Telegram bot setup ===")
    print("Paste the token BotFather gave you (it looks like 7123456789:AAH...)")
    print("Right-click in this window to paste, then press Enter.")
    print("Or just press Enter to skip and use only the website for now.\n")
    while True:
        try:
            tok = input("Bot token: ").strip().strip('"').strip("'").replace(" ", "")
        except EOFError:
            return
        if not tok:
            print("Skipped. The website will still work. Run set-token.bat any time to add the bot.\n")
            return
        if not re.fullmatch(TOKEN_RE, tok):
            print("That doesn't look like a bot token. Copy the whole line from BotFather and try again.\n")
            continue
        try:
            import httpx
            ok = httpx.get(f"https://api.telegram.org/bot{tok}/getMe", timeout=10).json()
        except Exception as e:  # noqa: BLE001
            print(f"Couldn't reach Telegram to test it ({e.__class__.__name__}), saving it anyway.")
            ok = {"ok": True, "result": {}}
        if not ok.get("ok"):
            print(f"Telegram says this token isn't valid ({ok.get('description')}). Try again.\n")
            continue
        save_setting("TELEGRAM_BOT_TOKEN", tok)
        config.TELEGRAM_BOT_TOKEN = tok
        name = ok["result"].get("username")
        print(f"\nSaved! Open {'@' + name if name else 'your bot'} in Telegram and send /start to it.\n")
        return


async def keep_awake():
    """Free hosts like Render sleep after 15 min without visits. Visiting ourselves keeps the bot running."""
    import httpx
    async with httpx.AsyncClient(timeout=20) as c:
        while True:
            await asyncio.sleep(600)
            try:
                await c.get(config.PUBLIC_URL + "/healthz")
            except Exception as e:  # noqa: BLE001
                log.debug("keep-awake ping failed: %s", e)


async def main():
    config.limit_malloc_arenas()
    config.meter_httpx()
    source_name = "mock" if "--demo" in sys.argv else config.DATA_SOURCE
    store = Store()
    brokers = None
    if source_name != "mock":
        from app.brokers import BrokerPool
        from app.crypto import Crypto
        brokers = BrokerPool(store, Crypto(store))
    engine = PriceEngine(make_source(source_name, store), store, config.POLL_INTERVAL, brokers=brokers)
    from app import ml
    ml.attach(store)
    app = create_app(engine, store)
    from app.bot import Bot
    bot = Bot(config.TELEGRAM_BOT_TOKEN or "0:none", engine, store)
    app.state.bot = bot             # the dashboard runs the same features as the bot
    server = uvicorn.Server(uvicorn.Config(app, host=config.WEB_HOST, port=config.WEB_PORT,
                                           log_level="warning"))
    tasks = [asyncio.create_task(engine.run()), asyncio.create_task(server.serve())]
    token_ok = bool(re.fullmatch(TOKEN_RE, config.TELEGRAM_BOT_TOKEN))
    if config.TELEGRAM_BOT_TOKEN and not token_ok:
        log.error("The saved Telegram token doesn't look right. Run set-token.bat to enter it again. "
                  "The website is still starting.")
    if token_ok:
        tasks.append(asyncio.create_task(bot.run()))
    elif not config.TELEGRAM_BOT_TOKEN:
        log.info("No Telegram bot token yet, so only the website is running (run set-token.bat to add one)")
    log.info("Prices: %s, refreshing every %ss", source_name, config.POLL_INTERVAL)
    log.info("Dashboard: http://%s:%s", "localhost" if config.WEB_HOST in ("127.0.0.1", "0.0.0.0") else config.WEB_HOST, config.WEB_PORT)
    if config.PUBLIC_URL:
        tasks.append(asyncio.create_task(keep_awake()))
        log.info("Online at %s (send /web to the bot for your private dashboard link)", config.PUBLIC_URL)
    if "--no-browser" not in sys.argv and not config.CLOUD:
        import webbrowser
        asyncio.get_running_loop().call_later(2, webbrowser.open, f"http://localhost:{config.WEB_PORT}")
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    ask_for_token()
    if "--set-token" in sys.argv and "--run" not in sys.argv:
        sys.exit(0)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
