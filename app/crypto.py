"""Encrypts each person's Angel One login details before they are stored or backed up."""
import base64
import hashlib
import json
import os

from cryptography.fernet import Fernet

from . import config


class Crypto:
    def __init__(self):
        seed = os.getenv("SECRET_KEY") or config.TELEGRAM_BOT_TOKEN or "stockpulse-local"
        key = base64.urlsafe_b64encode(hashlib.sha256(("stockpulse-creds:" + seed).encode()).digest())
        self.f = Fernet(key)

    def encrypt_json(self, obj) -> str:
        return self.f.encrypt(json.dumps(obj).encode()).decode()

    def decrypt_json(self, token: str):
        return json.loads(self.f.decrypt(token.encode()))
