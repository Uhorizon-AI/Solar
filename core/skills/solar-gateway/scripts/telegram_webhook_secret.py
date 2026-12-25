#!/usr/bin/env python3
"""Secret Telegram must send back on every update to /webhook/telegram.

Derived from the bot token, so there is nothing extra to configure: the script that
registers the webhook and the bridge that receives it compute the same value. The
derivation is one-way, so the secret does not reveal the token.
"""
import hashlib
import hmac
import os
import sys


def derive(bot_token: str) -> str:
    """Hex digest: inside the characters Telegram accepts in `secret_token`."""
    return hmac.new(bot_token.encode("utf-8"), b"solar-telegram-webhook-v1", hashlib.sha256).hexdigest()


if __name__ == "__main__":
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not token:
        sys.exit("Missing TELEGRAM_BOT_TOKEN")
    print(derive(token), end="")
