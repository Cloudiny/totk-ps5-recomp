#!/usr/bin/env python3
"""PS5 TOTK Builder CLI (used both directly and as the AppImage entrypoint).

Examples:
  # Self-check kit, clang, ld.lld, ps5-native-tool, and libtotkrt_ps5.a:
  python3 -m builder.cli --check

  # Print exact PS5 directory layout (/data/homebrew/PPSA99199 & /data/totk-ps5):
  python3 -m builder.cli --show-layout

  # Full build (eboot + PS prompts + shaders + mods) and direct FTP deploy to PS5:
  python3 -m builder.cli --exefs /path/to/exefs --romfs /path/to/romfs \
      --pretranslate-shaders --mod /path/to/mod.zip --deploy-ftp <PS5_IP> --out ./out
"""

from __future__ import annotations

import argparse
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .deploy import PS5_LAYOUT_TEXT, SUPPORTED_STORAGE_ROOTS, deploy_shaders_to_ps5, deploy_to_ps5
from .pipeline import (
    build_full_ps5_game,
    build_runtime_archive,
    default_kit_paths,
)
from .shaders import download_shader_list, update_and_repack_ps5_shaders


def extract_single_game_file(
    paths,
    game_file: Path,
    keys_file: Path | None,
    work_dir: Path,
    update_file: Path | None = None,
) -> tuple[Path, Path]:
    """Extract a .xci/.nsp base game (and optional update .nsp) into work_dir/extracted/v*/{exefs,romfs}."""
    extract_py = paths.totk_tools_dir / "extract.py"
    if not extract_py.is_file():
        raise FileNotFoundError(f"Extractor script missing: {extract_py}")
    if not game_file.is_file():
        raise FileNotFoundError(f"Game file not found: {game_file}")
    if not keys_file or not keys_file.is_file():
        raise FileNotFoundError("Switch prod.keys (--keys) is required to extract .xci/.nsp game files")
    work_dir.mkdir(parents=True, exist_ok=True)
    # Invalidate stale v0 extraction cache if the user switched base .nsp/.xci files
    # (upstream extract.py skips extract_exefs when v0/exefs matches, leaving extraction-manifest.json
    # pointing at the old/damaged source file!).
    v0_dir = work_dir / "extracted" / "v0"
    v0_manifest = v0_dir / "extraction-manifest.json"
    if v0_manifest.is_file():
        try:
            import json as _json

            m = _json.loads(v0_manifest.read_text(encoding="utf-8"))
            same_src = (
                m.get("source") == str(game_file.resolve())
                and m.get("source_size") == game_file.stat().st_size
            )
        except Exception:
            same_src = False
        if not same_src:
            print(f"[ps5-totk] Base game source changed; clearing stale cache {v0_dir}...")
            shutil.rmtree(v0_dir, ignore_errors=True)
    cmd = [
        str(paths.python_bin),
        str(extract_py),
        "--base",
        str(game_file),
        "--keys",
        str(keys_file),
        "--work",
        str(work_dir),
    ]
    if update_file and update_file.is_file():
        cmd += ["--update", str(update_file)]
    else:
        empty_cfg = work_dir / ".empty_extract.toml"
        if not empty_cfg.is_file():
            empty_cfg.write_text("", encoding="utf-8")
        cmd += ["--config", str(empty_cfg)]
    hactool = paths.totk_tools_dir.parent / "toolchain" / "hactool" / "hactool"
    if hactool.is_file():
        cmd += ["--hactool", str(hactool)]
    print(f"[ps5-totk] Extracting {game_file.name} -> {work_dir / 'extracted'}...")
    subprocess.run(cmd, check=True)
    ex_root = work_dir / "extracted"
    for ver in ("v143", "v121", "v112", "v110", "v0"):
        cand = ex_root / ver
        if (cand / "exefs" / "main").is_file() and (cand / "romfs" / "romfs.bin").is_file():
            return cand / "exefs", cand / "romfs"
    raise FileNotFoundError(f"Extraction finished but no valid exefs/romfs found under {ex_root}")


def resolve_build_dirs(paths, out_arg: Path | None, work_arg: Path | None) -> tuple[Path, Path]:
    """Return writable (out_root, work_dir); never place work_dir inside a read-only AppImage mount."""
    in_appimage = (paths.project_root / "kit_bundle").is_dir() or not os.access(paths.project_root, os.W_OK)
    if out_arg is not None:
        out_root = out_arg.resolve()
    elif in_appimage:
        out_root = (Path.home() / "TOTK-PS5-Out").resolve()
    else:
        out_root = (paths.project_root / "out").resolve()

    if work_arg is not None:
        work_dir = work_arg.resolve()
    elif in_appimage:
        work_dir = (out_root / ".work").resolve()
    else:
        work_dir = (paths.project_root / "build" / "game_ps5").resolve()
    return out_root, work_dir


def run_check(paths) -> int:
    print(f"[check] project_root : {paths.project_root}")
    print(f"[check] ps5-kit      : {paths.kit_root}")
    for tool in (paths.clang, paths.lld, paths.nm, paths.native_tool):
        if not tool.is_file():
            print(f"[FAIL] missing tool: {tool}", file=sys.stderr)
            return 1
    res = subprocess.run([str(paths.clang), "--version"], capture_output=True, text=True, check=True)
    print(f"[check] clang        : {res.stdout.splitlines()[0]}")
    print(f"[check] radv         : {paths.kit / 'lib' / 'libvulkan_radeon.ps5.a'}")
    print(f"[check] libavcodec   : {paths.kit / 'lib' / 'libavcodec.a'}")
    print(f"[check] sce_sys art  : {paths.assets_sce_sys}")
    bundle = paths.project_root / "kit_bundle"
    if bundle.is_dir():
        for label, req in (
            ("runtime lib", bundle / "libtotkrt_ps5.a"),
            ("hactool", paths.totk_tools_dir.parent / "toolchain" / "hactool" / "hactool"),
            ("prep_mvprev", bundle / "linux-tools" / "prep_mvprev"),
            ("totk_xlate", bundle / "linux-tools" / "totk_xlate"),
            ("totk_xlate.id", bundle / "linux-tools" / "totk_xlate.id"),
            ("shader list", paths.totk_tools_dir / "data" / "shader_list.tsv"),
        ):
            if not req.is_file():
                print(f"[FAIL] missing bundled {label}: {req}", file=sys.stderr)
                return 1
            print(f"[check] {label:12s} : {req}")
        bundled_ninja = paths.python_bin.parent / "ninja"
        ninja_path = bundled_ninja if bundled_ninja.is_file() else (Path(shutil.which("ninja")) if shutil.which("ninja") else None)
        if not ninja_path:
            print("[FAIL] missing ninja build tool", file=sys.stderr)
            return 1
        print(f"[check] ninja        : {ninja_path}")
        for mod_name in ("compression.zstd", "cryptography", "capstone", "lz4", "zstandard", "numpy", "fontTools", "PIL"):
            try:
                importlib.import_module(mod_name)
            except Exception as exc:
                print(f"[FAIL] missing bundled Python module '{mod_name}': {exc}", file=sys.stderr)
                return 1
        print("[check] py modules   : compression.zstd, cryptography, capstone, lz4, zstandard, numpy, fontTools, PIL")
    print("[ok] PS5 TOTK Builder kit self-check PASSED")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PS5 Tears of the Kingdom Builder (PPSA99199)")
    parser.add_argument("--check", action="store_true", help="Verify kit & toolchain")
    parser.add_argument("--show-layout", action="store_true", help="Print exact PS5 directory layout")
    parser.add_argument("--build-runtime-lib", action="store_true", help="Build reusable libtotkrt_ps5.a only")
    parser.add_argument("--game", type=Path, default=None, help="Base TOTK game file (.xci / .nsp)")
    parser.add_argument("--update", type=Path, default=None, help="Optional TOTK update file (.nsp, e.g. v1.4.3)")
    parser.add_argument("--keys", type=Path, default=None, help="Switch prod.keys (for --game)")
    parser.add_argument("--exefs", type=Path, default=None, help="Extracted ExeFS directory")
    parser.add_argument("--romfs", type=Path, default=None, help="Extracted RomFS directory")
    parser.add_argument("--gen-dir", type=Path, default=None, help="Existing lifted C directory")
    parser.add_argument("--skip-lift", action="store_true", help="Reuse existing --gen-dir without re-lifting")
    parser.add_argument("--shaders", type=Path, default=None, help="Directory with pre-translated shader caches")
    parser.add_argument(
        "--shader-list",
        type=Path,
        default=None,
        help="Explicit MacNativeGames shader_list.tsv path (auto-downloaded if omitted)",
    )
    parser.add_argument(
        "--download-shaders",
        action="store_true",
        help="Download MacNativeGames shader_list.tsv and repack missing PS5 shader variants",
    )
    parser.add_argument(
        "--pretranslate-shaders",
        action="store_true",
        help="Run full PC-side RomFS shader pre-translation for PS5 RADV (TOTK_ZERO_LOCALS=0)",
    )
    parser.add_argument(
        "--no-prompts",
        action="store_true",
        help="Skip PlayStation button prompt overlay generation (default: enabled)",
    )
    parser.add_argument(
        "--mod",
        dest="mods",
        action="append",
        type=Path,
        default=[],
        help="RomFS mod folder or .zip archive to stage into /data/totk-ps5/mods/ (repeatable)",
    )
    parser.add_argument(
        "--res",
        default="2560x1440",
        help="Default PS5 output resolution (default: 2560x1440; 1920x1080 / 3840x2160 supported)",
    )
    parser.add_argument(
        "--hz",
        type=int,
        default=120,
        choices=(60, 120),
        help="Default PS5 display refresh rate (60 or 120 Hz; default: 120)",
    )
    parser.add_argument(
        "--frame-gen",
        default="fsr3",
        choices=("off", "fsr3"),
        help="Default AMD FSR 3.1.5 Frame Generation mode (off or fsr3; default: fsr3)",
    )
    parser.add_argument(
        "--fps-limit",
        default="60",
        help="Target frame rate limit (60 locks 2-vblank 60 FPS on 120 Hz FIFO; 90/120/display for VRR)",
    )
    parser.add_argument("--scale", default="75", help="Default 3D render scale (default: 75)")
    parser.add_argument("--lang", default="es-419", help="Default game language (default: es-419)")
    parser.add_argument("--work", type=Path, default=None, help="Working build directory")
    parser.add_argument("--out", type=Path, default=None, help="Output directory (receives PPSA99199/ & data_totk_ps5/)")
    parser.add_argument(
        "--art-dir",
        type=Path,
        default=None,
        help="Optional custom PS5 sce_sys artwork folder (icon0.png, pic0.dds, pic1.dds, param.json)",
    )
    parser.add_argument("--runtime-lib", type=Path, default=None, help="Prebuilt libtotkrt_ps5.a path")
    parser.add_argument("--jobs", type=int, default=8, help="Parallel compile jobs")

    # Direct PS5 FTP deployment options
    parser.add_argument("--deploy-ftp", default=None, help="PS5 IP address to upload built output via ftpsrv")
    parser.add_argument("--ftp-port", type=int, default=2121, help="PS5 ftpsrv port (default: 2121)")
    parser.add_argument(
        "--storage",
        default="/data",
        choices=SUPPORTED_STORAGE_ROOTS,
        help="Target PS5 storage root: /data (Internal SSD), /mnt/ext1 (M.2 NVMe SSD), /mnt/ext0, or /mnt/usb0",
    )
    parser.add_argument("--deploy-only", action="store_true", help="Skip building; upload existing --out to PS5")
    parser.add_argument(
        "--deploy-shaders-only",
        action="store_true",
        help="Upload ONLY the pre-translated PS5 shader cache (shader-cache.pack + shader-prepared.bin) via FTP",
    )
    parser.add_argument("--deploy-romfs", action="store_true", help="Also upload 15.86 GiB romfs.bin over FTP")
    parser.add_argument("--skip-ftp-shaders", action="store_true", help="Skip shader-cache.pack upload over FTP")
    parser.add_argument("--skip-ftp-ini", action="store_true", help="Keep existing /data/totk-ps5/totk.ini on PS5")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    paths = default_kit_paths()
    if args.show_layout:
        print(PS5_LAYOUT_TEXT)
        return 0
    if args.check:
        return run_check(paths)

    out_root, work_dir = resolve_build_dirs(paths, args.out, args.work)
    data_out = out_root / "data_totk_ps5"

    # Standalone shader-list download / repack / shader-only FTP deploy flow
    if (args.download_shaders or args.deploy_shaders_only) and not args.game and not args.exefs:
        if args.download_shaders:
            stage_dir = (
                args.shaders.resolve()
                if args.shaders and (args.shaders / "seed-programs.bin").is_file()
                else (paths.project_root / "build" / "ps5_shaders_v143")
                if (paths.project_root / "build" / "ps5_shaders_v143" / "seed-programs.bin").is_file()
                else (work_dir / "ps5_shaders_v143")
            )
            try:
                update_and_repack_ps5_shaders(
                    paths,
                    stage_dir=stage_dir,
                    out_data_dir=data_out,
                    shader_list_tsv=args.shader_list.resolve() if args.shader_list else None,
                    shader_src_dir=args.shaders.resolve() if args.shaders else None,
                    romfs_dir=args.romfs.resolve() if args.romfs else None,
                    jobs=args.jobs,
                    download_list=args.shader_list is None,
                )
            except FileNotFoundError as exc:
                if args.deploy_shaders_only:
                    raise
                if args.shader_list is None:
                    download_shader_list()
                print(f"[warn] {exc}")
        if args.deploy_shaders_only:
            if not args.deploy_ftp:
                parser.error("--deploy-shaders-only requires --deploy-ftp <PS5_IP>")
            deploy_shaders_to_ps5(args.deploy_ftp, args.ftp_port, data_out, storage_root=args.storage, force=True)
        elif args.deploy_ftp:
            deploy_shaders_to_ps5(args.deploy_ftp, args.ftp_port, data_out, storage_root=args.storage, force=True)
        return 0

    default_rt_lib = paths.project_root / "build" / "libtotkrt_ps5.a"
    bundled_rt_lib = paths.project_root / "kit_bundle" / "libtotkrt_ps5.a"
    rt_lib = args.runtime_lib or (bundled_rt_lib if bundled_rt_lib.is_file() else default_rt_lib)

    if args.build_runtime_lib or (not args.deploy_only and not rt_lib.is_file()):
        build_runtime_archive(paths, rt_lib, work_dir)
        if args.build_runtime_lib:
            return 0

    exefs_dir = args.exefs
    romfs_dir = args.romfs

    if not args.deploy_only:
        if args.game:
            exefs_dir, romfs_dir = extract_single_game_file(paths, args.game, args.keys, work_dir, args.update)
        if not exefs_dir:
            parser.error("Provide --game <totk.xci|nsp> or --exefs <dir> (or --deploy-only)")

        shader_list_path = args.shader_list.resolve() if args.shader_list else None
        if args.download_shaders and shader_list_path is None:
            shader_list_path, _ = download_shader_list()

        gen_dir = (args.gen_dir or (work_dir / "generated")).resolve()
        build_full_ps5_game(
            paths=paths,
            exefs_dir=exefs_dir.resolve(),
            romfs_dir=romfs_dir.resolve() if romfs_dir else None,
            gen_dir=gen_dir,
            work_dir=work_dir,
            out_root=out_root,
            runtime_lib=rt_lib.resolve(),
            shader_src_dir=args.shaders.resolve() if args.shaders else None,
            shader_list_path=shader_list_path,
            jobs=args.jobs,
            skip_lift=args.skip_lift,
            build_prompts=not args.no_prompts,
            pretranslate_shaders=args.pretranslate_shaders or args.download_shaders,
            mods=[m.resolve() for m in args.mods],
            output_res=args.res,
            render_scale=args.scale,
            lang=args.lang,
            ps5_hz=args.hz,
            frame_gen=args.frame_gen,
            fps_limit=args.fps_limit,
            art_dir=args.art_dir.resolve() if args.art_dir else None,
        )

    if args.deploy_ftp:
        if args.deploy_shaders_only:
            deploy_shaders_to_ps5(args.deploy_ftp, args.ftp_port, data_out, storage_root=args.storage, force=True)
            return 0
        if not exefs_dir or not romfs_dir:
            for cand in (
                data_out,
                *(work_dir / "extracted" / v for v in ("v143", "v121", "v112", "v110", "v0")),
            ):
                if not exefs_dir and (cand / "exefs" / "main.npdm").is_file():
                    exefs_dir = cand / "exefs"
                if not romfs_dir and (cand / "romfs" / "romfs.bin").is_file():
                    romfs_dir = cand / "romfs"
        romfs_bin = (romfs_dir / "romfs.bin") if romfs_dir and (romfs_dir / "romfs.bin").is_file() else None
        deploy_to_ps5(
            host=args.deploy_ftp,
            port=args.ftp_port,
            out_root=out_root,
            storage_root=args.storage,
            exefs_dir=exefs_dir.resolve() if exefs_dir and exefs_dir.is_dir() else None,
            romfs_bin=romfs_bin,
            upload_shaders=not args.skip_ftp_shaders,
            upload_ini=not args.skip_ftp_ini,
            upload_romfs=args.deploy_romfs,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
