#!/usr/bin/env python3
"""PS5 TOTK Builder Pipeline — modeled after PS5LongshotPlusBuilder.

Supports:
  1. Building the reusable game-free PS5 runtime archive (`libtotkrt_ps5.a`).
  2. Building a full PS5 TOTK title (`PPSA99199/eboot.bin` + `sce_sys/` + `sce_module/`
     + `/data/totk-ps5/` data bundle with `romfs-index.bin`, `totk.ini`, and
     pre-translated shader cache) from user-supplied decrypted `--exefs` + `--romfs` directories.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .deploy import PS5_LAYOUT_TEXT

TITLE_ID = "PPSA99199"
CONTENT_ID = "UP9000-PPSA99199_00-PS5TOTKRECOMP001"
DEFAULT_PS5_XLATE_ID = "66331f8b769a63f2301b19630df9292ae7e91e5f0022a264f00d2dd76d3d36b2"

SKIP_RT_FILES = {
    "platform/linux.c",
    "gfx_window_sdl.c",
    "folder_pick_sdl.c",
    "input_sdl.c",
    "ui/menu_sdl.cpp",
}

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

PS5_BACKEND_SOURCES = [
    "ps5/plat_ps5_mem.c",
    "ps5/platform_ps5.c",
    "ps5/gfx_window_ps5.c",
    "ps5/sdl3_ps5.c",
    "ps5/vpx_ps5.c",
    "ps5/trophies_ps5.c",
    "ps5/folder_pick_ps5.c",
    "ps5/input_host_ps5.c",
    "ps5/vk_ps5_trampolines.c",
    "ps5/port_fast_mem_ps5.c",
    "ps5/port_clock_wrap_ps5.c",
    "ps5/port_heap_guard_ps5.c",
]

PS5_LOWLEVEL_WRAP_FLAGS: list[str] = [
    "--wrap=clock_gettime",
    "--wrap=linear_context_with_opts",
    "--wrap=ps5_heap_malloc",
    "--wrap=ps5_heap_calloc",
    "--wrap=ps5_heap_memalign",
    "--wrap=ps5_heap_realloc",
    "--wrap=ps5_heap_free",
    "--wrap=ps5_heap_usable_size",
    "--wrap=ps5_heap_owns",
]

VERSION_MAP = {
    "1.0.0": ("v0", 100, None),
    "1.1.0": ("v110", 110, "patches-v110.txt"),
    "1.1.2": ("v112", 112, "patches-v110.txt"),
    "1.2.1": ("v121", 121, "patches-v121.txt"),
    "1.4.3": ("v143", 143, "patches-v143.txt"),
}


@dataclass
class KitPaths:
    project_root: Path
    kit_root: Path
    totk_src_root: Path
    ps5_src_root: Path
    compat_inc: Path
    vk_inc: Path
    vma_inc: Path
    assets_sce_sys: Path
    python_bin: Path

    @property
    def kit(self) -> Path:
        return self.kit_root / "kit"

    @property
    def tools(self) -> Path:
        return self.kit_root / "tools" / "bin"

    @property
    def clang(self) -> Path:
        return self.tools / "clang"

    @property
    def lld(self) -> Path:
        return self.tools / "ld.lld"

    @property
    def nm(self) -> Path:
        return self.tools / "llvm-nm"

    @property
    def native_tool(self) -> Path:
        return self.tools / "ps5-native-tool"

    @property
    def runtime_dir(self) -> Path:
        return self.totk_src_root / "runtime"

    @property
    def recomp_dir(self) -> Path:
        return self.totk_src_root / "recomp"

    @property
    def totk_tools_dir(self) -> Path:
        return self.totk_src_root / "tools"


def default_kit_paths(project_root: Path | None = None) -> KitPaths:
    root = (project_root or Path(__file__).resolve().parent.parent).resolve()
    appdir_kit = root / "kit_bundle"
    if appdir_kit.is_dir():
        env_sdk = os.environ.get("TOTK_PS5_SDK_SRC", "").strip()
        bundled_sdk_dir = appdir_kit / "ps5-kit"
        if env_sdk:
            kit_root = Path(env_sdk).expanduser().resolve()
        elif bundled_sdk_dir.is_dir():
            kit_root = bundled_sdk_dir
        else:
            kit_root = bundled_sdk_dir
        return KitPaths(
            project_root=root,
            kit_root=kit_root,
            totk_src_root=appdir_kit / "totk-src",
            ps5_src_root=appdir_kit,
            compat_inc=appdir_kit / "ps5_compat_inc",
            vk_inc=appdir_kit / "vk_headers",
            vma_inc=appdir_kit / "vma",
            assets_sce_sys=appdir_kit / "sce_sys",
            python_bin=Path(sys.executable),
        )

    venv_py = root / ".venv" / "bin" / "python"
    return KitPaths(
        project_root=root,
        kit_root=root / "third_party" / "ps5-kit",
        totk_src_root=Path(os.environ.get("TOTK_UPSTREAM_SRC", str(root.parent / "totk-linux-native-recomp"))),
        ps5_src_root=root,
        compat_inc=root / "third_party" / "ps5_compat_inc",
        vk_inc=root / "third_party" / "vk_headers",
        vma_inc=root / "third_party" / "vma",
        assets_sce_sys=root / "assets" / "sce_sys",
        python_bin=venv_py if venv_py.is_file() else Path(sys.executable),
    )


def prepare_thread_count(cpus: int | None = None, asked: int = 0) -> int:
    """Return 75% logical-CPU thermal cap for shader preparation (adapted from Triforce v0.8.3).

    Leaves thermal/system headroom during heavy shader translation and pipeline warming while
    allowing explicit override via `asked > 0` or `PS5_PREPARE_THREADS` / `TOTK_PREPARE_THREADS`.
    """
    n = int(cpus if cpus is not None else (os.cpu_count() or 4))
    if n < 1:
        n = 1
    if asked > 0:
        return min(64, int(asked))
    t = n - (n // 4)
    half = max(1, n // 2)
    return min(64, max(half, t))


def _copy_file_safe(src: Path, dst: Path) -> None:
    """Copy file bytes without failing on WSL2 DrvFs / FAT / SMB metadata permission errors."""
    shutil.copyfile(src, dst)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass


def run_cmd(cmd: list[str], what: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    print(f"[ps5-totk] {what}")
    res = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if res.returncode != 0:
        print(f"ERROR during {what} (rc={res.returncode}):", file=sys.stderr)
        if res.stdout:
            print(res.stdout[-3000:], file=sys.stderr)
        if res.stderr:
            print(res.stderr[-3000:], file=sys.stderr)
        raise RuntimeError(f"{what} failed with exit code {res.returncode}")
    return res


def ninja_esc(p: Path) -> str:
    return p.as_posix().replace("$", "$$").replace(" ", "$ ").replace(":", "$:")


def cmd_quote(s: str) -> str:
    s = s.replace("$", "$$")
    return f'"{s}"' if " " in s else s


def write_rsp(path: Path, args: list[str]) -> str:
    path.write_text(
        "".join('"' + a.replace("\\", "/").replace('"', '\\"') + '"\n' for a in args),
        encoding="utf-8",
    )
    return f"@{path}"


def detect_totk_version(paths: KitPaths, exefs_dir: Path) -> tuple[str, int, Path | None, dict[str, str]]:
    """Identify TOTK version from exefs/main SHA-256 and return (ver_tag, ver_num, patches_txt, hashes)."""
    main_file = exefs_dir / "main"
    if not main_file.is_file():
        raise FileNotFoundError(f"Missing ExeFS main binary: {main_file}")

    actual_hashes: dict[str, str] = {}
    for name in ("main", "main.npdm", "sdk", "subsdk0"):
        f = exefs_dir / name
        if f.is_file():
            actual_hashes[name] = hashlib.sha256(f.read_bytes()).hexdigest()

    main_sha = actual_hashes["main"]
    data_dir = paths.totk_tools_dir / "data"
    supported: list[str] = []
    for exp_json in sorted(data_dir.glob("expected-*.json")):
        d = json.loads(exp_json.read_text(encoding="utf-8"))
        disp = d.get("display_version", "")
        if disp:
            supported.append(f"v{disp}")
        if d.get("exefs_sha256", {}).get("main") == main_sha:
            disp = disp or "1.4.3"
            ver_tag, ver_num, patch_name = VERSION_MAP.get(disp, ("v143", 143, "patches-v143.txt"))
            patch_path = (paths.recomp_dir / patch_name) if patch_name else None
            print(f"[ps5-totk] Detected TOTK v{disp} ({ver_tag}, main={main_sha[:12]}...)")
            return ver_tag, ver_num, patch_path, actual_hashes

    supported_str = ", ".join(supported) if supported else "v1.0.0, v1.1.0, v1.1.2, v1.2.1, v1.4.3"
    raise ValueError(
        f"Unsupported or modified TOTK ExeFS binary (exefs/main SHA-256: {main_sha}).\n"
        f"Supported clean Nintendo Switch 1 versions: {supported_str} (v1.4.3 recommended).\n"
        "Common causes:\n"
        "  - Game dump is an unsupported update (e.g. v1.2.0 / v1.4.0 / v1.4.1 / v1.4.2) or Switch 2 Edition.\n"
        "  - ExeFS was pre-patched with IPS/code mods (60fps/ultrawide patches) — use a clean, unmodded ExeFS dump.\n"
        "  - Incomplete or corrupted dump of exefs/main."
    )


def prepare_ps5_install_src(src: Path, work_dir: Path) -> Path:
    """Apply PS5-specific overrides to install-side runtime sources (without modifying upstream)."""
    if src.name == "romfs.c":
        txt = src.read_text(encoding="utf-8")
        anchor = "                strcmp(overlays[i].name, restbl_rel))   // restbl_overlay merges both tables"
        patched = (
            "                strcmp(overlays[i].name, restbl_rel) &&   // restbl_overlay merges both tables\n"
            '                strncmp(overlays[i].name, "Mals/", 5))    // PS5: keep Font/UI prompts when mods touch Mals/'
        )
        if 'strncmp(overlays[i].name, "Mals/", 5)' not in txt:
            if anchor not in txt:
                raise RuntimeError("PS5 romfs.c override failed: overlay_clash restbl_rel anchor not found")
            txt = txt.replace(anchor, patched, 1)
        # Allow --eboot-only (Fast Update) builds to mount the existing romfs-index.bin + romfs.bin on PS5
        # without requiring a full 15.86 GiB RomFS repack on PC.
        romfs_repls = [
            (
                '    if (strcmp(hex, ROMFS_INDEX_SHA256))\n'
                '        rt_fatal("RomFS index %s has SHA-256 %s, this build expects %s (rebuild with tools/build_game.py)", path, hex,\n'
                '                 ROMFS_INDEX_SHA256);\n'
                '    need(!memcmp(index_bytes, "TOTKRFS1", 8), "index format");\n'
                '    memcpy(&file_count, index_bytes + 8, 8);\n'
                '    memcpy(&strings_offset, index_bytes + 16, 8);\n'
                '    need(file_count == ROMFS_FILE_COUNT && file_count < 1000000 && strings_offset == 24 + file_count * 24 &&\n'
                '         strings_offset < index_size, "index layout");\n'
                '    const char *previous = NULL;\n'
                '    for (uint64_t i = 0; i < file_count; i++) {\n'
                '        Entry e = entry(i);\n'
                '        need(e.offset <= ROMFS_IMAGE_SIZE && e.size <= ROMFS_IMAGE_SIZE - e.offset, "file bounds");',
                '    if (ROMFS_INDEX_SHA256[0] && strcmp(hex, ROMFS_INDEX_SHA256))\n'
                '        rt_fatal("RomFS index %s has SHA-256 %s, this build expects %s (rebuild with tools/build_game.py)", path, hex,\n'
                '                 ROMFS_INDEX_SHA256);\n'
                '    need(!memcmp(index_bytes, "TOTKRFS1", 8), "index format");\n'
                '    memcpy(&file_count, index_bytes + 8, 8);\n'
                '    memcpy(&strings_offset, index_bytes + 16, 8);\n'
                '    need(((ROMFS_FILE_COUNT == 0 && file_count > 0) || file_count == ROMFS_FILE_COUNT) && file_count < 1000000 &&\n'
                '         strings_offset == 24 + file_count * 24 && strings_offset < index_size, "index layout");\n'
                '    const char *previous = NULL;\n'
                '    for (uint64_t i = 0; i < file_count; i++) {\n'
                '        Entry e = entry(i);\n'
                '        need(ROMFS_IMAGE_SIZE == 0 || (e.offset <= ROMFS_IMAGE_SIZE && e.size <= ROMFS_IMAGE_SIZE - e.offset), "file bounds");',
            ),
            (
                '#ifdef ROMFS_MISSING\n'
                '    rt_fatal("this build has no RomFS: tools/build_game.py found no index.json in its --romfs directory");\n'
                '#else\n'
                '    double t0 = now_s();',
                '#if 0\n'
                '    rt_fatal("this build has no RomFS: tools/build_game.py found no index.json in its --romfs directory");\n'
                '#else\n'
                '    double t0 = now_s();',
            ),
            (
                '    if (sz.size != ROMFS_IMAGE_SIZE)\n'
                '        rt_fatal("RomFS image %s has %llu bytes, the index was built for %llu", image_file,\n'
                '                 (unsigned long long)sz.size, (unsigned long long)ROMFS_IMAGE_SIZE);\n'
                '    rt_log("RomFS image %s: size ok (%llu bytes)", image_file, (unsigned long long)ROMFS_IMAGE_SIZE);',
                '    if (ROMFS_IMAGE_SIZE != 0 && sz.size != ROMFS_IMAGE_SIZE)\n'
                '        rt_fatal("RomFS image %s has %llu bytes, the index was built for %llu", image_file,\n'
                '                 (unsigned long long)sz.size, (unsigned long long)ROMFS_IMAGE_SIZE);\n'
                '    rt_log("RomFS image %s: size ok (%llu bytes)", image_file, (unsigned long long)sz.size);',
            ),
        ]
        for old, new in romfs_repls:
            if old not in txt:
                raise RuntimeError(f"PS5 romfs.c override failed: missing anchor {old[:60]!r}")
            txt = txt.replace(old, new, 1)
        out_dir = work_dir / "ps5_install_overrides"
        out_dir.mkdir(parents=True, exist_ok=True)
        dst = out_dir / src.name
        if not dst.is_file() or dst.read_text(encoding="utf-8") != txt:
            dst.write_text(txt, encoding="utf-8")
        return dst
    return src


def build_runtime_archive(paths: KitPaths, out_lib: Path, work_dir: Path) -> Path:
    """Archive all game-independent PS5 TOTK runtime objects into libtotkrt_ps5.a."""
    out_lib.parent.mkdir(parents=True, exist_ok=True)
    rt_obj_dir = paths.project_root / "build" / "probe_rt_obj"
    ps5_obj_dir = paths.project_root / "build" / "link_rt"

    if not rt_obj_dir.is_dir() or len(list(rt_obj_dir.rglob("*.o"))) < 120:
        raise RuntimeError("Missing compiled runtime objects in build/probe_rt_obj — run scripts/probe_runtime_compile.py first")

    objs: list[str] = []
    for p in sorted(rt_obj_dir.rglob("*.o")):
        rel_c = p.relative_to(rt_obj_dir).with_suffix(".c").as_posix()
        rel_cpp = p.relative_to(rt_obj_dir).with_suffix(".cpp").as_posix()
        if rel_c in SKIP_RT_FILES or rel_cpp in SKIP_RT_FILES:
            continue
        if p.with_suffix(".c").name in INSTALL_SIDE:
            continue
        objs.append(str(p))

    for src_rel in PS5_BACKEND_SOURCES:
        obj = ps5_obj_dir / f"{Path(src_rel).stem}.o"
        if not obj.is_file():
            raise RuntimeError(f"Missing PS5 backend object {obj} — run scripts/link_runtime_ps5.py first")
        objs.append(str(obj))

    objs.extend(sorted(str(p) for p in (paths.kit / "obj").glob("opus_*.o")))

    kit_llvm_ar = paths.tools / "llvm-ar"
    ar_bin = (
        str(kit_llvm_ar)
        if kit_llvm_ar.is_file()
        else (shutil.which("llvm-ar") or shutil.which("ar"))
    )
    if not ar_bin:
        raise RuntimeError("Neither llvm-ar nor ar found on PATH")
    if out_lib.exists():
        out_lib.unlink()

    rsp = work_dir / "ar_rt.rsp"
    work_dir.mkdir(parents=True, exist_ok=True)
    run_cmd([ar_bin, "rcs", str(out_lib), write_rsp(rsp, objs)], f"archive {out_lib.name} ({len(objs)} objects)")
    return out_lib


def write_romfs_config(paths: KitPaths, romfs_dir: Path | None, work_dir: Path) -> Path | None:
    """Generate exact romfs_config.h + romfs-index.bin from extracted RomFS index.json."""
    cfg_path = work_dir / "romfs_config.h"
    idx_out = work_dir / "romfs-index.bin"
    if romfs_dir and (romfs_dir / "index.json").is_file():
        sys.path.insert(0, str(paths.totk_tools_dir))
        import romfs_index  # type: ignore

        romfs_index.write(romfs_dir, work_dir)
        print(f"[ps5-totk] Generated romfs_config.h & romfs-index.bin from {romfs_dir}")
        return idx_out

    cfg_path.write_text(
        "#pragma once\n"
        "#define ROMFS_MISSING 1\n"
        "#define ROMFS_IMAGE_SIZE 0ull\n"
        '#define ROMFS_IMAGE_SHA256 ""\n'
        '#define ROMFS_INDEX_SHA256 ""\n'
        "#define ROMFS_FILE_COUNT 0ull\n",
        encoding="utf-8",
    )
    return None


def write_modules_c(
    gen_dir: Path,
    hashes: dict[str, str],
    ver_num: int,
    out_c: Path,
) -> list[str]:
    layout_data = json.loads((gen_dir / "layout.json").read_text(encoding="utf-8"))
    mods = [(m["name"], int(m["base"], 16), int(m["size"], 16)) for m in layout_data]
    mod_names = [m[0] for m in mods]

    lines = [
        "// Generated by builder/pipeline.py for PS5 TOTK (PPSA99199)",
        '#include "dispatch.h"',
        '#include "host.h"',
        '#include "layout.h"',
        "",
    ]
    for name, base, size in mods:
        u = name.upper()
        lines.append(
            f'_Static_assert(MOD_{u}_BASE == {base:#x}ull && MOD_{u}_SIZE == {size:#x}ull, '
            f'"layout mismatch for {name}");'
        )
    lines += ["", "const RtLayoutEntry rt_layout[] = {"]
    for name, _, _ in mods:
        lines.append(f'    {{"{name}", MOD_{name.upper()}_BASE, MOD_{name.upper()}_SIZE}},')
    lines += ["};", f"const int rt_layout_count = {len(mods)};", ""]

    for name in mod_names:
        lines += [
            f"extern const uint64_t {name}_fn_addrs[];",
            f"extern const GuestFn {name}_fn_ptrs[];",
            f"extern const uint64_t {name}_fn_count;",
        ]

    lines += ["", "int rt_linked_modules(RtModule *out, int max) {", "    int n = 0;"]
    for name in mod_names:
        u = name.upper()
        lines.append(
            f'    if (n < max) out[n++] = (RtModule){{"{name}", MOD_{u}_BASE, MOD_{u}_SIZE, '
            f"{name}_fn_addrs, {name}_fn_ptrs, {name}_fn_count}};"
        )
    lines += ["    return n;", "}", "", "const RtFileHash rt_exefs_sha256[] = {"]
    for fname, sha in sorted(hashes.items()):
        lines.append(f'    {{"{fname}", "{sha}"}},')
    lines += [
        "};",
        f"const int rt_exefs_sha256_count = {len(hashes)};",
        'const char rt_default_exefs[] = "/data/totk-ps5/exefs";',
        'const char rt_default_romfs[] = "/data/totk-ps5/romfs";',
        'const char rt_default_profile[] = "/data/totk-ps5/saves";',
        f"const int rt_game_version = {ver_num};",
        'const char rt_port_version[] = "0.1.0-ps5";',
        "",
    ]
    out_c.write_text("\n".join(lines), encoding="utf-8")
    return mod_names


def chunk_files(gen_dir: Path, mod: str) -> list[Path]:
    d = gen_dir / mod
    data = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    entries = data if isinstance(data, list) else data.get("chunks", data.get("files", []))
    names = [Path(e if isinstance(e, str) else e.get("file", e.get("path", e.get("name")))).name for e in entries]
    table = f"{mod}_table.c"
    if table not in names:
        names.append(table)
    return [d / n for n in names]


_HOT_DEF_RE = re.compile(rb"void (f_[0-9a-f]+)\(Cpu \*c\) \{")
_HOT_CALL_RE = re.compile(rb"f_[0-9a-f]+\(c\)")
_IS_WORD_BYTE = bytearray(256)
for _b in b"0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_":
    _IS_WORD_BYTE[_b] = 1
_RUNTIME_HOT_SYMS = [
    "vk_exec_record",
    "rec_run",
    "nvnCommandBufferCallCommands",
    "rt_dispatch",
    "rt_svc",
    "kern_checkpoint",
    "plat_now_ns",
    "plat_mutex_lock",
    "plat_mutex_unlock",
    "plat_mutex_lock_shared",
    "plat_mutex_unlock_shared",
]


def _read_mem_available_mib(meminfo_text: str | None = None) -> int | None:
    """Return Linux MemAvailable in MiB from /proc/meminfo (or None if unavailable)."""
    if meminfo_text is None:
        p = Path("/proc/meminfo")
        if not p.is_file():
            return None
        try:
            meminfo_text = p.read_text(encoding="ascii", errors="ignore")
        except OSError:
            return None
    for line in meminfo_text.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) // 1024
    return None


def cap_compile_jobs_for_memory(
    requested_jobs: int,
    *,
    budget_mib: int = 768,
    reserve_mib: int = 1024,
    meminfo_text: str | None = None,
) -> int:
    """Cap parallel clang jobs using post-codegen MemAvailable (Golden Rule §12c)."""
    req = max(1, int(requested_jobs))
    avail_mib = _read_mem_available_mib(meminfo_text)
    if avail_mib is None:
        return req
    usable_mib = max(0, avail_mib - max(0, int(reserve_mib)))
    max_by_mem = max(1, usable_mib // max(1, int(budget_mib)))
    return max(1, min(req, max_by_mem))


def order_chunks_lpt(
    items: list[tuple[str, Path]],
    hot_chunks: set[Path],
) -> list[tuple[str, Path]]:
    """Sort lifted C chunks by estimated compile cost descending (LPT, Golden Rule §12c)."""

    def _weight(item: tuple[str, Path]) -> tuple[int, str]:
        _mod, src = item
        try:
            sz = src.stat().st_size
        except OSError:
            sz = 0
        # -O3 hot chunks take ~2x longer than -O2 chunks of identical byte size
        est = sz * (2 if src in hot_chunks else 1)
        return (-est, src.as_posix())

    return sorted(items, key=_weight)


def score_hot_chunks(
    gen_dir: Path,
    mod_names: list[str],
    top_chunks: int = 64,
    max_order_syms: int = 4096,
) -> tuple[set[Path], list[str]]:
    """Score lifted C chunks by static direct call counts and build a linker symbol ordering list."""
    def_owner: dict[bytes, Path] = {}
    chunk_defs: dict[Path, list[bytes]] = {}
    call_counts: Counter[bytes] = Counter()
    is_word = _IS_WORD_BYTE

    for mod in mod_names:
        for src in chunk_files(gen_dir, mod):
            if src.name.endswith("_table.c") or not src.is_file():
                continue
            blob = src.read_bytes()
            defs = [
                m.group(1)
                for m in _HOT_DEF_RE.finditer(blob)
                if m.start() == 0 or blob[m.start() - 1] == 10
            ]
            chunk_defs[src] = defs
            for fn in defs:
                def_owner[fn] = src
            call_counts.update(
                m.group(0)[:-3]
                for m in _HOT_CALL_RE.finditer(blob)
                if m.start() == 0 or not is_word[blob[m.start() - 1]]
            )

    scored = sorted(
        ((sum(call_counts[fn] for fn in defs), src) for src, defs in chunk_defs.items()),
        key=lambda item: (-item[0], item[1].as_posix()),
    )
    hot_chunks = {src for _score, src in scored[: max(0, top_chunks)]}

    ordered_syms = list(_RUNTIME_HOT_SYMS)
    if max_order_syms > 0:
        ordered_syms.extend(
            fn.decode("ascii")
            for fn in sorted(def_owner.keys(), key=lambda fn: (-call_counts[fn], fn))[:max_order_syms]
        )
    return hot_chunks, ordered_syms


def resolve_game_input(
    game_path: Path,
    work_dir: Path,
    *,
    eboot_only: bool = False,
) -> tuple[Path, Path | None]:
    """Resolve a decrypted TOTK dump folder or unencrypted `.nup`/`.nx` container into `(exefs_dir, romfs_dir)`.

    For `.nup` / `.nx` containers, extracts `exefs/` and streams `romfs.bin` + `index.json`
    directly via `builder.nup_unpack.unpack_container(pack=True)` into `work_dir/nup_extracted`,
    caching across rebuilds by `(path, size, mtime, pack)`.
    """
    src = Path(game_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Decrypted game dump not found: {src}")

    nup_file: Path | None = None
    if src.is_file():
        if src.suffix.lower() not in (".nup", ".nx"):
            raise ValueError(
                f"Unsupported single-file input '{src.name}'. "
                "Provide an already-decrypted folder (exefs/ + romfs/) or an unencrypted .nup / .nx container."
            )
        nup_file = src
    elif src.is_dir():
        # Case-insensitive directory search up to 2 levels deep for exefs/ (+ romfs/)
        exefs_found: Path | None = None
        romfs_found: Path | None = None
        queue: list[tuple[Path, int]] = [(src, 0)]
        while queue:
            cur, depth = queue.pop(0)
            try:
                children = sorted(cur.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for child in children:
                if not child.is_dir():
                    continue
                low = child.name.lower()
                if low == "exefs" and (child / "main").is_file() and exefs_found is None:
                    exefs_found = child
                elif low == "romfs" and romfs_found is None:
                    romfs_found = child
                elif depth < 2 and not low.startswith("."):
                    queue.append((child, depth + 1))
        if exefs_found is not None:
            return exefs_found, romfs_found

        # Fallback: directory containing a single unencrypted .nup / .nx container
        cands = sorted(
            p for p in src.iterdir() if p.is_file() and p.suffix.lower() in (".nup", ".nx")
        )
        if len(cands) == 1:
            nup_file = cands[0]
        else:
            raise ValueError(
                f"No decrypted exefs/ folder (containing 'main') or .nup/.nx container found in: {src}"
            )

    assert nup_file is not None
    out_dir = work_dir / "nup_extracted"
    stamp_path = out_dir / ".nup_stamp.json"
    st = nup_file.stat()
    want_romfs = not eboot_only
    expected_stamp = {
        "source": str(nup_file),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "pack_romfs": want_romfs,
    }
    exefs_out = out_dir / "exefs"
    romfs_out = out_dir / "romfs"
    if (
        stamp_path.is_file()
        and (exefs_out / "main").is_file()
        and (not want_romfs or ((romfs_out / "romfs.bin").is_file() and (romfs_out / "index.json").is_file()))
    ):
        try:
            prev = json.loads(stamp_path.read_text(encoding="utf-8"))
            if (
                prev.get("source") == expected_stamp["source"]
                and prev.get("size") == expected_stamp["size"]
                and prev.get("mtime_ns") == expected_stamp["mtime_ns"]
                and (not want_romfs or prev.get("pack_romfs") is True)
            ):
                print(f"[ps5-totk] Reusing unpacked container from {out_dir}")
                return exefs_out, (romfs_out if want_romfs else None)
        except Exception:
            pass

    from . import nup_unpack

    out_dir.mkdir(parents=True, exist_ok=True)
    if want_romfs:
        print(f"[ps5-totk] Unpacking unencrypted container ({nup_file.name}, streaming packed RomFS) -> {out_dir}...")
        nup_unpack.unpack_container(nup_file, out_dir, select="latest", pack=True, verify=True)
    else:
        print(f"[ps5-totk] Unpacking ExeFS only from {nup_file.name} (--eboot-only) -> {exefs_out}...")
        container = nup_unpack.open_container(nup_file)
        try:
            zstd = nup_unpack.Zstd()
            plan = nup_unpack.install_plan(container, select="latest")
            entries = nup_unpack.merged_entries(container, [plan["exefs"]], "exefs")
            exefs_out.mkdir(parents=True, exist_ok=True)
            if entries:
                nup_unpack.extract_tree(container, zstd, None, "exefs", exefs_out, True, entries)
        finally:
            container.close()

    if not (exefs_out / "main").is_file():
        raise ValueError(
            f"Unpacked container '{nup_file.name}' did not contain exefs/main. "
            "Ensure you selected a full unencrypted TOTK dump (.nup/.nx with ExeFS + RomFS)."
        )
    stamp_path.write_text(json.dumps(expected_stamp, indent=2) + "\n", encoding="utf-8")
    return exefs_out, (romfs_out if want_romfs else None)


def ensure_packed_romfs(romfs_dir: Path | None, work_dir: Path) -> Path | None:
    """Return a RomFS directory containing romfs.bin + index.json.

    - If `romfs_dir` already has `romfs.bin` and `index.json`, returns it directly.
    - If `romfs_dir` is a standard decrypted RomFS directory tree (loose files such as
      `Pack/`, `Shader/`, `Font/`, etc. dumped by Ryujinx/Yuzu/NxDumpTool), packs it into
      `work_dir/romfs_packed/{romfs.bin, index.json}` (streaming 4 MiB chunks with SHA-256)
      and caches it across rebuilds using source path + file count + total byte size.
    """
    if romfs_dir is None or not romfs_dir.is_dir():
        return romfs_dir
    if (romfs_dir / "romfs.bin").is_file() and (romfs_dir / "index.json").is_file():
        return romfs_dir

    # Collect all loose files sorted by UTF-8 POSIX relative path (matching romfs_index.py order)
    file_list: list[tuple[str, Path, int]] = []
    total_size = 0
    for root, dirs, files in os.walk(romfs_dir):
        dirs.sort()
        files.sort()
        root_p = Path(root)
        for fn in files:
            fp = root_p / fn
            try:
                st = fp.stat()
            except OSError:
                continue
            rel = fp.relative_to(romfs_dir).as_posix()
            file_list.append((rel, fp, st.st_size))
            total_size += st.st_size
    if not file_list:
        return romfs_dir
    file_list.sort(key=lambda item: item[0].encode("utf-8"))

    packed_dir = work_dir / "romfs_packed"
    packed_bin = packed_dir / "romfs.bin"
    packed_idx = packed_dir / "index.json"
    stamp_file = packed_dir / ".pack_stamp.json"
    expected_stamp = {
        "source": str(romfs_dir.resolve()),
        "file_count": len(file_list),
        "total_size": total_size,
    }
    if packed_bin.is_file() and packed_idx.is_file() and stamp_file.is_file():
        try:
            if (
                json.loads(stamp_file.read_text(encoding="utf-8")) == expected_stamp
                and packed_bin.stat().st_size == total_size
            ):
                print(
                    f"[ps5-totk] Reusing packed RomFS ({len(file_list):,} files, "
                    f"{total_size / (1024**3):.2f} GiB) -> {packed_dir}"
                )
                return packed_dir
        except Exception:
            pass

    packed_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"[ps5-totk] Packing loose decrypted RomFS ({len(file_list):,} files, "
        f"{total_size / (1024**3):.2f} GiB) -> {packed_bin}..."
    )
    t_pack = time.time()
    hasher = hashlib.sha256()
    entries: list[dict[str, object]] = []
    offset = 0
    tmp_bin = packed_dir / "romfs.bin.tmp"
    buf_sz = 4 * 1024 * 1024
    with tmp_bin.open("wb") as out_f:
        for i, (rel, fp, sz) in enumerate(file_list, 1):
            entries.append({"path": rel, "offset": offset, "size": sz})
            with fp.open("rb") as in_f:
                while True:
                    chunk = in_f.read(buf_sz)
                    if not chunk:
                        break
                    out_f.write(chunk)
                    hasher.update(chunk)
            offset += sz
            if i % 50000 == 0 or i == len(file_list):
                pct = (offset / total_size * 100.0) if total_size else 100.0
                print(f"  [romfs-pack] {i:,}/{len(file_list):,} files ({pct:5.1f}%)", flush=True)
    os.replace(tmp_bin, packed_bin)
    manifest = {
        "status": "pass",
        "romfs_size": offset,
        "romfs_sha256": hasher.hexdigest(),
        "files": entries,
    }
    packed_idx.write_text(json.dumps(manifest), encoding="utf-8")
    stamp_file.write_text(json.dumps(expected_stamp, indent=2), encoding="utf-8")
    print(
        f"[ps5-totk] Packed loose RomFS in {time.time() - t_pack:.1f}s "
        f"({len(entries):,} files, {offset:,} bytes, sha256={manifest['romfs_sha256'][:12]}...)"
    )
    return packed_dir


def _python_with_fonttools(paths: KitPaths) -> str:
    """Pick a Python interpreter that can import fontTools (for button_icons.py)."""
    candidates = [str(paths.python_bin), sys.executable, shutil.which("python3") or "python3"]
    for py in candidates:
        res = subprocess.run([py, "-c", "import fontTools"], capture_output=True)
        if res.returncode == 0:
            return py
    return str(paths.python_bin)


def generate_ps5_prompts(paths: KitPaths, ver_tag: str, romfs_dir: Path | None, data_out: Path) -> bool:
    """Generate PlayStation button prompt RomFS overlays (△ ○ × □) for both Nintendo & Xbox face layouts."""
    if not romfs_dir or not (romfs_dir / "romfs.bin").is_file():
        print("[ps5-totk] Skipping PlayStation prompts generation (romfs.bin not provided)")
        return False
    script = paths.totk_tools_dir / "make_romfs_patches.py"
    if not script.is_file():
        print(f"[ps5-totk] Skipping PlayStation prompts generation ({script} not found)")
        return False

    py = _python_with_fonttools(paths)
    ps_dir = data_out / "romfs-patches-playstation"
    ps_xbox_dir = data_out / "romfs-patches-playstation-xbox"

    if (ps_dir / "manifest.tsv").is_file() and (ps_xbox_dir / "manifest.tsv").is_file():
        print(f"[ps5-totk] Reusing existing PlayStation button prompts in {data_out}")
        return True

    print("[ps5-totk] Generating PlayStation button prompts (romfs-patches-playstation: ○=A, ×=B)...")
    run_cmd(
        [py, str(script), "--version", ver_tag, "--romfs", str(romfs_dir), "--prompts", "playstation", "--out", str(ps_dir)],
        "generate romfs-patches-playstation",
    )
    print("[ps5-totk] Generating PlayStation Xbox-layout prompts (romfs-patches-playstation-xbox: ×=A, ○=B)...")
    run_cmd(
        [
            py,
            str(script),
            "--version",
            ver_tag,
            "--romfs",
            str(romfs_dir),
            "--prompts",
            "playstation-xbox",
            "--reuse",
            str(ps_dir),
            "--out",
            str(ps_xbox_dir),
        ],
        "generate romfs-patches-playstation-xbox",
    )
    return True


def pretranslate_ps5_shaders(
    paths: KitPaths,
    ver_tag: str,
    romfs_dir: Path | None,
    data_out: Path,
    work_dir: Path,
    exefs_dir: Path | None = None,
    shader_src_dir: Path | None = None,
    shader_list_path: Path | None = None,
    jobs: int = 8,
) -> str:
    """Pre-translate & pack all RomFS shaders for PS5 RADV (TOTK_ZERO_LOCALS=0) or reuse existing pack."""
    xlate_id = DEFAULT_PS5_XLATE_ID
    sc_out = data_out / "shader-cache"
    sc_out.mkdir(parents=True, exist_ok=True)

    # Check if shader_src_dir already has a pre-built PS5 shader-cache.pack
    if shader_src_dir and shader_src_dir.is_dir():
        for cand in (shader_src_dir / "shader-cache" / "shader-cache.pack", shader_src_dir / "shader-cache.pack"):
            if cand.is_file():
                dst = sc_out / "shader-cache.pack"
                if dst.resolve() != cand.resolve():
                    _copy_file_safe(cand, dst)
                print(f"[ps5-totk] Bundled PS5 shader-cache.pack ({cand.stat().st_size / (1024**2):.1f} MiB)")
                break
        id_file = shader_src_dir / "totk_xlate.id"
        if id_file.is_file():
            xlate_id = id_file.read_text(encoding="utf-8").strip() or xlate_id
            dst_id = data_out / "totk_xlate.id"
            if dst_id.resolve() != id_file.resolve():
                _copy_file_safe(id_file, dst_id)
        for fname in ("shader-prepared.bin", "shader-programs.bin", "shader-answers.bin"):
            src = shader_src_dir / fname
            if src.is_file():
                dst = data_out / fname
                if dst.resolve() != src.resolve():
                    _copy_file_safe(src, dst)
                print(f"[ps5-totk] Bundled shader file: {fname} ({src.stat().st_size / (1024**2):.2f} MiB)")

    if (sc_out / "shader-cache.pack").is_file() and (data_out / "shader-prepared.bin").is_file():
        return xlate_id

    # Otherwise, run full PC-side pre-translation targeting PS5 RADV (TOTK_ZERO_LOCALS=0 + mvprev)
    prep_py = paths.totk_tools_dir / "prepare_shaders.py"
    pack_py = paths.totk_tools_dir / "pack_shader_cache.py"

    prep_mvprev = None
    totk_xlate = None
    for d in (
        paths.project_root / "kit_bundle" / "linux-tools",
        paths.project_root / "build" / "xlate_mvprev",
    ):
        if (d / "prep_mvprev").is_file() and (d / "totk_xlate").is_file():
            prep_mvprev = d / "prep_mvprev"
            totk_xlate = d / "totk_xlate"
            break

    linux_totk = None
    if not prep_mvprev:
        for cand in (
            paths.project_root / "kit_bundle" / "linux-tools" / "totk",
            paths.totk_tools_dir.parent / "build" / ver_tag / "totk",
        ):
            if cand.is_file():
                linux_totk = cand
                break

    if not romfs_dir or not prep_py.is_file() or not pack_py.is_file() or (not prep_mvprev and not linux_totk):
        print(
            "[ps5-totk] Note: full RomFS shader pre-translation skipped "
            "(provide --shaders dir with shader-cache.pack or bundled prep_mvprev + totk_xlate)."
        )
        return xlate_id

    stage_dir = work_dir / f"ps5_shaders_{ver_tag}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    src_tool_dir = prep_mvprev.parent if prep_mvprev else linux_totk.parent  # type: ignore[union-attr]
    for bin_name in ("prep_mvprev", "totk", "totk_xlate", "totk_xlate.id"):
        src_b = src_tool_dir / bin_name
        if src_b.is_file():
            dst_b = stage_dir / bin_name
            if not dst_b.exists():
                _copy_file_safe(src_b, dst_b)

    from .shaders import build_seed_answers_from_programs, download_shader_list, resolve_shader_list

    resolved_list = resolve_shader_list(paths, explicit_list=shader_list_path)
    if resolved_list is None:
        try:
            resolved_list, _ = download_shader_list()
        except Exception as exc:
            print(f"[ps5-totk] WARNING: could not download MacNativeGames shader_list.tsv ({exc})")

    print(f"[ps5-totk] Preparing RomFS shader inventory ({ver_tag}) -> {stage_dir}...")
    prep_cmd = [
        str(paths.python_bin),
        str(prep_py),
        str(stage_dir),
        "--version",
        ver_tag,
        "--romfs",
        str(romfs_dir),
        "--no-run",
    ]
    resolved_exefs = exefs_dir or (romfs_dir.parent / "exefs" if romfs_dir else None)
    if resolved_exefs and resolved_exefs.is_dir():
        prep_cmd += ["--exefs", str(resolved_exefs)]
    if resolved_list is not None:
        print(f"[ps5-totk] Using MacNativeGames shader list: {resolved_list}")
        prep_cmd += ["--list", str(resolved_list)]
    run_cmd(prep_cmd, "prepare_shaders.py (--no-run)")

    # Build complete MacNativeGames seed-answers.bin (~58k real gameplay variants + mvprev=1 VS copies)
    # natively during regular builds so users never need a separate "Download & Repack" pass.
    seed_prog_path = stage_dir / "seed-programs.bin"
    ans_path = stage_dir / "seed-answers.bin"
    if prep_mvprev and resolved_list is not None and seed_prog_path.is_file():
        seed_stats = build_seed_answers_from_programs(
            seed_prog_path,
            resolved_list,
            ans_path,
            add_mvprev=True,
        )
        print(
            f"[ps5-totk] Built complete MacNativeGames seed-answers.bin: "
            f"{seed_stats['total_records']:,} variants "
            f"(tex={seed_stats['non_default_tex']:,}, attr={seed_stats['non_default_attr']:,}, "
            f"fout={seed_stats['non_default_fout']:,}, mvprev={seed_stats['mvprev_vs']:,})"
        )
    elif prep_mvprev and ans_path.is_file():
        import struct

        raw = bytearray(ans_path.read_bytes())
        magic, ver, rec_sz = struct.unpack_from("<8sII", raw, 0)
        if magic == b"TOTKSANS" and ver == 1 and rec_sz == 216:
            n = (len(raw) - 16) // rec_sz
            has_mv = any((raw[16 + i * rec_sz + 68 + 146] & 0x80) != 0 for i in range(n))
            if not has_mv:
                mv_recs = bytearray()
                vs_n = 0
                for i in range(n):
                    off = 16 + i * rec_sz
                    rec = bytearray(raw[off : off + rec_sz])
                    if struct.unpack_from("<I", rec, 0)[0] == 0:  # GFX_STAGE_VS
                        rec[68 + 146] |= 0x80
                        rec[36:68] = b"\x00" * 32
                        rec[rec_sz - 1] = 2
                        mv_recs.extend(rec)
                        vs_n += 1
                ans_path.write_bytes(bytes(raw) + bytes(mv_recs))
                print(f"[ps5-totk] Added {vs_n} mvprev VS records to seed-answers.bin (total {n + vs_n})")

    import tempfile
    from .shaders import choose_shader_scratch_base

    existing_pack = sc_out / "shader-cache.pack"
    fast_base = choose_shader_scratch_base(
        stage_dir,
        existing_pack=existing_pack if existing_pack.is_file() else None,
    )

    env = os.environ.copy()
    env["TOTK_ZERO_LOCALS"] = "0"
    prep_override_raw = env.get("PS5_PREPARE_THREADS") or env.get("TOTK_PREPARE_THREADS") or ""
    prep_override = int(prep_override_raw) if prep_override_raw.isdigit() else 0
    prep_threads = prepare_thread_count(os.cpu_count() or jobs, asked=prep_override)
    xlate_procs = max(1, min(jobs, prep_threads, 10))
    env["TOTK_XLATE_PROCS"] = str(xlate_procs)
    env["TOTK_PREPARE_THREADS"] = str(prep_threads)

    with tempfile.TemporaryDirectory(
        prefix="totk_ps5_sc_",
        dir=str(fast_base),
    ) as fast_sc_str:
        fast_sc_dir = Path(fast_sc_str)
        if existing_pack.is_file():
            _copy_file_safe(existing_pack, fast_sc_dir / "shader-cache.pack")

        if prep_mvprev:
            env["TOTK_XLATE"] = str(stage_dir / "totk_xlate")
            env["TOTK_SHADER_CACHE"] = str(fast_sc_dir)
            if (stage_dir / "totk_xlate.id").is_file():
                xlate_id = (stage_dir / "totk_xlate.id").read_text(encoding="utf-8").strip() or xlate_id
            env["TOTK_XLATE_ID"] = xlate_id
            print(
                f"[ps5-totk] Translating all shaders + mvprev for PS5 RADV "
                f"(TOTK_ZERO_LOCALS=0, workers={prep_threads}, xlate_procs={xlate_procs}, scratch={fast_sc_dir})..."
            )
            res = subprocess.run(
                [str(stage_dir / "prep_mvprev"), str(stage_dir), str(max(2, min(prep_threads, 12))), str(xlate_procs)],
                cwd=str(stage_dir),
                env=env,
            )
            if res.returncode != 0:
                raise RuntimeError(f"prep_mvprev failed with exit code {res.returncode}")
        else:
            env["TOTK_SHADER_CACHE"] = str(fast_sc_dir)
            print("[ps5-totk] Translating shaders for PS5 RADV (TOTK_ZERO_LOCALS=0)...")
            res = subprocess.run([str(stage_dir / "totk"), "--prepare-shaders"], cwd=str(stage_dir), env=env)
            if res.returncode != 0:
                raise RuntimeError(f"totk --prepare-shaders failed with exit code {res.returncode}")

        print("[ps5-totk] Packing shader-cache.pack for PS5...")
        run_cmd(
            [str(paths.python_bin), str(pack_py), str(fast_sc_dir)],
            "pack_shader_cache.py",
        )
        packed_src = fast_sc_dir / "shader-cache.pack"
        if packed_src.is_file():
            _copy_file_safe(packed_src, sc_out / "shader-cache.pack")
    for fname in ("shader-prepared.bin", "shader-programs.bin", "shader-answers.bin", "totk_xlate.id"):
        src = stage_dir / fname
        if src.is_file():
            _copy_file_safe(src, data_out / fname)
    if (data_out / "totk_xlate.id").is_file():
        xlate_id = (data_out / "totk_xlate.id").read_text(encoding="utf-8").strip() or xlate_id
    return xlate_id


def stage_game_payload(
    exefs_dir: Path,
    romfs_dir: Path | None,
    data_out: Path,
) -> tuple[Path, Path | None]:
    """Stage ExeFS binaries and romfs.bin into out/data_totk_ps5/ so the output is 100% self-contained."""
    exefs_out = data_out / "exefs"
    exefs_out.mkdir(parents=True, exist_ok=True)
    for fname in ("main", "main.npdm", "sdk", "subsdk0", "rtld"):
        src = exefs_dir / fname
        if src.is_file():
            dst = exefs_out / fname
            if not (dst.is_file() and dst.stat().st_size == src.stat().st_size):
                _copy_file_safe(src, dst)

    staged_romfs: Path | None = None
    if romfs_dir and (romfs_dir / "romfs.bin").is_file():
        src_romfs = (romfs_dir / "romfs.bin").resolve()
        romfs_out_dir = data_out / "romfs"
        romfs_out_dir.mkdir(parents=True, exist_ok=True)
        dst_romfs = romfs_out_dir / "romfs.bin"
        same_target = False
        if dst_romfs.exists() or dst_romfs.is_symlink():
            try:
                same_target = dst_romfs.resolve() == src_romfs or os.path.samefile(dst_romfs, src_romfs)
            except OSError:
                same_target = False
            if not same_target:
                dst_romfs.unlink()
        if not same_target:
            try:
                os.link(src_romfs, dst_romfs)
            except OSError:
                try:
                    os.symlink(src_romfs, dst_romfs)
                except OSError:
                    _copy_file_safe(src_romfs, dst_romfs)
        staged_romfs = dst_romfs
    return exefs_out, staged_romfs


def stage_ps5_mods(mod_sources: list[Path] | None, data_out: Path) -> list[str]:
    """Stage user RomFS mod folders or .zip archives into data_out/mods/<mod_name>/."""
    if not mod_sources:
        return []
    mods_root = data_out / "mods"
    mods_root.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []

    for src in mod_sources:
        if not src.exists():
            print(f"[ps5-totk] WARNING: mod path not found, skipping: {src}")
            continue
        mod_name = src.stem if src.is_file() else src.name
        dst = mods_root / mod_name
        if dst.exists():
            shutil.rmtree(dst)
        if src.is_file() and src.suffix.lower() == ".zip":
            tmp_dir = mods_root / f".extract_{mod_name}"
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
            tmp_dir.mkdir(parents=True)
            with zipfile.ZipFile(src, "r") as zf:
                zf.extractall(tmp_dir)
            children = [c for c in tmp_dir.iterdir() if c.name != "__MACOSX"]
            if len(children) == 1 and children[0].is_dir():
                shutil.move(str(children[0]), str(dst))
                shutil.rmtree(tmp_dir, ignore_errors=True)
            else:
                shutil.move(str(tmp_dir), str(dst))
            staged.append(mod_name)
            print(f"[ps5-totk] Staged ZIP mod: {mod_name} -> {dst}")
        elif src.is_dir():
            shutil.copytree(src, dst)
            staged.append(mod_name)
            print(f"[ps5-totk] Staged folder mod: {mod_name} -> {dst}")
    return staged


def write_ps5_totk_ini(
    data_out: Path,
    *,
    xlate_id: str = DEFAULT_PS5_XLATE_ID,
    output_res: str = "2560x1440",
    render_scale: str = "100",
    lang: str = "auto",
    pad_layout: str = "nintendo",
    prompts: str = "playstation",
    replay_async: int = 1,
    ps5_hz: int = 60,
    frame_gen: str = "off",
    fps_limit: str | int = 60,
    dynamic_res: int = 0,
    aniso: str | int = 8,
    sharpness: int = 35,
) -> Path:
    ini_path = data_out / "totk.ini"
    fps_limit_line = f"fps_limit = {fps_limit}\n"
    ini_path.write_text(
        "# PS5 Tears of the Kingdom configuration (/data/totk-ps5/totk.ini)\n"
        "TOTK_FULLSCREEN=1\n"
        "TOTK_ASSUME_FOCUS=1\n"
        "TOTK_ROMFS_VERIFY=off\n"
        "TOTK_ASYNC_PREEMPT=2\n"
        "TOTK_ZERO_LOCALS=0\n"
        "TOTK_PCORE=0\n"
        "TOTK_PS5_CCX=2\n"
        f"TOTK_PS5_HZ={int(ps5_hz)}\n"
        "TOTK_SYNC_AHEAD=1\n"
        "TOTK_SHADOW_DEFER=1\n"
        "TOTK_BIND_INC=1\n"
        "TOTK_CUBEMAP_DIV=1\n"
        "TOTK_FG_OBJECTS=1\n"
        "TOTK_FG_TIMES=0\n"
        f"TOTK_XLATE_ID={xlate_id}\n"
        "TOTK_MODS_DIR=/data/totk-ps5/mods\n"
        "\n"
        "[display]\n"
        "perf_overlay = fps\n"
        "ps5_hud_mode = badge\n"
        "ps5_hud_pos = tr\n"
        f"window_size = {output_res}\n"
        f"output_res = {output_res}\n"
        f"render_scale = {render_scale}\n"
        f"dynamic_res = {int(dynamic_res)}\n"
        f"aniso = {aniso}\n"
        "upscaler = fsr\n"
        "scene_upscaler = off\n"
        f"sharpness = {int(sharpness)}\n"
        "movie_aspect = keep\n"
        "hdr = 0\n"
        "\n"
        "[frame rate]\n"
        f"{fps_limit_line}"
        f"frame_gen = {frame_gen}\n"
        "\n"
        "[input]\n"
        f"pad_layout = {pad_layout}\n"
        f"prompts = {prompts}\n"
        "\n"
        "[language]\n"
        + (f"lang = {lang}\n" if lang and lang != "auto" else "# lang = auto (PS5 system language)\n")
        + ("menu_lang = zh-Hans\n" if lang in ("zh-Hans", "zh-CN") else "")
        + "# shared_fonts = /data/totk-ps5/shared-fonts\n"
        "\n"
        "[performance]\n"
        f"replay_async = {replay_async}\n"
        "replay_workers = 3\n"
        "tex_released_mib = 256\n"
        "tex_vram_pressure = 85\n"
        "vram_headroom = 0\n",
        encoding="utf-8",
    )
    return ini_path


def stage_ps5_sce_sys(paths: KitPaths, sce_sys_out: Path, art_dir: Path | None = None) -> list[str]:
    """Copy default PS5 sce_sys metadata/artwork, overlaying any user-provided art_dir files."""
    sce_sys_out.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []
    override_root: Path | None = None
    if art_dir is not None:
        cand = Path(art_dir)
        if (cand / "sce_sys").is_dir():
            cand = cand / "sce_sys"
        if cand.is_dir():
            override_root = cand
    for fname in ("icon0.png", "pic0.dds", "pic1.dds", "param.json"):
        src: Path | None = None
        if override_root is not None and (override_root / fname).is_file():
            src = override_root / fname
        elif (paths.assets_sce_sys / fname).is_file():
            src = paths.assets_sce_sys / fname
        if src is not None:
            _copy_file_safe(src, sce_sys_out / fname)
            staged.append(fname)
    return staged


def _require_valid_sdk(paths: KitPaths) -> None:
    """Fail fast (< 0.1s) before packing RomFS or lifting ExeFS if ps5-kit is missing (Rule 15.2)."""
    missing = [p for p in (paths.kit / "kit.json", paths.clang) if not p.is_file()]
    if not missing:
        return
    raise FileNotFoundError(
        f"Open-source PS5 Homebrew SDK (ps5-kit) not found at {paths.kit_root} "
        f"(missing: {', '.join(m.name for m in missing)}).\n"
        "Download and extract ps5-kit-v1 from https://github.com/Cloudiny/ps5-kit/releases/tag/ps5-kit-v1:\n"
        "  mkdir -p ~/ps5-kit\n"
        "  curl -L -o ps5-kit-v1.tar.zst https://github.com/Cloudiny/ps5-kit/releases/download/ps5-kit-v1/ps5-kit-v1.tar.zst\n"
        "  tar --zstd -xf ps5-kit-v1.tar.zst -C ~/ps5-kit\n"
        "  export TOTK_PS5_SDK_SRC=~/ps5-kit"
    )


def build_full_ps5_game(
    paths: KitPaths,
    exefs_dir: Path,
    romfs_dir: Path | None,
    gen_dir: Path,
    work_dir: Path,
    out_root: Path,
    runtime_lib: Path,
    shader_src_dir: Path | None = None,
    shader_list_path: Path | None = None,
    jobs: int = 8,
    skip_lift: bool = False,
    build_prompts: bool = True,
    pretranslate_shaders: bool = False,
    mods: list[Path] | None = None,
    output_res: str = "2560x1440",
    render_scale: str = "75",
    lang: str = "es-419",
    ps5_hz: int = 120,
    frame_gen: str = "fsr3",
    fps_limit: str | int = 60,
    art_dir: Path | None = None,
    obj_cache_dir: Path | None = None,
    eboot_only: bool = False,
) -> Path:
    t0 = time.time()
    work_dir.mkdir(parents=True, exist_ok=True)
    title_out = out_root / TITLE_ID
    data_out = out_root / "data_totk_ps5"
    title_out.mkdir(parents=True, exist_ok=True)
    data_out.mkdir(parents=True, exist_ok=True)

    _require_valid_sdk(paths)
    ver_tag, ver_num, patch_txt, hashes = detect_totk_version(paths, exefs_dir)
    if eboot_only:
        if romfs_dir is not None and not ((romfs_dir / "romfs.bin").is_file() and (romfs_dir / "index.json").is_file()):
            packed_cand = work_dir / "romfs_packed"
            romfs_dir = packed_cand if (packed_cand / "romfs.bin").is_file() and (packed_cand / "index.json").is_file() else None
    elif romfs_dir is not None:
        romfs_dir = ensure_packed_romfs(romfs_dir, work_dir)

    romfs_sha = ""
    if romfs_dir is not None and (romfs_dir / "index.json").is_file():
        try:
            romfs_sha = json.loads((romfs_dir / "index.json").read_text(encoding="utf-8")).get("romfs_sha256", "")
        except Exception:
            romfs_sha = ""

    eboot_bin = title_out / "eboot.bin"
    stamp_path = work_dir / ".eboot_stamp.json"
    expected_stamp = {
        "ver_tag": ver_tag,
        "main_sha256": hashes.get("main", ""),
        "runtime_lib_size": runtime_lib.stat().st_size,
        "romfs_sha256": romfs_sha,
    }
    reuse_eboot = False
    if eboot_bin.is_file() and eboot_bin.stat().st_size > 100 * 1024 * 1024:
        if stamp_path.is_file():
            try:
                reuse_eboot = json.loads(stamp_path.read_text(encoding="utf-8")) == expected_stamp
            except Exception:
                reuse_eboot = False
        elif (work_dir / "romfs-index.bin").is_file() and (gen_dir / "layout.json").is_file():
            reuse_eboot = True

    if reuse_eboot:
        print(f"[ps5-totk] Reusing verified signed eboot.bin ({eboot_bin.stat().st_size / (1024*1024):.2f} MiB) — skipping 429-object recompile")
        idx_bin = work_dir / "romfs-index.bin"
        if not idx_bin.is_file():
            idx_bin = write_romfs_config(paths, romfs_dir, work_dir)
    else:
        # Step 1: Lift ExeFS if not already lifted
        if not skip_lift or not (gen_dir / "layout.json").is_file():
            lift_cmd = [
                str(paths.python_bin),
                "-u",
                str(paths.recomp_dir / "gen.py"),
                "--exefs",
                str(exefs_dir),
                "--out",
                str(gen_dir),
                "--jobs",
                str(jobs),
            ]
            if patch_txt and patch_txt.is_file():
                lift_cmd += ["--patches", str(patch_txt)]
            run_cmd(lift_cmd, f"lift ExeFS ({ver_tag}) -> {gen_dir}")

        # Step 2: Generate romfs_config.h + romfs-index.bin + modules.c
        idx_bin = write_romfs_config(paths, romfs_dir, work_dir)
        modules_c = work_dir / "modules.c"
        mod_names = write_modules_c(gen_dir, hashes, ver_num, modules_c)

        # Step 3: Write Ninja build for all lifted chunks + install-side runtime sources + modules.c
        info = json.loads((paths.kit / "kit.json").read_text(encoding="utf-8"))
        place = lambda s: s.replace("{kit}", str(paths.kit))
        target_flags = [place(f) for f in info["target_flags"]]

        common_flags = target_flags + [
            "-march=znver2",
            "-mcx16",
            "-fno-omit-frame-pointer",
            "-fno-strict-aliasing",
            "-fno-builtin-memcmp",
            "-fno-builtin-bcmp",
            "-DRT_CPU_LEVEL=3",
            "-Dpreserve_most=noinline",
            "-Dpreserve_all=noinline",
            "-Dvk_sync_finish=totk_vk_sync_finish",
            "-ffunction-sections",
            "-fdata-sections",
            "-I",
            str(paths.compat_inc),
            "-I",
            str(paths.runtime_dir),
            "-I",
            str(gen_dir),
            "-I",
            str(work_dir),
            "-I",
            str(paths.vma_inc),
            "-isystem",
            str(paths.vk_inc),
        ]

        gen_flags = common_flags + [
            "-O2",
            "-DRT_FPFORM",
            "-DRT_FPNATIVE",
            "-ffp-contract=off",
            "-g0",
            "-Wno-everything",
            "-fvisibility=hidden",
            "-mllvm",
            "-rotation-max-header-size=0",
            "-mllvm",
            "-capture-tracking-max-uses-to-explore=5000",
        ]
        gen_hot_flags = [("-O3" if f == "-O2" else f) for f in gen_flags]
        rt_flags = common_flags + ["-O3", "-DNDEBUG", "-Wno-unused-function", "-Wno-unused-variable"]

        hot_chunks, hot_syms = score_hot_chunks(gen_dir, mod_names)
        hot_order = work_dir / "hot_order.txt"
        hot_order.write_text("\n".join(hot_syms) + "\n", encoding="utf-8")
        print(f"[ps5-totk] Hot-chunk profile: {len(hot_chunks)} -O3 chunks, {len(hot_syms)} ordered symbols -> {hot_order.name}")

        # Golden Rule §12c: reclaim Python buffers after codegen/scoring, then size clang jobs from live MemAvailable.
        gc.collect()
        avail_mib = _read_mem_available_mib()
        compile_jobs = cap_compile_jobs_for_memory(jobs, budget_mib=768, reserve_mib=1024)
        if compile_jobs != max(1, int(jobs)):
            print(
                f"[ps5-totk] Memory-aware compile jobs: {compile_jobs} "
                f"(requested={jobs}, MemAvailable={avail_mib} MiB, budget=768 MiB/worker)"
            )

        obj_root = work_dir / "obj"
        env_obj_cache = os.environ.get("TOTK_OBJ_CACHE_DIR", "").strip()
        cache_dir = obj_cache_dir or (Path(env_obj_cache).expanduser().resolve() if env_obj_cache else None)
        cc_cached_script = paths.project_root / "scripts" / "cc_gen_cached.py"
        use_obj_cache = cache_dir is not None and cc_cached_script.is_file()
        if use_obj_cache:
            assert cache_dir is not None
            cache_dir.mkdir(parents=True, exist_ok=True)
            if obj_root.is_symlink():
                if obj_root.resolve() != cache_dir:
                    obj_root.unlink()
                    obj_root.symlink_to(cache_dir)
            elif not obj_root.exists():
                obj_root.symlink_to(cache_dir)
            cc_prefix = (
                f"{cmd_quote(paths.python_bin.as_posix())} {cmd_quote(cc_cached_script.as_posix())} "
                f"--root {cmd_quote(work_dir.as_posix())} --root {cmd_quote(paths.project_root.as_posix())} -- "
            )
            cc_gen_cmd = f"  command = {cc_prefix}$cc $genflags -MD -MF $out.d -c $in -o $out"
            cc_gen_hot_cmd = f"  command = {cc_prefix}$cc $genhotflags -MD -MF $out.d -c $in -o $out"
            restat_line = ["  restat = 1"]
        else:
            cc_gen_cmd = "  command = $cc $genflags -MD -MF $out.d -c $in -o $out"
            cc_gen_hot_cmd = "  command = $cc $genhotflags -MD -MF $out.d -c $in -o $out"
            restat_line = []

        ninja_lines = [
            "ninja_required_version = 1.10",
            f"cc = {cmd_quote(paths.clang.as_posix())}",
            f"genflags = {' '.join(cmd_quote(f) for f in gen_flags)}",
            f"genhotflags = {' '.join(cmd_quote(f) for f in gen_hot_flags)}",
            f"rtflags = {' '.join(cmd_quote(f) for f in rt_flags)}",
            "",
            "pool gen",
            f"  depth = {compile_jobs}",
            "",
            "rule cc_gen",
            cc_gen_cmd,
            *restat_line,
            "  deps = gcc",
            "  depfile = $out.d",
            "  description = CC_GEN $out",
            "",
            "rule cc_gen_hot",
            cc_gen_hot_cmd,
            *restat_line,
            "  deps = gcc",
            "  depfile = $out.d",
            "  description = CC_GEN_HOT $out",
            "",
            "rule cc_rt",
            "  command = $cc $rtflags -MD -MF $out.d -c $in -o $out",
            "  deps = gcc",
            "  depfile = $out.d",
            "  description = CC_RT $out",
            "",
        ]

        compiled_objs: list[Path] = []

        # Golden Rule §12c: schedule heaviest (-O3 / largest byte size) chunks first (LPT) to avoid long-tail compiles.
        lifted_items = [(mod, src) for mod in mod_names for src in chunk_files(gen_dir, mod)]
        for mod, src in order_chunks_lpt(lifted_items, hot_chunks):
            obj = obj_root / mod / f"{src.stem}.o"
            obj.parent.mkdir(parents=True, exist_ok=True)
            compiled_objs.append(obj)
            rule = "cc_gen_hot" if src in hot_chunks else "cc_gen"
            ninja_lines += [
                f"build {ninja_esc(obj)}: {rule} {ninja_esc(src)}",
                "  pool = gen",
            ]

        install_srcs = [prepare_ps5_install_src(paths.runtime_dir / name, work_dir) for name in sorted(INSTALL_SIDE)] + [
            modules_c
        ]
        for src in install_srcs:
            obj = obj_root / "install" / f"{src.stem}.o"
            obj.parent.mkdir(parents=True, exist_ok=True)
            compiled_objs.append(obj)
            ninja_lines.append(f"build {ninja_esc(obj)}: cc_rt {ninja_esc(src)}")

        ninja_path = work_dir / "build.ninja"
        ninja_path.write_text("\n".join(ninja_lines) + "\n", encoding="utf-8")

        bundled_ninja = paths.python_bin.parent / "ninja"
        ninja_bin = str(bundled_ninja) if bundled_ninja.is_file() else (shutil.which("ninja") or "ninja")
        print(f"[ps5-totk] Compiling {len(compiled_objs)} PS5 objects with {ninja_bin} -j {compile_jobs}...")
        t_cc = time.time()
        res = subprocess.run([ninja_bin, "-f", str(ninja_path), "-j", str(compile_jobs)], cwd=str(work_dir))
        if res.returncode != 0:
            raise RuntimeError(f"ninja compile failed with exit code {res.returncode}")
        print(f"[ps5-totk] Compiled {len(compiled_objs)} objects in {time.time() - t_cc:.1f}s")

        # Step 4: Link with ld.lld against libtotkrt_ps5.a + RADV + PS5 SDK
        local_map = work_dir / "local.map"
        local_map.write_text(
            "{\n"
            "    local:\n"
            "        fork;\n"
            "        isatty;\n"
            "        memcmp;\n"
            "        bcmp;\n"
            "        __wrap_clock_gettime;\n"
            "        __wrap_linear_context_with_opts;\n"
            "        __wrap_ps5_heap_*;\n"
            "};\n",
            encoding="utf-8",
        )

        lk = info["link"]
        sdk_lib = paths.kit / "sdk" / "target" / "lib"
        stubs = [str(paths.kit / "lib" / "stubs" / n) for n in ("libSceAgc.so", "libSceAgcDriver.so")]
        elf = work_dir / "totk_ps5_pie.elf"
        link_map = work_dir / "totk_ps5.map"

        totk_ld = paths.ps5_src_root / "ps5" / "ps5-totk.ld"
        if not totk_ld.is_file():
            totk_ld = paths.project_root / "ps5" / "ps5-totk.ld"
        script_args = ["-T", str(totk_ld)] if totk_ld.is_file() else [place(a) for a in lk["script"]]

        link_args = (
            [
                "-m",
                "elf_x86_64",
                "-pie",
                "--eh-frame-hdr",
                "-z",
                "max-page-size=0x4000",
                "-mllvm",
                "-emulated-tls",
            ]
            + script_args
            + PS5_LOWLEVEL_WRAP_FLAGS
            + [place(a) for a in lk["flags"]]
            + [
                "--version-script",
                str(paths.kit / "link" / "native" / "app-symbols.map"),
                "--version-script",
                str(local_map),
                "--exclude-libs=ALL",
                "--gc-sections",
                f"--symbol-ordering-file={hot_order}",
                "--no-warn-symbol-ordering",
                "-e",
                "_start",
                f"-Map={link_map}",
                "-o",
                str(elf),
                str(paths.kit / "obj" / "app_crt.o"),
            ]
            + [str(o) for o in compiled_objs]
            + [
                "--whole-archive",
                str(runtime_lib),
                "--no-whole-archive",
                str(paths.kit / "lib" / "libzstd.a"),
                str(paths.kit / "lib" / "libavcodec.a"),
                str(paths.kit / "lib" / "libdav1d.a"),
                str(paths.kit / "lib" / "libavutil.a"),
            ]
            + stubs
            + [place(a) for a in lk["inputs"]]
            + ["--as-needed"]
            + sorted(str(sdk_lib / f) for f in os.listdir(sdk_lib) if f.endswith(".so"))
            + ["--hash-style=gnu"]
        )

        rsp = work_dir / "link.rsp"
        t_lk = time.time()
        run_cmd([str(paths.lld), write_rsp(rsp, link_args)], "ld.lld link full TOTK PS5 binary")

        exported = set((paths.kit / "link" / "exported.txt").read_text(encoding="utf-8").split())

        def undefined(kinds: tuple[str, ...]) -> list[str]:
            out = run_cmd([str(paths.nm), "-D", "--undefined-only", str(elf)], "inspect dynamic imports").stdout
            syms: set[str] = set()
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0] in kinds:
                    syms.add(parts[1].split("@")[0])
            return sorted(syms)

        weak_unexported = [s for s in undefined(("w", "v")) if s not in exported]
        if weak_unexported:
            run_cmd(
                [str(paths.lld), write_rsp(rsp, link_args + [f"--defsym={s}=0" for s in weak_unexported])],
                f"re-link resolving {len(weak_unexported)} unexported weak symbols",
            )

        unresolved = [s for s in undefined(("U",)) if s not in exported]
        if unresolved:
            raise RuntimeError(f"Unexported PS5 dynamic imports ({len(unresolved)}): {', '.join(unresolved[:20])}")

        print(f"[ps5-totk] Linked {elf.stat().st_size / (1024*1024):.1f} MiB ELF in {time.time() - t_lk:.1f}s")

        # Step 5: ps5-native-tool link + FSELF sign
        eboot_elf = work_dir / "eboot.elf.new"
        eboot_bin = title_out / "eboot.bin"
        run_cmd(
            [
                str(paths.native_tool),
                "link",
                "--in",
                str(elf),
                "--out",
                str(eboot_elf),
                "--stub-dir",
                str(sdk_lib),
                "--stub",
                str(paths.kit / "lib" / "stubs" / "libSceAgc.so"),
                "--stub",
                str(paths.kit / "lib" / "stubs" / "libSceAgcDriver.so"),
                "--module-sdk",
                "0x02000009",
                "--companion-sdk",
                "0x08050001",
                "--file-name",
                "eboot.elf",
            ],
            "ps5-native-tool link",
        )
        run_cmd(
            [
                str(paths.native_tool),
                "self",
                "--sign",
                "--in",
                str(eboot_elf),
                "--out",
                str(eboot_bin),
                "--magic",
                "0x1D3D154F",
            ],
            "ps5-native-tool self --sign",
        )
        insp = run_cmd([str(paths.native_tool), "self", "--inspect", "--file", str(eboot_bin)], "verify FSELF integrity")
        print(insp.stdout.strip())
        stamp_path.write_text(json.dumps(expected_stamp, indent=2) + "\n", encoding="utf-8")

    # Step 6: Package sce_sys (PS5 cover + icon + param.json, with optional --art-dir override) & sce_module/libc.prx
    sce_mod_out = title_out / "sce_module"
    sce_sys_out = title_out / "sce_sys"
    sce_mod_out.mkdir(parents=True, exist_ok=True)
    _copy_file_safe(paths.kit / "title" / "sce_module" / "libc.prx", sce_mod_out / "libc.prx")
    stage_ps5_sce_sys(paths, sce_sys_out, art_dir=art_dir)

    # Step 7: Stage /data/totk-ps5/ payload (skipped when --eboot-only for fast eboot.bin updates)
    xlate_id = DEFAULT_PS5_XLATE_ID
    for cand_id in (
        paths.project_root / "kit_bundle" / "linux-tools" / "totk_xlate.id",
        paths.project_root / "build" / "xlate_mvprev" / "totk_xlate.id",
    ):
        if cand_id.is_file():
            val = cand_id.read_text(encoding="utf-8").strip()
            if val:
                xlate_id = val
                break
    if not eboot_only:
        stage_game_payload(exefs_dir, romfs_dir, data_out)
        if idx_bin and idx_bin.is_file():
            _copy_file_safe(idx_bin, data_out / "romfs-index.bin")

        if build_prompts:
            generate_ps5_prompts(paths, ver_tag, romfs_dir, data_out)

        if pretranslate_shaders or (shader_src_dir and shader_src_dir.is_dir()):
            xlate_id = pretranslate_ps5_shaders(
                paths,
                ver_tag,
                romfs_dir,
                data_out,
                work_dir,
                exefs_dir=exefs_dir,
                shader_src_dir=shader_src_dir,
                shader_list_path=shader_list_path,
                jobs=jobs,
            )

        stage_ps5_mods(mods, data_out)

    write_ps5_totk_ini(
        data_out,
        xlate_id=xlate_id,
        output_res=output_res,
        render_scale=render_scale,
        lang=lang,
        ps5_hz=ps5_hz,
        frame_gen=frame_gen,
        fps_limit=fps_limit,
    )
    (out_root / "PS5_LAYOUT.txt").write_text(PS5_LAYOUT_TEXT, encoding="utf-8")

    print(
        f"[ok] BUILT FULL TOTK PS5 TITLE ({TITLE_ID}) in {time.time() - t0:.1f}s -> "
        f"{eboot_bin} ({eboot_bin.stat().st_size / (1024*1024):.2f} MiB)"
    )
    return eboot_bin
