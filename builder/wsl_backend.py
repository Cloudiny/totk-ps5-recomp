"""Private WSL2 backend for the Windows GUI; never touches personal WSL distros."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.request
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from builder import APP_NAME, ENV_PREFIX, PORT_SLUG, PROJECT_ROOT
from builder.build_cancel import CANCELLED_PREFIX as CANCELLED

DISTRO = os.environ.get("PS5_UNIVERSAL_WSL_DISTRO", "").strip() or f"{APP_NAME}-v2"
USER = os.environ.get("PS5_UNIVERSAL_WSL_USER", "").strip() or (re.sub(r"[^a-z0-9_-]", "", PORT_SLUG.lower()) or "totk-ps5")
MARKER = os.environ.get("PS5_UNIVERSAL_WSL_MARKER", "").strip() or f"{USER}-builder-image-v2"
MARKER_PATH = os.environ.get("PS5_UNIVERSAL_WSL_MARKER_PATH", "").strip() or f"/etc/{USER}-builder-image"
BOOTSTRAP_MARKER = f"{USER}-builder-bootstrap-v2"
ROOTFS = "wsl-rootfs.tar"
UBUNTU_WSL_BASE = "https://cdimages.ubuntu.com/ubuntu-wsl/noble/daily-live/current/"
UBUNTU_WSL_FILE = "noble-wsl-amd64.wsl"


def decode_wsl(raw: bytes) -> str:
    """WSL diagnostics can be UTF-16LE; Linux worker output is UTF-8."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace").replace("\x00", "").strip()
    if raw and raw.count(b"\x00") > len(raw) / 5:
        odd = raw[1::2].count(0)
        even = raw[::2].count(0)
        return raw.decode("utf-16-le" if odd >= even else "utf-16-be", errors="replace").replace("\x00", "").strip()
    return raw.decode("utf-8", errors="replace").strip()


def _wsl(*args: object, timeout: int = 120) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["wsl.exe", *map(str, args)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "WSL2 is not installed. Enable WSL2 in Windows (`wsl --install --no-distribution` in "
            "Administrator PowerShell, then reboot) and reopen the Builder."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "WSL did not respond. Check Windows virtualization and WSL service health; "
            "no personal distributions were removed."
        ) from exc


def _checked(*args: object, timeout: int = 120) -> str:
    p = _wsl(*args, timeout=timeout)
    if p.returncode:
        raise RuntimeError("WSL operation failed: " + decode_wsl(p.stdout) + "\n" + decode_wsl(p.stderr))
    return decode_wsl(p.stdout)


def _storage() -> Path:
    env_home = os.environ.get(f"{ENV_PREFIX}_WSL_HOME", "").strip()
    if env_home:
        return Path(env_home)
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return local / APP_NAME / "WSL"


@contextmanager
def _setup_lock(root: Path):
    import msvcrt

    root.mkdir(parents=True, exist_ok=True)
    with (root / "setup.lock").open("a+b") as f:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(
                "Another Builder instance is initializing WSL. Try again after it completes."
            ) from exc
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _download_ubuntu_wsl_image(cache_dir: Path, emit: Callable[[str], None] | None = None) -> Path:
    """Download and SHA-256-verify the official Ubuntu 24.04 WSL base image."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    if emit:
        emit("[WSL2] Fetching official Ubuntu 24.04 WSL checksums...\n")
    try:
        with urllib.request.urlopen(UBUNTU_WSL_BASE + "SHA256SUMS", timeout=60) as resp:
            sums = resp.read().decode("ascii")
    except OSError as exc:
        raise RuntimeError(
            "Unable to download Ubuntu 24.04 WSL image metadata. "
            "Check your internet connection or use a full offline Windows ZIP."
        ) from exc
    expected = None
    for line in sums.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1].lstrip("*") == UBUNTU_WSL_FILE:
            expected = fields[0].lower()
            break
    if not expected or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise RuntimeError("Cannot find official Ubuntu 24.04 WSL SHA-256 digest.")
    dest = cache_dir / "noble-wsl-amd64.tar.gz"
    if dest.is_file() and _sha256(dest) == expected:
        return dest
    temp = dest.with_suffix(dest.suffix + ".partial")
    if emit:
        emit("[WSL2] Downloading official Ubuntu 24.04 WSL base image (first launch only)...\n")
    try:
        with urllib.request.urlopen(UBUNTU_WSL_BASE + UBUNTU_WSL_FILE, timeout=300) as resp, temp.open("wb") as out:
            shutil.copyfileobj(resp, out, 1024 * 1024)
    except OSError as exc:
        temp.unlink(missing_ok=True)
        raise RuntimeError(
            "Unable to download Ubuntu 24.04 WSL base image. Check your internet connection and retry."
        ) from exc
    if _sha256(temp) != expected:
        temp.unlink(missing_ok=True)
        raise RuntimeError("Ubuntu 24.04 WSL image checksum mismatch; refusing to import.")
    temp.replace(dest)
    return dest


def _provision_online_distro(emit: Callable[[str], None] | None = None) -> None:
    """Install required Linux build tools inside the newly imported private WSL2 distro."""
    from scripts.prepare_private_wsl_image import FACTORY_SETUP

    if emit:
        emit(
            "[WSL2] Installing Linux build tools inside private distro "
            "(first launch only, takes 1-2 minutes)...\n"
        )
    cmd = ["wsl.exe", "-d", DISTRO, "-u", "root", "--cd", "/", "--exec", "/bin/bash", "-s"]
    tail: deque[bytes] = deque(maxlen=32)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    with proc:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(FACTORY_SETUP.encode("utf-8"))
            proc.stdin.close()
        except BrokenPipeError:
            pass
        for raw in proc.stdout:
            if raw.strip():
                tail.append(raw)
                msg = decode_wsl(raw)
                if msg and emit:
                    emit(f"[WSL2 setup] {msg}\n")
        rc = proc.wait()
    if rc:
        raise RuntimeError(
            f"Private WSL2 environment setup failed (exit {rc}). "
            "Check internet connectivity inside WSL2 and click Verify Kit to retry.\n"
            + decode_wsl(b"".join(tail))
        )


def _read_distro_file(path: str) -> str | None:
    p = _wsl("-d", DISTRO, "-u", "root", "--cd", "/", "--exec", "/bin/cat", path, timeout=30)
    if p.returncode:
        return None
    return decode_wsl(p.stdout).strip()


def ensure_private_distro(emit: Callable[[str], None] | None = None) -> str:
    """Ensure the private WSL2 distro exists and is provisioned; never touches personal distros."""
    root = _storage()
    with _setup_lock(root):
        listing = _wsl("--list", "--quiet")
        names = {line.strip().lstrip("\ufeff").casefold() for line in decode_wsl(listing.stdout).splitlines()}
        needs_online_provision = False
        if DISTRO.casefold() not in names:
            image = PROJECT_ROOT / ROOTFS
            checksum = PROJECT_ROOT / (ROOTFS + ".sha256")
            dest = root / DISTRO
            if dest.exists() and any(dest.iterdir()):
                raise RuntimeError(
                    f"Private WSL install directory is not empty: {dest}. "
                    "No files were removed. Inspect it before retrying."
                )
            if image.is_file() and checksum.is_file():
                expected = checksum.read_text(encoding="ascii").split()[0].lower()
                if emit:
                    emit("[WSL2] Checking bundled Linux filesystem...\n")
                if _sha256(image) != expected:
                    raise RuntimeError("Bundled Linux filesystem checksum mismatch. Extract a fresh release ZIP.")
                dest.mkdir(parents=True, exist_ok=True)
                if emit:
                    emit("[WSL2] Importing private Linux environment (first launch only)...\n")
                _checked("--import", DISTRO, dest, image, "--version", "2", timeout=1800)
            else:
                if emit:
                    emit("[WSL2] Auto-provisioning private Ubuntu 24.04 WSL2 environment (first launch only)...\n")
                base_image = _download_ubuntu_wsl_image(root / "_cache", emit=emit)
                dest.mkdir(parents=True, exist_ok=True)
                if emit:
                    emit("[WSL2] Importing private Ubuntu 24.04 base distro...\n")
                _checked("--import", DISTRO, dest, base_image, "--version", "2", timeout=1800)
                _checked(
                    "-d",
                    DISTRO,
                    "-u",
                    "root",
                    "--cd",
                    "/",
                    "--exec",
                    "/bin/sh",
                    "-c",
                    f"printf '%s\\n' '{BOOTSTRAP_MARKER}' > /etc/{USER}-builder-bootstrap",
                )
                needs_online_provision = True
        else:
            existing_marker = _read_distro_file(MARKER_PATH)
            if existing_marker != MARKER:
                boot_marker = _read_distro_file(f"/etc/{USER}-builder-bootstrap")
                if boot_marker == BOOTSTRAP_MARKER:
                    if emit:
                        emit("[WSL2] Resuming interrupted private Linux environment setup...\n")
                    needs_online_provision = True
                else:
                    raise RuntimeError(
                        f"Existing {DISTRO} does not match the Builder's image. It was not modified or removed."
                    )
        if needs_online_provision:
            _provision_online_distro(emit=emit)
        marker = _checked("-d", DISTRO, "-u", USER, "--cd", "/", "--exec", "/bin/cat", MARKER_PATH)
        if marker != MARKER:
            raise RuntimeError(
                f"Existing {DISTRO} does not match the Builder's image. It was not modified or removed."
            )
        if emit:
            emit("[WSL2] Private Linux environment ready.\n")
    return DISTRO


def should_route_cli_via_wsl(cli_args: list[str]) -> bool:
    """Return True when a Windows `builder.cli` invocation needs the Linux/WSL2 toolchain."""
    if "--show-layout" in cli_args:
        return False
    # Pure FTP-only pushes (no build, no shader download/pre-translation) are pure Python and run natively on Windows.
    if "--deploy-only" in cli_args:
        return False
    if "--deploy-shaders-only" in cli_args and "--download-shaders" not in cli_args:
        return False
    return True


def _ensure_windows_sdk_archive(emit: Callable[[str], None] | None = None) -> Path | None:
    """Download `ps5-kit-v1.tar.zst` on the Windows host (avoiding Windows 10 WSL2 NAT/DNS failures)."""
    from builder.bundled_sdk import ARCHIVE, download_sdk_archive

    for cand in (PROJECT_ROOT / ARCHIVE, PROJECT_ROOT.parent / ARCHIVE):
        if cand.is_file():
            return cand
    try:
        return download_sdk_archive(_storage() / "_cache", emit=emit)
    except Exception as exc:
        if emit:
            emit(f"[warn] Windows host SDK pre-fetch failed ({exc}); falling back to WSL2...\n")
        return None


def run_cli_in_wsl(
    cli_args: list[str],
    *,
    line_cb: Callable[[str], None] | None = None,
    cancel_file: Path | None = None,
) -> int:
    """Execute `builder.cli` inside the private WSL2 distro, streaming output live."""
    distro = ensure_private_distro(emit=line_cb)
    sdk_archive = _ensure_windows_sdk_archive(emit=line_cb)
    sdk_archive_str = str(sdk_archive) if sdk_archive is not None else None
    if cancel_file is not None:
        command = [
            "wsl.exe",
            "--distribution",
            distro,
            "--user",
            USER,
            "--cd",
            str(PROJECT_ROOT),
            "--exec",
            "/usr/bin/python3",
            "-u",
            "-m",
            "builder.wsl_supervisor",
        ]
        payload = json.dumps(
            {"cli_args": cli_args, "cancel_file": str(cancel_file), "sdk_archive": sdk_archive_str}
        )
    else:
        command = [
            "wsl.exe",
            "--distribution",
            distro,
            "--user",
            USER,
            "--cd",
            str(PROJECT_ROOT),
            "--exec",
            "/usr/bin/python3",
            "-u",
            "-m",
            "builder.wsl_entry",
        ]
        payload = json.dumps({"cli_args": cli_args, "sdk_archive": sdk_archive_str})

    cancelled = False
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        raise RuntimeError(f"Unable to start private WSL worker: {exc}") from exc

    with proc:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write((payload + "\n").encode("utf-8"))
            proc.stdin.close()
        except BrokenPipeError:
            pass
        for raw in proc.stdout:
            text = raw.decode("utf-8", errors="replace")
            if text.startswith(CANCELLED):
                cancelled = True
                try:
                    msg = json.loads(text[len(CANCELLED) :].strip())
                except ValueError:
                    msg = text[len(CANCELLED) :].strip()
                if line_cb:
                    line_cb(f"[warn] {msg}\n")
            else:
                if line_cb:
                    line_cb(text)
        rc = proc.wait()
    if cancelled:
        return 130
    return rc
