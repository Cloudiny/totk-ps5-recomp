"""PS5 TOTK Builder package metadata loaded from port_config.json."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

__version__ = "0.1.15"

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PORT_CONFIG: dict[str, Any] = {
    "slug": "totk",
    "title": "Tears of the Kingdom",
    "app_name": "PS5TotkBuilder",
    "title_id": "PPSA99199",
    "upstream_repo": "totk-linux-native-recomp",
    "data_slug": "totk-ps5",
    "ini_name": "totk.ini",
    "runtime_lib": "libtotkrt_ps5.a",
    "xlate_bin": "totk_xlate",
    "env_prefix": "TOTK",
    "c_prefix": "totk",
    "github_repo": "Cloudiny/totk-ps5-recomp",
    "flexible_memory_bytes": 754974720,
    "has_gui": False,
    "headless": True,
    "supports_framegen": True,
    "supports_fps_hud": True,
    "supports_hud_position": False,
    "supports_mods": True,
    "gamebanana_game_id": 7617,
    "default_res": "2560x1440",
    "default_fps_cap": 60,
    "default_framegen": "fsr3",
    "default_fps_hud": True,
    "default_hud_pos": "top_right",
}


def load_port_config(project_root: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Load and normalize port_config.json from *project_root*."""
    cfg = dict(DEFAULT_PORT_CONFIG)
    cfg_path = project_root / "port_config.json"
    if cfg_path.is_file():
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            for key, value in loaded.items():
                if value is not None:
                    cfg[key] = value
    slug = str(cfg["slug"]).strip().lower()
    cfg["slug"] = slug
    cfg.setdefault("data_slug", f"{slug}-ps5")
    cfg.setdefault("ini_name", f"{slug}.ini")
    cfg.setdefault("runtime_lib", f"lib{slug}rt_ps5.a")
    cfg.setdefault("xlate_bin", f"{slug}_xlate")
    cfg.setdefault("env_prefix", slug.upper().replace("-", "_"))
    cfg.setdefault("c_prefix", slug.replace("-", "_"))
    return cfg


PORT_CONFIG: dict[str, Any] = load_port_config(PROJECT_ROOT)
PORT_SLUG: str = str(PORT_CONFIG["slug"])
APP_TITLE: str = str(PORT_CONFIG["title"])
APP_NAME: str = str(PORT_CONFIG["app_name"])
TITLE_ID: str = str(PORT_CONFIG["title_id"])
UPSTREAM_REPO_NAME: str = str(PORT_CONFIG["upstream_repo"])
DATA_SLUG: str = str(PORT_CONFIG["data_slug"])
INI_NAME: str = str(PORT_CONFIG["ini_name"])
RUNTIME_LIB_NAME: str = str(PORT_CONFIG["runtime_lib"])
XLATE_BIN_NAME: str = str(PORT_CONFIG["xlate_bin"])
ENV_PREFIX: str = str(PORT_CONFIG["env_prefix"])
C_PREFIX: str = str(PORT_CONFIG["c_prefix"])
FLEXIBLE_MEMORY_BYTES: int = int(PORT_CONFIG.get("flexible_memory_bytes", 754974720))

REMOTE_TITLE_ROOT = f"/data/homebrew/{TITLE_ID}"
REMOTE_DATA_ROOT = f"/data/{DATA_SLUG}"


def env_get(suffix: str, default: str = "") -> str:
    """Read `<ENV_PREFIX>_<suffix>` from environment (or legacy `PS5_<suffix>` fallback)."""
    primary = os.environ.get(f"{ENV_PREFIX}_{suffix}", "").strip()
    if primary:
        return primary
    return os.environ.get(f"PS5_{suffix}", default).strip()


__all__ = [
    "APP_NAME",
    "APP_TITLE",
    "C_PREFIX",
    "DATA_SLUG",
    "DEFAULT_PORT_CONFIG",
    "ENV_PREFIX",
    "FLEXIBLE_MEMORY_BYTES",
    "INI_NAME",
    "PORT_CONFIG",
    "PORT_SLUG",
    "PROJECT_ROOT",
    "REMOTE_DATA_ROOT",
    "REMOTE_TITLE_ROOT",
    "RUNTIME_LIB_NAME",
    "TITLE_ID",
    "UPSTREAM_REPO_NAME",
    "XLATE_BIN_NAME",
    "__version__",
    "env_get",
    "load_port_config",
]
