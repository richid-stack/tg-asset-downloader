# tg-asset-downloader

Public GitHub Actions runner that fetches assets/files from Telegram (via Telethon / MTProto, up to **2 GiB per file**) and uploads them directly into a **GitHub Release** in your private repository:

- **Private target repo:** `richid-stack/tg-asset-vault`
- **Public runner repo:** `richid-stack/tg-asset-downloader`

> **Privacy notice:** Because this repo is **public**, its Actions logs are readable by anyone.
> - Downloaded files and `manifest.json` (original filenames, message IDs, SHA-256 hashes) are stored **only inside the private repo's Release**.
> - By default (`verbose_logs: false`), logs only show counts, media types, rounded sizes, and status (`uploaded`, `skipped_duplicate`, etc.) — no chat IDs, titles, message text, or filenames.
> - Leave `verbose_logs` **unchecked** for private Telegram chats.

## Setup (One-Time)

### 1. Create a Fine-Grained GitHub Token for the private repo
1. Go to **GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. Set **Repository access** to **Only select repositories** → pick `richid-stack/tg-asset-vault`.
3. Under **Repository permissions**, set **Contents** to **Read and write**.
4. Generate the token and copy it.

### 2. Get your Telegram API credentials
1. Visit https://my.telegram.org and log in.
2. Open **API development tools** and create an app.
3. Copy your `api_id` and `api_hash`.

### 3. Generate a Telegram Session String (recommended)
A user `StringSession` lets you download from **Saved Messages**, private channels/groups you're in, and files up to **2 GiB**. Run this **locally on your computer**:

```bash
pip install telethon
python scripts/generate_session.py
```

*(Alternative: instead of `TG_STRING_SESSION`, you can set `TG_BOT_TOKEN` from `@BotFather` and add the bot to your channel/group. Telethon uses MTProto so bots also support large files.)*

### 4. Add GitHub Secrets to THIS public repo (`richid-stack/tg-asset-downloader`)
Go to **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Value |
| --- | --- |
| `PRIVATE_REPO_TOKEN` | Fine-grained PAT with `Contents: Read and write` on `tg-asset-vault` |
| `TG_API_ID` | Integer API ID from `my.telegram.org` |
| `TG_API_HASH` | API Hash from `my.telegram.org` |
| `TG_STRING_SESSION` | Output from `scripts/generate_session.py` *(or use `TG_BOT_TOKEN`)* |
| `TG_SOURCE_CHAT` | `me` (Saved Messages), `@channelusername`, or numeric chat ID like `-1001234567890` |

*(Optional)* Add a **Repository variable** `TARGET_REPO` if you ever change the private target repo from `richid-stack/tg-asset-vault`.

## Usage

1. Open the **Actions** tab → **Sync Telegram Assets** → **Run workflow**.
2. Start with **`dry_run: true`** to verify authentication and see how many items match.
3. Run again with **`dry_run: false`** to upload assets into the private repo's Release (default tag: `tg-assets-YYYY-MM`).
4. Reruns automatically skip assets already present in any release.
5. A scheduled run scans the whole chat every day at 02:00 UTC and fetches only new files.

### Notes & Limits
- **2 GiB per file:** GitHub Releases caps each individual release asset at 2 GiB; larger files are skipped.
- **No git bloat:** Files are streamed to `$RUNNER_TEMP`, uploaded one at a time, and immediately deleted. Nothing is committed to git.
- **Manifest:** A `manifest.json` file mapping each `msg<id>_...` release asset back to its original filename, date, size, and SHA-256 hash is maintained inside the private release itself.
