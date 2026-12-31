"""AI Token 消耗统计（轻量本地持久化，按自然日累计）。"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()
_FILE: Path | None = None


def init_token_usage(path: Path):
    global _FILE
    _FILE = Path(path)


def _load() -> dict:
    if _FILE is None or not _FILE.is_file():
        return {"days": {}, "by_source": {}}
    try:
        return json.loads(_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"days": {}, "by_source": {}}


def record_usage_from_resp(data: dict | None, source: str = "other", est_in: int = 0, est_out: int = 0):
    """从 OpenAI 兼容响应的 usage 字段记录 token；缺失时按字符粗估。"""
    usage = (data or {}).get("usage") or {}
    inp = int(usage.get("prompt_tokens") or 0)
    out = int(usage.get("completion_tokens") or 0)
    est = False
    if inp == 0 and out == 0 and (est_in or est_out):
        inp, out, est = int(est_in), int(est_out), True
    tot = int(usage.get("total_tokens") or (inp + out))
    with _LOCK:
        d = _load()
        today = time.strftime("%Y-%m-%d")
        day = d.setdefault("days", {}).setdefault(today, {"prompt": 0, "completion": 0, "total": 0, "calls": 0})
        day["prompt"] += inp
        day["completion"] += out
        day["total"] += tot
        day["calls"] += 1
        src = d.setdefault("by_source", {}).setdefault(source, {"prompt": 0, "completion": 0, "total": 0, "calls": 0})
        src["prompt"] += 0 if est else inp
        src["completion"] += 0 if est else out
        src["total"] += tot
        src["calls"] += 1
        # 保留最近 90 天
        days = d["days"]
        if len(days) > 90:
            for k in sorted(days.keys())[:-90]:
                days.pop(k, None)
        if _FILE is not None:
            try:
                tmp = _FILE.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
                tmp.replace(_FILE)
            except Exception:
                pass


def get_token_usage_summary() -> dict:
    with _LOCK:
        d = _load()
    days = d.get("days") or {}
    today = time.strftime("%Y-%m-%d")
    t = days.get(today) or {"prompt": 0, "completion": 0, "total": 0, "calls": 0}
    total = {"prompt": 0, "completion": 0, "total": 0, "calls": 0}
    for v in days.values():
        for k in total:
            total[k] += int(v.get(k) or 0)
    # 最近 7 天
    last7 = [{"date": k, **days[k]} for k in sorted(days.keys(), reverse=True)[:7]]
    src = d.get("by_source") or {}
    return {
        "today": t,
        "total": total,
        "last7_days": last7,
        "by_source": sorted(src.items(), key=lambda kv: -kv[1].get("total", 0)),
    }
