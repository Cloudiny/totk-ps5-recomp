#!/usr/bin/env python3
"""Package PS5TotkBuilder-v<VER>-windows-x64.zip with Pillow and lief==0.17.6.

Supports both:
- Standard cross-packaged Windows ZIP (run on Linux or Windows with no extra flags).
- Self-contained Windows Offline ZIP with private WSL2 rootfs + verified `ps5-kit-v1`
  (pass `--rootfs`, `--rootfs-sha256`, and `--package-manifest` together).
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import struct
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from builder import APP_NAME, APP_TITLE, PORT_SLUG, __version__, bundled_sdk  # noqa: E402
from scripts.make_appimage import _file_sha256, assert_appdir_clean  # noqa: E402

APP_DISPLAY = f"PS5 {APP_TITLE} Builder"
LOCK = ROOT / "scripts" / "windows_runtime.lock"
DEFAULT_OUTPUT = ROOT / "out" / f"{APP_NAME}-v{__version__}-windows-x64.zip"
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)


def verified_download(cache: Path, url: str, expected_digest: str) -> Path:
    path = cache / url.rsplit("/", 1)[-1]
    cache.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if _file_sha256(path) != expected_digest:
            raise ValueError(
                f"Incorrect SHA-256 for cached file {path}. Remove it and retry."
            )
        return path
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        candidate = Path(temp) / path.name
        with urllib.request.urlopen(url, timeout=60) as response, candidate.open("wb") as target:
            shutil.copyfileobj(response, target)
        if _file_sha256(candidate) != expected_digest:
            raise ValueError(f"Incorrect SHA-256 for download {url}")
        candidate.replace(path)
    return path


def _parse_version_tuple(ver: str) -> tuple[int, int, int]:
    nums = [int(x) for x in re.findall(r"\d+", ver)]
    while len(nums) < 3:
        nums.append(0)
    return nums[0], nums[1], nums[2]


def version_resource(language: int, notices: dict[str, str]) -> bytes:
    def align(data: bytes) -> bytes:
        return data + bytes((-len(data)) % 4)

    def block(key: str, value: bytes = b"", children: tuple[bytes, ...] | list[bytes] = (), text: bool = False) -> bytes:
        name = (key + "\0").encode("utf-16-le")
        value_length = len(value) // 2 if text else len(value)
        data = align(struct.pack("<HHH", 0, value_length, int(text)) + name)
        data += value
        for child in children:
            data = align(data) + child
        return struct.pack("<H", len(data)) + data[2:]

    major, minor, patch = _parse_version_tuple(__version__)
    ms = (major << 16) | minor
    ls = patch << 16

    fixed = struct.pack(
        "<13I",
        0xFEEF04BD,
        0x00010000,
        ms,
        ls,
        ms,
        ls,
        0x3F,
        2,
        0x00040004,
        1,
        0,
        0,
        0,
    )

    strings = {
        **notices,
        "FileDescription": APP_DISPLAY,
        "FileVersion": f"{major}.{minor}.{patch}.0",
        "InternalName": APP_NAME,
        "OriginalFilename": f"{APP_NAME}.exe",
        "ProductName": APP_DISPLAY,
        "ProductVersion": __version__,
        "Comments": "PS5 Desktop Builder for Windows",
    }

    entries = [
        block(key, (value + "\0").encode("utf-16-le"), text=True)
        for key, value in strings.items()
    ]

    table = block(f"{language:04X}04B0", children=entries, text=True)
    string_info = block("StringFileInfo", children=[table], text=True)
    translation = block("Translation", struct.pack("<HH", language, 1200))
    var_info = block("VarFileInfo", children=[translation], text=True)

    return block("VS_VERSION_INFO", fixed, [string_info, var_info])


def write_windows_version(launcher: Path, binary) -> None:
    import ctypes
    from ctypes import wintypes

    notices: dict[str, str] = {}
    for version in binary.resources_manager.version:
        info = version.string_file_info
        if info is not None:
            for table in info.children:
                for entry in table.entries:
                    if entry.key in ("LegalCopyright", "LegalTrademarks"):
                        notices[entry.key] = entry.value

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    begin = kernel32.BeginUpdateResourceW
    begin.argtypes = [wintypes.LPCWSTR, wintypes.BOOL]
    begin.restype = wintypes.HANDLE

    update = kernel32.UpdateResourceW
    update.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.WORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    update.restype = wintypes.BOOL

    end = kernel32.EndUpdateResourceW
    end.argtypes = [wintypes.HANDLE, wintypes.BOOL]
    end.restype = wintypes.BOOL

    handle = begin(str(launcher.resolve()), False)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        import lief

        root = binary.resources_manager.get_node_type(lief.PE.ResourcesManager.TYPE.VERSION)
        if root is not None:
            for directory in root.childs:
                for old in directory.childs:
                    if directory.id == 1 and old.id == 0x0409:
                        continue
                    if not update(handle, 16, directory.id, old.id, None, 0):
                        raise ctypes.WinError(ctypes.get_last_error())

        payload = version_resource(0x0409, notices)
        buffer = ctypes.create_string_buffer(payload)
        if not update(handle, 16, 1, 0x0409, buffer, len(payload)):
            raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        end(handle, True)
        raise

    if not end(handle, False):
        raise ctypes.WinError(ctypes.get_last_error())


def brand_launcher(stub: bytes, image_path: Path, launcher: Path) -> None:
    import lief
    from PIL import Image

    binary = lief.PE.parse(stub)
    manager = binary.resources_manager
    with Image.open(image_path) as source:
        for old, size in zip(list(manager.icons), ICON_SIZES, strict=True):
            image = source.resize((size, size), Image.Resampling.LANCZOS)
            ico = io.BytesIO()
            image.save(ico, format="ICO", sizes=[(size, size)])
            new = lief.PE.ResourceIcon.from_serialization(ico.getvalue())
            new.id, new.lang, new.sublang = old.id, old.lang, old.sublang
            manager.change_icon(old, new)
    binary.write(str(launcher))
    if sys.platform == "win32":
        write_windows_version(launcher, binary)


def _resolve_icon_path() -> Path:
    for cand in (
        ROOT / "builder" / "assets" / "builder-icon.png",
        ROOT / "assets" / "sce_sys" / "icon0.png",
    ):
        if cand.is_file():
            return cand
    raise FileNotFoundError("Builder icon not found at builder/assets/builder-icon.png or assets/sce_sys/icon0.png")


def _stage_totk_kit_bundle(dst: Path) -> None:
    """Stage TOTK's game-free `kit_bundle/` (prebuilt runtime, lifter, headers, Linux xlate tools).

    Mirrors `scripts/make_appimage.py` (excluding `ps5-kit`, which `builder/bundled_sdk.py`
    extracts from `ps5-kit-v1.tar.zst` or auto-downloads inside WSL2 on first launch).
    """
    from builder.pipeline import INSTALL_SIDE

    rt_lib = ROOT / "build" / "libtotkrt_ps5.a"
    if not rt_lib.is_file():
        raise FileNotFoundError(
            f"Missing prebuilt PS5 runtime archive {rt_lib}. "
            "Run `python3 -m builder.cli --build-runtime-lib` before packaging the Windows Builder."
        )
    totk_src = Path(os.environ.get("TOTK_UPSTREAM_SRC", str(ROOT.parent / "totk-linux-native-recomp")))
    if not (totk_src / "recomp").is_dir():
        raise FileNotFoundError(
            f"Missing upstream TOTK source at {totk_src} (set TOTK_UPSTREAM_SRC if located elsewhere)."
        )

    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "*~")
    bundle = dst / "kit_bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    shutil.copy2(rt_lib, bundle / "libtotkrt_ps5.a")

    for src_d, dst_d in (
        (ROOT / "third_party" / "ps5_compat_inc", bundle / "ps5_compat_inc"),
        (ROOT / "third_party" / "vma", bundle / "vma"),
        (ROOT / "third_party" / "vk_headers", bundle / "vk_headers"),
        (ROOT / "assets" / "sce_sys", bundle / "sce_sys"),
    ):
        if src_d.is_dir():
            shutil.copytree(src_d, dst_d, symlinks=False, ignore=ignore)

    (bundle / "ps5").mkdir(parents=True, exist_ok=True)
    if (ROOT / "ps5" / "ps5-totk.ld").is_file():
        shutil.copy2(ROOT / "ps5" / "ps5-totk.ld", bundle / "ps5" / "ps5-totk.ld")

    # Prebuilt Linux host shader translator tools (game-free native ELFs run inside WSL2)
    xlate_dir = ROOT / "build" / "xlate_mvprev"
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

    # TOTK lifter (recomp/), minimal decrypted-files tools/, and runtime headers + INSTALL_SIDE .c
    totk_dst = bundle / "totk-src"
    shutil.copytree(totk_src / "recomp", totk_dst / "recomp", symlinks=False, ignore=ignore)
    tools_dst = totk_dst / "tools"
    tools_dst.mkdir(parents=True, exist_ok=True)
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
        src_t = totk_src / "tools" / tname
        if src_t.is_file():
            shutil.copy2(src_t, tools_dst / tname)
    if (totk_src / "tools" / "data").is_dir():
        shutil.copytree(totk_src / "tools" / "data", tools_dst / "data", symlinks=False, ignore=ignore)
    else:
        (tools_dst / "data").mkdir(parents=True, exist_ok=True)
    bundled_tsv = tools_dst / "data" / "shader_list.tsv"
    if not (bundled_tsv.is_file() and bundled_tsv.stat().st_size > 1_000_000):
        from builder.shaders import default_shader_list_cache_path

        cached_tsv = default_shader_list_cache_path()
        if cached_tsv.is_file() and cached_tsv.stat().st_size > 1_000_000:
            shutil.copy2(cached_tsv, bundled_tsv)

    rt_dst = totk_dst / "runtime"
    rt_dst.mkdir(parents=True, exist_ok=True)
    for p in (totk_src / "runtime").rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(totk_src / "runtime")
        if p.suffix in (".h", ".inc") or (len(rel.parts) == 1 and p.name in INSTALL_SIDE):
            dst_p = rt_dst / rel
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst_p)


def stage_windows_project(dst: Path) -> Path:
    """Stage clean, game-free TOTK PS5 project files for the portable Windows Builder."""
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "*~")
    for rel_dir in ("builder", "ps5", "scripts", "assets/sce_sys", "third_party/ps5_compat_inc"):
        src_d = ROOT / rel_dir
        if src_d.is_dir():
            shutil.copytree(src_d, dst / rel_dir, symlinks=False, ignore=ignore)
    for rel_file in ("port_config.json", "LICENSE", "NOTICE", "README.md", "pyproject.toml"):
        src_f = ROOT / rel_file
        if src_f.is_file():
            shutil.copy2(src_f, dst / rel_file)
    _stage_totk_kit_bundle(dst)
    assert_appdir_clean(dst, check_pycache=True)
    return dst


def write_launcher(folder: Path, distlib: zipfile.ZipFile, icon_path: Path) -> None:
    launcher = folder / f"{APP_NAME}.exe"
    brand_launcher(distlib.read("distlib/w64.exe"), icon_path, launcher)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as entry:
        entry.write(ROOT / "scripts" / "windows_gui.py", "__main__.py")
    with launcher.open("ab") as exe:
        exe.write(b"#!<launcher_dir>\\runtime\\pythonw.exe\n")
        exe.write(payload.getvalue())
    license_path = next(
        name for name in distlib.namelist() if name.endswith("/licenses/LICENSE.txt")
    )
    (folder / "distlib-LICENSE.txt").write_bytes(distlib.read(license_path))


def build(
    cache: Path,
    output: Path,
    *,
    rootfs: Path | None = None,
    rootfs_sha256: Path | None = None,
    package_manifest: Path | None = None,
    sdk_archive: Path | None = None,
    sdk_url: str | None = None,
) -> Path:
    digest: str | None = None
    if rootfs is not None:
        if rootfs_sha256 is None or package_manifest is None:
            raise ValueError("Rootfs checksum and installed-package manifest are required.")
        digest = rootfs_sha256.read_text(encoding="ascii").split()[0].lower()
        if len(digest) != 64 or _file_sha256(rootfs) != digest:
            raise ValueError("Private WSL rootfs SHA-256 mismatch.")
        if not package_manifest.is_file() or not package_manifest.stat().st_size:
            raise ValueError("Missing installed-package manifest.")
        # Golden Rule §18.9: verify rootfs image marker matches this port before bundling
        import tarfile
        from builder.wsl_backend import MARKER as EXPECTED_WSL_MARKER, USER as EXPECTED_WSL_USER

        marker_candidates = (f"etc/{EXPECTED_WSL_USER}-builder-image", f"./etc/{EXPECTED_WSL_USER}-builder-image")
        marker_found: str | None = None
        with tarfile.open(rootfs, "r:*") as tf:
            for cand in marker_candidates:
                try:
                    member = tf.getmember(cand)
                except KeyError:
                    continue
                fp = tf.extractfile(member)
                if fp is not None:
                    marker_found = fp.read().decode("ascii", errors="replace").strip()
                    break
        if marker_found != EXPECTED_WSL_MARKER:
            raise ValueError(
                f"Private WSL rootfs marker mismatch: expected {EXPECTED_WSL_MARKER!r} at "
                f"/etc/{EXPECTED_WSL_USER}-builder-image, got {marker_found!r}."
            )
        if sdk_archive is None:
            url = sdk_url or bundled_sdk.default_sdk_url()
            if not url:
                raise ValueError(
                    "Provide --sdk-archive or --sdk-url (or set github_repo/sdk_url in port_config.json)."
                )
            sdk_archive = verified_download(cache, url, bundled_sdk.DIGEST)
        if _file_sha256(sdk_archive) != bundled_sdk.DIGEST:
            raise ValueError("Bundled SDK SHA-256 mismatch.")

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        work = Path(temp)
        folder = work / APP_NAME
        folder.mkdir()
        icon_path = _resolve_icon_path()
        project = stage_windows_project(folder / "project")
        if rootfs is not None:
            assert digest is not None and sdk_archive is not None
            offline_doc = ROOT / "docs" / "windows-offline-release.md"
            if offline_doc.is_file():
                (project / "docs").mkdir(parents=True, exist_ok=True)
                shutil.copyfile(offline_doc, project / "docs" / "windows-offline-release.md")
            shutil.copyfile(rootfs, project / "wsl-rootfs.tar")
            (project / "wsl-rootfs.tar.sha256").write_text(digest + "\n", encoding="ascii")
            shutil.copyfile(package_manifest, project / "wsl-rootfs-packages.txt")
            shutil.copyfile(sdk_archive, project / bundled_sdk.ARCHIVE)
        shutil.copyfile(ROOT / "scripts" / "windows_runtime_sources.txt", folder / "RUNTIME-NOTICES.txt")
        runtime = folder / "runtime"
        for line in LOCK.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            dep_digest, url = line.split()
            dependency = verified_download(cache, url, dep_digest)
            with zipfile.ZipFile(dependency) as archive:
                if dependency.name.startswith("distlib-"):
                    write_launcher(folder, archive, icon_path)
                elif dependency.suffix == ".whl":
                    archive.extractall(runtime / "packages")
                else:
                    archive.extractall(runtime)
        (runtime / "python314._pth").write_bytes(
            b"python314.zip\r\n.\r\npackages\r\n..\\project\r\n"
        )
        archive = Path(shutil.make_archive(str(work / "release"), "zip", work, APP_NAME))
        archive.replace(output)
    Path(f"{output}.sha256").write_text(
        f"{_file_sha256(output)}  {output.name}\n",
        encoding="ascii",
    )
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=ROOT / "build" / "windows-downloads")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--rootfs",
        type=Path,
        default=None,
        help="Prepared private WSL2 rootfs archive (.tar) for offline Windows packaging.",
    )
    parser.add_argument(
        "--rootfs-sha256",
        type=Path,
        default=None,
        help="SHA-256 sidecar for --rootfs (required when --rootfs is provided).",
    )
    parser.add_argument(
        "--package-manifest",
        type=Path,
        default=None,
        help="Package manifest file for --rootfs (required when --rootfs is provided).",
    )
    parser.add_argument(
        "--sdk-archive",
        type=Path,
        default=None,
        help="Existing verified ps5-kit-v1.tar.zst archive; otherwise downloaded via --sdk-url.",
    )
    parser.add_argument(
        "--sdk-url",
        default=None,
        help="Override download URL for ps5-kit-v1.tar.zst (defaults to port's own release URL).",
    )
    args = parser.parse_args(argv)
    offline_args = (args.rootfs, args.rootfs_sha256, args.package_manifest)
    if any(offline_args) and not all(offline_args):
        parser.error("--rootfs, --rootfs-sha256, and --package-manifest must all be provided together")
    out = build(
        args.cache,
        args.out,
        rootfs=args.rootfs,
        rootfs_sha256=args.rootfs_sha256,
        package_manifest=args.package_manifest,
        sdk_archive=args.sdk_archive,
        sdk_url=args.sdk_url,
    )
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
