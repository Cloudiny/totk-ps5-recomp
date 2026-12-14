"""Install the packaged (or downloaded) open-source Linux PS5 SDK (`ps5-kit-v1`) in the WSL user's cache."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Callable

from builder import ENV_PREFIX, PORT_CONFIG, PORT_SLUG, PROJECT_ROOT

ARCHIVE = "ps5-kit-v1.tar.zst"
DIGEST = "57f1c2a98b915eae28435387452bb91979a6b14847ffc9cc42a94903a4596081"
SHARED_SDK_REPO = "Cloudiny/ps5-kit"


def default_sdk_url() -> str:
    """Return the shared `Cloudiny/ps5-kit` `ps5-kit-v1` release download URL (Rule 15)."""
    env_url = os.environ.get(f"{ENV_PREFIX}_PS5_KIT_URL", "").strip()
    if env_url:
        return env_url
    cfg_url = str(PORT_CONFIG.get("sdk_url", "")).strip()
    if cfg_url:
        return cfg_url
    return f"https://github.com/{SHARED_SDK_REPO}/releases/download/ps5-kit-v1/{ARCHIVE}"


def candidate_sdk_urls() -> list[str]:
    """Return primary + fallback download URLs for `ps5-kit-v1.tar.zst`."""
    urls = [default_sdk_url()]
    repo = str(PORT_CONFIG.get("github_repo", "")).strip()
    if repo:
        mirror = f"https://github.com/{repo}/releases/download/ps5-kit-v1/{ARCHIVE}"
        if mirror not in urls:
            urls.append(mirror)
    return urls


def download_sdk_archive(cache: Path, *, emit: Callable[[str], None] | None = None) -> Path:
    """Download and SHA-256-verify `ps5-kit-v1.tar.zst` into `cache` (retries + fallback URL)."""
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / ARCHIVE
    if dest.is_file():
        with dest.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == DIGEST:
                return dest
        dest.unlink(missing_ok=True)

    log = emit or (lambda s: print(s, end="", flush=True))
    log(f"[SDK] Downloading open-source {ARCHIVE} (~123 MiB, first launch only)...\n")
    temp = dest.with_suffix(dest.suffix + ".partial")
    last_err: Exception | None = None
    urls = candidate_sdk_urls()
    for url in urls:
        for attempt in range(1, 3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": f"PS5TotkBuilder/1.0 (+https://github.com/{SHARED_SDK_REPO})"})
                with urllib.request.urlopen(req, timeout=300) as resp, temp.open("wb") as out:
                    shutil.copyfileobj(resp, out, 1024 * 1024)
                with temp.open("rb") as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != DIGEST:
                        temp.unlink(missing_ok=True)
                        raise ValueError("Downloaded PS5 SDK checksum failed. Please retry.")
                temp.replace(dest)
                return dest
            except Exception as exc:
                temp.unlink(missing_ok=True)
                last_err = exc
                if attempt < 2:
                    time.sleep(1.5)

    raise RuntimeError(
        f"Unable to download open-source PS5 SDK ({urls[0]}): {last_err}\n"
        f"Check your internet connection, or manually download {ARCHIVE} from "
        f"https://github.com/{SHARED_SDK_REPO}/releases/tag/ps5-kit-v1 and place it inside the "
        f"PS5TotkBuilder folder (next to PS5TotkBuilder.exe) or set {ENV_PREFIX}_PS5_SDK_SRC."
    ) from last_err


def installed_sdk(*, archive_path: Path | None = None, allow_download: bool = True) -> Path | None:
    """Extract and cache `ps5-kit-v1.tar.zst` (bundled, host-cached, or auto-downloaded)."""
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / f"{PORT_SLUG}-builder"
    destination = cache / DIGEST
    if destination.is_dir() and (destination / "kit" / "kit.json").is_file():
        return destination
    cache.mkdir(parents=True, exist_ok=True)

    archive: Path | None = None
    for cand in (archive_path, PROJECT_ROOT / ARCHIVE, PROJECT_ROOT.parent / ARCHIVE):
        if cand is not None and cand.is_file():
            archive = cand
            break
    if archive is None:
        if not allow_download:
            return None
        archive = download_sdk_archive(cache)

    print(f"[SDK] Verifying & extracting {ARCHIVE}...", flush=True)
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        stage = Path(temp) / "sdk"
        stage.mkdir()
        with archive.open("rb") as stream:
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            if digest.hexdigest() != DIGEST:
                raise ValueError(
                    "Bundled SDK checksum failed. Extract a fresh copy of the Windows ZIP or re-download ps5-kit-v1.tar.zst."
                )
            stream.seek(0)
            proc = subprocess.run(
                ["tar", "-x", "--zstd", "-f", "-", "-C", str(stage)],
                stdin=stream,
                stderr=subprocess.PIPE,
                text=True,
            )
            if proc.returncode:
                raise RuntimeError(
                    "Unable to extract the bundled SDK. Check disk space and install zstd in WSL. "
                    f"{proc.stderr.strip()}"
                )
        try:
            stage.rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
    print("[SDK] Open-source PS5 Homebrew SDK ready.", flush=True)
    return destination
