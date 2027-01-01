"""抓取范围与数量配置持久化（data/fetch_config.json）。

- scope = "pending_only"：默认增量，只抓官方「待处理」里未抓过的新审批中单；
- scope = "history_done"：抓官方「已处理」列表里的历史审批单（已通过/已同意/已驳回等，用于事后复核金额与单据）；
- scope = "all_status"：不限状态混合抓取（先抓「待处理」未审单，不够数量再自动接着抓「已处理」列表的历史单补齐）。

max_cards 支持 1 ~ 50 张。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

VALID_SCOPES = {"pending_only", "history_done", "all_status"}

DEFAULT_FETCH_CONFIG: dict[str, Any] = {
    "scope": "pending_only",
    "max_cards": 10,
}


def fetch_config_path(cfg: dict) -> Path:
    return Path(cfg.get("app", {}).get("data_dir", "./data")) / "fetch_config.json"


def normalize_fetch_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULT_FETCH_CONFIG)
    if raw:
        for k in ("scope", "max_cards"):
            if k in raw and raw[k] is not None:
                out[k] = raw[k]
    scope = str(out.get("scope") or "pending_only").strip()
    if scope not in VALID_SCOPES:
        scope = "pending_only"
    out["scope"] = scope
    raw_mc = out.get("max_cards")
    try:
        mc = int(raw_mc if raw_mc is not None else 10)
    except Exception:
        mc = 10
    out["max_cards"] = max(1, min(mc, 50))
    return out


def load_fetch_config(cfg: dict) -> dict[str, Any]:
    p = fetch_config_path(cfg)
    raw: dict[str, Any] = {}
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
    return normalize_fetch_config(raw)


def save_fetch_config(cfg: dict, body: dict[str, Any]) -> dict[str, Any]:
    cur = load_fetch_config(cfg)
    merged = dict(cur)
    for k in ("scope", "max_cards"):
        if k in body and body[k] is not None:
            merged[k] = body[k]
    norm = normalize_fetch_config(merged)
    p = fetch_config_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(norm, ensure_ascii=False, indent=2), encoding="utf-8")
    return norm
