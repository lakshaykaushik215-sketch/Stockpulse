"""Phone notifications from the dashboard (Web Push), so alerts reach you without Telegram.

The server's push keys are made once and kept with the rest of the bot's data. Each phone that
turns notifications on is saved for that person; phones that have turned them off are dropped.
"""
import asyncio
import base64
import json
import logging
import re

log = logging.getLogger(__name__)


def _keys(store) -> dict:
    k = store.root.get("vapid")
    if not k:
        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid01
        v = Vapid01()
        v.generate_keys()
        pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        priv = v.private_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()).decode()
        k = {"public": base64.urlsafe_b64encode(pub).decode().rstrip("="), "private": priv}
        store.root["vapid"] = k
        store.save()
    return k


def public_key(store) -> str:
    return _keys(store)["public"]


def subscribe(store, sub: dict) -> bool:
    if not isinstance(sub, dict) or not str(sub.get("endpoint", "")).startswith("https://") or not sub.get("keys"):
        return False
    subs = store.data.setdefault("push", [])
    if not any(s["endpoint"] == sub["endpoint"] for s in subs):
        subs.append({"endpoint": sub["endpoint"], "keys": sub["keys"]})
        del subs[:-5]
        store.save()
    return True


def plain(text: str) -> tuple[str, str]:
    t = re.sub(r"<[^>]+>", "", text)
    t = t.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&#x27;", "'")
    lines = [ln.strip() for ln in t.strip().split("\n") if ln.strip()]
    return (lines[0][:80] if lines else "StockPulse"), " · ".join(lines[1:4])[:240]


def _send_one(sub: dict, payload: str, priv: str) -> int:
    from pywebpush import WebPushException, webpush
    try:
        webpush(sub, payload, vapid_private_key=priv, vapid_claims={"sub": "mailto:alerts@stockpulse.invalid"}, ttl=3600)
        return 201
    except WebPushException as e:
        return getattr(e.response, "status_code", 0) or 0
    except Exception as e:  # noqa: BLE001
        log.info("push failed: %s", e)
        return 0


async def notify(store, uid: str, text: str, url: str = "/") -> int:
    users = store.root.get("users", {})
    subs = (users.get(str(uid)) or {}).get("push") or []
    if not subs:
        return 0
    title, body = plain(text)
    payload = json.dumps({"title": title, "body": body, "url": url})
    priv = _keys(store)["private"]
    codes = await asyncio.gather(*(asyncio.to_thread(_send_one, s, payload, priv) for s in subs))
    gone = [s for s, c in zip(subs, codes) if c in (404, 410)]
    if gone:
        users[str(uid)]["push"] = [s for s in subs if s not in gone]
        store.save()
    return sum(1 for c in codes if 200 <= c < 300)
