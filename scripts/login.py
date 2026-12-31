#!/usr/bin/env python3
"""Sign in to Telegram from GitHub Actions and store the session as a secret.

The login code is read from the repository variable TG_LOGIN_CODE. The session
string is piped straight into `gh secret set` and is never printed, because
this repository's logs are public.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import time

import requests
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

CODE_VARIABLE = "TG_LOGIN_CODE"
WAIT_SECONDS = 600


def clean_code(raw: str) -> str:
    return re.sub(r"\D", "", raw)


async def login() -> None:
    needed = ("TG_API_ID", "TG_API_HASH", "TG_PHONE", "GH_TOKEN", "REPO")
    missing = [n for n in needed if not os.getenv(n, "").strip()]
    if missing:
        raise SystemExit("Missing secrets: " + ", ".join("PRIVATE_REPO_TOKEN" if n == "GH_TOKEN" else n for n in missing))
    env = {n: os.environ[n].strip() for n in needed}

    api = f"https://api.github.com/repos/{env['REPO']}/actions"
    gh = requests.Session()
    gh.headers.update({"Authorization": f"Bearer {env['GH_TOKEN']}", "Accept": "application/vnd.github+json"})

    # Fail before Telegram sends a code if the token cannot finish the job.
    for path, permission in (("secrets/public-key", "Secrets: Read and write"), ("variables", "Variables: Read and write")):
        if not gh.get(f"{api}/{path}", timeout=30).ok:
            raise SystemExit(f"The token needs '{permission}' on {env['REPO']}.")
    gh.delete(f"{api}/variables/{CODE_VARIABLE}", timeout=30)  # drop any old code

    client = TelegramClient(StringSession(), int(env["TG_API_ID"]), env["TG_API_HASH"])
    await client.connect()
    try:
        sent = await client.send_code_request(env["TG_PHONE"])
        print(f"Code sent. Within 10 minutes, add a repository variable named {CODE_VARIABLE} with the code:")
        print(f"https://github.com/{env['REPO']}/settings/variables/actions/new", flush=True)

        deadline = time.monotonic() + WAIT_SECONDS
        code = ""
        while not code:
            if time.monotonic() > deadline:
                raise SystemExit("No code arrived in time. Run the workflow again.")
            await asyncio.sleep(5)
            resp = gh.get(f"{api}/variables/{CODE_VARIABLE}", timeout=30)
            if resp.status_code == 200:
                code = clean_code(resp.json().get("value", ""))

        try:
            await client.sign_in(env["TG_PHONE"], code, phone_code_hash=sent.phone_code_hash)
        except SessionPasswordNeededError:
            password = os.getenv("TG_2FA_PASSWORD", "")
            if not password:
                raise SystemExit("Your account has a 2-step password. Add the TG_2FA_PASSWORD secret and run again.")
            await client.sign_in(password=password)

        subprocess.run(
            ["gh", "secret", "set", "TG_STRING_SESSION", "--repo", env["REPO"]],
            input=client.session.save(), text=True, check=True, capture_output=True,
        )
        print("Signed in. TG_STRING_SESSION is saved.")
    finally:
        gh.delete(f"{api}/variables/{CODE_VARIABLE}", timeout=30)
        await client.disconnect()


def main() -> int:
    try:
        asyncio.run(login())
    except Exception as exc:  # public logs: never echo details
        print(f"Login failed: {exc.__class__.__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
