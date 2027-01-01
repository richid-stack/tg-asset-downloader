#!/usr/bin/env python3
"""Fetch assets from Telegram and upload them to a private GitHub Release.

Designed to run inside a public GitHub Actions repository (unlimited runner
minutes) while keeping downloaded assets, metadata manifests, and release
access strictly inside a private target repository.

Security notes:
  - Actions logs of a PUBLIC repo are publicly readable. By default
    (VERBOSE_LOGS=false), this script omits chat IDs, chat titles, message
    text, and raw filenames from stdout/stderr.
  - Downloaded files are streamed to a temporary directory, uploaded one by
    one to the private release, and deleted immediately afterwards.
  - An exact mapping manifest (`manifest.json`) is stored inside the private
    release itself, never committed to either repository.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.types import (
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
    Message,
)

GITHUB_API_BASE = "https://api.github.com"
GITHUB_ASSET_LIMIT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB GitHub Release asset cap
MANIFEST_ASSET_NAME = "manifest.json"
PART_BYTES = 1900 * 1024 * 1024  # bigger files are stored as numbered parts
MAX_ASSET_NAME_LEN = 120


@dataclass(frozen=True)
class Config:
    tg_api_id: int
    tg_api_hash: str
    tg_source_chat: str
    tg_string_session: str | None
    tg_bot_token: str | None
    target_repo: str
    github_token: str
    release_tag: str
    release_name: str
    limit: int
    min_message_id: int
    media_filter: str
    include_extensions: tuple[str, ...]
    dry_run: bool
    verbose_logs: bool
    temp_dir: Path


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_extensions(raw: str | None) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return ()
    exts: list[str] = []
    for item in raw.split(","):
        ext = item.strip().lower()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = f".{ext}"
        exts.append(ext)
    return tuple(dict.fromkeys(exts))


def parse_chat_target(raw: str) -> str | int:
    value = raw.strip()
    if value.lower() in {"me", "self", "saved", "saved_messages"}:
        return "me"
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def sanitize_asset_name(
    message_id: int,
    original_name: str | None,
    mime_type: str | None = None,
    fallback_ext: str = ".bin",
) -> str:
    """Build a deterministic, collision-free GitHub Release asset name.

    GitHub normalizes spaces and special characters in uploaded release asset
    names, so normalizing up front guarantees reliable duplicate checks.
    """
    prefix = f"msg{message_id}_"
    name = Path(original_name).name if original_name else ""
    stem = Path(name).stem if name else "asset"
    ext = Path(name).suffix.lower() if name else ""

    if not ext and mime_type:
        guessed = mimetypes.guess_extension(mime_type.split(";")[0].strip())
        if guessed:
            ext = ".jpg" if guessed == ".jpe" else guessed.lower()
    if not ext:
        ext = fallback_ext.lower()

    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "asset"
    safe_ext = re.sub(r"[^A-Za-z0-9.]+", "", ext)
    if safe_ext and not safe_ext.startswith("."):
        safe_ext = f".{safe_ext}"
    if len(safe_ext) > 16:
        safe_ext = safe_ext[:16]

    max_stem_len = max(8, MAX_ASSET_NAME_LEN - len(prefix) - len(safe_ext))
    if len(safe_stem) > max_stem_len:
        safe_stem = safe_stem[:max_stem_len].rstrip("._-") or "asset"

    return f"{prefix}{safe_stem}{safe_ext}"


def classify_message_media(message: Message) -> tuple[str | None, str | None, str | None, int | None]:
    """Return (kind, original_filename, mime_type, size_bytes) or Nones."""
    if not getattr(message, "media", None):
        return None, None, None, None

    if getattr(message, "photo", None):
        file_obj = getattr(message, "file", None)
        size = getattr(file_obj, "size", None)
        name = f"photo_{message.id}.jpg"
        return "photos", name, "image/jpeg", size

    doc = getattr(message, "document", None)
    if not doc:
        return None, None, None, None

    attrs = getattr(doc, "attributes", []) or []
    filename: str | None = None
    kind = "documents"

    for attr in attrs:
        if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
            filename = attr.file_name
        elif isinstance(attr, DocumentAttributeVideo):
            kind = "videos"
        elif isinstance(attr, DocumentAttributeAudio):
            kind = "audio"

    mime_type = getattr(doc, "mime_type", None) or None
    if kind == "documents" and mime_type:
        if mime_type.startswith("video/"):
            kind = "videos"
        elif mime_type.startswith("audio/"):
            kind = "audio"
        elif mime_type.startswith("image/"):
            kind = "photos"

    size = getattr(doc, "size", None)
    if not filename:
        file_obj = getattr(message, "file", None)
        ext = getattr(file_obj, "ext", None) or ""
        filename = f"{kind[:-1] if kind.endswith('s') else kind}_{message.id}{ext}"

    return kind, filename, mime_type, size


def matches_media_filter(kind: str | None, media_filter: str) -> bool:
    if not kind:
        return False
    selected = media_filter.strip().lower()
    if not selected or selected == "all":
        return True
    return kind == selected


def matches_extensions(asset_name: str, include_extensions: tuple[str, ...]) -> bool:
    if not include_extensions:
        return True
    return Path(asset_name).suffix.lower() in include_extensions


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def part_names(asset_name: str, size: int) -> list[str]:
    """Release names for a file: itself, or numbered parts if it is too big."""
    if size <= PART_BYTES:
        return [asset_name]
    total = -(-size // PART_BYTES)
    return [f"{asset_name}.part{i:02d}of{total:02d}" for i in range(1, total + 1)]


def write_part(source: Path, dest: Path, index: int) -> None:
    """Copy the index-th (from 0) PART_BYTES slice of source into dest."""
    with source.open("rb") as src, dest.open("wb") as out:
        src.seek(index * PART_BYTES)
        left = PART_BYTES
        while left:
            chunk = src.read(min(left, 1024 * 1024))
            if not chunk:
                break
            out.write(chunk)
            left -= len(chunk)


def file_keys(file_id: int | None, name: str | None, size: int | None) -> set[tuple]:
    """Ways to recognise the same file again when it is posted twice."""
    keys: set[tuple] = set()
    if file_id:
        keys.add(("id", file_id))
    if name and size:
        keys.add(("file", name, size))
    return keys


def merge_manifest(existing: dict[str, Any] | None, new_entries: list[dict[str, Any]]) -> dict[str, Any]:
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    by_asset: dict[str, dict[str, Any]] = {}
    if existing and isinstance(existing.get("assets"), list):
        for entry in existing["assets"]:
            key = entry.get("asset_name")
            if key:
                by_asset[key] = entry
    for entry in new_entries:
        key = entry.get("asset_name")
        if key:
            by_asset[key] = entry

    assets = sorted(by_asset.values(), key=lambda e: (e.get("message_id", 0), e.get("asset_name", "")))
    return {
        "schema_version": 1,
        "updated_at": now,
        "asset_count": len(assets),
        "assets": assets,
    }


class GitHubReleaseClient:
    def __init__(self, repo: str, token: str, session: requests.Session | None = None) -> None:
        if "/" not in repo or len(repo.split("/")) != 2:
            raise ValueError("TARGET_REPO must be in 'owner/repo' format.")
        self.repo = repo.strip()
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "tg-asset-downloader/1.0",
            }
        )

    def _raise_for_status(self, resp: requests.Response, action: str) -> None:
        if resp.ok:
            return
        if resp.status_code in {401, 403}:
            raise RuntimeError(
                f"GitHub API {resp.status_code} during {action}. "
                "Verify PRIVATE_REPO_TOKEN is valid and has 'Contents: Read and write' "
                "access to the target private repository."
            )
        if resp.status_code == 404:
            raise RuntimeError(
                f"GitHub API 404 during {action}. "
                "Verify TARGET_REPO exists and PRIVATE_REPO_TOKEN is scoped to it."
            )
        raise RuntimeError(f"GitHub API {resp.status_code} during {action}: {resp.text[:300]}")

    def get_or_create_release(self, tag: str, name: str, dry_run: bool = False) -> dict[str, Any]:
        url = f"{GITHUB_API_BASE}/repos/{self.repo}/releases/tags/{tag}"
        resp = self.session.get(url, timeout=30)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code != 404:
            self._raise_for_status(resp, "fetch release by tag")

        if dry_run:
            return {"id": None, "tag_name": tag, "upload_url": "", "assets": []}

        create_url = f"{GITHUB_API_BASE}/repos/{self.repo}/releases"
        payload = {
            "tag_name": tag,
            "name": name,
            "body": "Automated Telegram asset archive uploaded from tg-asset-downloader.",
            "draft": False,
            "prerelease": False,
        }
        create_resp = self.session.post(create_url, json=payload, timeout=30)
        if create_resp.status_code == 422:
            # Retry lookup in case a concurrent run just created it or a tag exists.
            retry = self.session.get(url, timeout=30)
            if retry.status_code == 200:
                return retry.json()
        self._raise_for_status(create_resp, "create release")
        return create_resp.json()

    def list_releases(self) -> list[dict[str, Any]]:
        releases: list[dict[str, Any]] = []
        page = 1
        while True:
            url = f"{GITHUB_API_BASE}/repos/{self.repo}/releases"
            resp = self.session.get(url, params={"per_page": 100, "page": page}, timeout=30)
            self._raise_for_status(resp, "list releases")
            batch = resp.json()
            releases.extend(batch)
            if len(batch) < 100:
                return releases
            page += 1

    def archived_names(self) -> set[str]:
        """Names of fully uploaded assets in every release, so a new month does not refetch."""
        return {
            asset["name"]
            for release in self.list_releases()
            for asset in self.list_assets(release["id"])
            if asset.get("state", "uploaded") == "uploaded" and asset["name"] != MANIFEST_ASSET_NAME
        }

    def archived_keys(self) -> set[tuple]:
        """File keys recorded in the manifest of every release."""
        keys: set[tuple] = set()
        for release in self.list_releases():
            for asset in self.list_assets(release["id"]):
                if asset["name"] != MANIFEST_ASSET_NAME or asset.get("state", "uploaded") != "uploaded":
                    continue
                manifest = self.download_asset_json(asset["id"]) or {}
                for e in manifest.get("assets", []):
                    keys |= file_keys(e.get("tg_file_id"), e.get("original_name"), e.get("size_bytes"))
        return keys

    def list_assets(self, release_id: int) -> list[dict[str, Any]]:
        assets: list[dict[str, Any]] = []
        page = 1
        while True:
            url = f"{GITHUB_API_BASE}/repos/{self.repo}/releases/{release_id}/assets"
            resp = self.session.get(url, params={"per_page": 100, "page": page}, timeout=30)
            self._raise_for_status(resp, "list release assets")
            batch = resp.json()
            if not batch:
                break
            assets.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return assets

    def download_asset_json(self, asset_id: int) -> dict[str, Any] | None:
        url = f"{GITHUB_API_BASE}/repos/{self.repo}/releases/assets/{asset_id}"
        headers = {"Accept": "application/octet-stream"}
        resp = self.session.get(url, headers=headers, timeout=60, allow_redirects=True)
        if resp.status_code == 404:
            return None
        self._raise_for_status(resp, "download manifest asset")
        try:
            data = resp.json()
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    def delete_asset(self, asset_id: int) -> None:
        url = f"{GITHUB_API_BASE}/repos/{self.repo}/releases/assets/{asset_id}"
        resp = self.session.delete(url, timeout=30)
        if resp.status_code == 404:
            return
        self._raise_for_status(resp, "delete release asset")

    def upload_asset(
        self,
        upload_url_template: str,
        file_path: Path,
        asset_name: str,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        upload_base = upload_url_template.split("{", 1)[0]
        file_size = file_path.stat().st_size
        if file_size >= GITHUB_ASSET_LIMIT_BYTES:
            raise ValueError(f"Asset exceeds GitHub's 2 GiB release limit ({format_size(file_size)}).")

        headers = {
            "Content-Type": content_type or "application/octet-stream",
            "Content-Length": str(file_size),
        }
        with file_path.open("rb") as fh:
            resp = self.session.post(
                upload_base,
                params={"name": asset_name},
                headers=headers,
                data=fh,
                timeout=(30, 1800),
            )
        self._raise_for_status(resp, "upload release asset")
        return resp.json()


def load_config() -> Config:
    missing: list[str] = []

    def require(name: str) -> str:
        val = os.getenv(name, "").strip()
        if not val:
            missing.append(name)
        return val

    raw_api_id = require("TG_API_ID")
    tg_api_hash = require("TG_API_HASH")
    tg_source_chat = require("TG_SOURCE_CHAT")
    target_repo = require("TARGET_REPO")
    github_token = require("PRIVATE_REPO_TOKEN")

    tg_string_session = os.getenv("TG_STRING_SESSION", "").strip() or None
    tg_bot_token = os.getenv("TG_BOT_TOKEN", "").strip() or None
    if not tg_string_session and not tg_bot_token:
        missing.append("TG_STRING_SESSION (or TG_BOT_TOKEN)")

    if missing:
        raise SystemExit(
            "Missing required environment variables / GitHub Secrets:\n  - "
            + "\n  - ".join(missing)
            + "\nSee README.md for setup instructions."
        )

    try:
        tg_api_id = int(raw_api_id)
    except ValueError as exc:
        raise SystemExit("TG_API_ID must be an integer from https://my.telegram.org.") from exc

    default_tag = f"tg-assets-{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m')}"
    release_tag = os.getenv("RELEASE_TAG", "").strip() or default_tag
    release_name = os.getenv("RELEASE_NAME", "").strip() or f"Telegram Assets ({release_tag})"

    raw_limit = os.getenv("SCAN_LIMIT", "50").strip()
    try:
        limit = int(raw_limit) if raw_limit else 50
    except ValueError as exc:
        raise SystemExit("SCAN_LIMIT must be an integer (0 means unlimited).") from exc

    raw_min_id = os.getenv("MIN_MESSAGE_ID", "0").strip()
    try:
        min_message_id = int(raw_min_id) if raw_min_id else 0
    except ValueError as exc:
        raise SystemExit("MIN_MESSAGE_ID must be an integer.") from exc

    media_filter = (os.getenv("MEDIA_FILTER", "all").strip() or "all").lower()
    valid_filters = {"all", "documents", "photos", "videos", "audio"}
    if media_filter not in valid_filters:
        raise SystemExit(f"MEDIA_FILTER must be one of: {', '.join(sorted(valid_filters))}.")

    runner_temp = os.getenv("RUNNER_TEMP", "").strip()
    base_tmp = Path(runner_temp) if runner_temp else Path(tempfile.gettempdir())
    temp_dir = base_tmp / "tg_asset_downloader"

    return Config(
        tg_api_id=tg_api_id,
        tg_api_hash=tg_api_hash,
        tg_source_chat=tg_source_chat,
        tg_string_session=tg_string_session,
        tg_bot_token=tg_bot_token,
        target_repo=target_repo,
        github_token=github_token,
        release_tag=release_tag,
        release_name=release_name,
        limit=max(0, limit),
        min_message_id=max(0, min_message_id),
        media_filter=media_filter,
        include_extensions=parse_extensions(os.getenv("INCLUDE_EXTENSIONS")),
        dry_run=parse_bool(os.getenv("DRY_RUN"), default=False),
        verbose_logs=parse_bool(os.getenv("VERBOSE_LOGS"), default=False),
        temp_dir=temp_dir,
    )


async def download_message_with_retry(message: Message, dest_path: Path, max_retries: int = 3) -> Path | None:
    for attempt in range(1, max_retries + 1):
        try:
            result = await message.download_media(file=str(dest_path))
            return Path(result) if result else None
        except FloodWaitError as exc:
            wait_s = int(exc.seconds) + 2
            print(f"  Telegram FloodWait encountered; sleeping {wait_s}s (attempt {attempt}/{max_retries}).")
            await asyncio.sleep(wait_s)
    raise RuntimeError("Exceeded retry limit due to Telegram FloodWaitError.")


async def resolve_chat_entity(client: TelegramClient, chat_target: str | int) -> Any:
    try:
        return await client.get_entity(chat_target)
    except ValueError:
        # Fresh StringSessions have an empty entity cache; populating dialogs
        # allows numeric channel/group IDs (-100...) to resolve reliably.
        await client.get_dialogs()
        return await client.get_entity(chat_target)


async def run_sync(cfg: Config) -> int:
    gh = GitHubReleaseClient(cfg.target_repo, cfg.github_token)
    release = gh.get_or_create_release(cfg.release_tag, cfg.release_name, dry_run=cfg.dry_run)
    release_id = release.get("id")
    upload_url = release.get("upload_url", "")

    existing_assets: dict[str, dict[str, Any]] = {}
    if release_id is not None:
        for asset in gh.list_assets(release_id):
            # A broken earlier upload blocks its own name; remove it and retry.
            if asset.get("state", "uploaded") != "uploaded" and not cfg.dry_run:
                gh.delete_asset(asset["id"])
                continue
            existing_assets[asset["name"]] = asset
    archived = gh.archived_names()
    known_files = gh.archived_keys()

    existing_manifest: dict[str, Any] | None = None
    manifest_asset = existing_assets.get(MANIFEST_ASSET_NAME)
    if manifest_asset and not cfg.dry_run:
        existing_manifest = gh.download_asset_json(manifest_asset["id"])

    print(
        f"Target release tag: {cfg.release_tag} | "
        f"existing assets: {len(existing_assets)} | "
        f"filter: {cfg.media_filter} | "
        f"scan limit: {'all' if cfg.limit == 0 else cfg.limit} | "
        f"dry_run: {cfg.dry_run}"
    )

    cfg.temp_dir.mkdir(parents=True, exist_ok=True)
    counts = {
        "scanned": 0,
        "matched": 0,
        "uploaded": 0,
        "skipped_duplicate": 0,
        "failed": 0,
    }
    new_manifest_entries: list[dict[str, Any]] = []

    def save_manifest() -> None:
        updated = merge_manifest(existing_manifest, new_manifest_entries)
        path = cfg.temp_dir / MANIFEST_ASSET_NAME
        path.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
        try:
            old = existing_assets.get(MANIFEST_ASSET_NAME)
            if old and old.get("id"):
                gh.delete_asset(old["id"])
            existing_assets[MANIFEST_ASSET_NAME] = gh.upload_asset(
                upload_url, path, MANIFEST_ASSET_NAME, content_type="application/json"
            )
        finally:
            path.unlink(missing_ok=True)

    session = StringSession(cfg.tg_string_session) if cfg.tg_string_session else StringSession()
    client = TelegramClient(session, cfg.tg_api_id, cfg.tg_api_hash)

    try:
        if cfg.tg_string_session:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError(
                    "TG_STRING_SESSION is invalid or expired. "
                    "Run the Log in to Telegram workflow again."
                )
        else:
            await client.start(bot_token=cfg.tg_bot_token)

        chat_target = parse_chat_target(cfg.tg_source_chat)
        entity = await resolve_chat_entity(client, chat_target)

        iter_kwargs: dict[str, Any] = {"limit": None if cfg.limit == 0 else cfg.limit}
        if cfg.min_message_id > 0:
            iter_kwargs["min_id"] = cfg.min_message_id

        async for message in client.iter_messages(entity, **iter_kwargs):
            counts["scanned"] += 1
            kind, original_name, mime_type, size_bytes = classify_message_media(message)
            if not matches_media_filter(kind, cfg.media_filter):
                continue

            asset_name = sanitize_asset_name(message.id, original_name, mime_type)
            if not matches_extensions(asset_name, cfg.include_extensions):
                continue

            counts["matched"] += 1
            label = f"item {counts['matched']} ({kind}, {format_size(size_bytes) if size_bytes else 'unknown size'})"
            if cfg.verbose_logs:
                label = f"msg={message.id} {asset_name} ({kind}, {format_size(size_bytes) if size_bytes else 'unknown size'})"

            if asset_name in archived or (size_bytes and set(part_names(asset_name, size_bytes)) <= archived):
                counts["skipped_duplicate"] += 1
                print(f"[SKIP] {label} - already archived")
                continue

            media = getattr(message, "photo", None) or getattr(message, "document", None)
            file_id = getattr(media, "id", None)
            keys = file_keys(file_id, original_name, size_bytes)
            if keys & known_files:
                counts["skipped_duplicate"] += 1
                print(f"[SKIP] {label} - same file already archived")
                continue

            if cfg.dry_run:
                known_files |= keys
                print(f"[DRY-RUN] Would upload {label}")
                continue

            dest_path = cfg.temp_dir / asset_name
            downloaded: Path | None = None
            try:
                downloaded = await download_message_with_retry(message, dest_path)
                if not downloaded or not downloaded.exists():
                    counts["failed"] += 1
                    print(f"[FAIL] {label} - empty download")
                    continue

                actual_size = downloaded.stat().st_size
                digest = sha256_file(downloaded)
                content_type = mime_type or mimetypes.guess_type(asset_name)[0] or "application/octet-stream"
                names = part_names(asset_name, actual_size)
                for index, name in enumerate(names):
                    if name in archived:
                        continue
                    piece = downloaded
                    if len(names) > 1:
                        piece = cfg.temp_dir / name
                        write_part(downloaded, piece, index)
                    try:
                        existing_assets[name] = gh.upload_asset(upload_url, piece, name, content_type=content_type)
                    finally:
                        if piece != downloaded:
                            piece.unlink(missing_ok=True)
                counts["uploaded"] += 1

                msg_date = message.date.astimezone(dt.timezone.utc).isoformat() if message.date else None
                new_manifest_entries.append(
                    {
                        "message_id": message.id,
                        "message_date": msg_date,
                        "media_kind": kind,
                        "original_name": original_name,
                        "asset_name": asset_name,
                        "parts": names,
                        "tg_file_id": file_id,
                        "mime_type": content_type,
                        "size_bytes": actual_size,
                        "sha256": digest,
                        "uploaded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    }
                )
                print(f"[OK] Uploaded {label}")
                save_manifest()
                known_files |= keys
            except Exception as exc:
                counts["failed"] += 1
                err_msg = str(exc) if cfg.verbose_logs else exc.__class__.__name__
                print(f"[FAIL] {label} - {err_msg}")
            finally:
                if downloaded and downloaded.exists():
                    downloaded.unlink(missing_ok=True)
                if dest_path.exists():
                    dest_path.unlink(missing_ok=True)

    finally:
        await client.disconnect()
        shutil.rmtree(cfg.temp_dir, ignore_errors=True)

    print(
        "\nSummary: "
        f"scanned={counts['scanned']}, "
        f"matched={counts['matched']}, "
        f"uploaded={counts['uploaded']}, "
        f"skipped_duplicate={counts['skipped_duplicate']}, "
        f"failed={counts['failed']}"
    )
    return 1 if counts["failed"] > 0 else 0


def main() -> int:
    cfg = load_config()
    return asyncio.run(run_sync(cfg))


if __name__ == "__main__":
    sys.exit(main())
