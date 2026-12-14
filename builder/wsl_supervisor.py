"""Linux-only supervisor for WSL2 builds. Cancels just this build's process group, not WSL."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from builder import PORT_SLUG
from builder.build_cancel import CANCELLED_PREFIX as CANCELLED


def linux_path(path: str) -> Path:
    return Path(subprocess.check_output(["wslpath", "-u", str(path)], text=True).strip())


def stop_group(proc: subprocess.Popen[bytes], grace: float = 2.0) -> None:
    """Terminate the child process group, including compiler grandchildren."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=15)
    deadline = time.monotonic() + 15
    while True:
        live = []
        for p in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = p.read_text().rsplit(")", 1)[1].split()
                if int(fields[2]) == proc.pid and fields[0] not in ("Z", "X"):
                    live.append(p)
            except (OSError, ValueError, IndexError):
                pass
        if not live:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("Could not confirm all compiler processes stopped")
        time.sleep(0.1)


def supervise(
    cli_args: list[str],
    cancel_file_win: str,
    child_command: list[str] | None = None,
    convert=linux_path,
    sdk_archive_win: str | None = None,
) -> int:
    cancel_file = convert(cancel_file_win)

    def requested() -> str | None:
        try:
            mode = cancel_file.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return None
        return mode if mode in ("keep", "discard") else None

    lock_path = Path.home() / f".{PORT_SLUG}-build.lock"
    with lock_path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another TOTK PS5 build is already active in WSL2")
        if requested():
            print(CANCELLED + json.dumps("Cancelled before compilation began."), flush=True)
            return 0
        proc = subprocess.Popen(
            child_command or [sys.executable, "-u", "-m", "builder.wsl_entry"],
            stdin=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            assert proc.stdin is not None
            try:
                proc.stdin.write(
                    (json.dumps({"cli_args": cli_args, "sdk_archive": sdk_archive_win}) + "\n").encode("utf-8")
                )
                proc.stdin.close()
            except BrokenPipeError:
                pass
            while True:
                rc = proc.poll()
                if rc is not None:
                    return rc
                mode = requested()
                if mode:
                    print("[cancel] Stopping active Linux build processes...", flush=True)
                    stop_group(proc)
                    print(
                        CANCELLED
                        + json.dumps("Build cancelled. Reusable progress kept; run Build again to resume."),
                        flush=True,
                    )
                    return 0
                time.sleep(0.2)
        finally:
            if proc.poll() is None:
                stop_group(proc)


if __name__ == "__main__":
    try:
        data = json.loads(sys.stdin.readline())
        raise SystemExit(
            supervise(list(data["cli_args"]), str(data["cancel_file"]), sdk_archive_win=data.get("sdk_archive"))
        )
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[err] {exc}", flush=True)
        raise SystemExit(1)
