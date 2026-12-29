"""后台自动 AI 复核队列：单据入库/被查看时自动排队生成建议，前端轮询取结果，无需人工点击。"""
from __future__ import annotations

import json
import queue
import re
import threading
from pathlib import Path
from typing import Any, Callable

from audit.ai_assist import compute_context_hash, get_ai_config, request_ai_review


class AutoReviewer:
    def __init__(self, cfg: dict, loader: Callable[[str], dict | None], ai_dir: str | Path, workers: int = 2, review_fn: Callable | None = None):
        self.cfg = cfg
        self.loader = loader
        self.ai_dir = Path(ai_dir)
        self.ai_dir.mkdir(parents=True, exist_ok=True)
        self.review_fn = review_fn or request_ai_review
        self.q: queue.PriorityQueue = queue.PriorityQueue()
        self.lock = threading.Lock()
        self._queued_or_running: set[str] = set()
        self.errors: dict[str, str] = {}
        self._seq = 0
        self._threads: list[threading.Thread] = []
        for i in range(max(1, workers)):
            t = threading.Thread(target=self._worker, daemon=True, name=f"ai-auto-{i}")
            t.start()
            self._threads.append(t)

    def path_for(self, approval_id: str) -> Path:
        safe = re.sub(r"[^0-9A-Za-z_-]", "_", approval_id)[:80] or "unknown"
        return self.ai_dir / f"{safe}.json"

    def read_saved(self, approval_id: str) -> dict | None:
        fp = self.path_for(approval_id)
        if fp.is_file():
            try:
                return json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    def _save(self, record: dict) -> None:
        fp = self.path_for(str(record.get("approval_id") or ""))
        tmp = fp.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(fp)

    def is_pending(self, approval_id: str) -> bool:
        with self.lock:
            return approval_id in self._queued_or_running

    def get_error(self, approval_id: str) -> str:
        with self.lock:
            return self.errors.get(approval_id, "")

    def clear_error(self, approval_id: str) -> None:
        with self.lock:
            self.errors.pop(approval_id, None)

    def needs_review(self, approval_id: str, detail: dict | None = None) -> bool:
        ai = get_ai_config(self.cfg)
        if not ai.get("enabled"):
            return False
        saved = self.read_saved(approval_id)
        if not saved or saved.get("is_demo") or not saved.get("context_hash"):
            return True
        if saved.get("model") != ai.get("model"):
            return True
        if detail is not None:
            return saved.get("context_hash") != compute_context_hash(detail, self.cfg)
        return False

    def enqueue(self, approval_id: str, priority: int = 0, force: bool = False) -> bool:
        with self.lock:
            if approval_id in self._queued_or_running:
                return False
            self._queued_or_running.add(approval_id)
            self.errors.pop(approval_id, None)
        self._seq += 1
        self.q.put((priority, self._seq, approval_id, force))
        return True

    def ensure_for_detail(self, detail: dict) -> bool:
        if not detail:
            return False
        aid = detail.get("approval", {}).get("id")
        ai = get_ai_config(self.cfg)
        if not aid or not ai.get("enabled") or not ai.get("auto", True):
            return False
        if self.needs_review(aid, detail):
            return self.enqueue(aid, priority=0)
        return False

    def ensure_for_ids(self, approval_ids: list[str]) -> None:
        ai = get_ai_config(self.cfg)
        if not ai.get("enabled") or not ai.get("auto", True):
            return
        for aid in approval_ids[:50]:
            if self.needs_review(aid, None):
                self.enqueue(aid, priority=10)

    def run_now(self, approval_id: str, detail: dict | None = None) -> dict[str, Any]:
        d = detail if detail is not None else self.loader(approval_id)
        if not d:
            raise ValueError("审批不存在")
        rec = self.review_fn(d, self.cfg)
        self._save(rec)
        self.clear_error(approval_id)
        return rec

    def _worker(self) -> None:
        while True:
            _pri, _seq, aid, force = self.q.get()
            try:
                detail = self.loader(aid)
                if detail and (force or self.needs_review(aid, detail)):
                    rec = self.review_fn(detail, self.cfg)
                    self._save(rec)
                    self.clear_error(aid)
            except Exception as exc:
                with self.lock:
                    self.errors[aid] = str(exc)[:300]
            finally:
                with self.lock:
                    self._queued_or_running.discard(aid)
                self.q.task_done()


GLOBAL: AutoReviewer | None = None


def init_global(cfg: dict, loader: Callable[[str], dict | None], ai_dir: str | Path) -> AutoReviewer:
    global GLOBAL
    if GLOBAL is None:
        GLOBAL = AutoReviewer(cfg, loader, ai_dir)
    return GLOBAL


def ensure_for_detail(detail: dict) -> None:
    if GLOBAL is not None:
        GLOBAL.ensure_for_detail(detail)


def ensure_for_ids(aids: list[str]) -> None:
    if GLOBAL is not None:
        GLOBAL.ensure_for_ids(aids)


def is_pending(aid: str) -> bool:
    return GLOBAL.is_pending(aid) if GLOBAL is not None else False


def get_error(aid: str) -> str:
    return GLOBAL.get_error(aid) if GLOBAL is not None else ""
