"""Linux worker executed inside the private WSL2 distro for the Windows GUI.

Requests arrive as a single JSON line over stdin (`{"cli_args": [...]}`), never
via shell interpolation. Windows paths in path-valued CLI flags are converted to
Linux paths via `wslpath -u`, rejecting `\\wsl$\\` / `\\wsl.localhost\\` paths
that target foreign WSL distributions (Golden Rule 16.1).
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

from builder import PORT_SLUG, PROJECT_ROOT
from builder.bundled_sdk import installed_sdk
from builder.wsl_backend import MARKER, MARKER_PATH, USER

# CLI flags in `builder/cli.py` whose next argument is a filesystem path.
PATH_FLAGS = {
    "--out",
    "--decrypted-dump",
    "--nup",
    "--exefs",
    "--romfs",
    "--shaders",
    "--shader-list",
    "--art-dir",
    "--mod",
    "--runtime-lib",
    "--gen-dir",
    "--work",
    "--work-dir",
    "--obj-cache-dir",
}


def convert_win_to_wsl(path: str, *, wslpath_fn=None) -> str:
    """Convert a Windows path to a Linux path inside the active WSL2 distro."""
    s = str(path)
    if s.startswith("/"):
        return s
    win = PureWindowsPath(s)
    share = win.drive.split("\\")
    if len(share) == 4 and share[2].lower() in ("wsl$", "wsl.localhost"):
        active = os.environ.get("WSL_DISTRO_NAME", "")
        if not active or share[3].casefold() != active.casefold():
            raise ValueError(f"Select files from Windows or the active WSL distribution (not {share[3]}): {win}")
        return str(PurePosixPath("/", *win.parts[1:]))
    if wslpath_fn is not None:
        return wslpath_fn(s)
    return subprocess.check_output(["wslpath", "-u", s], encoding="utf-8").rstrip("\r\n")


def convert_cli_args(cli_args: list[str], *, convert_fn=convert_win_to_wsl) -> list[str]:
    """Convert all path-valued flags in `cli_args` from Windows paths to WSL Linux paths."""
    out: list[str] = []
    i = 0
    while i < len(cli_args):
        arg = cli_args[i]
        if arg in PATH_FLAGS and i + 1 < len(cli_args):
            out.append(arg)
            out.append(convert_fn(cli_args[i + 1]))
            i += 2
            continue
        matched_eq = False
        for flag in PATH_FLAGS:
            prefix = f"{flag}="
            if arg.startswith(prefix):
                out.append(prefix + convert_fn(arg[len(prefix) :]))
                matched_eq = True
                break
        if not matched_eq:
            out.append(arg)
        i += 1
    return out


def _ensure_compression_zstd_shim() -> None:
    """Ensure `import compression.zstd` works on Ubuntu 24.04 Python 3.12 and its subprocesses."""
    try:
        import compression.zstd  # type: ignore  # noqa: F401

        return
    except ImportError:
        pass
    src = PROJECT_ROOT / "builder" / "compat_compression_zstd.py"
    if not src.is_file():
        return
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / f"{PORT_SLUG}-builder" / "py_shims"
    pkg = cache / "compression"
    pkg.mkdir(parents=True, exist_ok=True)
    init_py = pkg / "__init__.py"
    zstd_py = pkg / "zstd.py"
    if not init_py.is_file():
        init_py.write_text("from . import zstd\n__all__ = ['zstd']\n", encoding="utf-8")
    if not zstd_py.is_file() or zstd_py.read_bytes() != src.read_bytes():
        shutil.copy2(src, zstd_py)
    shim_str = str(cache)
    if shim_str not in sys.path:
        sys.path.insert(0, shim_str)
    cur_pp = os.environ.get("PYTHONPATH", "")
    parts = [p for p in cur_pp.split(os.pathsep) if p]
    if shim_str not in parts:
        parts.insert(0, shim_str)
        os.environ["PYTHONPATH"] = os.pathsep.join(parts)


def dispatch(cli_args: list[str], *, sdk_archive_win: str | None = None) -> int:
    native_linux = os.environ.get("PS5_UNIVERSAL_NATIVE_LINUX", "").strip().lower() in ("1", "true", "yes")
    if not native_linux:
        if "wsl2" not in platform.release().lower() or platform.machine() != "x86_64":
            raise RuntimeError("Select an x86-64 WSL2 distribution for the Linux PS5 SDK.")
        marker_path = os.environ.get("PS5_UNIVERSAL_WSL_MARKER_PATH", "").strip() or MARKER_PATH
        marker = os.environ.get("PS5_UNIVERSAL_WSL_MARKER", "").strip() or MARKER
        user = os.environ.get("PS5_UNIVERSAL_WSL_USER", "").strip() or USER
        marker_file = Path(marker_path)
        if not marker_file.is_file() or marker_file.read_text(encoding="ascii").strip() != marker:
            raise RuntimeError(f"Unexpected Linux environment; use the private {user} builder image.")

    required = ("gcc", "g++", "tar", "zstd", "ninja")
    missing = [tool for tool in required if not shutil.which(tool)]
    if missing:
        raise RuntimeError("Private WSL2 image is missing: " + ", ".join(missing))

    _ensure_compression_zstd_shim()

    # Golden Rule §16 / template ebdd5cb: export PROJECT_ROOT in PYTHONPATH for WSL2 subprocesses
    proj_root = str(Path(__file__).resolve().parent.parent)
    prev_py = os.environ.get("PYTHONPATH", "")
    if proj_root not in [p for p in prev_py.split(os.pathsep) if p]:
        os.environ["PYTHONPATH"] = f"{proj_root}{os.pathsep}{prev_py}" if prev_py else proj_root

    # Ensure open-source PS5 Homebrew SDK (`ps5-kit-v1`) is cached inside WSL2 (honoring PS5_UNIVERSAL_SDK_DIR).
    univ_sdk = os.environ.get("PS5_UNIVERSAL_SDK_DIR", "").strip()
    if univ_sdk and (Path(univ_sdk) / "kit" / "kit.json").is_file():
        sdk: Path | None = Path(univ_sdk)
    else:
        host_archive = Path(convert_win_to_wsl(sdk_archive_win)) if sdk_archive_win else None
        sdk = installed_sdk(archive_path=host_archive, allow_download=True)
    if sdk is None:
        raise RuntimeError("Open-source PS5 SDK (`ps5-kit-v1`) is missing and could not be installed.")
    os.environ["TOTK_PS5_SDK_SRC"] = str(sdk)
    os.environ["PYTHONUNBUFFERED"] = "1"

    linux_args = convert_cli_args(cli_args)

    # When invoked from PS5RecompHub-v2's system Python (e.g. Ubuntu 24.04 Python 3.12),
    # delegate to the AppImage's own bundled CPython 3.13 so compiled C-extension wheels
    # (zstandard, capstone, lz4, numpy, PIL, fontTools, compression.zstd) match the exact ABI.
    bundled_py = Path(proj_root) / "python" / "bin" / "python3"
    if bundled_py.is_file() and Path(sys.executable).resolve() != bundled_py.resolve():
        env = os.environ.copy()
        env["PYTHONHOME"] = str(Path(proj_root) / "python")
        env["PYTHONPATH"] = proj_root
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["PATH"] = f"{bundled_py.parent}{os.pathsep}{env.get('PATH', '')}"
        res = subprocess.run([str(bundled_py), "-s", "-P", "-m", "builder.cli", *linux_args], env=env)
        return int(res.returncode)

    from builder import cli

    return int(cli.main(linux_args))


if __name__ == "__main__":
    try:
        payload = json.loads(sys.stdin.readline())
        rc = dispatch(list(payload["cli_args"]), sdk_archive_win=payload.get("sdk_archive"))
        raise SystemExit(rc)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[err] {exc}", flush=True)
        raise SystemExit(1)
