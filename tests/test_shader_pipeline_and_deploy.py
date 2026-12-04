"""TDD tests for MacNativeGames shader_list download, seed generation, and PS5 shader-only FTP deploy."""

from __future__ import annotations

import hashlib
import struct
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _make_fake_seed_programs(path: Path) -> tuple[str, str]:
    """Create a valid TOTKSPRG v1 file with 1 VS and 1 FS shader; return (vs_key, fs_key)."""
    buf = bytearray(b"TOTKSPRG" + struct.pack("<II", 1, 0))
    keys: list[str] = []
    for stage_id, seed_byte in ((0, 0x11), (4, 0x22)):
        control = bytearray(0x880)
        control[0:4] = b"\x34\x12\x76\x98"
        code = bytes([seed_byte]) * 64
        c1 = code[48:64]
        struct.pack_into("<II", control, 0x700, 48, len(code))
        h = hashlib.sha256(
            struct.pack("<I", stage_id)
            + bytes(control)
            + struct.pack("<Q", len(code))
            + code
            + struct.pack("<I", len(c1))
            + c1
        ).digest()
        key = hashlib.sha256(bytes(control) + code).hexdigest()
        keys.append(key)
        buf.extend(struct.pack("<III", stage_id, len(code), len(c1)) + h + bytes(control) + code + c1)
    path.write_bytes(bytes(buf))
    return keys[0], keys[1]


def test_extract_shader_list_history_recovers_dropped_v_rows(tmp_path: Path) -> None:
    from builder.shaders import MACNATIVEGAMES_LIST_PATH, extract_shader_list_history_from_repo

    repo = tmp_path / "mng"
    repo.mkdir()
    list_file = repo / MACNATIVEGAMES_LIST_PATH
    list_file.parent.mkdir(parents=True)

    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "PATH": "/usr/bin:/bin",
    }

    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=env)
    old_v = "V\t" + ("a" * 64) + '\t{"attr":{"0":"uint"}}\n'
    kept_v = "V\t" + ("b" * 64) + '\t{"tex":{"0":"2darray"}}\n'
    list_file.write_text(old_v + kept_v, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v1"], check=True, env=env)

    # Commit 2 prunes old_v and adds a warm S row
    warm_s = "S\t" + ("b" * 64) + "\t0\tt\n"
    list_file.write_text(kept_v + warm_s, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v2"], check=True, env=env)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/HEAD", head], check=True, env=env)

    combined = extract_shader_list_history_from_repo(repo)
    assert kept_v.strip() in combined.splitlines()
    assert old_v.strip() in combined.splitlines()
    assert warm_s.strip() in combined.splitlines()


def test_build_seed_answers_from_programs_includes_non_default_and_mvprev(tmp_path: Path) -> None:
    from builder.shaders import build_seed_answers_from_programs

    prog_bin = tmp_path / "seed-programs.bin"
    vs_key, fs_key = _make_fake_seed_programs(prog_bin)

    tsv = tmp_path / "shader_list.tsv"
    tsv.write_text(
        f'V\t{vs_key}\t{{"attr":{{"2":"uint"}},"tex":{{"0":"2d"}}}}\n'
        f'V\t{fs_key}\t{{"tex":{{"1":"2darray","3":"cube"}},"fout":{{"0":"sint"}}}}\n'
        f"S\t{vs_key}\t0\tt\n",
        encoding="utf-8",
    )

    out_ans = tmp_path / "seed-answers.bin"
    stats = build_seed_answers_from_programs(prog_bin, tsv, out_ans, add_mvprev=True)

    assert stats["programs"] == 2
    assert stats["matched_v_rows"] == 2
    assert stats["non_default_attr"] >= 1
    assert stats["non_default_tex"] >= 1
    assert stats["non_default_fout"] >= 1
    # 2 non-default + 2 default = 4 base+list, plus 2 mvprev VS copies (non-default VS + default VS) = 6
    assert stats["base_and_list"] == 4
    assert stats["mvprev_vs"] == 2
    assert stats["total_records"] == 6

    raw = out_ans.read_bytes()
    magic, ver, rsz = struct.unpack_from("<8sII", raw, 0)
    assert magic == b"TOTKSANS" and ver == 1 and rsz == 216
    assert len(raw) == 16 + 6 * 216

    # Check title priority=0 on the warm VS record and mvprev bit 0x80 on 2 records
    mv_flags = [raw[16 + i * 216 + 68 + 146] & 0x80 for i in range(6)]
    assert sum(1 for f in mv_flags if f) == 2
    prios = [raw[16 + i * 216 + 215] for i in range(6)]
    assert 0 in prios


def test_resolve_shader_list_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from builder.pipeline import KitPaths
    from builder.shaders import resolve_shader_list

    bundled_dir = tmp_path / "totk-src" / "tools" / "data"
    bundled_dir.mkdir(parents=True)
    bundled = bundled_dir / "shader_list.tsv"
    bundled.write_text("V\t" + ("0" * 64) + "\t{}\n", encoding="utf-8")

    cache_home = tmp_path / "xdg_cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    cached = cache_home / "ps5-totk-builder" / "shader_list.tsv"

    explicit = tmp_path / "custom.tsv"
    explicit.write_text("V\t" + ("1" * 64) + "\t{}\n", encoding="utf-8")

    paths = KitPaths(
        project_root=tmp_path,
        kit_root=tmp_path,
        totk_src_root=tmp_path / "totk-src",
        ps5_src_root=tmp_path,
        compat_inc=tmp_path,
        vk_inc=tmp_path,
        vma_inc=tmp_path,
        assets_sce_sys=tmp_path,
        python_bin=Path(sys.executable),
    )

    # 1) Without cache, resolves bundled
    assert resolve_shader_list(paths) == bundled
    # 2) With cache present, cache takes precedence over bundled
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_text("V\t" + ("2" * 64) + "\t{}\n", encoding="utf-8")
    assert resolve_shader_list(paths) == cached
    # 3) Explicit path takes precedence over cache
    assert resolve_shader_list(paths, explicit_list=explicit) == explicit


def test_deploy_shaders_to_ps5_uploads_only_shader_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import builder.deploy as deploy_mod

    data_dir = tmp_path / "data_totk_ps5"
    (data_dir / "shader-cache").mkdir(parents=True)
    (data_dir / "saves").mkdir(parents=True)
    (data_dir / "totk_xlate.id").write_text("7f4216ce\n", encoding="utf-8")
    (data_dir / "shader-prepared.bin").write_bytes(b"PREP" * 4)
    (data_dir / "shader-cache" / "shader-cache.pack").write_bytes(b"TKSPACK1" + b"\x00" * 16)
    (data_dir / "totk.ini").write_text("should_not_upload=1\n", encoding="utf-8")
    (data_dir / "saves" / "save.dat").write_bytes(b"SECRET_SAVE")

    uploaded: list[tuple[str, bool, bool]] = []
    mkdirs: list[str] = []

    class FakeDeployer:
        def __init__(self, host: str, port: int, log_fn=None) -> None:
            self.host = host
            self.port = port

        def mkdir_p(self, rdir: str) -> None:
            deploy_mod._assert_safe_remote(rdir)
            mkdirs.append(rdir)

        def chmod_777(self, rpath: str) -> None:
            pass

        def list_sizes(self, _rdir: str) -> dict[str, int]:
            return {}

        def upload_file(
            self,
            local_path: Path,
            remote_path: str,
            existing_sizes=None,
            force=False,
            delete_first=False,
            atomic=False,
        ) -> None:
            deploy_mod._assert_safe_remote(remote_path)
            assert local_path.is_file()
            uploaded.append((remote_path, force, atomic))

        def close(self) -> None:
            pass

    monkeypatch.setattr(deploy_mod, "PS5Deployer", FakeDeployer)
    sent = deploy_mod.deploy_shaders_to_ps5("192.0.2.10", 2121, data_dir, force=True)

    remote_paths = [p for p, _, _ in uploaded]
    assert remote_paths == [
        "/data/totk-ps5/totk_xlate.id",
        "/data/totk-ps5/shader-prepared.bin",
        "/data/totk-ps5/shader-cache/shader-cache.pack",
    ]
    assert sent == remote_paths
    assert all(f is True for _, f, _ in uploaded)
    assert all(a is True for _, _, a in uploaded)
    assert all("saves" not in p and "totk.ini" not in p and "eboot" not in p for p in remote_paths)


def test_gui_i18n_and_cli_shader_flags_exist() -> None:
    from builder import cli, gui

    for lang in ("es", "en"):
        for key in (
            "c_sh_t",
            "c_sh_s",
            "btn_sh_dl",
            "btn_sh_push",
            "btn_sh_both",
        ):
            assert key in gui.I18N[lang], f"Missing I18N[{lang!r}][{key!r}]"

    # Verify CLI accepts --download-shaders, --deploy-shaders-only, and --shader-list without error
    p = cli.build_arg_parser()
    args = p.parse_args(["--download-shaders", "--deploy-shaders-only", "--deploy-ftp", "192.0.2.10", "--shader-list", "/tmp/x.tsv"])
    assert args.download_shaders is True
    assert args.deploy_shaders_only is True
    assert args.deploy_ftp == "192.0.2.10"
    assert args.shader_list == Path("/tmp/x.tsv")


def test_stage_game_payload_copies_exefs_and_links_romfs(tmp_path: Path) -> None:
    from builder.pipeline import stage_game_payload

    exefs = tmp_path / "src" / "exefs"
    romfs = tmp_path / "src" / "romfs"
    exefs.mkdir(parents=True)
    romfs.mkdir(parents=True)
    for fname in ("main", "main.npdm", "sdk", "subsdk0", "rtld"):
        (exefs / fname).write_bytes(fname.encode() * 4)
    (romfs / "romfs.bin").write_bytes(b"ROMFS_FAKE_IMAGE_DATA")

    data_out = tmp_path / "out" / "data_totk_ps5"
    data_out.mkdir(parents=True)
    staged_exefs, staged_romfs = stage_game_payload(exefs, romfs, data_out)

    assert staged_exefs == data_out / "exefs"
    for fname in ("main", "main.npdm", "sdk", "subsdk0"):
        assert (data_out / "exefs" / fname).is_file()
        assert (data_out / "exefs" / fname).read_bytes() == fname.encode() * 4
    assert staged_romfs == data_out / "romfs" / "romfs.bin"
    assert staged_romfs.is_file()
    assert staged_romfs.read_bytes() == b"ROMFS_FAKE_IMAGE_DATA"


def test_deploy_to_ps5_auto_discovers_staged_exefs_and_uploads_missing_romfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builder.deploy as deploy_mod

    out_root = tmp_path / "out"
    title_dir = out_root / "PPSA99199"
    data_dir = out_root / "data_totk_ps5"
    (title_dir / "sce_module").mkdir(parents=True)
    (title_dir / "sce_sys").mkdir(parents=True)
    (title_dir / "eboot.bin").write_bytes(b"EBOOT")
    (title_dir / "sce_module" / "libc.prx").write_bytes(b"LIBC")
    (title_dir / "sce_sys" / "param.json").write_text("{}", encoding="utf-8")

    (data_dir / "exefs").mkdir(parents=True)
    for fname in ("main", "main.npdm", "sdk", "subsdk0"):
        (data_dir / "exefs" / fname).write_bytes(b"EXEFS_" + fname.encode())
    (data_dir / "romfs").mkdir(parents=True)
    (data_dir / "romfs" / "romfs.bin").write_bytes(b"ROMFS_PAYLOAD")
    (data_dir / "totk.ini").write_text("TOTK_FULLSCREEN=1\n", encoding="utf-8")

    remote_fs: dict[str, dict[str, int]] = {}
    uploaded: list[str] = []

    class FakeDeployer:
        def __init__(self, host: str, port: int, log_fn=None) -> None:
            pass

        def mkdir_p(self, rdir: str) -> None:
            deploy_mod._assert_safe_remote(rdir)
            remote_fs.setdefault(rdir, {})

        def chmod_777(self, rpath: str) -> None:
            pass

        def list_sizes(self, rdir: str) -> dict[str, int]:
            return dict(remote_fs.get(rdir, {}))

        def upload_file(
            self,
            local_path: Path,
            remote_path: str,
            existing_sizes=None,
            force=False,
            delete_first=False,
            atomic=False,
        ) -> None:
            deploy_mod._assert_safe_remote(remote_path)
            parent, name = remote_path.rsplit("/", 1)
            sz = local_path.stat().st_size
            if not force and existing_sizes is not None and existing_sizes.get(name) == sz:
                return
            remote_fs.setdefault(parent, {})[name] = sz
            uploaded.append(remote_path)

        def upload_dir(self, local_dir: Path, remote_dir: str, force: bool = False) -> int:
            return 0

        def close(self) -> None:
            pass

    monkeypatch.setattr(deploy_mod, "PS5Deployer", FakeDeployer)

    # Freshly formatted PS5: upload_romfs=False and no explicit exefs_dir/romfs_bin passed
    deploy_mod.deploy_to_ps5("192.0.2.10", 2121, out_root, upload_romfs=False)

    assert "/data/totk-ps5/exefs/main.npdm" in uploaded
    assert "/data/totk-ps5/exefs/main" in uploaded
    assert "/data/totk-ps5/exefs/sdk" in uploaded
    assert "/data/totk-ps5/exefs/subsdk0" in uploaded
    assert "/data/totk-ps5/romfs/romfs.bin" in uploaded

    # Second deploy on already-populated PS5 with upload_romfs=False skips romfs.bin
    uploaded.clear()
    deploy_mod.deploy_to_ps5("192.0.2.10", 2121, out_root, upload_romfs=False)
    assert "/data/totk-ps5/romfs/romfs.bin" not in uploaded


def test_deploy_to_ps5_fails_loudly_when_fresh_ps5_missing_exefs_or_romfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builder.deploy as deploy_mod

    out_root = tmp_path / "out"
    (out_root / "PPSA99199").mkdir(parents=True)
    (out_root / "data_totk_ps5").mkdir(parents=True)
    (out_root / "data_totk_ps5" / "totk.ini").write_text("TOTK_FULLSCREEN=1\n", encoding="utf-8")

    remote_fs: dict[str, dict[str, int]] = {}

    class FakeDeployer:
        def __init__(self, host: str, port: int, log_fn=None) -> None:
            pass

        def mkdir_p(self, rdir: str) -> None:
            remote_fs.setdefault(rdir, {})

        def chmod_777(self, rpath: str) -> None:
            pass

        def list_sizes(self, rdir: str) -> dict[str, int]:
            return dict(remote_fs.get(rdir, {}))

        def upload_file(self, local_path: Path, remote_path: str, *args, **kwargs) -> None:
            parent, name = remote_path.rsplit("/", 1)
            remote_fs.setdefault(parent, {})[name] = local_path.stat().st_size

        def upload_dir(self, local_dir: Path, remote_dir: str, force: bool = False) -> int:
            return 0

        def close(self) -> None:
            pass

    monkeypatch.setattr(deploy_mod, "PS5Deployer", FakeDeployer)

    with pytest.raises(RuntimeError, match="main.npdm"):
        deploy_mod.deploy_to_ps5("192.0.2.10", 2121, out_root, upload_romfs=False)


def test_build_prep_mvprev_compiles_and_starts_from_source(tmp_path: Path) -> None:
    from scripts.build_from_scratch import build_prep_mvprev

    upstream = PROJECT_ROOT.parent / "totk-linux-native-recomp"
    if not (upstream / "runtime" / "gfx_shader.c").is_file():
        pytest.skip("totk-linux-native-recomp sibling checkout not present")
    out_bin = build_prep_mvprev(upstream, tmp_path / "prep_mvprev")
    assert out_bin.is_file()
    assert out_bin.stat().st_size > 20_000


def test_make_appimage_fails_loudly_when_xlate_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.make_appimage as mk

    fake_root = tmp_path / "repo"
    (fake_root / "build").mkdir(parents=True)
    (fake_root / "build" / "libtotkrt_ps5.a").write_bytes(b"ARCHIVE")
    (fake_root / "builder").mkdir()
    (fake_root / "third_party" / "ps5-kit" / "tools").mkdir(parents=True)
    (fake_root / "third_party" / "ps5-kit" / "kit" / "lib").mkdir(parents=True)
    (fake_root / "third_party" / "ps5-kit" / "kit" / "link").mkdir(parents=True)
    (fake_root / "third_party" / "ps5-kit" / "kit" / "sdk").mkdir(parents=True)
    (fake_root / "third_party" / "ps5-kit" / "kit" / "obj").mkdir(parents=True)
    (fake_root / "third_party" / "ps5-kit" / "kit" / "obj" / "app_crt.o").write_bytes(b"CRT")
    (fake_root / "third_party" / "ps5-kit" / "kit" / "title" / "sce_module").mkdir(parents=True)
    (fake_root / "third_party" / "ps5-kit" / "kit" / "title" / "sce_module" / "libc.prx").write_bytes(b"LIBC")
    (fake_root / "third_party" / "ps5-kit" / "kit" / "kit.json").write_text("{}", encoding="utf-8")
    (fake_root / "third_party" / "ps5_compat_inc").mkdir(parents=True)
    (fake_root / "third_party" / "vma").mkdir(parents=True)
    (fake_root / "third_party" / "vk_headers").mkdir(parents=True)
    (fake_root / "assets" / "sce_sys").mkdir(parents=True)
    (fake_root / "ps5").mkdir(parents=True)
    (fake_root / "ps5" / "ps5-totk.ld").write_text("", encoding="utf-8")

    monkeypatch.setattr(mk, "PROJECT_ROOT", fake_root)
    monkeypatch.setattr(mk, "APPDIR", tmp_path / "AppDir")
    with pytest.raises(FileNotFoundError, match="build_from_scratch.py"):
        mk.stage_appdir()


def test_deploy_to_ps5_m2_storage_writes_marker_and_rewrites_ini(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builder.deploy as deploy_mod

    out_root = tmp_path / "out"
    title_dir = out_root / "PPSA99199"
    data_dir = out_root / "data_totk_ps5"
    (title_dir / "sce_module").mkdir(parents=True)
    (title_dir / "sce_sys").mkdir(parents=True)
    (title_dir / "eboot.bin").write_bytes(b"EBOOT")
    (title_dir / "sce_module" / "libc.prx").write_bytes(b"LIBC")
    (title_dir / "sce_sys" / "param.json").write_text("{}", encoding="utf-8")

    (data_dir / "exefs").mkdir(parents=True)
    for fname in ("main", "main.npdm", "sdk", "subsdk0"):
        (data_dir / "exefs" / fname).write_bytes(b"EXEFS")
    (data_dir / "romfs").mkdir(parents=True)
    (data_dir / "romfs" / "romfs.bin").write_bytes(b"ROMFS")
    (data_dir / "totk.ini").write_text("TOTK_MODS_DIR=/data/totk-ps5/mods\n", encoding="utf-8")

    remote_fs: dict[str, dict[str, int]] = {}
    uploaded_contents: dict[str, bytes] = {}

    class FakeDeployer:
        def __init__(self, host: str, port: int, log_fn=None) -> None:
            pass

        def mkdir_p(self, rdir: str) -> None:
            deploy_mod._assert_safe_remote(rdir)
            remote_fs.setdefault(rdir, {})

        def chmod_777(self, rpath: str) -> None:
            pass

        def list_sizes(self, rdir: str) -> dict[str, int]:
            return dict(remote_fs.get(rdir, {}))

        def upload_file(self, local_path: Path, remote_path: str, *args, **kwargs) -> None:
            deploy_mod._assert_safe_remote(remote_path)
            data = local_path.read_bytes()
            parent, name = remote_path.rsplit("/", 1)
            remote_fs.setdefault(parent, {})[name] = len(data)
            uploaded_contents[remote_path] = data

        def upload_dir(self, local_dir: Path, remote_dir: str, force: bool = False) -> int:
            return 0

        def close(self) -> None:
            pass

    monkeypatch.setattr(deploy_mod, "PS5Deployer", FakeDeployer)
    deploy_mod.deploy_to_ps5("192.0.2.10", 2121, out_root, storage_root="/mnt/ext1", upload_romfs=False)

    assert uploaded_contents["/mnt/ext1/homebrew/PPSA99199/totk_data_root.txt"].decode().strip() == "/mnt/ext1/totk-ps5"
    assert "/mnt/ext1/totk-ps5/mods" in uploaded_contents["/mnt/ext1/totk-ps5/totk.ini"].decode()
    assert "/mnt/ext1/totk-ps5/exefs/main.npdm" in uploaded_contents
    assert "/mnt/ext1/totk-ps5/romfs/romfs.bin" in uploaded_contents
    assert all(not p.startswith("/data/") for p in uploaded_contents)


def test_probe_generated_headers_fallback_without_exefs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.probe_runtime_compile as prc

    gen_dir = tmp_path / "gen"
    monkeypatch.setattr(prc, "GEN_DIR", gen_dir)
    monkeypatch.setattr(prc, "VMA_DIR", tmp_path / "vma")
    monkeypatch.setenv("TOTK_EXEFS", str(tmp_path / "nonexistent_exefs"))

    prc.ensure_generated_headers()

    layout_h = (gen_dir / "layout.h").read_text(encoding="utf-8")
    assert "#define MOD_MAIN_BASE 0x7000000000ull" in layout_h
    assert "#define MOD_SUBSDK0_BASE " in layout_h
    assert "#define MOD_SDK_BASE " in layout_h
    assert "#define MOD_COUNT 3" in layout_h


def test_ensure_xlate_tools_bypasses_dirty_mng_vendor_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.build_from_scratch as bfs

    upstream = tmp_path / "upstream"
    (upstream / "tools").mkdir(parents=True)
    mng_vendor = upstream / "refs" / "MacNativeGames" / "vendor" / "ryujinx"
    mng_vendor.mkdir(parents=True)

    # Simulate upstream tools/build_xlate.py that aborts if MNG_VENDOR.is_dir() is True
    (upstream / "tools" / "build_xlate.py").write_text(
        "import argparse, sys\n"
        "from pathlib import Path\n"
        f"MNG_VENDOR = Path({str(mng_vendor)!r})\n"
        "def main():\n"
        "    ap = argparse.ArgumentParser()\n"
        "    ap.add_argument('--out', type=Path, required=True)\n"
        "    a = ap.parse_args()\n"
        "    if MNG_VENDOR.is_dir():\n"
        "        sys.exit('tools/vendor/ryujinx differs from MNG in 2 files')\n"
        "    a.out.mkdir(parents=True, exist_ok=True)\n"
        "    (a.out / 'totk_xlate').write_bytes(b'ELF')\n"
        "    (a.out / 'totk_xlate.id').write_text('abc123\\n', encoding='ascii')\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(bfs, "PROJECT_ROOT", tmp_path / "proj")
    monkeypatch.setattr(bfs, "build_prep_mvprev", lambda u, out: (out.write_bytes(b"PREP"), out)[1])

    out_dir = bfs.ensure_xlate_tools(upstream, force=True)
    assert (out_dir / "totk_xlate").is_file()
    assert (out_dir / "totk_xlate.id").read_text(encoding="ascii").strip() == "abc123"
    assert (out_dir / "prep_mvprev").is_file()


def test_appimage_work_dir_never_inside_readonly_bundle(tmp_path: Path) -> None:
    from types import SimpleNamespace
    import builder.cli as cli_mod
    import scripts.make_appimage as mk

    app_root = tmp_path / "mounted_appimage"
    (app_root / "kit_bundle").mkdir(parents=True)
    fake_paths = SimpleNamespace(project_root=app_root)

    chosen_out = tmp_path / "user_out"
    out_root, work_dir = cli_mod.resolve_build_dirs(fake_paths, chosen_out, None)
    assert out_root == chosen_out.resolve()
    assert work_dir == (chosen_out / ".work").resolve()
    assert not str(work_dir).startswith(str(app_root))

    pkgs = " ".join(mk.BUNDLED_PACKAGES)
    assert "cryptography" not in pkgs
    assert "ninja" in pkgs


def test_stage_ps5_sce_sys_and_art_dir_override(tmp_path: Path) -> None:
    from types import SimpleNamespace
    import builder.cli as cli_mod
    from builder.pipeline import stage_ps5_sce_sys

    default_art = tmp_path / "default_sce_sys"
    default_art.mkdir()
    (default_art / "icon0.png").write_bytes(b"DEFAULT_ICON")
    (default_art / "pic0.dds").write_bytes(b"DEFAULT_PIC0")
    (default_art / "param.json").write_text('{"titleId":"PPSA99199"}', encoding="utf-8")

    custom_art = tmp_path / "my_art" / "sce_sys"
    custom_art.mkdir(parents=True)
    (custom_art / "icon0.png").write_bytes(b"CUSTOM_ICON")

    out_sce = tmp_path / "out_sce_sys"
    staged = stage_ps5_sce_sys(SimpleNamespace(assets_sce_sys=default_art), out_sce, art_dir=tmp_path / "my_art")
    assert set(staged) == {"icon0.png", "pic0.dds", "param.json"}
    assert (out_sce / "icon0.png").read_bytes() == b"CUSTOM_ICON"
    assert (out_sce / "pic0.dds").read_bytes() == b"DEFAULT_PIC0"

    parsed = cli_mod.build_arg_parser().parse_args(["--art-dir", str(custom_art)])
    assert parsed.art_dir == custom_art


def test_gui_mount_bookmarks_includes_mnt_and_last_dir(tmp_path: Path) -> None:
    import builder.gui as gui_mod

    fake_mnt = tmp_path / "mnt"
    games_drv = fake_mnt / "Games"
    usb_drv = fake_mnt / "USB"
    last = games_drv / "Switch"
    last.mkdir(parents=True)
    usb_drv.mkdir(parents=True)

    bookmarks = gui_mod._discover_mount_bookmarks(str(last), mount_roots=(fake_mnt,))
    assert bookmarks[0] == last
    assert games_drv in bookmarks
    assert usb_drv in bookmarks
    assert fake_mnt in bookmarks
    assert Path("/") in bookmarks


def test_gui_window_instantiates_offscreen() -> None:
    import os
    import subprocess

    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    code = (
        "import sys; "
        "from PyQt6.QtWidgets import QApplication; "
        "from builder.gui import PS5TotkWindow; "
        "app = QApplication([]); "
        "w = PS5TotkWindow(); "
        "assert hasattr(w, 'ed_art_dir'); "
        "assert hasattr(w, 'ed_ftp_host'); "
        "assert hasattr(w, '_open_file_dialog'); "
        "assert list(w.nav_items.keys()) == ['build', 'layout', 'mods', 'ftp']; "
        "w.close()"
    )
    res = subprocess.run([sys.executable, "-c", code], cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True)
    assert res.returncode == 0, f"GUI failed to instantiate offscreen:\n{res.stdout}\n{res.stderr}"


def test_builder_decrypted_only_hygiene() -> None:
    import builder.cli as cli_mod
    import scripts.make_appimage as mk

    parser = cli_mod.build_arg_parser()
    option_strings = {opt for act in parser._actions for opt in act.option_strings}
    assert "--exefs" in option_strings
    assert "--romfs" in option_strings
    assert "--keys" not in option_strings
    assert "--game" not in option_strings
    assert "--update" not in option_strings
    assert not hasattr(cli_mod, "extract_single_game_file")

    mk_src = Path(mk.__file__).read_text(encoding="utf-8")
    assert "hactool" not in mk_src
    assert "extract.py" not in mk_src
    assert "cryptography" not in mk_src


def test_compat_compression_zstd_shim_roundtrip() -> None:
    import io
    import builder.compat_compression_zstd as cz

    sample = b"TOTK PS5 compression.zstd shim test payload " * 64
    comp = cz.compress(sample, level=5)
    info = cz.get_frame_info(comp)
    assert info.dictionary_id == 0
    assert info.decompressed_size == len(sample)
    assert cz.decompress(comp) == sample
    with cz.ZstdFile(io.BytesIO(comp)) as zf:
        assert zf.read() == sample
    with pytest.raises(cz.ZstdError):
        cz.decompress(b"not-a-valid-zstd-frame")


def test_choose_shader_scratch_base_avoids_small_tmpfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections import namedtuple
    import builder.shaders as sh_mod

    Usage = namedtuple("Usage", ["total", "used", "free"])
    gib = 1024**3

    fake_home = tmp_path / "home"
    fake_cache = fake_home / ".cache" / "ps5-totk-builder"
    stage_dir = tmp_path / "stage"
    stage_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("TOTK_SHADER_SCRATCH", raising=False)

    # Scenario 1: 12 GB RAM laptop where /tmp tmpfs has only 5.8 GiB free -> must skip /tmp and pick ~/.cache
    free_map = {
        Path("/tmp"): int(5.8 * gib),
        fake_cache: 120 * gib,
        Path("/var/tmp"): 120 * gib,
        stage_dir: 120 * gib,
    }

    def fake_disk_usage(p: Path):
        p = Path(p)
        for k, v in free_map.items():
            if p == k:
                return Usage(v, 0, v)
        return Usage(10 * gib, 0, 10 * gib)

    monkeypatch.setattr(sh_mod.shutil, "disk_usage", fake_disk_usage)
    chosen = sh_mod.choose_shader_scratch_base(stage_dir)
    assert chosen == fake_cache

    # Scenario 2: /tmp has 9 GiB free -> fine for fresh build (>= 8 GiB),
    # but NOT enough when reusing an existing 2.8 GiB shader-cache.pack (needs >= 10.8 GiB)
    free_map[Path("/tmp")] = 9 * gib
    assert sh_mod.choose_shader_scratch_base(stage_dir) == Path("/tmp")

    existing_pack = tmp_path / "shader-cache.pack"
    existing_pack.write_bytes(b"\x00")
    orig_stat = Path.stat

    class _FakeStat:
        st_size = int(2.8 * gib)
        st_mode = 0o100644

    monkeypatch.setattr(
        Path,
        "stat",
        lambda self, *a, **kw: _FakeStat() if self == existing_pack else orig_stat(self, *a, **kw),
    )
    assert sh_mod.choose_shader_scratch_base(stage_dir, existing_pack=existing_pack) == fake_cache

    # Scenario 3: explicit TOTK_SHADER_SCRATCH override wins
    custom_scratch = tmp_path / "custom_scratch"
    monkeypatch.setenv("TOTK_SHADER_SCRATCH", str(custom_scratch))
    assert sh_mod.choose_shader_scratch_base(stage_dir) == custom_scratch
    assert custom_scratch.is_dir()


def test_ensure_packed_romfs_packs_loose_decrypted_tree_and_caches(tmp_path: Path) -> None:
    import hashlib
    import json
    from builder.pipeline import ensure_packed_romfs

    # 1. Loose decrypted RomFS folder (as dumped by Ryujinx/Yuzu/NxDumpTool)
    loose = tmp_path / "loose_romfs"
    samples = {
        "Pack/ZsDic.pack.zs": b"ZSDIC_SAMPLE_DATA_0123456789",
        "Shader/Test.bfsha.zs": b"SHADER_PAYLOAD_ABCDEF",
        "Font/Font.Nin_NX_NVN.bfarc.zs": b"FONT_DATA",
    }
    for rel, content in samples.items():
        p = loose / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    work = tmp_path / "work"
    packed = ensure_packed_romfs(loose, work)
    assert packed != loose
    romfs_bin = packed / "romfs.bin"
    index_json = packed / "index.json"
    assert romfs_bin.is_file()
    assert index_json.is_file()

    manifest = json.loads(index_json.read_text(encoding="utf-8"))
    assert manifest["status"] == "pass"
    raw = romfs_bin.read_bytes()
    assert manifest["romfs_size"] == len(raw)
    assert manifest["romfs_sha256"] == hashlib.sha256(raw).hexdigest()
    assert [e["path"] for e in manifest["files"]] == sorted(samples.keys())
    for entry in manifest["files"]:
        sl = raw[entry["offset"] : entry["offset"] + entry["size"]]
        assert sl == samples[entry["path"]]

    # 2. Second call reuses cached romfs.bin without rewriting
    mtime_before = romfs_bin.stat().st_mtime_ns
    packed2 = ensure_packed_romfs(loose, work)
    assert packed2 == packed
    assert romfs_bin.stat().st_mtime_ns == mtime_before

    # 3. Already-packed RomFS folder is returned untouched
    assert ensure_packed_romfs(packed, work) == packed
