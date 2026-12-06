"""Install the packaged (or downloaded) open-source Linux PS5 SDK (`ps5-kit-v1`) in the WSL user's cache."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from builder import ENV_PREFIX, PORT_CONFIG, PORT_SLUG, PROJECT_ROOT

ARCHIVE = "ps5-kit-v1.tar.zst"
DIGEST = "57f1c2a98b915eae28435387452bb91979a6b14847ffc9cc42a94903a4596081"


def default_sdk_url() -> str:
    """Return the port's own `ps5-kit-v1` release download URL (Rule 15)."""
    env_url = os.environ.get(f"{ENV_PREFIX}_PS5_KIT_URL", "").strip()
    if env_url:
        return env_url
    cfg_url = str(PORT_CONFIG.get("sdk_url", "")).strip()
    if cfg_url:
        return cfg_url
    repo = str(PORT_CONFIG.get("github_repo", "")).strip()
    if repo:
        return f"https://github.com/{repo}/releases/download/ps5-kit-v1/{ARCHIVE}"
    return ""


def _download_sdk_archive(cache: Path) -> Path:
    url = default_sdk_url()
    if not url:
        raise RuntimeError(
            "Bundled PS5 SDK is missing and no SDK download URL is configured in port_config.json."
        )
    dest = cache / ARCHIVE
    if dest.is_file():
        with dest.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == DIGEST:
                return dest
        dest.unlink(missing_ok=True)
    print(f"[SDK] Downloading open-source {ARCHIVE} (~123 MiB, first launch only)...", flush=True)
    temp = dest.with_suffix(dest.suffix + ".partial")
    try:
        with urllib.request.urlopen(url, timeout=300) as resp, temp.open("wb") as out:
            shutil.copyfileobj(resp, out, 1024 * 1024)
    except OSError as exc:
        temp.unlink(missing_ok=True)
        raise RuntimeError(
            f"Unable to download open-source PS5 SDK ({url}). "
            "Check your internet connection or point TOTK_PS5_SDK_SRC to a local ps5-kit folder."
        ) from exc
    with temp.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != DIGEST:
            temp.unlink(missing_ok=True)
            raise ValueError("Downloaded PS5 SDK checksum failed. Please retry.")
    temp.replace(dest)
    return dest


def installed_sdk(*, allow_download: bool = True) -> Path | None:
    """Extract and cache `ps5-kit-v1.tar.zst` (bundled at `PROJECT_ROOT` or auto-downloaded)."""
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / f"{PORT_SLUG}-builder"
    destination = cache / DIGEST
    if destination.is_dir() and (destination / "kit" / "kit.json").is_file():
        return destination
    cache.mkdir(parents=True, exist_ok=True)
    archive = PROJECT_ROOT / ARCHIVE
    if not archive.is_file():
        if not allow_download:
            return None
        archive = _download_sdk_archive(cache)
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
                    "Bundled SDK checksum failed. Extract a fresh copy of the Windows ZIP."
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
