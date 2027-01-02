#!/usr/bin/env python3
"""
Pull an action-game subset of BONES-SEED (SOMA uniform BVH) into a PRIVATE release.

The dataset is gated: HF_TOKEN must belong to an account that accepted the BONES-SEED
License. Raw motion files are confidential and must never be published, so this script
refuses to run against a public target and never prints clip names (logs are public).
Credit required in shipped products: "Motion Data by Bones Studio".
"""
from __future__ import annotations

import csv
import io
import os
import re
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path

import requests

BASE = "https://huggingface.co/datasets/bones-studio/seed/resolve/main/"
META = "metadata/seed_metadata_v004.csv"
ARCHIVE = "soma_uniform.tar.gz"
SKELETON = "soma_shapes/soma_base_rig/soma_base_skel_minimal.bvh"
CHUNK_BYTES = 1500 * 1024 * 1024

TEXT_FIELDS = ("content_name", "content_short_description", "content_natural_desc_1", "content_props")
GROUPS = {
    "firearms": r"pistols?|handguns?|guns?|rifles?|shotguns?|reload\w*|holster\w*|shooting|firearms?",
    "fighting": r"punch\w*|kick(s|ing)?|fight\w*|combat|boxing|martial|takedown|disarm\w*|grappl\w*|chok\w+|headbutt|melee|knife|stab\w*",
    "reactions": r"dodg\w+|stagger\w*|knocked|falls? (down|back|forward)|get(s|ting)? up|injured|limp\w*|death|dying",
    "traversal": r"vault\w*|climb\w*|crouch\w*|sneak\w*|crawl\w*|roll(s|ing)?|sprint\w*|take cover",
}
PATTERNS = {k: re.compile(rf"\b({v})\b", re.I) for k, v in GROUPS.items()}
# Firearms and fighting are kept in full; the broad groups are capped.
CAPS = {"reactions": 1200, "traversal": 1200}


def select_clips(rows) -> dict[str, str]:
    """Map BVH basename -> group for unmirrored clips that match an action keyword."""
    selected: dict[str, str] = {}
    counts = {k: 0 for k in GROUPS}
    for row in rows:
        if str(row.get("is_mirror", "")).lower() == "true":
            continue  # mirrored takes can be regenerated from the originals
        path = row.get("move_soma_uniform_path") or ""
        if not path:
            continue
        text = " ".join(row.get(f) or "" for f in TEXT_FIELDS)
        for group, pat in PATTERNS.items():
            if pat.search(text) and counts[group] < CAPS.get(group, 10**9):
                selected[path.rsplit("/", 1)[-1]] = group
                counts[group] += 1
                break
    return selected


class ResumingStream(io.RawIOBase):
    """Sequential HTTP reader that reconnects with a Range header after a drop."""

    def __init__(self, url: str, headers: dict[str, str]):
        self.url, self.headers, self.pos, self.resp, self.total = url, headers, 0, None, None

    def readable(self) -> bool:
        return True

    def _connect(self) -> None:
        headers = dict(self.headers)
        if self.pos:
            headers["Range"] = f"bytes={self.pos}-"
        resp = requests.get(self.url, headers=headers, stream=True, timeout=(30, 120))
        resp.raise_for_status()
        if self.pos and resp.status_code != 206:
            raise RuntimeError("server ignored Range; cannot resume")
        if self.total is None:
            self.total = int(resp.headers.get("Content-Length") or 0)
        self.resp = resp

    def readinto(self, buf) -> int:
        for attempt in range(1, 8):
            try:
                if self.resp is None:
                    self._connect()
                data = self.resp.raw.read(len(buf))
                if not data and self.total and self.pos < self.total:
                    raise ConnectionError("stream ended early")
                buf[: len(data)] = data
                self.pos += len(data)
                return len(data)
            except Exception as exc:
                print(f"  reconnect {attempt}/7 at {self.pos >> 20} MB: {type(exc).__name__}", flush=True)
                self.resp = None
                time.sleep(5 * attempt)
        raise RuntimeError("download failed after repeated reconnects")


def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ, GH_TOKEN=os.environ["PRIVATE_REPO_TOKEN"])
    return subprocess.run(["gh", *args], env=env, text=True, capture_output=True, check=check)


def main() -> None:
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        sys.exit("HF_TOKEN secret is not set")
    repo = os.environ.get("TARGET_REPO", "richid-stack/tg-asset-vault")
    tag = os.environ.get("RELEASE_TAG") or "bones-seed-2027-01"
    dry = os.environ.get("DRY_RUN", "false").lower() == "true"
    if gh("api", f"repos/{repo}", "--jq", ".private").stdout.strip() != "true":
        sys.exit("Target repo is not private; BONES-SEED must not be published.")
    auth = {"Authorization": f"Bearer {token}"}
    work = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "bones"
    work.mkdir(parents=True, exist_ok=True)

    meta = work / "meta.csv"
    with requests.get(BASE + META, headers=auth, stream=True, timeout=(30, 120)) as r:
        if r.status_code in (401, 403):
            sys.exit(f"HTTP {r.status_code}: check the token's gated-repo read access and the accepted license.")
        r.raise_for_status()
        with open(meta, "wb") as f:
            for block in r.iter_content(1 << 20):
                f.write(block)
    with open(meta, newline="", encoding="utf-8") as f:
        selected = select_clips(csv.DictReader(f))
    for group in GROUPS:
        print(f"selected {group}: {sum(g == group for g in selected.values())}", flush=True)
    if not selected:
        sys.exit("no clips matched")

    existing: set[str] = set()
    if not dry:
        view = gh("api", f"repos/{repo}/releases/tags/{tag}", "--jq", ".assets[].name", check=False)
        if view.returncode:
            gh("release", "create", tag, "-R", repo, "--title", f"BONES-SEED action subset ({tag})", "--notes",
               "PRIVATE. Raw BONES-SEED files are confidential: do not redistribute or publish. "
               "Shipped products must credit: Motion Data by Bones Studio.")
        else:
            existing = set(view.stdout.split())

    part, size, count, found = 1, 0, 0, 0
    zf = None

    def flush() -> None:
        nonlocal part, size, count, zf
        if zf is None:
            return
        zf.close()
        path = Path(zf.filename)
        if path.name not in existing:
            gh("release", "upload", tag, str(path), "-R", repo, "--clobber")
            print(f"uploaded {path.name} ({count} clips)", flush=True)
        path.unlink()
        part, size, count, zf = part + 1, 0, 0, None

    stream = io.BufferedReader(ResumingStream(BASE + ARCHIVE, auth), 1 << 20)
    with tarfile.open(fileobj=stream, mode="r|gz") as tar:
        for member in tar:
            base = member.name.rsplit("/", 1)[-1]
            group = selected.get(base)
            if not member.isfile() or group is None:
                continue
            data = tar.extractfile(member).read()
            found += 1
            if dry:
                print(f"probe OK: first matching clip read ({len(data) >> 10} KB)", flush=True)
                return
            if zf is None:
                zf = zipfile.ZipFile(work / f"bones_seed_action_part{part:02d}.zip", "w", zipfile.ZIP_DEFLATED)
            zf.writestr(f"{group}/{base}", data)
            size += len(data)
            count += 1
            if size >= CHUNK_BYTES:
                flush()
            if found == len(selected):
                break
    flush()
    print(f"DONE: found={found} of {len(selected)}", flush=True)
    if found == 0:
        sys.exit("no selected clips found in the archive")

    extra = work / "bones_seed_metadata_and_skeleton.zip"
    with zipfile.ZipFile(extra, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(meta, "seed_metadata_v004.csv")
        r = requests.get(BASE + SKELETON, headers=auth, timeout=(30, 60))
        r.raise_for_status()
        z.writestr("soma_base_skel_minimal.bvh", r.content)
        r = requests.get(BASE + "LICENSE.md", headers=auth, timeout=(30, 60))
        r.raise_for_status()
        z.writestr("LICENSE.md", r.content)
        z.writestr("CREDIT.txt", "Motion Data by Bones Studio\n")
    gh("release", "upload", tag, str(extra), "-R", repo, "--clobber")


if __name__ == "__main__":
    main()
