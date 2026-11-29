#!/usr/bin/env python3
"""Safe FTP deployer for PS5 Tears of the Kingdom (PPSA99199 + /data/totk-ps5/).

Used by both the AppImage GUI/CLI and scripts/deploy_ftp.py.
Strictly restricts all writes to /data/homebrew/PPSA99199 and /data/totk-ps5
(never touches PPSA99198 / Longshot Plus or any other title).
"""

from __future__ import annotations

import ftplib
import tempfile
import time
from pathlib import Path
from typing import Callable

SUPPORTED_STORAGE_ROOTS = (
    "/data",
    "/mnt/ext1",
    "/mnt/ext0",
    "/mnt/usb0",
)

STORAGE_LABELS = {
    "/data": ("SSD Interno (/data)", "Internal SSD (/data)"),
    "/mnt/ext1": ("SSD M.2 NVMe (/mnt/ext1) — sobrevive formateo", "M.2 NVMe SSD (/mnt/ext1) — survives PS5 format"),
    "/mnt/ext0": ("Almacenamiento USB extendido (/mnt/ext0)", "Extended USB Storage (/mnt/ext0)"),
    "/mnt/usb0": ("Unidad USB (/mnt/usb0)", "USB Drive (/mnt/usb0)"),
}

ALLOWED_REMOTE_PREFIXES = tuple(
    p
    for root in SUPPORTED_STORAGE_ROOTS
    for p in (f"{root}/homebrew/PPSA99199", f"{root}/totk-ps5")
)


def normalize_storage_root(storage_root: str | None) -> str:
    norm = "/" + (storage_root or "/data").strip().strip("/")
    if norm not in SUPPORTED_STORAGE_ROOTS:
        raise ValueError(
            f"Unsupported PS5 storage root: {storage_root!r}. "
            f"Choose one of: {', '.join(SUPPORTED_STORAGE_ROOTS)}"
        )
    return norm


def storage_paths(storage_root: str | None = "/data") -> tuple[str, str]:
    """Return (remote_title_dir, remote_data_dir) for the chosen PS5 storage root."""
    root = normalize_storage_root(storage_root)
    return f"{root}/homebrew/PPSA99199", f"{root}/totk-ps5"


def discover_ps5_storages(
    host: str,
    port: int = 2121,
    timeout: int = 6,
) -> list[tuple[str, str, str]]:
    """Probe the PS5 over FTP and return available (root, label_es, label_en) storage targets."""
    ftp = ftplib.FTP()
    ftp.connect(host, port, timeout=timeout)
    ftp.login()
    ftp.set_pasv(True)
    found: list[tuple[str, str, str]] = [("/data", *STORAGE_LABELS["/data"])]
    try:
        for root in ("/mnt/ext1", "/mnt/ext0", "/mnt/usb0"):
            lines: list[str] = []
            try:
                ftp.retrlines(f"LIST {root}", lines.append)
            except Exception:
                continue
            entries = [
                cols[8].strip()
                for line in lines
                for cols in (line.split(None, 8),)
                if len(cols) >= 9 and cols[8].strip() not in (".", "..")
            ]
            # Mounted M.2 (/mnt/ext1) or USB (/mnt/usb0, /mnt/ext0) has contents (user/, homebrew/, PS5/, etc.)
            if entries:
                found.append((root, *STORAGE_LABELS[root]))
    finally:
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass
    return found

PS5_LAYOUT_TEXT = """\
======================================================================
  ESTRUCTURA EXACTA EN PS5 (FTP / USB) — TOTK PS5 Recomp (PPSA99199)
======================================================================

/data/homebrew/PPSA99199/
  ├── eboot.bin                 (FSELF firmado de TOTK PS5)
  ├── sce_module/
  │   └── libc.prx
  └── sce_sys/
      ├── icon0.png             (ícono del juego)
      ├── pic0.dds              (logo 4K BC7)
      ├── pic1.dds              (fondo 4K BC7)
      └── param.json            (metadata PPSA99199 — subir al final)

/data/totk-ps5/
  ├── totk.ini                  (config PS5: 1440p, 100%, ○=A / ×=B, íconos PS, es-419)
  ├── romfs-index.bin           (índice RomFS generado al compilar)
  ├── totk_xlate.id             (identidad del traductor de shaders RADV PS5)
  ├── shader-prepared.bin       (28,667 use-masks precompilados)
  ├── shader-programs.bin       (registro de programas)
  ├── shader-answers.bin        (respuestas de shaders)
  ├── shader-cache/
  │   └── shader-cache.pack     (pack completo de shaders pre-traducidos RADV PS5)
  ├── romfs-patches-playstation/       (íconos PlayStation △ ○ × □ — layout ○ confirmar)
  ├── romfs-patches-playstation-xbox/  (íconos PlayStation △ ○ × □ — layout × confirmar)
  ├── exefs/
  │   ├── main
  │   ├── main.npdm
  │   ├── sdk
  │   └── subsdk0
  ├── romfs/
  │   └── romfs.bin             (~15.86 GiB RomFS extraído)
  ├── mods/                     (carpeta de MODS RomFS; gestionables desde el menú)
  │   └── <nombre_del_mod>/romfs/...
  ├── saves/                    (partidas separadas AUTOMÁTICAMENTE por usuario de PS5)
  │   ├── user_<id_1>/          (partida + backups + trofeos + tiempo de juego Usuario 1)
  │   └── user_<id_2>/          (partida independiente Usuario 2)
  └── logs/
      └── totk.log

Controles en DualSense (PS5):
  • ○ (Círculo)       = Confirmar / Interactuar (Switch A)
  • × (Equis)         = Cancelar / Correr       (Switch B)
  • △ (Triángulo)     = Saltar                  (Switch X)
  • □ (Cuadrado)      = Atacar                  (Switch Y)
  • Touchpad + Options = Abrir menú de ajustes en pantalla
  • L3 + R3           = Mostrar/cambiar overlay de FPS y rendimiento
======================================================================
"""


def _assert_safe_remote(remote_path: str) -> None:
    norm = "/" + remote_path.lstrip("/")
    if not any(norm == p or norm.startswith(p + "/") for p in ALLOWED_REMOTE_PREFIXES):
        raise ValueError(f"Refusing to write outside TOTK PS5 paths: {remote_path}")


class PS5Deployer:
    def __init__(
        self,
        host: str,
        port: int = 2121,
        timeout: int = 60,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.log = log_fn or (lambda msg: print(msg, flush=True))
        self.ftp = ftplib.FTP()
        self.ftp.connect(host, port, timeout=timeout)
        self.ftp.login()
        self.ftp.set_pasv(True)
        self.log(f"[ftp] Connected to {host}:{port}")

    def close(self) -> None:
        try:
            self.ftp.quit()
        except Exception:
            try:
                self.ftp.close()
            except Exception:
                pass

    def mkdir_p(self, remote_dir: str) -> None:
        _assert_safe_remote(remote_dir)
        parts = [p for p in remote_dir.strip("/").split("/") if p]
        cur = ""
        for part in parts:
            cur += "/" + part
            try:
                self.ftp.sendcmd(f"MKD {cur}")
            except ftplib.error_perm:
                pass

    def list_sizes(self, remote_dir: str) -> dict[str, int]:
        sizes: dict[str, int] = {}
        try:
            lines: list[str] = []
            self.ftp.retrlines(f"LIST {remote_dir}", lines.append)
            for line in lines:
                cols = line.split(None, 8)
                if len(cols) >= 9 and not cols[0].startswith("d"):
                    sizes[cols[8]] = int(cols[4])
        except Exception:
            pass
        return sizes

    def list_dirs(self, remote_dir: str) -> list[str]:
        _assert_safe_remote(remote_dir)
        dirs: list[str] = []
        try:
            lines: list[str] = []
            self.ftp.retrlines(f"LIST {remote_dir}", lines.append)
            for line in lines:
                cols = line.split(None, 8)
                if len(cols) >= 9 and cols[0].startswith("d"):
                    name = cols[8].strip()
                    if name not in (".", ".."):
                        dirs.append(name)
        except Exception:
            pass
        return sorted(dirs, key=str.lower)

    def rm_rf(self, remote_path: str) -> None:
        _assert_safe_remote(remote_path)
        lines: list[str] = []
        try:
            self.ftp.retrlines(f"LIST {remote_path}", lines.append)
        except Exception:
            self.delete_quiet(remote_path)
            return
        for line in lines:
            cols = line.split(None, 8)
            if len(cols) < 9:
                continue
            name = cols[8].strip()
            if name in (".", ".."):
                continue
            child = f"{remote_path.rstrip('/')}/{name}"
            if cols[0].startswith("d"):
                self.rm_rf(child)
            else:
                self.delete_quiet(child)
        try:
            self.ftp.rmd(remote_path)
        except Exception:
            pass

    def delete_quiet(self, remote_path: str) -> None:
        _assert_safe_remote(remote_path)
        try:
            self.ftp.delete(remote_path)
        except ftplib.error_reply as exc:
            # PS5 ftpsrv returns "226 File deleted" instead of 250
            if not str(exc).startswith("226"):
                raise
        except ftplib.error_perm:
            pass

    def chmod_777(self, remote_path: str) -> None:
        try:
            self.ftp.sendcmd(f"SITE CHMOD 777 {remote_path}")
        except Exception:
            pass

    def upload_file(
        self,
        local_path: Path,
        remote_path: str,
        existing_sizes: dict[str, int] | None = None,
        force: bool = False,
        delete_first: bool = False,
        atomic: bool = False,
    ) -> None:
        _assert_safe_remote(remote_path)
        if not local_path.is_file():
            raise FileNotFoundError(local_path)
        total = local_path.stat().st_size
        name = remote_path.rsplit("/", 1)[-1]
        if not force and existing_sizes is not None and existing_sizes.get(name) == total:
            self.log(f"[skip] {remote_path} already present ({total:,} bytes)")
            return

        target_path = f"{remote_path}.tmp" if atomic else remote_path
        if delete_first and not atomic:
            self.delete_quiet(remote_path)
        if atomic:
            self.delete_quiet(target_path)

        sent = 0
        t0 = time.monotonic()
        last_pct = -10

        def on_chunk(chunk: bytes) -> None:
            nonlocal sent, last_pct
            sent += len(chunk)
            if total >= 25 * 1024 * 1024:
                pct = int(sent * 100 / total)
                if pct >= last_pct + 10 or sent == total:
                    last_pct = pct
                    elapsed = max(0.01, time.monotonic() - t0)
                    mbps = (sent / (1024 * 1024)) / elapsed
                    self.log(
                        f"  [upload] {name}: {pct:3d}% "
                        f"({sent / (1024**2):.1f}/{total / (1024**2):.1f} MiB, {mbps:.1f} MiB/s)"
                    )

        self.log(f"[put] {local_path.name} ({total / (1024**2):.2f} MiB) -> {remote_path}")
        try:
            with local_path.open("rb") as fp:
                self.ftp.storbinary(f"STOR {target_path}", fp, blocksize=512 * 1024, callback=on_chunk)
            if atomic:
                self.ftp.rename(target_path, remote_path)
        except ftplib.error_perm as exc:
            if atomic:
                self.delete_quiet(target_path)
            if "Text file busy" in str(exc) or "550" in str(exc):
                raise RuntimeError(
                    f"PS5 rechazó escribir {remote_path} ({exc}). "
                    "Cierra Tears of the Kingdom en la PS5 e inténtalo de nuevo."
                ) from exc
            raise
        except Exception:
            if atomic:
                self.delete_quiet(target_path)
            raise
        self.chmod_777(remote_path)

    def upload_dir(
        self,
        local_dir: Path,
        remote_dir: str,
        force: bool = False,
    ) -> int:
        _assert_safe_remote(remote_dir)
        if not local_dir.is_dir():
            return 0
        self.mkdir_p(remote_dir)
        self.chmod_777(remote_dir)
        count = 0
        existing = self.list_sizes(remote_dir)
        for entry in sorted(local_dir.iterdir()):
            rpath = f"{remote_dir}/{entry.name}"
            if entry.is_dir():
                count += self.upload_dir(entry, rpath, force=force)
            elif entry.is_file():
                self.upload_file(entry, rpath, existing_sizes=existing, force=force)
                count += 1
        return count


def deploy_to_ps5(
    host: str,
    port: int,
    out_root: Path,
    *,
    storage_root: str = "/data",
    exefs_dir: Path | None = None,
    romfs_bin: Path | None = None,
    upload_title: bool = True,
    upload_prompts: bool = True,
    upload_shaders: bool = True,
    upload_mods: bool = True,
    upload_ini: bool = True,
    upload_romfs: bool = False,
    force_eboot: bool = True,
    log_fn: Callable[[str], None] | None = None,
) -> None:
    """Deploy built TOTK PS5 output directory to a jailbroken PS5 over FTP."""
    log = log_fn or (lambda msg: print(msg, flush=True))
    remote_title, remote_data = storage_paths(storage_root)
    title_dir = out_root / "PPSA99199"
    data_dir = out_root / "data_totk_ps5"

    d = PS5Deployer(host, port, log_fn=log)
    try:
        log(f"[storage] Target PS5 storage: {normalize_storage_root(storage_root)} ({remote_title} + {remote_data})")
        # 1. Prepare <storage_root>/totk-ps5/ skeleton
        for rdir in (
            remote_data,
            f"{remote_data}/exefs",
            f"{remote_data}/romfs",
            f"{remote_data}/shader-cache",
            f"{remote_data}/mods",
            f"{remote_data}/saves",
            f"{remote_data}/tmp",
            f"{remote_data}/logs",
        ):
            d.mkdir_p(rdir)
            d.chmod_777(rdir)

        data_sizes = d.list_sizes(remote_data)

        # 2. totk.ini (rewriting TOTK_MODS_DIR to match target storage) + romfs-index.bin
        if upload_ini and (data_dir / "totk.ini").is_file():
            ini_src = data_dir / "totk.ini"
            if remote_data != "/data/totk-ps5":
                ini_text = ini_src.read_text(encoding="utf-8").replace("/data/totk-ps5", remote_data)
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".ini", delete=False) as tmp_ini:
                    tmp_ini.write(ini_text)
                    tmp_ini_path = Path(tmp_ini.name)
                try:
                    d.upload_file(tmp_ini_path, f"{remote_data}/totk.ini", force=True, delete_first=True)
                finally:
                    tmp_ini_path.unlink(missing_ok=True)
            else:
                d.upload_file(ini_src, f"{remote_data}/totk.ini", force=True, delete_first=True)
        if (data_dir / "romfs-index.bin").is_file():
            d.upload_file(data_dir / "romfs-index.bin", f"{remote_data}/romfs-index.bin", data_sizes)

        # 3. Pre-translated shader caches
        if upload_shaders:
            for fname in ("totk_xlate.id", "shader-prepared.bin", "shader-programs.bin", "shader-answers.bin"):
                src = data_dir / fname
                if src.is_file():
                    d.upload_file(src, f"{remote_data}/{fname}", data_sizes)
            pack = data_dir / "shader-cache" / "shader-cache.pack"
            if pack.is_file():
                sc_sizes = d.list_sizes(f"{remote_data}/shader-cache")
                d.upload_file(pack, f"{remote_data}/shader-cache/shader-cache.pack", sc_sizes, atomic=True)

        # 4. PlayStation button prompts overlays
        if upload_prompts:
            for pfolder in ("romfs-patches-playstation", "romfs-patches-playstation-xbox"):
                src_dir = data_dir / pfolder
                if src_dir.is_dir():
                    n = d.upload_dir(src_dir, f"{remote_data}/{pfolder}")
                    log(f"[ok] Uploaded {pfolder} ({n} files)")

        # 5. User MODS (RomFS)
        if upload_mods and (data_dir / "mods").is_dir():
            mod_entries = [p for p in (data_dir / "mods").iterdir() if p.is_dir()]
            if mod_entries:
                n = d.upload_dir(data_dir / "mods", f"{remote_data}/mods")
                log(f"[ok] Uploaded {len(mod_entries)} mod(s) ({n} files) to {remote_data}/mods")

        # 6. ExeFS binaries (auto-discover staged out/data_totk_ps5/exefs when omitted)
        resolved_exefs = exefs_dir if (exefs_dir and exefs_dir.is_dir()) else (
            (data_dir / "exefs") if (data_dir / "exefs").is_dir() else None
        )
        if resolved_exefs:
            exefs_sizes = d.list_sizes(f"{remote_data}/exefs")
            for fname in ("main", "main.npdm", "sdk", "subsdk0"):
                src = resolved_exefs / fname
                if src.is_file():
                    d.upload_file(src, f"{remote_data}/exefs/{fname}", exefs_sizes)

        # 7. <storage_root>/homebrew/PPSA99199/ (param.json last so ShadowMountPlus sees complete title)
        if upload_title and title_dir.is_dir():
            for rdir in (
                remote_title,
                f"{remote_title}/sce_module",
                f"{remote_title}/sce_sys",
            ):
                d.mkdir_p(rdir)
                d.chmod_777(rdir)

            mod_sizes = d.list_sizes(f"{remote_title}/sce_module")
            sys_sizes = d.list_sizes(f"{remote_title}/sce_sys")
            title_sizes = d.list_sizes(remote_title)

            # Write totk_data_root.txt inside title folder (/app0) so runtime deterministically locates M.2 / USB / internal data & saves
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as tmp_root:
                tmp_root.write(remote_data + "\n")
                tmp_root_path = Path(tmp_root.name)
            try:
                d.upload_file(tmp_root_path, f"{remote_title}/totk_data_root.txt", force=True, delete_first=True)
            finally:
                tmp_root_path.unlink(missing_ok=True)

            if (title_dir / "eboot.bin").is_file():
                d.upload_file(
                    title_dir / "eboot.bin",
                    f"{remote_title}/eboot.bin",
                    existing_sizes=title_sizes,
                    force=force_eboot,
                    delete_first=force_eboot,
                )
            libc = title_dir / "sce_module" / "libc.prx"
            if libc.is_file():
                d.upload_file(libc, f"{remote_title}/sce_module/libc.prx", mod_sizes)
            for fname in ("icon0.png", "pic0.dds", "pic1.dds"):
                art = title_dir / "sce_sys" / fname
                if art.is_file():
                    d.upload_file(art, f"{remote_title}/sce_sys/{fname}", sys_sizes)
            param = title_dir / "sce_sys" / "param.json"
            if param.is_file():
                d.upload_file(param, f"{remote_title}/sce_sys/param.json", sys_sizes)
            log(f"[ok] PPSA99199 title uploaded to {remote_title}!")

        # 8. Full romfs.bin (~15.86 GiB): auto-discover staged copy and upload whenever requested OR missing on PS5
        resolved_romfs = romfs_bin if (romfs_bin and romfs_bin.is_file()) else (
            (data_dir / "romfs" / "romfs.bin") if (data_dir / "romfs" / "romfs.bin").is_file() else None
        )
        romfs_sizes = d.list_sizes(f"{remote_data}/romfs")
        if resolved_romfs and (upload_romfs or "romfs.bin" not in romfs_sizes):
            d.upload_file(resolved_romfs, f"{remote_data}/romfs/romfs.bin", romfs_sizes)
            log("[ok] Full romfs.bin uploaded!")

        # 9. Post-deploy readiness check: never report success if PS5 lacks required ExeFS or RomFS files
        remote_exefs = d.list_sizes(f"{remote_data}/exefs")
        remote_romfs = d.list_sizes(f"{remote_data}/romfs")
        missing_remote: list[str] = []
        for req in ("main", "main.npdm", "sdk", "subsdk0"):
            if req not in remote_exefs:
                missing_remote.append(f"{remote_data}/exefs/{req}")
        if "romfs.bin" not in remote_romfs:
            missing_remote.append(f"{remote_data}/romfs/romfs.bin")
        if missing_remote:
            raise RuntimeError(
                "PS5 deploy is INCOMPLETE — the console is missing required game files "
                f"({', '.join(missing_remote)}). Provide --game/--exefs + --romfs (or run a full build) "
                f"so ExeFS and romfs.bin are uploaded to {remote_data}/."
            )

        log(f"[ok] PS5 FTP deploy complete ({remote_title} + {remote_data})!")
    finally:
        d.close()


def deploy_shaders_to_ps5(
    host: str,
    port: int,
    data_dir: Path,
    *,
    storage_root: str = "/data",
    force: bool = True,
    log_fn: Callable[[str], None] | None = None,
) -> list[str]:
    """Upload ONLY the pre-translated PS5 shader cache files to <storage_root>/totk-ps5/ via FTP.

    Strictly touches <storage_root>/totk-ps5/totk_xlate.id, shader-prepared.bin, and
    shader-cache/shader-cache.pack (never modifies saves, mods, totk.ini, or eboot.bin).
    """
    log = log_fn or (lambda msg: print(msg, flush=True))
    _, remote_data = storage_paths(storage_root)
    pack = data_dir / "shader-cache" / "shader-cache.pack"
    if not pack.is_file():
        raise FileNotFoundError(
            f"No se encontró shader-cache.pack en {pack}. "
            "Descarga y reempaqueta los shaders primero."
        )

    uploaded: list[str] = []
    d = PS5Deployer(host, port, log_fn=log)
    try:
        for rdir in (remote_data, f"{remote_data}/shader-cache"):
            d.mkdir_p(rdir)
            d.chmod_777(rdir)

        data_sizes = d.list_sizes(remote_data)
        for fname in ("totk_xlate.id", "shader-prepared.bin"):
            src = data_dir / fname
            if src.is_file():
                rpath = f"{remote_data}/{fname}"
                d.upload_file(src, rpath, existing_sizes=data_sizes, force=force, atomic=True)
                uploaded.append(rpath)

        sc_sizes = d.list_sizes(f"{remote_data}/shader-cache")
        rpack = f"{remote_data}/shader-cache/shader-cache.pack"
        d.upload_file(pack, rpack, existing_sizes=sc_sizes, force=force, atomic=True)
        uploaded.append(rpack)
        log(f"[ok] Shaders enviados a PS5 ({len(uploaded)} archivos, {pack.stat().st_size / (1024**2):.1f} MiB -> {remote_data})!")
        return uploaded
    finally:
        d.close()
