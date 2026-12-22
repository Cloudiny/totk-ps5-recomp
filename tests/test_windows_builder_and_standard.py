"""Unit tests for Golden Rule / template alignment: Windows Builder, Cancel, Progress & AppDir Hygiene."""

from __future__ import annotations

import os
import re
import zipfile
from pathlib import Path
import pytest

from builder import APP_NAME, ENV_PREFIX, PORT_SLUG, TITLE_ID, __version__, bundled_sdk
from builder.build_cancel import CancelRequest
from builder.progress_detail import detail_from_message
from scripts import make_appimage, make_windows_builder, prepare_private_wsl_image


def test_port_config_metadata_exports() -> None:
    assert PORT_SLUG == "totk"
    assert APP_NAME == "PS5TotkBuilder"
    assert TITLE_ID == "PPSA99199"
    assert ENV_PREFIX == "TOTK"
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)
    assert make_appimage.OUT_APPIMAGE.name == f"PS5TotkBuilder-v{__version__}-linux-x64.AppImage"
    assert make_windows_builder.DEFAULT_OUTPUT.name == f"PS5TotkBuilder-v{__version__}-windows-x64.zip"


def test_cancel_request_lifecycle(tmp_path: Path) -> None:
    req = CancelRequest()
    assert not req.requested()
    marker = tmp_path / "cancel.flag"
    req.bind(marker)
    assert req.request("keep") is True
    assert req.request("discard") is False
    assert req.requested() is True
    assert marker.read_text(encoding="ascii") == "keep"
    assert req.finish_build() is False

    req2 = CancelRequest()
    assert req2.finish_build() is True
    assert req2.request("discard") is False


def test_progress_detail_parses_totk_lines_without_fake_percentages() -> None:
    assert detail_from_message("[42/429] CC_GEN_HOT /tmp/main_0001.o") == (
        42,
        429,
        "Compiling PS5 objects (42/429)",
    )
    assert detail_from_message("  [romfs-pack] 50,000/304,243 files ( 16.4%)") == (
        50000,
        304243,
        "Packing RomFS (50,000/304,243 files)",
    )
    assert detail_from_message("gfx_shader: prepare: 18616 of 79171 pairs, 16185 translated, 10092 ms") == (
        18616,
        79171,
        "Translating PS5 shaders (18,616/79,171)",
    )
    assert detail_from_message("  [upload] shader-cache.pack:  20% (561.5/2805.9 MiB, 81.4 MiB/s)") == (
        20,
        100,
        "FTP upload shader-cache.pack (20%)",
    )
    assert detail_from_message("[detail] 10/20 Custom phase") == (10, 20, "Custom phase")
    # Indeterminate phases must report total == 0
    assert detail_from_message("[ps5-totk] lift ExeFS (v143) -> /tmp/gen") == (0, 0, "Lifting ExeFS to C")
    assert detail_from_message("ordinary info log line") is None


def test_appdir_hygiene_rejects_forbidden_files(tmp_path: Path) -> None:
    clean = tmp_path / "clean"
    (clean / "builder").mkdir(parents=True)
    (clean / "builder" / "cli.py").write_text("# ok\n", encoding="utf-8")
    make_appimage.assert_appdir_clean(clean, check_pycache=True)

    dirty_key = tmp_path / "dirty_key"
    dirty_key.mkdir()
    (dirty_key / "prod.keys").write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="forbidden filename"):
        make_appimage.assert_appdir_clean(dirty_key)

    dirty_romfs = tmp_path / "dirty_romfs"
    (dirty_romfs / "romfs").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="forbidden dir"):
        make_appimage.assert_appdir_clean(dirty_romfs)


def test_windows_runtime_lock_and_wsl_parameterization() -> None:
    lines = [
        line.strip()
        for line in make_windows_builder.LOCK.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(lines) >= 6
    for line in lines:
        digest, url = line.split()
        assert re.fullmatch(r"[0-9a-f]{64}", digest)
        assert url.startswith("https://")

    setup = prepare_private_wsl_image.build_factory_setup("totk")
    assert "totk-builder-factory-v1" in setup
    assert "totk-builder-image-v2" in setup
    assert "default=totk" in setup


def test_make_windows_builder_cli_validation_and_synthetic_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blob = make_windows_builder.version_resource(0x0409, {"LegalCopyright": "MIT"})
    assert APP_NAME.encode("utf-16-le") in blob
    assert "VS_VERSION_INFO".encode("utf-16-le") in blob

    with pytest.raises(SystemExit):
        make_windows_builder.main(["--rootfs", "/tmp/only-rootfs.tar"])

    assert "Cloudiny/ps5-kit" in bundled_sdk.default_sdk_url()

    cache = tmp_path / "cache"
    cache.mkdir()
    out_zip = tmp_path / "out" / f"{APP_NAME}-test-windows-x64.zip"
    lock_entries = []
    for idx, line in enumerate(make_windows_builder.LOCK.read_text(encoding="utf-8").splitlines()):
        if not line.strip() or line.strip().startswith("#"):
            continue
        _, url = line.split()
        fname = url.rsplit("/", 1)[-1]
        zpath = cache / fname
        with zipfile.ZipFile(zpath, "w") as zf:
            if fname.startswith("distlib-"):
                zf.writestr("distlib/w64.exe", b"MZ-SYNTHETIC-STUB")
                zf.writestr("distlib-0.4.4.dist-info/licenses/LICENSE.txt", b"PSF License\n")
            else:
                zf.writestr(f"stub_{idx}.txt", b"ok\n")
        lock_entries.append((make_appimage._file_sha256(zpath), url))

    fake_lock = tmp_path / "windows_runtime.lock"
    fake_lock.write_text("\n".join(f"{d} {u}" for d, u in lock_entries) + "\n", encoding="utf-8")
    monkeypatch.setattr(make_windows_builder, "LOCK", fake_lock)
    monkeypatch.setattr(
        make_windows_builder,
        "brand_launcher",
        lambda stub, _icon, launcher: launcher.write_bytes(stub),
    )

    result = make_windows_builder.build(cache, out_zip)
    assert result == out_zip and out_zip.is_file()
    sha_file = Path(f"{out_zip}.sha256")
    assert sha_file.is_file()
    assert sha_file.read_text(encoding="ascii").startswith(make_appimage._file_sha256(out_zip))

    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
    assert f"{APP_NAME}/{APP_NAME}.exe" in names
    assert f"{APP_NAME}/RUNTIME-NOTICES.txt" in names
    assert f"{APP_NAME}/distlib-LICENSE.txt" in names
    assert f"{APP_NAME}/runtime/python314._pth" in names
    assert f"{APP_NAME}/project/port_config.json" in names
    assert f"{APP_NAME}/project/builder/gui.py" in names
    assert f"{APP_NAME}/project/builder/gamebanana.py" in names
    assert f"{APP_NAME}/project/builder/wsl_backend.py" in names
    assert f"{APP_NAME}/project/builder/wsl_entry.py" in names
    assert f"{APP_NAME}/project/builder/wsl_supervisor.py" in names
    assert f"{APP_NAME}/project/kit_bundle/libtotkrt_ps5.a" in names
    assert f"{APP_NAME}/project/kit_bundle/linux-tools/totk_xlate" in names
    assert f"{APP_NAME}/project/kit_bundle/linux-tools/prep_mvprev" in names


def test_gui_busy_locking_and_progress_detail_offscreen(monkeypatch: pytest.MonkeyPatch) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtWidgets import QApplication
    import builder.gui as gui_mod

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(gui_mod.QTimer, "singleShot", lambda *_a, **_kw: None)
    win = gui_mod.PS5TotkWindow()
    assert hasattr(gui_mod, "main")
    win._set_busy(True, "Building")
    assert not win.stack.isEnabled()
    assert not win.btn_build.isEnabled()
    assert win.btn_cancel.isEnabled()
    win._on_cmd_line("[100/429] CC_GEN /tmp/main_0001.o\n")
    assert win.pbar.maximum() == 429
    assert win.pbar.value() == 100
    assert "100/429" in win.lbl_progress_detail.text()
    win._set_busy(False)
    assert win.stack.isEnabled()
    assert win.btn_build.isEnabled()
    assert not win.btn_cancel.isEnabled()
    win.close()
    app.processEvents()


def test_no_undefined_names_in_builder_and_scripts() -> None:
    import ast
    import builtins

    allowed = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__", "__spec__", "__all__"}
    root = Path(__file__).resolve().parent.parent
    errors: list[str] = []
    for sub in ("builder", "scripts"):
        for py in sorted((root / sub).glob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            defined = set(allowed)
            annotations: set[ast.AST] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defined.add(node.name)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if node.returns:
                            annotations.update(ast.walk(node.returns))
                        for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                            defined.add(a.arg)
                            if a.annotation:
                                annotations.update(ast.walk(a.annotation))
                        if node.args.vararg:
                            defined.add(node.args.vararg.arg)
                            if node.args.vararg.annotation:
                                annotations.update(ast.walk(node.args.vararg.annotation))
                        if node.args.kwarg:
                            defined.add(node.args.kwarg.arg)
                            if node.args.kwarg.annotation:
                                annotations.update(ast.walk(node.args.kwarg.annotation))
                elif isinstance(node, ast.AnnAssign) and node.annotation:
                    annotations.update(ast.walk(node.annotation))
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        defined.add(alias.asname or alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        defined.add(alias.asname or alias.name)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    defined.add(node.id)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    defined.add(node.name)
                elif isinstance(node, ast.arg):
                    defined.add(node.arg)
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node not in annotations:
                    if node.id not in defined:
                        errors.append(f"{py.relative_to(root)}:{node.lineno}: undefined name '{node.id}'")
    assert not errors, "Undefined names detected:\n" + "\n".join(errors)


def test_command_worker_runs_subprocess_cleanly() -> None:
    import sys

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtWidgets import QApplication
    import builder.gui as gui_mod

    app = QApplication.instance() or QApplication([])
    lines: list[str] = []
    rcs: list[int] = []
    worker = gui_mod.CommandWorker([sys.executable, "-c", "print('hello-worker')"])
    worker.line.connect(lines.append)
    worker.finished_rc.connect(rcs.append)
    worker.start()
    assert worker.wait(5000)
    app.processEvents()
    assert rcs == [0]
    assert any("hello-worker" in ln for ln in lines)


def test_wsl_cli_routing_and_path_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    from builder.wsl_backend import should_route_cli_via_wsl
    from builder.wsl_entry import convert_cli_args, convert_win_to_wsl
    from builder.gui import _extract_builder_cli_args

    assert should_route_cli_via_wsl(["--check"]) is True
    assert should_route_cli_via_wsl(["--out", "C:\\out", "--exefs", "C:\\exefs"]) is True
    assert should_route_cli_via_wsl(["--out", "C:\\out", "--download-shaders"]) is True
    assert should_route_cli_via_wsl(["--out", "C:\\out", "--download-shaders", "--deploy-shaders-only"]) is True
    assert should_route_cli_via_wsl(["--out", "C:\\out", "--deploy-only", "--deploy-ftp", "192.168.1.2"]) is False
    assert should_route_cli_via_wsl(["--out", "C:\\out", "--deploy-shaders-only", "--deploy-ftp", "192.168.1.2"]) is False
    assert should_route_cli_via_wsl(["--show-layout"]) is False

    assert _extract_builder_cli_args(["python.exe", "-P", "-u", "-m", "builder.cli", "--check"]) == ["--check"]
    assert _extract_builder_cli_args(["python.exe", "-c", "print(1)"]) is None

    converted = convert_cli_args(
        ["--out", r"C:\Users\me\Out", r"--exefs=D:\Dump\exefs", "--lang", "en-US"],
        convert_fn=lambda p: "/mnt/" + p[0].lower() + p[2:].replace("\\", "/"),
    )
    assert converted == ["--out", "/mnt/c/Users/me/Out", "--exefs=/mnt/d/Dump/exefs", "--lang", "en-US"]

    monkeypatch.setenv("WSL_DISTRO_NAME", "PS5TotkBuilder-v2")
    assert convert_win_to_wsl(r"\\wsl$\PS5TotkBuilder-v2\home\totk\out") == "/home/totk/out"
    with pytest.raises(ValueError, match="active WSL distribution"):
        convert_win_to_wsl(r"\\wsl$\Ubuntu\home\user\out")


def test_chinese_language_and_drvfs_safe_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    from builder.pipeline import write_ps5_totk_ini
    from builder.shaders import _copy_file_safe

    ini = write_ps5_totk_ini(tmp_path, lang="zh-Hans")
    txt = ini.read_text(encoding="utf-8")
    assert "lang = zh-Hans" in txt
    assert "menu_lang = zh-Hans" in txt
    assert "shared_fonts = /data/totk-ps5/shared-fonts" in txt

    src = tmp_path / "src.bin"
    dst = tmp_path / "dst.bin"
    src.write_bytes(b"shader-pack-bytes")
    monkeypatch.setattr(shutil, "copystat", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError(1, "EPERM")))
    _copy_file_safe(src, dst)
    assert dst.read_bytes() == b"shader-pack-bytes"


def test_exefs_fail_fast_zstd_streaming_and_rootfs_marker_guard(tmp_path: Path) -> None:
    import tarfile
    from builder.compat_compression_zstd import ZstdCompressor, ZstdDecompressor
    from builder.pipeline import default_kit_paths, detect_totk_version
    from scripts import make_appimage, make_windows_builder

    # 1. Fail-fast on unknown/modified exefs/main BEFORE packing 19 GiB RomFS (#11)
    bad_exefs = tmp_path / "bad_exefs"
    bad_exefs.mkdir()
    (bad_exefs / "main").write_bytes(b"NOT_A_VALID_TOTK_MAIN")
    with pytest.raises(ValueError, match="Unsupported or modified TOTK ExeFS binary"):
        detect_totk_version(default_kit_paths(), bad_exefs)

    # 2. Golden Rule §18.7: PEP 784 streaming ZstdCompressor + ZstdDecompressor
    comp = ZstdCompressor(level=3)
    raw = b"totk-ps5-streaming-zstd-" * 64
    framed = comp.compress(raw) + comp.flush()
    dec = ZstdDecompressor()
    assert dec.decompress(framed) == raw
    assert dec.eof is True
    with pytest.raises(EOFError):
        dec.decompress(b"")

    # 3. Golden Rule §18.9: Rootfs marker guard rejects wrong-port rootfs
    wrong_tar = tmp_path / "wrong-rootfs.tar"
    marker_file = tmp_path / "other-marker"
    marker_file.write_text("other-builder-image-v2\n", encoding="ascii")
    with tarfile.open(wrong_tar, "w") as tf:
        tf.add(marker_file, arcname="etc/other-builder-image")
    sha_file = tmp_path / "wrong-rootfs.tar.sha256"
    sha_file.write_text(f"{make_appimage._file_sha256(wrong_tar)}  wrong-rootfs.tar\n", encoding="ascii")
    manifest = tmp_path / "packages.txt"
    manifest.write_text("python3\n", encoding="ascii")
    with pytest.raises(ValueError, match="Private WSL rootfs marker mismatch"):
        make_windows_builder.build(
            tmp_path / "cache",
            tmp_path / "out.zip",
            rootfs=wrong_tar,
            rootfs_sha256=sha_file,
            package_manifest=manifest,
        )


def test_v0_1_14_headless_port_contract_and_wsl_entry(tmp_path: Path, monkeypatch) -> None:
    """Verify v0.1.14 headless Port Contract, --eboot-only CLI flag, and PS5RecompHub wsl_entry compatibility."""
    from builder import PORT_CONFIG, __version__, cli, wsl_entry
    from scripts import make_appimage

    assert __version__ == "0.1.15"
    assert PORT_CONFIG["has_gui"] is False
    assert PORT_CONFIG["headless"] is True
    assert PORT_CONFIG["supports_framegen"] is True
    assert PORT_CONFIG["supports_fps_hud"] is True
    assert PORT_CONFIG["supports_mods"] is True
    assert PORT_CONFIG["gamebanana_game_id"] == 7617
    assert PORT_CONFIG["default_res"] == "2560x1440"
    assert PORT_CONFIG["default_fps_cap"] == 60
    assert PORT_CONFIG["default_framegen"] == "fsr3"
    assert PORT_CONFIG["default_fps_hud"] is True
    assert PORT_CONFIG["default_hud_pos"] == "top_right"

    # Headless AppImage must not bundle PyQt6
    assert not any(p.lower().startswith("pyqt6") for p in make_appimage.BUNDLED_PACKAGES)

    # --eboot-only CLI flag is accepted
    parsed = cli.build_arg_parser().parse_args(["--exefs", "/tmp/exefs", "--eboot-only"])
    assert parsed.eboot_only is True

    # Already-Linux paths short-circuit without calling wslpath
    def _boom(_p: str) -> str:
        raise AssertionError("wslpath should not be called for already-Linux paths")

    assert wsl_entry.convert_win_to_wsl("/home/ps5builder/out", wslpath_fn=_boom) == "/home/ps5builder/out"

    # Dynamic PS5_UNIVERSAL_WSL_MARKER_PATH / PS5_UNIVERSAL_WSL_MARKER support
    custom_marker = tmp_path / "ps5recomp-hub-v2"
    custom_marker.write_text("ps5recomp-hub-v2\n", encoding="ascii")
    monkeypatch.setenv("PS5_UNIVERSAL_WSL_MARKER_PATH", str(custom_marker))
    monkeypatch.setenv("PS5_UNIVERSAL_WSL_MARKER", "ps5recomp-hub-v2")
    monkeypatch.setenv("PS5_UNIVERSAL_WSL_USER", "ps5builder")
    monkeypatch.setenv("PS5_UNIVERSAL_SDK_DIR", str(tmp_path / "sdk"))
    (tmp_path / "sdk" / "kit").mkdir(parents=True)
    (tmp_path / "sdk" / "kit" / "kit.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(wsl_entry.platform, "release", lambda: "5.15.167.4-microsoft-standard-WSL2")
    monkeypatch.setattr(wsl_entry.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(wsl_entry.shutil, "which", lambda _name: "/usr/bin/true")
    called: list[list[str]] = []
    monkeypatch.setattr(cli, "main", lambda args: (called.append(list(args)) or 0))

    rc = wsl_entry.dispatch(["--out", "/home/ps5builder/out", "--eboot-only"])
    assert rc == 0
    assert called == [["--out", "/home/ps5builder/out", "--eboot-only"]]


def test_rule_12c_mem_available_jobs_and_lpt_chunk_ordering(tmp_path: Path) -> None:
    """Verify Golden Rule §12c: MemAvailable job capping and LPT (largest/-O3 first) chunk ordering."""
    from builder.pipeline import cap_compile_jobs_for_memory, order_chunks_lpt

    # 9.7 GiB WSL2 host (9932 MiB MemAvailable) -> (9932 - 1024) // 768 = 11 -> honors requested=6 or 8
    mem_9_7g = "MemTotal:       10170368 kB\nMemAvailable:   10170368 kB\n"
    assert cap_compile_jobs_for_memory(6, meminfo_text=mem_9_7g) == 6
    assert cap_compile_jobs_for_memory(8, meminfo_text=mem_9_7g) == 8

    # Tight 4 GiB MemAvailable -> (4096 - 1024) // 768 = 4 -> caps requested=8 down to 4
    mem_4g = "MemTotal:        8388608 kB\nMemAvailable:    4194304 kB\n"
    assert cap_compile_jobs_for_memory(8, meminfo_text=mem_4g) == 4

    # Ultra-low 1 GiB MemAvailable -> never drops below 1
    mem_1g = "MemTotal:        2097152 kB\nMemAvailable:    1048576 kB\n"
    assert cap_compile_jobs_for_memory(8, meminfo_text=mem_1g) == 1

    # LPT ordering: hot -O3 chunk (weighted 2x) and largest -O2 chunk scheduled before tiny chunks
    small = tmp_path / "main_0001.c"
    medium_hot = tmp_path / "main_0002.c"
    large_cold = tmp_path / "main_0003.c"
    small.write_bytes(b"a" * 100)
    medium_hot.write_bytes(b"b" * 600)  # weighted 1200
    large_cold.write_bytes(b"c" * 1000)  # weighted 1000

    ordered = order_chunks_lpt(
        [("main", small), ("main", large_cold), ("main", medium_hot)],
        hot_chunks={medium_hot},
    )
    assert [src for _mod, src in ordered] == [medium_hot, large_cold, small]


def test_nup_container_and_game_flag_resolution(tmp_path: Path) -> None:
    """Verify unencrypted .nup container unpacking (--nup / --decrypted-dump), caching, and case-insensitive ExeFS/RomFS."""
    import hashlib
    import struct
    from builder import cli, nup_unpack, wsl_entry
    from builder.pipeline import resolve_game_input

    assert "--nup" in wsl_entry.PATH_FLAGS
    assert "--decrypted-dump" in wsl_entry.PATH_FLAGS
    parsed = cli.build_arg_parser().parse_args(["--nup", "/tmp/totk.nup"])
    assert parsed.decrypted_dump == Path("/tmp/totk.nup")

    # 1. Case-insensitive nested ExeFS/ + RomFS/
    nested = tmp_path / "dump_root" / "0100F2C0115B6000"
    (nested / "ExeFS").mkdir(parents=True)
    (nested / "RomFS").mkdir(parents=True)
    (nested / "ExeFS" / "main").write_bytes(b"MAIN_BIN")
    ex_dir, rm_dir = resolve_game_input(tmp_path / "dump_root", tmp_path / "work1")
    assert ex_dir == (nested / "ExeFS").resolve()
    assert rm_dir == (nested / "RomFS").resolve()

    # 2. Synthetic valid NUP\x01 container with exefs/main + romfs/hello.txt
    main_bytes = b"TOTK_MAIN_DATA!!"  # 16 bytes
    rom_bytes = b"HELLO_ROMFS_DATA"   # 16 bytes
    pool = b"exefsromfsmainhello.txt"
    # dirs: 0=root(""), 1=exefs, 2=romfs; files: 0=main (child idx 3), 1=hello.txt (child idx 4)
    dir_count = 3
    file_count = 2
    children = struct.pack("<IIII", 1, 2, dir_count + 0, dir_count + 1)

    needed = nup_unpack.TOC_HEADER_SIZE + nup_unpack.PACKAGE_SIZE + dir_count * nup_unpack.DIR_SIZE + file_count * nup_unpack.FILE_SIZE
    pool_off = needed + len(children)
    toc_len = pool_off + len(pool)
    toc_off = nup_unpack.SUPER_SIZE
    blob_off = (toc_off + toc_len + 15) & ~15
    ext0_off = blob_off
    ext1_off = (ext0_off + len(main_bytes) + 15) & ~15
    file_size = ext1_off + len(rom_bytes)

    toc_hdr = struct.pack("<IIQQQQQ", nup_unpack.TOC_MAGIC, 1, dir_count, file_count, pool_off, len(pool), 0)
    pkg_rec = struct.pack("<QIIIIBBHIQI", 0x0100F2C0115B6000, 0, 1, 2, 0, 0, 0, 0, 0, 0, 0).ljust(nup_unpack.PACKAGE_SIZE, b"\x00")
    dir0 = struct.pack("<IIIIQ", 0, 0, 0, 2, 0)     # root -> children[0..1] (exefs, romfs)
    dir1 = struct.pack("<IIIIQ", 0, 5, 2, 1, 0)     # exefs -> children[2] (file 0: main)
    dir2 = struct.pack("<IIIIQ", 5, 5, 3, 1, 0)     # romfs -> children[3] (file 1: hello.txt)
    file0 = struct.pack("<IIQQQ32sBBH12s", 10, 4, len(main_bytes), ext0_off, len(main_bytes), hashlib.sha256(main_bytes).digest(), 0, 0, 0, b"\x00" * 12)
    file1 = struct.pack("<IIQQQ32sBBH12s", 14, 9, len(rom_bytes), ext1_off, len(rom_bytes), hashlib.sha256(rom_bytes).digest(), 0, 0, 0, b"\x00" * 12)
    toc = toc_hdr + pkg_rec + dir0 + dir1 + dir2 + file0 + file1 + children + pool
    assert len(toc) == toc_len

    sb = (
        b"NUP\x01"
        + struct.pack(
            "<HHQQ32sQQII",
            nup_unpack.SUPER_SIZE,
            1,
            toc_off,
            toc_len,
            hashlib.sha256(toc).digest(),
            blob_off,
            file_size,
            1,
            0,
        )
    ).ljust(nup_unpack.SUPER_SIZE, b"\x00")

    blob = b"\x00" * (blob_off - (toc_off + toc_len)) + main_bytes + b"\x00" * (ext1_off - (ext0_off + len(main_bytes))) + rom_bytes
    nup_path = tmp_path / "totk_v143.nup"
    nup_path.write_bytes(sb + toc + blob)
    assert nup_path.stat().st_size == file_size

    work2 = tmp_path / "work2"
    ex2, rm2 = resolve_game_input(nup_path, work2, eboot_only=False)
    assert (ex2 / "main").read_bytes() == main_bytes
    assert rm2 is not None
    assert (rm2 / "romfs.bin").read_bytes() == rom_bytes
    assert (rm2 / "index.json").is_file()

    # Cache hit on second call
    ex2_cached, rm2_cached = resolve_game_input(nup_path, work2, eboot_only=False)
    assert ex2_cached == ex2 and rm2_cached == rm2
