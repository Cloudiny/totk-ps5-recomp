#!/usr/bin/env python3
"""100% reproducible fresh-clone bootstrapper for totk-ps5-recomp.

From a clean `git clone`, this single script builds every prerequisite and produces a
fully self-contained Linux x64 AppImage (`out/PS5TotkBuilder-v0.1.3-linux-x64.AppImage`):

  1. Clones or locates `totk-linux-native-recomp` (`--upstream-dir` / `TOTK_UPSTREAM_SRC`).
  2. Runs `scripts/setup_deps.py` (GPUOpen VMA v3.3.0 + Vulkan/Opus/Zstd headers).
  3. Bootstraps `third_party/ps5-kit/` (from existing kit, `--kit-dir`, sibling OOT kit,
     `--kit-appimage`, or automatically downloading the pinned upstream PS5 builder kit).
  4. Compiles `build/hactool/hactool` from SciresM/hactool (pinned commit + patches).
  5. Compiles `build/xlate_mvprev/{totk_xlate,totk_xlate.id}` (NativeAOT Ryujinx + patches)
     and `build/xlate_mvprev/prep_mvprev` (offline PS5 shader pre-translator harness).
  6. Compiles `build/libtotkrt_ps5.a` (game-free PS5 runtime archive).
  7. Packages and verifies `out/PS5TotkBuilder-v0.1.3-linux-x64.AppImage` + `SHA256SUMS.txt`.
  8. Optionally builds & deploys the game to a PS5 immediately if `--game` is provided.

Usage:
  python3 scripts/build_from_scratch.py
  python3 scripts/build_from_scratch.py --game /path/base.nsp --update /path/v143.nsp \\
      --keys /path/prod.keys --deploy-ftp <PS5_IP>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
CACHE_DIR = PROJECT_ROOT / ".local" / "builder-downloads"
DEFAULT_UPSTREAM_URL = os.environ.get(
    "TOTK_UPSTREAM_URL",
    "https://github.com/Cloudiny/totk-linux-native-recomp.git",
)
UPSTREAM_KIT_RELEASE_API = "https://api.github.com/repos/groovy2312/PS5_Longshot_Plus/releases/latest"


def _run(cmd: list[str], what: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    print(f"[scratch] {what}...")
    res = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env)
    if res.returncode != 0:
        raise RuntimeError(f"{what} failed with exit code {res.returncode}")


def ensure_upstream_repo(upstream_dir: Path, upstream_url: str) -> Path:
    if (upstream_dir / "runtime").is_dir() and (upstream_dir / "recomp").is_dir():
        print(f"[ok] Upstream TOTK source ready: {upstream_dir}")
        return upstream_dir
    upstream_dir.parent.mkdir(parents=True, exist_ok=True)
    _run(
        ["git", "clone", "--depth", "1", upstream_url, str(upstream_dir)],
        f"clone upstream TOTK recomp ({upstream_url})",
    )
    return upstream_dir


def ensure_ps5_kit(
    kit_dir: Path | None = None,
    kit_appimage: Path | None = None,
    force: bool = False,
) -> Path:
    dest = PROJECT_ROOT / "third_party" / "ps5-kit"
    if not force and (dest / "kit" / "kit.json").is_file() and (dest / "tools" / "bin" / "clang").is_file():
        print(f"[ok] PS5 kit already ready: {dest}")
        return dest

    # 1. Explicit --kit-dir or sibling oot-ps5-recomp/dist
    for cand_root in filter(None, [kit_dir, PROJECT_ROOT.parent / "oot-ps5-recomp" / "dist"]):
        if (cand_root / "kit" / "kit.json").is_file() and (cand_root / "tools" / "bin" / "clang").is_file():
            if dest.exists():
                shutil.rmtree(dest)
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copytree(cand_root / "kit", dest / "kit", symlinks=True)
            shutil.copytree(cand_root / "tools", dest / "tools", symlinks=True)
            print(f"[ok] Copied PS5 kit from {cand_root} -> {dest}")
            return dest

    # 2. Explicit --kit-appimage, env PS5_KIT_APPIMAGE, or local sibling AppImage
    appimage_candidates: list[Path] = []
    if kit_appimage:
        appimage_candidates.append(kit_appimage)
    env_img = os.environ.get("PS5_KIT_APPIMAGE")
    if env_img:
        appimage_candidates.append(Path(env_img))
    for search_dir in (
        PROJECT_ROOT.parent / "oot-ps5-recomp" / "dist" / "builder",
        Path.home() / "AppImages",
        CACHE_DIR,
    ):
        if search_dir.is_dir():
            for pat in ("PS5OotBuilder-*-linux-x64.AppImage", "PS5LongshotPlusBuilder-*-linux-x64.AppImage"):
                appimage_candidates.extend(sorted(search_dir.glob(pat), reverse=True))

    chosen_img = next((p for p in appimage_candidates if p.is_file()), None)

    # 3. Automatic download from upstream GitHub release when no local kit or AppImage exists
    if chosen_img is None:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(
            UPSTREAM_KIT_RELEASE_API,
            headers={"User-Agent": "totk-ps5-recomp/build_from_scratch"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            rel = json.loads(resp.read().decode("utf-8"))
        asset = next(
            (
                a
                for a in rel.get("assets", [])
                if a.get("name", "").endswith(".AppImage") and "linux" in a.get("name", "").lower()
            ),
            None,
        )
        if not asset:
            raise RuntimeError(
                "Could not locate Linux AppImage asset in upstream PS5_Longshot_Plus release. "
                "Provide --kit-dir or --kit-appimage."
            )
        chosen_img = CACHE_DIR / asset["name"]
        if not chosen_img.is_file():
            dl_url = asset["browser_download_url"]
            print(f"[dl] Fetching PS5 kit carrier {dl_url} -> {chosen_img}")
            dl_req = urllib.request.Request(dl_url, headers={"User-Agent": "totk-ps5-recomp/build_from_scratch"})
            tmp = chosen_img.with_suffix(".AppImage.tmp")
            with urllib.request.urlopen(dl_req, timeout=300) as resp, tmp.open("wb") as out_f:
                shutil.copyfileobj(resp, out_f, length=1024 * 1024)
            os.replace(tmp, chosen_img)
            chosen_img.chmod(chosen_img.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    cmd = [sys.executable, str(PROJECT_ROOT / "scripts" / "extract_ps5_kit.py"), "--appimage", str(chosen_img)]
    if force:
        cmd.append("--force")
    _run(cmd, f"extract PS5 kit from {chosen_img.name}")
    return dest


def ensure_hactool(upstream_dir: Path, force: bool = False) -> Path:
    out_dir = PROJECT_ROOT / "build" / "hactool"
    bin_path = out_dir / "hactool"
    if not force and bin_path.is_file():
        print(f"[ok] hactool already ready: {bin_path}")
        return bin_path
    build_hactool = upstream_dir / "tools" / "build_hactool.py"
    if not build_hactool.is_file():
        raise FileNotFoundError(f"Missing upstream build_hactool.py: {build_hactool}")
    _run(
        [
            sys.executable,
            str(build_hactool),
            "--src",
            str(PROJECT_ROOT / "build" / "hactool_src"),
            "--out",
            str(out_dir),
        ],
        "compile hactool (SciresM pinned commit + patches)",
    )
    if not bin_path.is_file():
        raise RuntimeError(f"hactool build did not produce {bin_path}")
    return bin_path


def build_prep_mvprev(upstream_dir: Path, out_bin: Path, cc: str | None = None) -> Path:
    """Compile the standalone Linux host shader pre-translator harness (prep_mvprev)."""
    compiler = cc or shutil.which("clang") or shutil.which("cc") or shutil.which("gcc")
    if not compiler:
        raise RuntimeError("No host C compiler (clang/cc) found to build prep_mvprev")

    rt_dir = upstream_dir / "runtime"
    sources = [
        PROJECT_ROOT / "scripts" / "prep_mvprev_main.c",
        rt_dir / "gfx_shader.c",
        rt_dir / "cfg.c",
        rt_dir / "platform" / "linux.c",
        rt_dir / "platform" / "common.c",
        rt_dir / "sha256.c",
    ]
    for s in sources:
        if not s.is_file():
            raise FileNotFoundError(f"Missing prep_mvprev source file: {s}")

    out_bin.parent.mkdir(parents=True, exist_ok=True)
    tmp_bin = out_bin.with_suffix(".tmp")
    cmd = [
        compiler,
        "-O2",
        "-pthread",
        f"-I{rt_dir}",
        f"-I{PROJECT_ROOT / 'third_party' / 'vk_headers'}",
        *[str(s) for s in sources],
        "-o",
        str(tmp_bin),
        "-lm",
        "-ldl",
    ]
    _run(cmd, f"compile {out_bin.name}")
    os.replace(tmp_bin, out_bin)
    out_bin.chmod(out_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # Smoke-check binary starts and prints usage (exit 2)
    probe = subprocess.run([str(out_bin)], capture_output=True, text=True)
    if "usage:" not in (probe.stdout + probe.stderr).lower():
        raise RuntimeError(f"prep_mvprev smoke check failed (rc={probe.returncode}): {probe.stderr}")
    print(f"[ok] Built and verified {out_bin} ({out_bin.stat().st_size:,} bytes)")
    return out_bin


def ensure_xlate_tools(upstream_dir: Path, force: bool = False) -> Path:
    out_dir = PROJECT_ROOT / "build" / "xlate_mvprev"
    xlate_bin = out_dir / "totk_xlate"
    xlate_id = out_dir / "totk_xlate.id"
    prep_bin = out_dir / "prep_mvprev"

    if force or not (xlate_bin.is_file() and xlate_id.is_file()):
        build_xlate = upstream_dir / "tools" / "build_xlate.py"
        if not build_xlate.is_file():
            raise FileNotFoundError(f"Missing upstream build_xlate.py: {build_xlate}")
        # Run upstream build_xlate.py via an in-process shim that skips the optional
        # refs/MacNativeGames vendor diff check (Cloudiny/totk-linux-native-recomp omits
        # Ryujinx's .gitignore/README.md, so an untracked refs/MacNativeGames folder
        # otherwise aborts before dotnet publish without affecting totk_xlate.id).
        shim = (
            "import importlib.util, pathlib, sys; "
            "p = pathlib.Path(sys.argv[1]); "
            "spec = importlib.util.spec_from_file_location('build_xlate', p); "
            "mod = importlib.util.module_from_spec(spec); "
            "spec.loader.exec_module(mod); "
            "mod.MNG_VENDOR = pathlib.Path('/nonexistent-skip-mng-verify'); "
            "sys.argv = [str(p), *sys.argv[2:]]; "
            "mod.main()"
        )
        _run(
            [sys.executable, "-c", shim, str(build_xlate), "--out", str(out_dir)],
            "compile totk_xlate (NativeAOT Ryujinx + mvprev patches)",
        )
    else:
        print(f"[ok] totk_xlate already ready: {xlate_bin}")

    if force or not prep_bin.is_file():
        build_prep_mvprev(upstream_dir, prep_bin)
    else:
        print(f"[ok] prep_mvprev already ready: {prep_bin}")

    return out_dir


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build PS5TotkBuilder AppImage from a fresh git clone")
    ap.add_argument("--upstream-dir", type=Path, default=None, help="Path to totk-linux-native-recomp")
    ap.add_argument("--upstream-url", default=DEFAULT_UPSTREAM_URL, help="Git URL for totk-linux-native-recomp")
    ap.add_argument("--kit-dir", type=Path, default=None, help="Existing PS5 kit directory containing kit/ and tools/")
    ap.add_argument("--kit-appimage", type=Path, default=None, help="PS5OotBuilder/PS5LongshotPlusBuilder AppImage to extract kit from")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 8, help="Parallel compile jobs")
    ap.add_argument("--force", action="store_true", help="Force rebuilding cached prerequisites")

    # Optional end-to-end game build & PS5 FTP deploy right after AppImage creation
    ap.add_argument("--game", type=Path, default=None, help="Optional TOTK base .nsp/.xci to build immediately")
    ap.add_argument("--update", type=Path, default=None, help="Optional TOTK v1.4.3 update .nsp")
    ap.add_argument("--keys", type=Path, default=None, help="Switch prod.keys (for --game)")
    ap.add_argument("--out", type=Path, default=None, help="Output folder for game build")
    ap.add_argument("--deploy-ftp", default=None, help="PS5 IP to deploy game after building")
    ap.add_argument("--ftp-port", type=int, default=2121, help="PS5 FTP port (default: 2121)")
    ap.add_argument("--storage", default="/data", help="PS5 storage root (/data, /mnt/ext1, /mnt/ext0, /mnt/usb0)")
    args = ap.parse_args(argv)

    upstream_dir = (
        args.upstream_dir
        or Path(os.environ.get("TOTK_UPSTREAM_SRC", str(PROJECT_ROOT.parent / "totk-linux-native-recomp")))
    ).resolve()
    ensure_upstream_repo(upstream_dir, args.upstream_url)

    env = os.environ.copy()
    env["TOTK_UPSTREAM_SRC"] = str(upstream_dir)

    _run([sys.executable, str(PROJECT_ROOT / "scripts" / "setup_deps.py")], "bootstrap VMA & system headers", env=env)
    ensure_ps5_kit(kit_dir=args.kit_dir, kit_appimage=args.kit_appimage, force=args.force)
    ensure_hactool(upstream_dir, force=args.force)
    ensure_xlate_tools(upstream_dir, force=args.force)

    rt_obj_dir = PROJECT_ROOT / "build" / "probe_rt_obj"
    if args.force or not rt_obj_dir.is_dir() or len(list(rt_obj_dir.rglob("*.o"))) < 120:
        _run(
            [sys.executable, str(PROJECT_ROOT / "scripts" / "probe_runtime_compile.py")],
            "cross-compile upstream TOTK runtime objects for PS5",
            cwd=PROJECT_ROOT,
            env=env,
        )
    else:
        print(f"[ok] PS5 runtime objects already ready: {rt_obj_dir}")

    ps5_src_mtime = max((p.stat().st_mtime for p in (PROJECT_ROOT / "ps5").glob("*.c")), default=0.0)
    link_rt_dir = PROJECT_ROOT / "build" / "link_rt"
    platform_o = link_rt_dir / "platform_ps5.o"
    if args.force or not platform_o.is_file() or platform_o.stat().st_mtime < ps5_src_mtime:
        _run(
            [sys.executable, str(PROJECT_ROOT / "scripts" / "link_runtime_ps5.py")],
            "cross-compile PS5 platform backend objects (platform_ps5, trophies_ps5, etc.)",
            cwd=PROJECT_ROOT,
            env=env,
        )
    else:
        print(f"[ok] PS5 backend objects already ready: {link_rt_dir}")

    rt_lib = PROJECT_ROOT / "build" / "libtotkrt_ps5.a"
    if args.force or not rt_lib.is_file() or rt_lib.stat().st_mtime < platform_o.stat().st_mtime:
        _run(
            [sys.executable, "-m", "builder.cli", "--build-runtime-lib", "--jobs", str(args.jobs)],
            "compile libtotkrt_ps5.a (PS5 runtime archive)",
            cwd=PROJECT_ROOT,
            env=env,
        )
    else:
        print(f"[ok] PS5 runtime library already ready: {rt_lib}")

    _run([sys.executable, str(PROJECT_ROOT / "scripts" / "make_appimage.py")], "package standalone AppImage", cwd=PROJECT_ROOT, env=env)

    from scripts.make_appimage import OUT_APPIMAGE

    sha = hashlib.sha256(OUT_APPIMAGE.read_bytes()).hexdigest()
    (OUT_APPIMAGE.parent / "SHA256SUMS.txt").write_text(f"{sha}  {OUT_APPIMAGE.name}\n", encoding="utf-8")
    print(f"[ok] SHA-256: {sha}  {OUT_APPIMAGE.name}")

    _run(
        ["env", "-i", "PATH=/usr/bin:/bin", "HOME=/tmp", str(OUT_APPIMAGE), "--check"],
        "verify standalone AppImage in isolated environment",
    )

    if args.game:
        cmd = [
            str(OUT_APPIMAGE),
            "--game",
            str(args.game.resolve()),
            "--pretranslate-shaders",
            "--jobs",
            str(args.jobs),
        ]
        if args.update:
            cmd += ["--update", str(args.update.resolve())]
        if args.keys:
            cmd += ["--keys", str(args.keys.resolve())]
        if args.out:
            cmd += ["--out", str(args.out.resolve())]
        if args.deploy_ftp:
            cmd += [
                "--deploy-ftp",
                args.deploy_ftp,
                "--ftp-port",
                str(args.ftp_port),
                "--storage",
                args.storage,
                "--deploy-romfs",
            ]
        _run(cmd, "build and deploy TOTK PS5 using newly built AppImage")

    print(f"[ok] Fresh-clone bootstrap complete: {OUT_APPIMAGE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
