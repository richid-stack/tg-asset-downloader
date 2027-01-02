#!/usr/bin/env python3
"""
Download verified free/open 3D animation & vehicle packs listed in
catalog/free_animations.json and upload them into a dedicated GitHub Release
in TARGET_REPO (default: richid-stack/tg-asset-vault).

- Supports direct HTTP downloads, GitHub repo ZIPs, and Playwright click-throughs
  for free no-login download pages (itch.io free / PWYW "No thanks", MediaFire, Indie Forge).
- Never attempts to bypass logins, paywalls, or CAPTCHA / bot checks.
- Generates manifest.json and SOURCES_AND_LICENSES.md inside the release.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = ROOT / "catalog" / "free_animations.json"
SPLIT_LIMIT = 1900 * 1024 * 1024  # 1900 MiB (safe margin under GitHub's 2 GiB limit)

TARGET_REPO = os.environ.get("TARGET_REPO", "richid-stack/tg-asset-vault")
PRIVATE_REPO_TOKEN = os.environ.get("PRIVATE_REPO_TOKEN", "")
RELEASE_TAG = os.environ.get("RELEASE_TAG", "").strip()
INCLUDE_NONCOMMERCIAL = os.environ.get("INCLUDE_NONCOMMERCIAL", "true").lower() == "true"
INCLUDE_LARGE_CMU = os.environ.get("INCLUDE_LARGE_CMU", "true").lower() == "true"
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"

WORK_DIR = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "free_anim_downloader"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def split_file(file_path: Path, chunk_size: int = SPLIT_LIMIT) -> list[Path]:
    size = file_path.stat().st_size
    if size <= chunk_size:
        return [file_path]
    total = (size + chunk_size - 1) // chunk_size
    parts: list[Path] = []
    with open(file_path, "rb") as src:
        for i in range(1, total + 1):
            p = file_path.with_name(f"{file_path.name}.part{i:02d}of{total:02d}")
            rem = chunk_size
            with open(p, "wb") as dst:
                while rem > 0:
                    buf = src.read(min(rem, 8 * 1024 * 1024))
                    if not buf:
                        break
                    dst.write(buf)
                    rem -= len(buf)
            parts.append(p)
    file_path.unlink()
    return parts


def gh_env() -> dict[str, str]:
    env = dict(os.environ)
    if PRIVATE_REPO_TOKEN:
        env["GH_TOKEN"] = PRIVATE_REPO_TOKEN
    return env


def ensure_release(tag: str) -> set[str]:
    if DRY_RUN:
        return set()
    res = subprocess.run(
        ["gh", "release", "view", tag, "-R", TARGET_REPO, "--json", "assets"],
        env=gh_env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    if res.returncode != 0:
        log(f"Creating release {tag} in {TARGET_REPO}...")
        subprocess.run(
            [
                "gh", "release", "create", tag, "-R", TARGET_REPO,
                "--title", f"Free Game Animations ({tag})",
                "--notes", (
                    "Automated collection of verified free/open 3D game animations, mocap datasets, "
                    "and animated vehicles (CC0, CC-BY, free commercial, and optional CC-BY-NC). "
                    "See `SOURCES_AND_LICENSES.md` and `manifest.json` inside this release for exact "
                    "source URLs, licenses, and required attributions."
                ),
            ],
            env=gh_env(), check=True,
        )
        return set()
    data = json.loads(res.stdout)
    return {a["name"] for a in data.get("assets", [])}


def upload_asset(tag: str, file_path: Path) -> None:
    for attempt in range(1, 4):
        res = subprocess.run(
            ["gh", "release", "upload", tag, str(file_path), "-R", TARGET_REPO, "--clobber"],
            env=gh_env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        if res.returncode == 0:
            return
        log(f"  upload retry {attempt}/3 for {file_path.name}: {(res.stderr or res.stdout)[:160]}")
        time.sleep(5 * attempt)
    raise RuntimeError(f"Upload failed for {file_path.name}")


def download_stream(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, stream=True, headers={"User-Agent": USER_AGENT}, timeout=(30, 300), allow_redirects=True) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=4 * 1024 * 1024):
                if chunk:
                    f.write(chunk)
    if dest.stat().st_size < 1024:
        raise RuntimeError(f"Downloaded file unexpectedly small ({dest.stat().st_size} bytes)")
    return dest


def _check_blocked(page) -> str | None:
    body = (page.title() + " " + page.url).lower()
    if any(k in body for k in ("just a moment", "attention required", "captcha", "verify you are human")):
        return "bot_check_or_captcha"
    return None


def download_itch_free(url: str, dest: Path) -> Path:
    """Use headless Playwright to click itch.io free download / PWYW 'No thanks' link."""
    from playwright.sync_api import sync_playwright

    dest.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(accept_downloads=True, user_agent=USER_AGENT)
        page = context.new_page()
        page.set_default_timeout(30000)
        try:
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_timeout(1500)
            blocked = _check_blocked(page)
            if blocked:
                raise RuntimeError(f"blocked:{blocked}")

            # 1) Click primary "Download Now" or "Download" button
            btn = page.locator("a.buy_btn, button.buy_btn, a.download_btn, .buy_row a").first
            if btn.count() > 0:
                text = (btn.inner_text() or "").strip().lower()
                if "unavailable" in text:
                    raise RuntimeError("unavailable")
                # If it immediately triggers a download, capture it
                try:
                    with page.expect_download(timeout=6000) as dl_info:
                        btn.click()
                    dl = dl_info.value
                    dl.save_as(str(dest))
                    return dest
                except Exception:
                    page.wait_for_timeout(1500)

            # 2) On PWYW dialog/page, click "No thanks, just take me to the downloads"
            direct_link = page.locator("a.direct_download_link, a:has-text('No thanks')").first
            if direct_link.count() > 0:
                direct_link.click()
                page.wait_for_timeout(2000)

            blocked = _check_blocked(page)
            if blocked:
                raise RuntimeError(f"blocked:{blocked}")

            # 3) On downloads list, pick the FIRST free download button (Standard / Free tier)
            # Skip rows mentioning "if you pay" / "$".
            dl_buttons = page.locator(".upload_list_widget .upload")
            count = dl_buttons.count()
            chosen = None
            for i in range(count):
                row = dl_buttons.nth(i)
                row_text = (row.inner_text() or "").lower()
                if "if you pay" in row_text or "pro" in row_text or "source" in row_text:
                    # Prefer explicit free/standard tier first
                    continue
                b = row.locator("a.download_btn").first
                if b.count() > 0:
                    chosen = b
                    break
            if chosen is None:
                chosen = page.locator("a.download_btn").first
            if chosen.count() == 0:
                raise RuntimeError("no_free_download_button_found")

            with page.expect_download(timeout=180000) as dl_info:
                chosen.click()
            dl = dl_info.value
            dl.save_as(str(dest))
            return dest
        finally:
            browser.close()


def download_mediafire(url: str, dest: Path) -> Path:
    """Use headless Playwright to click MediaFire's direct download button (no login/CAPTCHA bypass)."""
    from playwright.sync_api import sync_playwright

    dest.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(accept_downloads=True, user_agent=USER_AGENT)
        page = context.new_page()
        page.set_default_timeout(30000)
        try:
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            blocked = _check_blocked(page)
            if blocked:
                raise RuntimeError(f"blocked:{blocked}")
            dl_btn = page.locator("#downloadButton, a.input.popsok, a[aria-label='Download file']").first
            if dl_btn.count() == 0:
                raise RuntimeError("no_download_button_found")
            with page.expect_download(timeout=180000) as dl_info:
                dl_btn.click()
            dl = dl_info.value
            dl.save_as(str(dest))
            return dest
        finally:
            browser.close()


def download_indie_forge_glb(url: str, dest: Path) -> Path:
    """Use headless Playwright to find/click the .glb download link on Indie Forge Studio."""
    from playwright.sync_api import sync_playwright

    dest.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(accept_downloads=True, user_agent=USER_AGENT)
        page = context.new_page()
        page.set_default_timeout(30000)
        try:
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            blocked = _check_blocked(page)
            if blocked:
                raise RuntimeError(f"blocked:{blocked}")
            # Try explicit .glb href first
            glb_link = page.locator("a[href$='.glb'], a[href*='.glb?'], a:has-text('Download GLB'), a:has-text('Download')").first
            if glb_link.count() == 0:
                raise RuntimeError("no_glb_download_link_found")
            href = glb_link.get_attribute("href")
            if href and ".glb" in href.lower():
                if href.startswith("/"):
                    from urllib.parse import urljoin
                    href = urljoin(url, href)
                return download_stream(href, dest)
            with page.expect_download(timeout=120000) as dl_info:
                glb_link.click()
            dl = dl_info.value
            dl.save_as(str(dest))
            return dest
        finally:
            browser.close()


def build_sources_md(results: list[dict[str, Any]], manual_only: list[dict[str, Any]], tag: str) -> str:
    lines = [
        f"# Free Game Animations & Vehicles — Sources & Licenses (`{tag}`)",
        "",
        "This release is populated automatically by `richid-stack/tg-asset-downloader`.",
        "**Always verify each pack's license and included README before commercial use.**",
        "",
        "## Automated Packs",
        "",
        "| File | Pack | Category | License | Commercial? | Attribution | Status |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        comm = "Yes" if r.get("commercial_ok") else "**NO (NC)**"
        attr = r.get("attribution", "None required" if not r.get("attribution_required") else "Required (check README)")
        lines.append(
            f"| `{r['filename']}` | [{r['name']}]({r['url']}) | `{r['category']}` | "
            f"`{r['license']}` | {comm} | {attr} | `{r['status']}` |"
        )
    lines += [
        "",
        "## Manual-Only / Account-Gated / Unavailable Sources",
        "",
        "These sources require accounts/logins, interactive browser export, or are unavailable, so they are **not** downloaded automatically:",
        "",
        "| Source | Reason |",
        "| --- | --- |",
    ]
    for m in manual_only:
        lines.append(f"| [{m['name']}]({m['url']}) | {m['reason']} |")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    tag = RELEASE_TAG or catalog.get("default_release_tag", "free-animations-2027-01")
    sources = catalog["sources"]
    manual_only = catalog.get("manual_only", [])

    WORK_DIR.mkdir(parents=True, exist_ok=True)
    existing = ensure_release(tag)
    log(f"Target: {TARGET_REPO} release `{tag}` (existing assets: {len(existing)}, dry_run={DRY_RUN})")

    results: list[dict[str, Any]] = []
    uploaded_count = 0
    skipped_count = 0
    failed_count = 0

    for idx, src in enumerate(sources, start=1):
        rec = dict(src)
        filename = src["filename"]

        if not src.get("commercial_ok", True) and not INCLUDE_NONCOMMERCIAL:
            log(f"[{idx}/{len(sources)}] SKIP (non-commercial disabled): {src['id']}")
            rec["status"] = "skipped_noncommercial"
            skipped_count += 1
            results.append(rec)
            continue

        if src.get("large_optional") == "cmu" and not INCLUDE_LARGE_CMU:
            log(f"[{idx}/{len(sources)}] SKIP (large CMU disabled): {src['id']}")
            rec["status"] = "skipped_large_optional"
            skipped_count += 1
            results.append(rec)
            continue

        if filename in existing or f"{filename}.part01of02" in existing:
            log(f"[{idx}/{len(sources)}] SKIP (already in release): {filename}")
            rec["status"] = "skipped_existing"
            skipped_count += 1
            results.append(rec)
            continue

        if DRY_RUN:
            log(f"[{idx}/{len(sources)}] DRY-RUN would fetch: {src['id']} -> {filename} ({src['type']})")
            rec["status"] = "dry_run"
            results.append(rec)
            continue

        dest = WORK_DIR / filename
        if dest.exists():
            dest.unlink()

        t0 = time.time()
        log(f"[{idx}/{len(sources)}] FETCH {src['id']} ({src['type']})...")
        try:
            stype = src["type"]
            if stype in ("direct_url", "github_zip"):
                download_stream(src["url"], dest)
            elif stype == "itch_free":
                download_itch_free(src["url"], dest)
            elif stype == "playwright_mediafire":
                download_mediafire(src["url"], dest)
            elif stype == "playwright_direct_glb":
                download_indie_forge_glb(src["url"], dest)
            else:
                raise RuntimeError(f"unsupported_type:{stype}")

            size = dest.stat().st_size
            parts = split_file(dest)
            sha = sha256_file(parts[0]) if len(parts) == 1 else ""
            for part in parts:
                upload_asset(tag, part)
                part.unlink(missing_ok=True)

            rec["status"] = "uploaded"
            rec["size_bytes"] = size
            rec["sha256"] = sha
            rec["parts"] = [p.name for p in parts]
            uploaded_count += 1
            log(f"  OK {filename} ({size/1048576:.2f} MB, {len(parts)} part(s), {time.time()-t0:.1f}s)")
        except Exception as exc:
            dest.unlink(missing_ok=True)
            msg = str(exc)[:200]
            rec["status"] = f"failed:{msg}"
            failed_count += 1
            log(f"  FAIL {src['id']}: {msg}")
        results.append(rec)

    md_text = build_sources_md(results, manual_only, tag)
    if not DRY_RUN:
        manifest_path = WORK_DIR / "manifest.json"
        md_path = WORK_DIR / "SOURCES_AND_LICENSES.md"
        manifest_path.write_text(
            json.dumps({
                "schema_version": 1,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "release_tag": tag,
                "sources": results,
                "manual_only": manual_only,
            }, indent=2),
            encoding="utf-8",
        )
        md_path.write_text(md_text, encoding="utf-8")
        upload_asset(tag, manifest_path)
        upload_asset(tag, md_path)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write(md_text + f"\n**Summary:** uploaded={uploaded_count}, skipped={skipped_count}, failed={failed_count}\n")

    log(f"DONE: uploaded={uploaded_count}, skipped={skipped_count}, failed={failed_count}")
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    # Do not hard-fail the entire job if a single external site is temporarily blocked/changed
    sys.exit(0)


if __name__ == "__main__":
    main()
