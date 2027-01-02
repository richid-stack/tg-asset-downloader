# tg-asset-downloader

Public GitHub Actions runner that fetches assets/files from Telegram (via Telethon / MTProto, splitting files over 1900 MiB) and uploads them directly into a **GitHub Release** in your private repository:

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

### 3. Add GitHub Secrets to this repo
**Settings → Secrets and variables → Actions**: `PRIVATE_REPO_TOKEN`, `TG_API_ID`, `TG_API_HASH`, `TG_PHONE` (with country code), and `TG_2FA_PASSWORD` if you use two-step verification. `TG_SOURCE_CHAT` is optional (default: Saved Messages).

The token needs access to both repos, with **Contents**, **Secrets** and **Variables** set to **Read and write**.

### 4. Log in
Run **Actions → Log in to Telegram**. When the code arrives, add a repository variable `TG_LOGIN_CODE` containing it. The workflow saves the session secret and deletes the variable.

## Usage

1. Open the **Actions** tab → **Sync Telegram Assets** → **Run workflow**.
2. Start with **`dry_run: true`** to verify authentication and see how many items match.
3. Run again with **`dry_run: false`** to upload assets into the private repo's Release (default tag: `tg-assets-YYYY-MM`).
4. Reruns automatically skip assets already present in any release.
5. A scheduled run scans the whole chat every day at 02:00 UTC and fetches only new files.

### Notes & Limits
- **Big files:** anything over 1900 MiB is uploaded as `name.part01of02`, `name.part02of02`. Download all parts and run `cat name.part* > name` (Windows: `copy /b name.part01of02+name.part02of02 name`).
- **No repeats:** a file posted or forwarded again is skipped.
- **No git bloat:** Files are streamed to `$RUNNER_TEMP`, uploaded one at a time, and immediately deleted. Nothing is committed to git.
- **Manifest:** A `manifest.json` file mapping each `msg<id>_...` release asset back to its original filename, date, size, and SHA-256 hash is maintained inside the private release itself.

## Free 3D Models, Animations & Mocap

- **Sync Free Game Animations** (`.github/workflows/sync-free-animations.yml`) populates `free-animations-2027-01` from `catalog/free_animations.json`.
- **Sync Free 3D Models & Mocap** (`.github/workflows/sync-free-models.yml`) populates `free-models-2027-01` in resumable ≤1.65 GiB ZIP chunks from open Hugging Face datasets (Microsoft Rocketbox rigged humans & NPC mocap, Parkour mocap, 100STYLE, RoboCasa365, Google Scanned Objects, NVIDIA SimReady, PLATEAU city tiles, Objaverse Clean), Poly Haven CC0 models, FreeGameUI CC0 building/vehicle kits, Blendkit free API, and optional `SKETCHFAB_API_TOKEN`.
- See [`docs/MEGASCANS_AND_MANUAL_CHECKLIST.md`](docs/MEGASCANS_AND_MANUAL_CHECKLIST.md) for claiming the free Quixel Megascans library on Fab, downloading via `StarksLabs/epic-fab`, and grabbing high-ROI manual packs.

