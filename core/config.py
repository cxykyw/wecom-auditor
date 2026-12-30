from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _deep_merge(base: dict, override: dict) -> dict:
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    cfg_path = Path(path) if path else PROJECT_ROOT / "config" / "app.yaml"
    if not cfg_path.is_absolute():
        cfg_path = PROJECT_ROOT / cfg_path
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    if path is None:
        # 本机私有覆盖（如 API 密钥），不入库，避免公开仓库泄露密钥。
        local_path = PROJECT_ROOT / "config" / "local.yaml"
        if local_path.is_file():
            with open(local_path, "r", encoding="utf-8") as f:
                _deep_merge(cfg, yaml.safe_load(f) or {})
    cfg["_project_root"] = str(PROJECT_ROOT)
    data_dir = Path(cfg.get("app", {}).get("data_dir", "./data"))
    if not data_dir.is_absolute():
        data_dir = PROJECT_ROOT / data_dir
    cfg.setdefault("app", {})["data_dir"] = str(data_dir.resolve())
    return cfg


def save_local_override(updates: dict[str, Any]) -> Path:
    """把运行时修改的配置项（如 app.data_dir）合并写入 config/local.yaml，重启后依然生效。"""
    local_path = PROJECT_ROOT / "config" / "local.yaml"
    existing: dict[str, Any] = {}
    if local_path.is_file():
        with open(local_path, "r", encoding="utf-8") as f:
            existing = yaml.safe_load(f) or {}
    _deep_merge(existing, updates)
    local_path.parent.mkdir(parents=True, exist_ok=True)
    with open(local_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(existing, f, allow_unicode=True, sort_keys=False)
    return local_path


def load_rules_config(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else PROJECT_ROOT / "config" / "rules.yaml"
    with open(p, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def ensure_data_dirs(cfg: dict[str, Any]) -> dict[str, Path]:
    root = Path(cfg["app"]["data_dir"])
    dirs = {
        "root": root,
        "database": root / "database",
        "raw": root / "raw",
        "extracted": root / "extracted",
        "reports": root / "reports",
        "quarantine": root / "quarantine",
        "downloads_tmp": root / "downloads_tmp",
        "screenshots": root / "screenshots",
        "imports": root / "imports",
    }
    for p in dirs.values():
        p.mkdir(parents=True, exist_ok=True)
    return dirs
