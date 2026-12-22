#!/usr/bin/env python3
"""Package PS5TotkBuilder Linux x64 AppImage (Golden Rule / template standard).

Contains ZERO Nintendo game data or decryption tools:
  - Prebuilt game-free libtotkrt_ps5.a (all TOTK runtime + PS5 backends + Opus)
  - PS5 toolchain (clang, ld.lld, llvm-nm, ps5-native-tool) + Mesa RADV PS5 + PS5 SDK
  - TOTK lifter (recomp/), romfs_index.py, shader & prompt tools, install-side runtime .c & headers
  - Custom TOTK PS5 branding (icon0.png, 4K BC7 pic0/pic1.dds, param.json for PPSA99199)
  - Headless CLI entrypoint (AppRun -> builder.cli "$@"; GUI lives in PS5RecompHub)
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import builder  # noqa: E402
from builder import APP_NAME  # noqa: E402

APP_VERSION = builder.__version__
TOTK_SRC = Path(os.environ.get("TOTK_UPSTREAM_SRC", str(PROJECT_ROOT.parent / "totk-linux-native-recomp")))
APPDIR = PROJECT_ROOT / "AppDir"
OUT_APPIMAGE = PROJECT_ROOT / "out" / f"{APP_NAME}-v{APP_VERSION}-linux-x64.AppImage"
CACHE_DIR = PROJECT_ROOT / ".local" / "builder-downloads"
APPIMAGETOOL = Path(shutil.which("appimagetool") or (Path.home() / ".local" / "bin" / "appimagetool"))
APPIMAGETOOL_URL = (
    "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage"
)

FORBIDDEN_EXTENSIONS: tuple[str, ...] = (".xci", ".nsp", ".nup", ".nx", ".keys", ".bfarc.zs")
FORBIDDEN_DIRS: frozenset[str] = frozenset({"romfs", "exefs"})
FORBIDDEN_FILENAMES: frozenset[str] = frozenset(
    {"prod.keys", "title.keys", "eboot.bin", "romfs-index.bin", "aoc-index.bin"}
)


def _file_sha256(path: Path, chunk_size: int = 65536) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while chunk := fp.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def _check_forbidden_relpath(rel_posix: str) -> str | None:
    parts = [p.lower() for p in Path(rel_posix).parts]
    for p in parts:
        if p in FORBIDDEN_DIRS:
            return f"forbidden directory '{p}' in {rel_posix}"
    name_lower = Path(rel_posix).name.lower()
    if name_lower in FORBIDDEN_FILENAMES:
        return f"forbidden filename '{name_lower}' in {rel_posix}"
    if any(name_lower.endswith(ext) for ext in FORBIDDEN_EXTENSIONS):
        return f"forbidden extension in {rel_posix}"
    return None


def assert_appdir_clean(appdir: Path, *, check_pycache: bool = False) -> None:
    """Abort if any game dump, key file, or decryption tool exists in *appdir*."""
    for root, dirnames, filenames in os.walk(appdir, followlinks=False):
        cur = Path(root)
        for d in dirnames:
            rel_dir = (cur / d).relative_to(appdir).as_posix()
            if d.lower() in FORBIDDEN_DIRS:
                raise RuntimeError(f"AppDir hygiene violation: forbidden dir '{rel_dir}'")
            if check_pycache and d == "__pycache__":
                raise RuntimeError(f"AppDir hygiene violation: __pycache__ at '{rel_dir}'")
        for fname in filenames:
            rel = (cur / fname).relative_to(appdir).as_posix()
            reason = _check_forbidden_relpath(rel)
            if reason is not None:
                raise RuntimeError(f"AppDir hygiene violation: {reason}")
            if check_pycache and fname.lower().endswith((".pyc", ".pyo")):
                raise RuntimeError(f"AppDir hygiene violation: bytecode file '{rel}'")


def _ensure_appimagetool() -> Path:
    if APPIMAGETOOL.is_file():
        return APPIMAGETOOL
    cached = CACHE_DIR / "appimagetool-x86_64.AppImage"
    if cached.is_file():
        return cached
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[dl] Downloading appimagetool -> {cached}")
    req = urllib.request.Request(APPIMAGETOOL_URL, headers={"User-Agent": "totk-ps5-recomp/make_appimage"})
    tmp = cached.with_suffix(".tmp")
    with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out_f:
        shutil.copyfileobj(resp, out_f, length=1024 * 1024)
    os.replace(tmp, cached)
    cached.chmod(cached.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return cached

PYTHON_STANDALONE_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/20261110/"
    "cpython-3.13.18+20261110-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
)
PYTHON_STANDALONE_SHA256 = "f2d2199eb25880e07863b391cf7124e7ffa1338b0d65600dfcec117c4223a7fb"
BUNDLED_PACKAGES = [
    "Pillow>=10.4.0",
    "capstone==5.0.9",
    "lz4==4.4.5",
    "ninja>=1.11.1",
    "zstandard==0.25.0",
    "numpy==2.5.4",
    "fonttools>=4.53.0",
]

INSTALL_SIDE = {
    "romfs.c",
    "patches.c",
    "ov_zstd.c",
    "mouse_direct.c",
    "ov_ability.c",
    "plugin_init.c",
    "freecam.c",
    "exit_buttons.c",
    "frame_rate.c",
}


def copy_clean_tree(src: Path, dst: Path, ignore_fn=None) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, symlinks=True, ignore=ignore_fn)


def _prepare_standalone_python() -> Path:
    """Download & cache CPython 3.13 standalone with headless lifter/builder wheels (no PyQt6)."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    env_dir = CACHE_DIR / "python313-env-headless"
    marker = env_dir / ".totk_pkgs_ready_v4_headless"
    if marker.is_file() and (env_dir / "bin" / "python3").is_file():
        return env_dir

    tar_path = CACHE_DIR / "cpython-3.13-linux-x64.tar.gz"
    if not tar_path.is_file():
        print(f"[dl] Fetching CPython 3.13 standalone -> {tar_path}")
        req = urllib.request.Request(PYTHON_STANDALONE_URL, headers={"User-Agent": "PS5TotkBuilder/0.1"})
        tmp_dl = tar_path.with_suffix(".part")
        with urllib.request.urlopen(req, timeout=120) as resp, tmp_dl.open("wb") as out_f:
            shutil.copyfileobj(resp, out_f, length=524288)
        h = hashlib.sha256(tmp_dl.read_bytes()).hexdigest()
        if h != PYTHON_STANDALONE_SHA256:
            tmp_dl.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-256 mismatch for CPython standalone: {h} != {PYTHON_STANDALONE_SHA256}")
        os.replace(tmp_dl, tar_path)

    if env_dir.exists():
        shutil.rmtree(env_dir)
    unpack_tmp = CACHE_DIR / "python313-unpack"
    if unpack_tmp.exists():
        shutil.rmtree(unpack_tmp)
    unpack_tmp.mkdir(parents=True)
    with tarfile.open(tar_path, "r:gz") as tf:
        tf.extractall(unpack_tmp)
    shutil.move(str(unpack_tmp / "python"), str(env_dir))
    shutil.rmtree(unpack_tmp, ignore_errors=True)

    py_bin = env_dir / "bin" / "python3"
    print(f"[pip] Installing bundled wheels into standalone Python 3.13...")
    subprocess.run(
        [str(py_bin), "-I", "-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check", *BUNDLED_PACKAGES],
        check=True,
    )
    shutil.rmtree(env_dir / "share", ignore_errors=True)
    shutil.rmtree(env_dir / "include", ignore_errors=True)
    marker.write_text("ok\n", encoding="utf-8")
    return env_dir


def stage_appdir() -> Path:
    rt_lib = PROJECT_ROOT / "build" / "libtotkrt_ps5.a"
    if not rt_lib.is_file():
        raise FileNotFoundError(f"Missing {rt_lib} — run python3 -m builder.cli --build-runtime-lib first")

    if APPDIR.exists():
        shutil.rmtree(APPDIR)
    APPDIR.mkdir(parents=True)

    app_root = APPDIR / "usr" / "PS5TotkBuilder"
    bundle = app_root / "kit_bundle"
    bundle.mkdir(parents=True)

    # 1. Builder Python package (headless: exclude legacy gui.py) + port_config.json
    copy_clean_tree(
        PROJECT_ROOT / "builder",
        app_root / "builder",
        ignore_fn=shutil.ignore_patterns("__pycache__", "*.pyc", "gui.py"),
    )
    if (PROJECT_ROOT / "port_config.json").is_file():
        shutil.copy2(PROJECT_ROOT / "port_config.json", app_root / "port_config.json")
    if (PROJECT_ROOT / "scripts" / "cc_gen_cached.py").is_file():
        (app_root / "scripts").mkdir(parents=True, exist_ok=True)
        shutil.copy2(PROJECT_ROOT / "scripts" / "cc_gen_cached.py", app_root / "scripts" / "cc_gen_cached.py")

    # 2. Prebuilt game-free PS5 runtime archive
    shutil.copy2(rt_lib, bundle / "libtotkrt_ps5.a")

    # 3. Lean PS5 kit (omit Longshot's OOT-specific .o files; keep app_crt.o + RADV + SDK + tools)
    ps5_kit_dst = bundle / "ps5-kit"
    ps5_kit_src = PROJECT_ROOT / "third_party" / "ps5-kit"
    copy_clean_tree(ps5_kit_src / "tools", ps5_kit_dst / "tools")
    for sub in ("lib", "link", "sdk"):
        copy_clean_tree(ps5_kit_src / "kit" / sub, ps5_kit_dst / "kit" / sub)
    obj_dst = ps5_kit_dst / "kit" / "obj"
    obj_dst.mkdir(parents=True)
    shutil.copy2(ps5_kit_src / "kit" / "obj" / "app_crt.o", obj_dst / "app_crt.o")
    for opus_obj in sorted((ps5_kit_src / "kit" / "obj").glob("opus_*.o")):
        shutil.copy2(opus_obj, obj_dst / opus_obj.name)
    (ps5_kit_dst / "kit" / "title" / "sce_module").mkdir(parents=True)
    shutil.copy2(
        ps5_kit_src / "kit" / "title" / "sce_module" / "libc.prx",
        ps5_kit_dst / "kit" / "title" / "sce_module" / "libc.prx",
    )
    shutil.copy2(ps5_kit_src / "kit" / "kit.json", ps5_kit_dst / "kit" / "kit.json")

    # 4. Compat headers, Vulkan headers, VMA, PS5 linker script, custom TOTK sce_sys
    copy_clean_tree(PROJECT_ROOT / "third_party" / "ps5_compat_inc", bundle / "ps5_compat_inc")
    copy_clean_tree(PROJECT_ROOT / "third_party" / "vma", bundle / "vma")
    # Dereference symlinks for Vulkan/zstd/opus headers so AppImage is 100% self-contained
    shutil.copytree(PROJECT_ROOT / "third_party" / "vk_headers", bundle / "vk_headers", symlinks=False)
    copy_clean_tree(PROJECT_ROOT / "assets" / "sce_sys", bundle / "sce_sys")
    (bundle / "ps5").mkdir(parents=True, exist_ok=True)
    shutil.copy2(PROJECT_ROOT / "ps5" / "ps5-totk.ld", bundle / "ps5" / "ps5-totk.ld")

    # 4b. Host Linux shader pre-translation tools (100% game-free: prep_mvprev + totk_xlate with mvprev patch 0015)
    xlate_dir = PROJECT_ROOT / "build" / "xlate_mvprev"
    req_xlate = ("prep_mvprev", "totk_xlate", "totk_xlate.id")
    missing_xlate = [b for b in req_xlate if not (xlate_dir / b).is_file()]
    if missing_xlate:
        raise FileNotFoundError(
            f"Missing shader pre-translation tools in {xlate_dir}: {', '.join(missing_xlate)}. "
            "Run `python3 scripts/build_from_scratch.py` to compile them before packaging."
        )
    lt_dst = bundle / "linux-tools"
    lt_dst.mkdir(parents=True, exist_ok=True)
    for bname in req_xlate:
        shutil.copy2(xlate_dir / bname, lt_dst / bname)

    # 5. TOTK lifter (recomp/), minimal decrypted-files tools/, and runtime headers
    totk_dst = bundle / "totk-src"
    copy_clean_tree(
        TOTK_SRC / "recomp",
        totk_dst / "recomp",
        ignore_fn=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    tools_dst = totk_dst / "tools"
    tools_dst.mkdir(parents=True)
    for tname in (
        "button_icons.py",
        "check_content.py",
        "hostmem.py",
        "make_romfs_patches.py",
        "pack_shader_cache.py",
        "prepare_shaders.py",
        "romfs_index.py",
        "shader_census.py",
        "shader_list.py",
        "ultrawide_layout.py",
    ):
        src_t = TOTK_SRC / "tools" / tname
        if src_t.is_file():
            shutil.copy2(src_t, tools_dst / tname)
    if (TOTK_SRC / "tools" / "data").is_dir():
        copy_clean_tree(TOTK_SRC / "tools" / "data", tools_dst / "data")
    else:
        (tools_dst / "data").mkdir(parents=True, exist_ok=True)
    # Guarantee MacNativeGames complete shader_list.tsv (~32.8 MiB -> ~4 MiB compressed in SquashFS)
    # is natively bundled inside the AppImage so normal builds pre-translate all ~58k variants offline.
    bundled_tsv = tools_dst / "data" / "shader_list.tsv"
    if not (bundled_tsv.is_file() and bundled_tsv.stat().st_size > 1_000_000):
        sys.path.insert(0, str(PROJECT_ROOT))
        from builder.shaders import default_shader_list_cache_path, download_shader_list

        cached_tsv = default_shader_list_cache_path()
        if cached_tsv.is_file() and cached_tsv.stat().st_size > 1_000_000:
            shutil.copy2(cached_tsv, bundled_tsv)
        else:
            dl_tsv, _ = download_shader_list()
            shutil.copy2(dl_tsv, bundled_tsv)
    if not (bundled_tsv.is_file() and bundled_tsv.stat().st_size > 1_000_000):
        raise FileNotFoundError(f"Missing complete MacNativeGames shader_list.tsv at {bundled_tsv}")

    rt_dst = totk_dst / "runtime"
    rt_dst.mkdir(parents=True)
    for p in (TOTK_SRC / "runtime").rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(TOTK_SRC / "runtime")
        if p.suffix in (".h", ".inc") or (len(rel.parts) == 1 and p.name in INSTALL_SIDE):
            dst_p = rt_dst / rel
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst_p)

    # 6. Bundle standalone CPython 3.13 + Pillow + capstone + lz4 + zstandard + numpy + fontTools (headless; no PyQt6)
    standalone_py = _prepare_standalone_python()
    copy_clean_tree(
        standalone_py,
        app_root / "python",
        ignore_fn=shutil.ignore_patterns("__pycache__", "*.pyc", "tests", "test", ".totk_pkgs_ready_*"),
    )
    # Install PEP 784 compression.zstd compat package into bundled Python 3.13 site-packages
    # so upstream TOTK scripts (make_romfs_patches.py, shader_census.py, ncz.py) run standalone.
    compat_dir = app_root / "python" / "lib" / "python3.13" / "site-packages" / "compression"
    compat_dir.mkdir(parents=True, exist_ok=True)
    (compat_dir / "__init__.py").write_text("from . import zstd\n__all__ = ['zstd']\n", encoding="utf-8")
    shutil.copy2(PROJECT_ROOT / "builder" / "compat_compression_zstd.py", compat_dir / "zstd.py")

    # 7. Desktop entry, icon, and AppRun
    icon_src = PROJECT_ROOT / "assets" / "sce_sys" / "icon0.png"
    shutil.copy2(icon_src, APPDIR / "ps5-totk-builder.png")
    shutil.copy2(icon_src, APPDIR / ".DirIcon")

    (APPDIR / "ps5-totk-builder.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=PS5 TOTK Builder\n"
        "Comment=Build Tears of the Kingdom for PlayStation 5 (PPSA99199)\n"
        "Exec=AppRun\n"
        "Icon=ps5-totk-builder\n"
        "Categories=Game;Utility;\n"
        "Terminal=true\n",
        encoding="utf-8",
    )

    apprun = APPDIR / "AppRun"
    apprun.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'HERE="$(dirname "$(readlink -f "$0")")"\n'
        'APP="$HERE/usr/PS5TotkBuilder"\n'
        'export PYTHONHOME="$APP/python"\n'
        'export PYTHONPATH="$APP"\n'
        "export PYTHONDONTWRITEBYTECODE=1\n"
        'exec "$APP/python/bin/python3" -s -P -m builder.cli "$@"\n',
        encoding="utf-8",
    )
    apprun.chmod(apprun.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"[ok] Staged AppDir at {APPDIR}")
    return APPDIR


def build_appimage() -> Path:
    stage_appdir()
    assert_appdir_clean(APPDIR)
    subprocess.run(["chmod", "-R", "a+rX", str(APPDIR)], check=True)
    OUT_APPIMAGE.parent.mkdir(parents=True, exist_ok=True)
    tool = _ensure_appimagetool()

    tmp_out = OUT_APPIMAGE.with_suffix(".AppImage.tmp")
    if tmp_out.exists():
        tmp_out.unlink()
    env = os.environ.copy()
    env["ARCH"] = "x86_64"
    cmd = [str(tool), "--no-appstream", str(APPDIR), str(tmp_out)]
    print(f"[run] {' '.join(cmd)}")
    subprocess.run(cmd, env=env, check=True)
    os.replace(tmp_out, OUT_APPIMAGE)
    digest = _file_sha256(OUT_APPIMAGE)
    Path(f"{OUT_APPIMAGE}.sha256").write_text(f"{digest}  {OUT_APPIMAGE.name}\n", encoding="ascii")
    size_mb = OUT_APPIMAGE.stat().st_size / (1024 * 1024)
    print(f"[ok] Built AppImage: {OUT_APPIMAGE} ({size_mb:.1f} MiB, sha256={digest[:16]}...)")
    return OUT_APPIMAGE


if __name__ == "__main__":
    build_appimage()
