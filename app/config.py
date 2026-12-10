import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)


def _load_env_file() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env_file()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip().strip('"').strip("'")
TELEGRAM_ALLOWED_CHAT_IDS = {
    int(x) for x in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").replace(" ", "").split(",") if x
}
DATA_SOURCE = os.getenv("DATA_SOURCE", "yahoo").lower()
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "1"))
# Cloud hosts (Render etc.) give the port in $PORT and the public address in RENDER_EXTERNAL_URL
PUBLIC_URL = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
CLOUD = bool(PUBLIC_URL or os.getenv("PORT"))
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0" if CLOUD else "127.0.0.1")
WEB_PORT = int(os.getenv("PORT") or os.getenv("WEB_PORT", "8000"))
ALERT_MOVE_PCT = float(os.getenv("ALERT_MOVE_PCT", "2"))
NEWS_PUSH_MINUTES = float(os.getenv("NEWS_PUSH_MINUTES", "15"))

def dashboard_key() -> str:
    """Secret that unlocks the online dashboard. Empty means no lock (local use)."""
    import hashlib
    if os.getenv("DASHBOARD_KEY"):
        return os.environ["DASHBOARD_KEY"]
    if not CLOUD:
        return ""
    seed = TELEGRAM_BOT_TOKEN or os.getenv("RENDER_SERVICE_ID", "stockpulse")
    return hashlib.sha256(("stockpulse-web:" + seed).encode()).hexdigest()[:24]


INDICES = {"^NSEI": "NIFTY 50", "^BSESN": "SENSEX", "^NSEBANK": "BANK NIFTY"}
ALIASES = {"NIFTY": "^NSEI", "NIFTY50": "^NSEI", "SENSEX": "^BSESN", "BANKNIFTY": "^NSEBANK"}


def normalize_symbol(raw: str) -> str:
    """'reliance' -> 'RELIANCE.NS', 'tcs.bo' -> 'TCS.BO', 'nifty' -> '^NSEI'."""
    s = raw.strip().upper().replace(" ", "")
    if not s:
        return s
    if s in ALIASES:
        return ALIASES[s]
    if s.startswith("^") or "." in s or "=" in s:
        return s
    return s + ".NS"


def display_symbol(sym: str) -> str:
    if sym in INDICES:
        return INDICES[sym]
    return sym.removesuffix(".NS").removesuffix(".BO") + (" (BSE)" if sym.endswith(".BO") else "")
