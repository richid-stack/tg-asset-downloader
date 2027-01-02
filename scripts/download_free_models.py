#!/usr/bin/env python3
"""
Download curated free/open 3D model and mocap packs listed in
catalog/free_models.json and upload them as <=1.65 GiB standalone ZIP chunks
into a private GitHub Release (default: richid-stack/tg-asset-vault).

Supported source types:
  - hf_dataset: Hugging Face public datasets (with optional metadata.jsonl filtering)
  - polyhaven_models: Poly Haven CC0 glTF + textures API
  - freegameui_kits: Direct no-auth CC0 GLB kits from 3d.freegameui.net
  - blendkit_search: Polite free-model search/download from blendkit.com API
  - sketchfab_search: Official Sketchfab Data API v3 (only when SKETCHFAB_API_TOKEN is set)

Security / compliance notes:
  - Never attempts to bypass logins, paywalls, CAPTCHAs, or Cloudflare challenges.
  - Keeps GitHub Actions runner disk usage bounded by streaming each chunk ZIP,
    uploading it immediately to the private release, and deleting it locally.
  - Stores manifest.json and SOURCES_AND_LICENSES.md inside the private release.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

import requests

ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = ROOT / "catalog" / "free_models.json"
DEFAULT_CHUNK_LIMIT = 1650 * 1024 * 1024  # 1650 MiB safe margin under GitHub's 2 GiB cap

TARGET_REPO = os.environ.get("TARGET_REPO", "richid-stack/tg-asset-vault")
PRIVATE_REPO_TOKEN = os.environ.get("PRIVATE_REPO_TOKEN", "")
RELEASE_TAG = os.environ.get("RELEASE_TAG", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"

INCLUDE_WAVE1 = os.environ.get("INCLUDE_WAVE1", "true").lower() == "true"
INCLUDE_WAVE2 = os.environ.get("INCLUDE_WAVE2", "true").lower() == "true"
INCLUDE_WAVE3 = os.environ.get("INCLUDE_WAVE3", "true").lower() == "true"
INCLUDE_BLENDKIT = os.environ.get("INCLUDE_BLENDKIT", "true").lower() == "true"
INCLUDE_SKETCHFAB_API = os.environ.get("INCLUDE_SKETCHFAB_API", "true").lower() == "true"
ONLY_SOURCES = {
    s.strip() for s in os.environ.get("ONLY_SOURCES", "").split(",") if s.strip()
}

SKETCHFAB_API_TOKEN = os.environ.get("SKETCHFAB_API_TOKEN", "").strip()
WORK_DIR = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "free_models_downloader"
USER_AGENT = "tg-asset-downloader/1.0 (+https://github.com/richid-stack/tg-asset-downloader)"

STORED_EXTS = {
    ".glb", ".zip", ".rar", ".7z", ".png", ".jpg", ".jpeg", ".webp", ".ktx2", ".hdr", ".exr", ".mp4",
}


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def gh_env() -> dict[str, str]:
    env = dict(os.environ)
    if PRIVATE_REPO_TOKEN:
        env["GH_TOKEN"] = PRIVATE_REPO_TOKEN
    return env


def parse_next_link(link_header: str | None) -> str | None:
    """Extract rel='next' URL from an HTTP Link header."""
    if not link_header:
        return None
    for part in link_header.split(","):
        if 'rel="next"' in part:
            m = re.search(r"<([^>]+)>", part)
            if m:
                return m.group(1)
    return None


def plan_batches(
    items: list[tuple[str, int]],
    chunk_limit: int = DEFAULT_CHUNK_LIMIT,
) -> list[list[tuple[str, int]]]:
    """Deterministically group (path, size_bytes) items into batches <= chunk_limit."""
    if not items:
        return []
    sorted_items = sorted(items, key=lambda pair: pair[0])
    batches: list[list[tuple[str, int]]] = []
    current: list[tuple[str, int]] = []
    current_bytes = 0
    for path, size in sorted_items:
        est = max(int(size or 0), 1)
        if current and current_bytes + est > chunk_limit:
            batches.append(current)
            current = []
            current_bytes = 0
        current.append((path, est))
        current_bytes += est
    if current:
        batches.append(current)
    return batches


def chunk_archive_name(prefix: str, batch_index: int, total_batches: int) -> str:
    """Build deterministic archive filename for a batch."""
    if total_batches <= 1:
        return f"{prefix}.zip"
    return f"{prefix}_part{batch_index:02d}of{total_batches:02d}.zip"


def filter_metadata_records(
    records: list[dict[str, Any]],
    cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    """Filter metadata.jsonl rows by keyword regex, license allowlist, size cap, and sort."""
    fields = cfg.get("fields", ["title", "name", "category", "kind", "asset"])
    keywords = [k.lower() for k in cfg.get("keywords", []) if k]
    licenses = {l.strip().lower() for l in cfg.get("licenses", []) if l.strip()}
    sort_by = cfg.get("sort_by", "")
    max_items = int(cfg.get("max_items", 0) or 0)
    max_file_bytes = int(cfg.get("max_file_bytes", 0) or 0)

    pattern = re.compile("|".join(re.escape(k) for k in keywords), re.I) if keywords else None
    matched: list[dict[str, Any]] = []
    for rec in records:
        if licenses:
            lic = str(rec.get("license", "")).strip().lower()
            if lic and lic not in licenses:
                continue
        if max_file_bytes:
            fbytes = rec.get("engine_bytes") or rec.get("web_bytes") or 0
            if isinstance(fbytes, (int, float)) and fbytes > max_file_bytes:
                continue
        if pattern is not None:
            haystack = " ".join(str(rec.get(f, "")) for f in fields)
            if not pattern.search(haystack):
                continue
        matched.append(rec)

    if sort_by:
        matched.sort(key=lambda r: float(r.get(sort_by) or 0), reverse=True)
    if max_items > 0:
        matched = matched[:max_items]
    return matched


def source_selected(src: dict[str, Any]) -> tuple[bool, str]:
    """Return (should_run, skip_reason) for a catalog entry."""
    if ONLY_SOURCES:
        return (src["id"] in ONLY_SOURCES, "filtered_by_only_sources")
    wave = src.get("wave", "")
    if wave == "wave1" and not INCLUDE_WAVE1:
        return (False, "wave1_disabled")
    if wave == "wave2" and not INCLUDE_WAVE2:
        return (False, "wave2_disabled")
    if wave == "wave3" and not INCLUDE_WAVE3:
        return (False, "wave3_disabled")
    opt = src.get("optional_flag")
    if opt == "include_blendkit" and not INCLUDE_BLENDKIT:
        return (False, "blendkit_disabled")
    if opt == "include_sketchfab_api" and not INCLUDE_SKETCHFAB_API:
        return (False, "sketchfab_api_disabled")
    req_env = src.get("requires_env")
    if req_env and not os.environ.get(req_env, "").strip():
        return (False, f"missing_secret:{req_env}")
    return (True, "")


def ensure_release(tag: str) -> tuple[set[str], dict[str, Any]]:
    if DRY_RUN:
        return set(), {}
    res = subprocess.run(
        ["gh", "release", "view", tag, "-R", TARGET_REPO, "--json", "assets"],
        env=gh_env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if res.returncode != 0:
        log(f"Creating release {tag} in {TARGET_REPO}...")
        subprocess.run(
            [
                "gh", "release", "create", tag, "-R", TARGET_REPO,
                "--title", f"Free 3D Models & Mocap ({tag})",
                "--notes", (
                    "Automated collection of verified free/open 3D models, photogrammetry scans, "
                    "rigged characters, and realistic mocap packs (MIT, Apache-2.0, CC0, CC-BY-4.0, "
                    "and curated Blendkit Royalty-Free). Always check `SOURCES_AND_LICENSES.md` "
                    "and `manifest.json` inside this release for exact attributions and licenses."
                ),
            ],
            env=gh_env(), check=True,
        )
        return set(), {}
    data = json.loads(res.stdout)
    names = {a["name"] for a in data.get("assets", [])}
    existing_manifest: dict[str, Any] = {}
    if "manifest.json" in names:
        with tempfile.TemporaryDirectory() as td:
            dl = subprocess.run(
                [
                    "gh", "release", "download", tag, "-R", TARGET_REPO,
                    "--pattern", "manifest.json", "--dir", td, "--clobber",
                ],
                env=gh_env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            if dl.returncode == 0:
                mp = Path(td) / "manifest.json"
                if mp.exists():
                    existing_manifest = json.loads(mp.read_text(encoding="utf-8"))
    return names, existing_manifest


def upload_asset(tag: str, file_path: Path) -> None:
    for attempt in range(1, 4):
        res = subprocess.run(
            ["gh", "release", "upload", tag, str(file_path), "-R", TARGET_REPO, "--clobber"],
            env=gh_env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        if res.returncode == 0:
            return
        log(f"  upload retry {attempt}/3 for {file_path.name}: {(res.stderr or res.stdout)[:160]}")
        time.sleep(5 * attempt)
    raise RuntimeError(f"Upload failed for {file_path.name}")


MAX_ASSET_BYTES = 1_800_000_000  # GitHub rejects release assets of 2 GiB or more


def upload_zip(tag: str, zip_path: Path, limit: int = MAX_ASSET_BYTES) -> list[str]:
    """Upload a zip, repacking it into valid smaller zips if it is too large.

    part01 goes up last, so finding it in a release means every part is there.
    """
    if zip_path.stat().st_size <= limit:
        upload_asset(tag, zip_path)
        return [zip_path.name]
    with zipfile.ZipFile(zip_path) as src:
        groups: list[list[zipfile.ZipInfo]] = [[]]
        size = 0
        for info in src.infolist():
            if info.compress_size > limit:
                log(f"    WARN skipped, too large for one release asset: {info.filename} ({info.compress_size >> 20} MB)")
                continue
            if groups[-1] and size + info.compress_size > limit:
                groups.append([])
                size = 0
            groups[-1].append(info)
            size += info.compress_size
        names: list[str] = []
        for n in reversed(range(1, len(groups) + 1)):
            part = zip_path.with_name(f"{zip_path.stem}_part{n:02d}.zip")
            with zipfile.ZipFile(part, "w", allowZip64=True) as out:
                for info in groups[n - 1]:
                    with src.open(info) as r, out.open(info, "w", force_zip64=True) as w:
                        shutil.copyfileobj(r, w, 1024 * 1024)
            upload_asset(tag, part)
            part.unlink()
            names.insert(0, part.name)
    return names


def http_get_with_retry(
    session: requests.Session,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    stream: bool = False,
    timeout: tuple[int, int] = (20, 180),
    retries: int = 3,
) -> requests.Response:
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, headers=headers, stream=stream, timeout=timeout, allow_redirects=True)
            if resp.status_code in (429, 500, 502, 503, 504):
                resp.close()
                wait = min(30, 3 * attempt)
                log(f"  HTTP {resp.status_code} retry {attempt}/{retries} in {wait}s: {url[:90]}")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"GET failed after {retries} attempts for {url[:100]}: {last_exc}")


def write_zip_entry(zf: zipfile.ZipFile, arcname: str, data: bytes | Path) -> None:
    ext = Path(arcname).suffix.lower()
    comp = zipfile.ZIP_STORED if ext in STORED_EXTS else zipfile.ZIP_DEFLATED
    if isinstance(data, Path):
        zf.write(data, arcname=arcname, compress_type=comp)
    else:
        zf.writestr(arcname, data, compress_type=comp)


def download_url_to_file(session: requests.Session, url: str, dest: Path, headers: dict[str, str] | None = None) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with http_get_with_retry(session, url, headers=headers, stream=True) as r:
        total = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    total += len(chunk)
    return total


def list_hf_tree(session: requests.Session, repo: str, subdir: str) -> list[tuple[str, int]]:
    """List all (path, size_bytes) files under a Hugging Face dataset subdir."""
    url: str | None = f"https://huggingface.co/api/datasets/{repo}/tree/main/{subdir}?recursive=true&limit=1000"
    files: list[tuple[str, int]] = []
    while url:
        resp = http_get_with_retry(session, url, timeout=(20, 60))
        entries = resp.json()
        for entry in entries:
            if entry.get("type") == "file":
                files.append((entry["path"], int(entry.get("size") or 0)))
        url = parse_next_link(resp.headers.get("Link"))
    return files


def fetch_hf_metadata(session: requests.Session, repo: str) -> list[dict[str, Any]]:
    url = f"https://huggingface.co/datasets/{repo}/resolve/main/metadata.jsonl"
    resp = http_get_with_retry(session, url, timeout=(20, 120))
    rows: list[dict[str, Any]] = []
    for line in resp.text.splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def run_hf_dataset(
    session: requests.Session,
    src: dict[str, Any],
    tag: str,
    existing: set[str],
    chunk_limit: int,
) -> dict[str, Any]:
    repo = src["hf_repo"]
    prefix = src["archive_prefix"]
    allowed_exts = {e.lower() for e in src.get("include_extensions", [".glb", ".json", ".jsonl", ".md"])}
    root_files = src.get("root_files", [])
    subdirs = src.get("subdirs", ["engine"])
    meta_filter = src.get("metadata_filter")

    all_files: dict[str, int] = {}
    if meta_filter:
        records = fetch_hf_metadata(session, repo)
        selected = filter_metadata_records(records, meta_filter)
        log(f"  metadata filter kept {len(selected)}/{len(records)} items from {repo}")
        selected_ids = set()
        selected_paths = set()
        for rec in selected:
            fn = rec.get("file_name")
            if fn:
                selected_paths.add(fn)
                stem = Path(fn).stem
                selected_ids.add(stem)
                parts = fn.split("/")
                if len(parts) >= 2:
                    selected_ids.add(parts[1])
            for key in ("id", "asset"):
                if rec.get(key):
                    selected_ids.add(str(rec[key]))
        for sd in subdirs:
            for path, size in list_hf_tree(session, repo, sd):
                if Path(path).suffix.lower() not in allowed_exts:
                    continue
                if path in selected_paths or Path(path).stem in selected_ids:
                    all_files[path] = size
                else:
                    parts = path.split("/")
                    if len(parts) >= 2 and parts[1] in selected_ids:
                        all_files[path] = size
    else:
        for sd in subdirs:
            for path, size in list_hf_tree(session, repo, sd):
                if Path(path).suffix.lower() in allowed_exts:
                    all_files[path] = size

    # Always include root license/metadata files in batch 1 if present
    for rf in root_files:
        if rf not in all_files:
            all_files[rf] = 0

    batches = plan_batches(list(all_files.items()), chunk_limit)
    total_est_mb = sum(all_files.values()) / 1048576
    log(f"  planned {len(all_files)} file(s) (~{total_est_mb:.1f} MB) across {len(batches)} zip chunk(s)")

    if DRY_RUN:
        return {
            "status": "dry_run",
            "file_count": len(all_files),
            "estimated_mb": round(total_est_mb, 2),
            "chunks": [chunk_archive_name(prefix, i, len(batches)) for i in range(1, len(batches) + 1)],
        }

    uploaded_chunks: list[str] = []
    skipped_chunks: list[str] = []
    failed_files = 0
    total_bytes = 0

    for idx, batch in enumerate(batches, start=1):
        arc_name = chunk_archive_name(prefix, idx, len(batches))
        if arc_name in existing:
            log(f"  SKIP chunk {idx}/{len(batches)} (already in release): {arc_name}")
            skipped_chunks.append(arc_name)
            continue

        zip_path = WORK_DIR / arc_name
        tmp_file = WORK_DIR / f"_tmp_{uuid.uuid4().hex}"
        count_in_chunk = 0
        try:
            with zipfile.ZipFile(zip_path, mode="w", allowZip64=True) as zf:
                for rel_path, _est in batch:
                    url = f"https://huggingface.co/datasets/{repo}/resolve/main/{quote(rel_path, safe='/')}"
                    try:
                        size = download_url_to_file(session, url, tmp_file)
                        write_zip_entry(zf, rel_path, tmp_file)
                        total_bytes += size
                        count_in_chunk += 1
                    except Exception as exc:
                        failed_files += 1
                        log(f"    WARN skip {rel_path}: {str(exc)[:120]}")
                    finally:
                        tmp_file.unlink(missing_ok=True)
            if count_in_chunk == 0:
                zip_path.unlink(missing_ok=True)
                continue
            upload_asset(tag, zip_path)
            existing.add(arc_name)
            uploaded_chunks.append(arc_name)
            log(f"  OK {arc_name} ({zip_path.stat().st_size / 1048576:.1f} MB, {count_in_chunk} files)")
        finally:
            tmp_file.unlink(missing_ok=True)
            zip_path.unlink(missing_ok=True)

    return {
        "status": "uploaded" if uploaded_chunks else ("skipped_existing" if skipped_chunks else "empty"),
        "file_count": len(all_files),
        "failed_files": failed_files,
        "total_bytes": total_bytes,
        "chunks": uploaded_chunks + skipped_chunks,
    }


def run_polyhaven_models(
    session: requests.Session,
    src: dict[str, Any],
    tag: str,
    existing: set[str],
    chunk_limit: int,
) -> dict[str, Any]:
    prefix = src["archive_prefix"]
    res_key = src.get("resolution", "2k")
    max_items = int(src.get("max_items", 550))
    arc_name = f"{prefix}_part01.zip"
    if arc_name in existing or f"{prefix}.zip" in existing:
        existing_parts = sorted(n for n in existing if n.startswith(f"{prefix}_part") and n.endswith(".zip"))
        log(f"  SKIP (already in release): {existing_parts or [arc_name]}")
        return {"status": "skipped_existing", "chunks": existing_parts or [arc_name]}

    catalog = http_get_with_retry(session, "https://api.polyhaven.com/assets?t=models", timeout=(20, 60)).json()
    model_ids = sorted(catalog.keys())[:max_items]
    log(f"  found {len(model_ids)} Poly Haven CC0 models (resolution={res_key})")
    if DRY_RUN:
        return {"status": "dry_run", "file_count": len(model_ids), "chunks": [arc_name]}

    uploaded_chunks: list[str] = []
    part_idx = 1
    current_bytes = 0
    failed = 0
    downloaded = 0
    tmp_file = WORK_DIR / f"_ph_{uuid.uuid4().hex}"

    def open_zip(idx: int) -> tuple[Path, zipfile.ZipFile]:
        name = f"{prefix}_part{idx:02d}.zip"
        p = WORK_DIR / name
        return p, zipfile.ZipFile(p, mode="w", allowZip64=True)

    zip_path, zf = open_zip(part_idx)
    try:
        for mid in model_ids:
            try:
                files_info = http_get_with_retry(session, f"https://api.polyhaven.com/files/{mid}", timeout=(20, 60)).json()
                gltf_block = files_info.get("gltf", {})
                chosen_res = res_key if res_key in gltf_block else ("1k" if "1k" in gltf_block else next(iter(gltf_block), None))
                if not chosen_res:
                    continue
                entry = gltf_block[chosen_res].get("gltf", {})
                main_url = entry.get("url")
                if not main_url:
                    continue
                dl_list: list[tuple[str, str]] = [(f"{mid}/{Path(main_url).name}", main_url)]
                for inc_path, inc_meta in (entry.get("include") or {}).items():
                    if isinstance(inc_meta, dict) and inc_meta.get("url"):
                        dl_list.append((f"{mid}/{inc_path}", inc_meta["url"]))

                est_model = sum(int((inc_meta or {}).get("size", 0)) for inc_meta in (entry.get("include") or {}).values() if isinstance(inc_meta, dict))
                if current_bytes > 0 and current_bytes + est_model > chunk_limit:
                    zf.close()
                    upload_asset(tag, zip_path)
                    uploaded_chunks.append(zip_path.name)
                    log(f"  OK {zip_path.name} ({zip_path.stat().st_size / 1048576:.1f} MB)")
                    zip_path.unlink(missing_ok=True)
                    part_idx += 1
                    current_bytes = 0
                    zip_path, zf = open_zip(part_idx)

                for arc_rel, url in dl_list:
                    sz = download_url_to_file(session, url, tmp_file)
                    write_zip_entry(zf, arc_rel, tmp_file)
                    current_bytes += sz
                    tmp_file.unlink(missing_ok=True)
                downloaded += 1
                time.sleep(0.05)
            except Exception as exc:
                failed += 1
                tmp_file.unlink(missing_ok=True)
                log(f"    WARN polyhaven {mid}: {str(exc)[:100]}")

        zf.close()
        if downloaded > 0:
            upload_asset(tag, zip_path)
            uploaded_chunks.append(zip_path.name)
            log(f"  OK {zip_path.name} ({zip_path.stat().st_size / 1048576:.1f} MB, models={downloaded}, failed={failed})")
        zip_path.unlink(missing_ok=True)
    finally:
        tmp_file.unlink(missing_ok=True)
        try:
            zf.close()
        except Exception:
            pass
        zip_path.unlink(missing_ok=True)

    return {"status": "uploaded" if uploaded_chunks else "empty", "file_count": downloaded, "failed_files": failed, "chunks": uploaded_chunks}


def run_freegameui_kits(
    session: requests.Session,
    src: dict[str, Any],
    tag: str,
    existing: set[str],
    _chunk_limit: int,
) -> dict[str, Any]:
    prefix = src["archive_prefix"]
    arc_name = f"{prefix}.zip"
    if arc_name in existing:
        log(f"  SKIP (already in release): {arc_name}")
        return {"status": "skipped_existing", "chunks": [arc_name]}

    slugs: list[str] = []
    seen: set[str] = set()
    for list_url in src.get("listing_urls", []):
        html = http_get_with_retry(session, list_url, timeout=(20, 60)).text
        for s in re.findall(r'href="/en/models/([a-z0-9][a-z0-9-]+)"', html):
            if s not in ("category", "style", "tag") and s not in seen:
                seen.add(s)
                slugs.append(s)
    slugs = slugs[: int(src.get("max_kits", 80))]
    log(f"  discovered {len(slugs)} FreeGameUI CC0 model kit slug(s)")
    if DRY_RUN:
        return {"status": "dry_run", "file_count": len(slugs), "chunks": [arc_name]}

    zip_path = WORK_DIR / arc_name
    tmp_file = WORK_DIR / f"_fgui_{uuid.uuid4().hex}"
    downloaded = 0
    failed = 0
    try:
        with zipfile.ZipFile(zip_path, mode="w", allowZip64=True) as zf:
            for slug in slugs:
                try:
                    page_url = f"https://3d.freegameui.net/en/models/{slug}"
                    html = http_get_with_retry(session, page_url, timeout=(20, 60)).text
                    glbs = re.findall(r'https://3d-api\.freegameui\.net/files/models/[^\s"\'<>\\]+\.glb(?:\?dl=1)?', html)
                    if not glbs:
                        continue
                    glb_url = glbs[0]
                    download_url_to_file(session, glb_url, tmp_file)
                    write_zip_entry(zf, f"{slug}/{slug}.glb", tmp_file)
                    tmp_file.unlink(missing_ok=True)
                    downloaded += 1
                    time.sleep(0.15)
                except Exception as exc:
                    failed += 1
                    tmp_file.unlink(missing_ok=True)
                    log(f"    WARN freegameui {slug}: {str(exc)[:100]}")
        if downloaded == 0:
            zip_path.unlink(missing_ok=True)
            return {"status": "empty", "file_count": 0, "failed_files": failed, "chunks": []}
        upload_asset(tag, zip_path)
        log(f"  OK {arc_name} ({zip_path.stat().st_size / 1048576:.1f} MB, kits={downloaded}, failed={failed})")
        return {"status": "uploaded", "file_count": downloaded, "failed_files": failed, "chunks": [arc_name]}
    finally:
        tmp_file.unlink(missing_ok=True)
        zip_path.unlink(missing_ok=True)


BLENDKIT_HOSTS = ("www.blenderkit.com", "www.blendkit.com")


def run_blendkit_search(
    session: requests.Session,
    src: dict[str, Any],
    tag: str,
    existing: set[str],
    _chunk_limit: int,
) -> dict[str, Any]:
    prefix = src["archive_prefix"]
    arc_name = f"{prefix}.zip"
    if arc_name in existing or f"{prefix}_part01.zip" in existing:
        log(f"  SKIP (already in release): {arc_name}")
        return {"status": "skipped_existing", "chunks": [arc_name]}

    queries = src.get("queries", [])
    per_query = int(src.get("per_query", 10))
    pref = src.get("file_type_preference", ["gltf_godot", "gltf", "blend"])
    allowed_lics = {l.lower() for l in src.get("allowed_licenses", ["royalty_free", "cc_zero", "cc0"])}

    if DRY_RUN:
        return {"status": "dry_run", "file_count": len(queries) * per_query, "chunks": [arc_name]}

    zip_path = WORK_DIR / arc_name
    tmp_file = WORK_DIR / f"_bk_{uuid.uuid4().hex}"
    seen_uuids: set[str] = set()
    downloaded = 0
    failed = 0
    meta_lines: list[str] = []
    try:
        with zipfile.ZipFile(zip_path, mode="w", allowZip64=True) as zf:
            for q in queries:
                results = None
                errors = []
                for host in BLENDKIT_HOSTS:
                    search_url = (
                        f"https://{host}/api/v1/search/"
                        f"?query={quote(q)}+asset_type:model+is_free:true&page_size={per_query}&order=-score"
                    )
                    try:
                        results = http_get_with_retry(session, search_url, timeout=(20, 60)).json().get("results", [])
                        break
                    except Exception as exc:
                        # Drop the URL so the log keeps the actual reason.
                        errors.append(f"{host}: {str(exc).split(': ', 1)[-1][-200:]}")
                if results is None:
                    log(f"    WARN blendkit search '{q}' failed: {' | '.join(errors)}")
                    continue

                for item in results:
                    aid = item.get("assetBaseId") or item.get("id")
                    if not aid or aid in seen_uuids:
                        continue
                    if not item.get("isFree"):
                        continue
                    lic = str(item.get("license", "")).lower()
                    if allowed_lics and lic not in allowed_lics:
                        continue
                    seen_uuids.add(aid)

                    by_type = {f.get("fileType"): f for f in item.get("files", []) if f.get("fileType")}
                    chosen_type = next((t for t in pref if t in by_type), None)
                    if not chosen_type:
                        continue
                    dl_api = by_type[chosen_type].get("downloadUrl")
                    if not dl_api:
                        continue
                    try:
                        meta_resp = http_get_with_retry(
                            session, f"{dl_api}?scene_uuid={uuid.uuid4()}", timeout=(20, 60)
                        ).json()
                        file_url = meta_resp.get("filePath")
                        if not file_url:
                            continue
                        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", item.get("name") or aid)[:60].strip("_")
                        ext = ".glb" if "gltf" in chosen_type else ".blend"
                        q_slug = re.sub(r"[^a-z0-9]+", "_", q.lower()).strip("_")
                        download_url_to_file(session, file_url, tmp_file)
                        arc_rel = f"{q_slug}/{safe_name}_{str(aid)[:8]}{ext}"
                        write_zip_entry(zf, arc_rel, tmp_file)
                        tmp_file.unlink(missing_ok=True)
                        meta_lines.append(json.dumps({
                            "query": q, "name": item.get("name"), "id": aid,
                            "license": item.get("license"), "fileType": chosen_type,
                            "archive_path": arc_rel,
                        }))
                        downloaded += 1
                        time.sleep(0.3)
                    except Exception as exc:
                        failed += 1
                        tmp_file.unlink(missing_ok=True)
                        log(f"    WARN blendkit item {aid}: {str(exc)[:100]}")

            if meta_lines:
                write_zip_entry(zf, "blendkit_metadata.jsonl", ("\n".join(meta_lines) + "\n").encode("utf-8"))

        if downloaded == 0:
            zip_path.unlink(missing_ok=True)
            return {"status": "empty", "file_count": 0, "failed_files": failed, "chunks": []}
        names = upload_zip(tag, zip_path)
        log(f"  OK {arc_name} ({zip_path.stat().st_size / 1048576:.1f} MB, models={downloaded}, failed={failed})")
        return {"status": "uploaded", "file_count": downloaded, "failed_files": failed, "chunks": names}
    finally:
        tmp_file.unlink(missing_ok=True)
        zip_path.unlink(missing_ok=True)


def run_sketchfab_search(
    session: requests.Session,
    src: dict[str, Any],
    tag: str,
    existing: set[str],
    _chunk_limit: int,
) -> dict[str, Any]:
    prefix = src["archive_prefix"]
    arc_name = f"{prefix}.zip"
    if arc_name in existing or f"{prefix}_part01.zip" in existing:
        log(f"  SKIP (already in release): {arc_name}")
        return {"status": "skipped_existing", "chunks": [arc_name]}

    if DRY_RUN:
        return {"status": "dry_run", "chunks": [arc_name]}

    auth_hdr = {"Authorization": f"Token {SKETCHFAB_API_TOKEN}"}
    queries = src.get("queries", [])
    per_query = int(src.get("per_query", 10))
    licenses = src.get("licenses", "cc0,by")
    max_bytes = int(src.get("max_archive_bytes", 150_000_000))

    zip_path = WORK_DIR / arc_name
    tmp_file = WORK_DIR / f"_sf_{uuid.uuid4().hex}"
    seen_uids: set[str] = set()
    attr_lines: list[str] = []
    downloaded = 0
    failed = 0
    try:
        with zipfile.ZipFile(zip_path, mode="w", allowZip64=True) as zf:
            for q in queries:
                search_url = (
                    "https://api.sketchfab.com/v3/models"
                    f"?downloadable=true&archives_flavours=false&licenses={quote(licenses)}"
                    f"&sort_by=-likeCount&count={per_query}&q={quote(q)}"
                )
                try:
                    results = http_get_with_retry(session, search_url, headers=auth_hdr, timeout=(20, 60)).json().get("results", [])
                except Exception as exc:
                    log(f"    WARN sketchfab search '{q}': {str(exc)[:100]}")
                    continue
                for item in results:
                    uid = item.get("uid")
                    if not uid or uid in seen_uids:
                        continue
                    seen_uids.add(uid)
                    try:
                        dl_info = http_get_with_retry(
                            session, f"https://api.sketchfab.com/v3/models/{uid}/download",
                            headers=auth_hdr, timeout=(20, 60),
                        ).json()
                        fmt = "glb" if "glb" in dl_info else ("gltf" if "gltf" in dl_info else None)
                        if not fmt:
                            continue
                        finfo = dl_info[fmt]
                        if int(finfo.get("size") or 0) > max_bytes:
                            continue
                        ext = ".glb" if fmt == "glb" else ".zip"
                        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", item.get("name") or uid)[:60].strip("_")
                        q_slug = re.sub(r"[^a-z0-9]+", "_", q.lower()).strip("_")
                        download_url_to_file(session, finfo["url"], tmp_file)
                        arc_rel = f"{q_slug}/{safe_name}_{uid[:8]}{ext}"
                        write_zip_entry(zf, arc_rel, tmp_file)
                        tmp_file.unlink(missing_ok=True)
                        user = item.get("user") or {}
                        lic = item.get("license") or {}
                        attr_lines.append(json.dumps({
                            "uid": uid, "name": item.get("name"),
                            "author": user.get("displayName") or user.get("username"),
                            "author_url": user.get("profileUrl"),
                            "model_url": item.get("viewerUrl"),
                            "license": lic.get("label") or lic.get("slug"),
                            "archive_path": arc_rel,
                        }))
                        downloaded += 1
                        time.sleep(0.5)
                    except Exception as exc:
                        failed += 1
                        tmp_file.unlink(missing_ok=True)
                        log(f"    WARN sketchfab model {uid}: {str(exc)[:100]}")
            if attr_lines:
                write_zip_entry(zf, "sketchfab_attributions.jsonl", ("\n".join(attr_lines) + "\n").encode("utf-8"))

        if downloaded == 0:
            zip_path.unlink(missing_ok=True)
            return {"status": "empty", "file_count": 0, "failed_files": failed, "chunks": []}
        names = upload_zip(tag, zip_path)
        log(f"  OK {arc_name} ({zip_path.stat().st_size / 1048576:.1f} MB, models={downloaded}, failed={failed})")
        return {"status": "uploaded", "file_count": downloaded, "failed_files": failed, "chunks": names}
    finally:
        tmp_file.unlink(missing_ok=True)
        zip_path.unlink(missing_ok=True)


POLYHAVEN_MAPS = ("Diffuse", "nor_gl", "Rough", "AO", "Displacement")


AMBIENTCG_FILTERS = {
    "ambientcg_materials": "type=material&technique=surface-photogrammetry",
    "ambientcg_decals": "type=decal",
}


def list_cc0_items(session: requests.Session, src: dict[str, Any]) -> list[str]:
    """Return asset IDs for a CC0 library source, most popular first."""
    provider, max_items = src["provider"], int(src["max_items"])
    if provider in ("polyhaven_hdris", "polyhaven_textures"):
        kind = provider.split("_")[1]
        data = http_get_with_retry(session, f"https://api.polyhaven.com/assets?t={kind}", timeout=(20, 60)).json()
        ids = sorted(data, key=lambda i: (-int(data[i].get("download_count") or 0), i))
        return ids[:max_items]
    if provider in AMBIENTCG_FILTERS:
        url = (
            f"https://ambientcg.com/api/v3/assets?{AMBIENTCG_FILTERS[provider]}"
            f"&sort=popular&limit={min(max_items, 500)}"
        )
        data = http_get_with_retry(session, url, timeout=(20, 60)).json()
        rows = data if isinstance(data, list) else data.get("assets") or []
        return [str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")][:max_items]
    raise RuntimeError(f"unsupported_provider:{provider}")


def cc0_item_files(session: requests.Session, src: dict[str, Any], item_id: str) -> list[tuple[str, str]]:
    """Return (archive_path, url) pairs for one asset."""
    provider, res = src["provider"], src["resolution"]
    if provider in AMBIENTCG_FILTERS:
        name = f"{item_id}_{res}.zip"
        return [(name, f"https://ambientcg.com/get?file={name}")]
    info = http_get_with_retry(session, f"https://api.polyhaven.com/files/{item_id}", timeout=(20, 60)).json()
    if provider == "polyhaven_hdris":
        entry = ((info.get("hdri") or {}).get(res) or {}).get("hdr") or {}
        url = entry.get("url")
        return [(f"{item_id}_{res}.hdr", url)] if url else []
    pairs: list[tuple[str, str]] = []
    for map_name in POLYHAVEN_MAPS:
        entry = ((info.get(map_name) or {}).get(res) or {}).get("jpg") or {}
        if entry.get("url"):
            pairs.append((f"{item_id}/{Path(entry['url']).name}", entry["url"]))
    return pairs


def run_cc0_library(
    session: requests.Session,
    src: dict[str, Any],
    tag: str,
    existing: set[str],
    _chunk_limit: int,
) -> dict[str, Any]:
    """Download popular CC0 assets in fixed-size groups so reruns resume cleanly."""
    prefix = src["archive_prefix"]
    per_chunk = int(src["items_per_chunk"])
    ids = list_cc0_items(session, src)
    if not ids:
        raise RuntimeError("no_assets_listed")
    groups = [ids[i:i + per_chunk] for i in range(0, len(ids), per_chunk)]
    names = [chunk_archive_name(prefix, i, len(groups)) for i in range(1, len(groups) + 1)]
    log(f"  {len(ids)} CC0 assets across {len(groups)} zip chunk(s)")

    tmp_file = WORK_DIR / f"_cc0_{uuid.uuid4().hex}"
    if DRY_RUN:
        # Fetch one real asset so a dry run proves the API and URL shapes work.
        probe = cc0_item_files(session, src, ids[0])
        if not probe:
            raise RuntimeError(f"probe_found_no_files:{ids[0]}")
        try:
            size = download_url_to_file(session, probe[0][1], tmp_file)
            with open(tmp_file, "rb") as f:
                head = f.read(2)
            if head == b"<!" or size < 1000:
                raise RuntimeError(f"probe_not_an_asset:{probe[0][0]}")
            log(f"  probe OK: {probe[0][0]} ({size / 1048576:.1f} MB)")
        finally:
            tmp_file.unlink(missing_ok=True)
        return {"status": "dry_run", "file_count": len(ids), "chunks": names}

    done: list[str] = []
    downloaded = 0
    failed = 0
    for name, group in zip(names, groups):
        if name in existing:
            log(f"  SKIP (already in release): {name}")
            done.append(name)
            continue
        zip_path = WORK_DIR / name
        count = 0
        try:
            with zipfile.ZipFile(zip_path, mode="w", allowZip64=True) as zf:
                for item_id in group:
                    try:
                        files = cc0_item_files(session, src, item_id)
                        if not files:
                            raise RuntimeError("no_files_at_resolution")
                        for arc_rel, url in files:
                            download_url_to_file(session, url, tmp_file)
                            write_zip_entry(zf, arc_rel, tmp_file)
                            tmp_file.unlink(missing_ok=True)
                        count += 1
                    except Exception as exc:
                        failed += 1
                        tmp_file.unlink(missing_ok=True)
                        log(f"    WARN {item_id}: {str(exc)[:100]}")
            if count:
                upload_asset(tag, zip_path)
                existing.add(name)
                done.append(name)
                downloaded += count
                log(f"  OK {name} ({zip_path.stat().st_size / 1048576:.1f} MB, assets={count})")
        finally:
            tmp_file.unlink(missing_ok=True)
            zip_path.unlink(missing_ok=True)

    return {"status": "uploaded" if done else "empty", "file_count": downloaded, "failed_files": failed, "chunks": done}


def build_sources_md(results: list[dict[str, Any]], manual_only: list[dict[str, Any]], tag: str) -> str:
    lines = [
        f"# Free 3D Models & Mocap — Sources & Licenses (`{tag}`)",
        "",
        "Populated automatically by `richid-stack/tg-asset-downloader`.",
        "**Always verify each pack's license and included `LICENSES.md` / `metadata.jsonl` before commercial use.**",
        "",
        "| Source | Wave | Category | License | Commercial? | Status | Chunks |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        comm = "Yes" if r.get("commercial_ok") else "**NO**"
        chunks = ", ".join(f"`{c}`" for c in r.get("chunks", [])[:4])
        if len(r.get("chunks", [])) > 4:
            chunks += f" (+{len(r['chunks']) - 4} more)"
        lines.append(
            f"| {r['name']} | `{r.get('wave', '')}` | `{r['category']}` | "
            f"`{r['license']}` | {comm} | `{r.get('status', 'not_run')}` | {chunks} |"
        )
    lines += [
        "",
        "## Manual-Only / Account-Gated Sources",
        "",
        "See `docs/MEGASCANS_AND_MANUAL_CHECKLIST.md` for claim/CLI automation steps (including Quixel Megascans via `epic-fab`).",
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
    tag = RELEASE_TAG or catalog.get("default_release_tag", "free-models-2027-01")
    chunk_limit = int(catalog.get("chunk_limit_bytes", DEFAULT_CHUNK_LIMIT))
    sources = catalog["sources"]
    manual_only = catalog.get("manual_only", [])

    WORK_DIR.mkdir(parents=True, exist_ok=True)
    existing, prev_manifest = ensure_release(tag)
    prev_by_id = {s["id"]: s for s in prev_manifest.get("sources", []) if isinstance(s, dict) and "id" in s}

    log(f"Target: {TARGET_REPO} release `{tag}` (existing assets: {len(existing)}, dry_run={DRY_RUN})")

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    results_by_id = dict(prev_by_id)
    run_results: list[dict[str, Any]] = []
    uploaded_sources = 0
    skipped_sources = 0
    failed_sources = 0

    for idx, src in enumerate(sources, start=1):
        rec = dict(src)
        should_run, reason = source_selected(src)
        if not should_run:
            log(f"[{idx}/{len(sources)}] SKIP ({reason}): {src['id']}")
            rec["status"] = f"skipped:{reason}"
            skipped_sources += 1
            run_results.append(rec)
            continue

        log(f"[{idx}/{len(sources)}] PROCESS {src['id']} ({src['type']})...")
        try:
            stype = src["type"]
            if stype == "hf_dataset":
                outcome = run_hf_dataset(session, src, tag, existing, chunk_limit)
            elif stype == "polyhaven_models":
                outcome = run_polyhaven_models(session, src, tag, existing, chunk_limit)
            elif stype == "freegameui_kits":
                outcome = run_freegameui_kits(session, src, tag, existing, chunk_limit)
            elif stype == "blendkit_search":
                outcome = run_blendkit_search(session, src, tag, existing, chunk_limit)
            elif stype == "sketchfab_search":
                outcome = run_sketchfab_search(session, src, tag, existing, chunk_limit)
            elif stype == "cc0_library":
                outcome = run_cc0_library(session, src, tag, existing, chunk_limit)
            else:
                raise RuntimeError(f"unsupported_type:{stype}")

            rec.update(outcome)
            if rec["status"] == "uploaded":
                uploaded_sources += 1
            elif str(rec["status"]).startswith("skipped"):
                skipped_sources += 1
            results_by_id[src["id"]] = rec
        except Exception as exc:
            msg = str(exc)[:200]
            rec["status"] = f"failed:{msg}"
            failed_sources += 1
            log(f"  FAIL {src['id']}: {msg}")
        run_results.append(rec)

    merged_sources = [results_by_id.get(s["id"], s) for s in sources]
    # Show current-run status in step summary
    md_text = build_sources_md(run_results, manual_only, tag)

    if not DRY_RUN:
        manifest_path = WORK_DIR / "manifest.json"
        md_path = WORK_DIR / "SOURCES_AND_LICENSES.md"
        manifest_path.write_text(
            json.dumps({
                "schema_version": 1,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "release_tag": tag,
                "sources": merged_sources,
                "manual_only": manual_only,
            }, indent=2),
            encoding="utf-8",
        )
        md_path.write_text(build_sources_md(merged_sources, manual_only, tag), encoding="utf-8")
        upload_asset(tag, manifest_path)
        upload_asset(tag, md_path)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write(md_text + f"\n**Summary:** uploaded={uploaded_sources}, skipped={skipped_sources}, failed={failed_sources}\n")

    log(f"DONE: uploaded={uploaded_sources}, skipped={skipped_sources}, failed={failed_sources}")
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    sys.exit(0)


if __name__ == "__main__":
    main()
