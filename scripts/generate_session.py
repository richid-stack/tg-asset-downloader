#!/usr/bin/env python3
"""Generate a Telethon StringSession locally for GitHub Actions.

Run this script on your own computer (NOT in GitHub Actions):
    pip install telethon
    python scripts/generate_session.py

Copy the printed session string into your public repo's GitHub Secret:
    TG_STRING_SESSION

Treat the session string like a password — anyone with it can access your
Telegram account. Never commit it to git or paste it into chat.
"""

from telethon.sessions import StringSession
from telethon.sync import TelegramClient


def main() -> None:
    raw_api_id = input("Enter your Telegram API ID: ").strip()
    api_id = int(raw_api_id)
    api_hash = input("Enter your Telegram API Hash: ").strip()

    with TelegramClient(StringSession(), api_id, api_hash) as client:
        session_string = client.session.save()
        print("\n=== TG_STRING_SESSION (copy the line below into GitHub Secrets) ===")
        print(session_string)
        print("===================================================================")
        print("\nDo NOT commit this string or share it publicly.")


if __name__ == "__main__":
    main()
