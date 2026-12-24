import time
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

def dashboard_key(uid: str | None = None) -> str:
    """Secret that unlocks a person's online dashboard. Empty means no lock (local use).
    Each user gets their own key; the key with no user is the original owner link."""
    import hashlib
    if not CLOUD and not os.getenv("DASHBOARD_KEY"):
        return ""
    if os.getenv("DASHBOARD_KEY") and uid is None:
        return os.environ["DASHBOARD_KEY"]
    seed = os.getenv("DASHBOARD_KEY") or TELEGRAM_BOT_TOKEN or os.getenv("RENDER_SERVICE_ID") or "stockpulse"
    tag = "stockpulse-web:" + seed + ("" if uid is None else f":user:{uid}")
    return hashlib.sha256(tag.encode()).hexdigest()[:24]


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

# Heartbeat of the Telegram bot's message loop: /healthz reports a problem when it stops,
# so Render restarts the server by itself.
PROCESS_START = time.time()
BOT_HEARTBEAT = {"t": None, "started": None}


def limit_malloc_arenas():
    """Fewer memory pools for background threads: less wasted memory on a 512 MB server."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").mallopt(-8, 2)        # M_ARENA_MAX = 2
    except Exception:  # noqa: BLE001
        pass


def trim_memory():
    """Give memory that Python has freed back to the server (it otherwise keeps it after a busy job)."""
    import gc
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001
        pass


def memory_mb() -> float | None:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        return None
    return None
