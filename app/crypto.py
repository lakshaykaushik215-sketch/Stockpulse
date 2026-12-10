"""Encrypts each person's broker login details before they are stored or backed up.

The key no longer depends on the Telegram bot token, so changing the token doesn't lose
everyone's linked brokers. Key order:
  1. SECRET_KEY from the host's settings, if set
  2. a random master key made on first start, kept in the owner's backup in Telegram
Details saved by older versions (key made from the bot token) can still be read, and are
re-encrypted with the new key on startup.
"""
import base64
import hashlib
import json
import os
import secrets

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from . import config


def _fernet(seed: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("stockpulse-creds:" + seed).encode()).digest()))


class Crypto:
    def __init__(self, store=None):
        self.store = store

    def _keys(self) -> list[Fernet]:
        keys = []
        if os.getenv("SECRET_KEY", "").strip():
            keys.append(_fernet(os.environ["SECRET_KEY"].strip()))
        mk = (self.store.root.get("master_key") if self.store else None)
        if mk:
            keys.append(_fernet("master:" + mk))
        keys.append(_fernet(config.TELEGRAM_BOT_TOKEN or "stockpulse-local"))    # older versions
        return keys

    def ensure_master_key(self) -> bool:
        """Make the random master key if there isn't one. Call after restoring backups."""
        if self.store is None or self.store.root.get("master_key"):
            return False
        self.store.root["master_key"] = secrets.token_urlsafe(32)
        return True

    def encrypt_json(self, obj) -> str:
        return self._keys()[0].encrypt(json.dumps(obj).encode()).decode()

    def decrypt_json(self, token: str):
        return json.loads(MultiFernet(self._keys()).decrypt(token.encode()))

    def rotate_all(self) -> int:
        """Re-encrypt every saved login with the current key. Returns how many changed."""
        if self.store is None:
            return 0
        bc = self.store.root.get("broker_creds") or {}
        keys = self._keys()
        mf = MultiFernet(keys)
        n = 0
        for uid, tok in list(bc.items()):
            try:
                keys[0].decrypt(tok.encode())
                continue                      # already on the current key
            except InvalidToken:
                pass
            try:
                bc[uid] = mf.rotate(tok.encode()).decode()
                n += 1
            except InvalidToken:
                continue
        return n
