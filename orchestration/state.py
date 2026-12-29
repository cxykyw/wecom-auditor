from __future__ import annotations

import threading
from datetime import datetime


class _RunnerState:
    def __init__(self):
        self._lock = threading.Lock()
        self._data = {
            "running": False,
            "run_id": "",
            "phase": "",
            "action": "空闲",
            "current_approval_id": "",
            "processed": 0,
            "total": 0,
            "started_at": "",
            "ended_at": "",
            "last_error": "",
            "report_path": "",
        }

    def begin(self, run_id: str, resume: bool = False):
        with self._lock:
            self._data.update(
                {
                    "running": True,
                    "run_id": run_id,
                    "phase": "CREATED",
                    "action": ("正在断点续跑" if resume else "正在启动批次"),
                    "current_approval_id": "",
                    "processed": 0,
                    "total": 0,
                    "started_at": datetime.now().isoformat(timespec="seconds"),
                    "ended_at": "",
                    "last_error": "",
                    "report_path": "",
                }
            )

    def update(self, **kwargs):
        with self._lock:
            self._data.update(kwargs)

    def finish(self, ok: bool, report_path: str = "", error: str = ""):
        with self._lock:
            self._data.update(
                {
                    "running": False,
                    "phase": "COMPLETED" if ok else ("PARTIAL" if not error else "FAILED"),
                    "action": "批次完成" if ok else f"运行中断：{error}",
                    "current_approval_id": "",
                    "ended_at": datetime.now().isoformat(timespec="seconds"),
                    "last_error": error,
                    "report_path": report_path,
                }
            )

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._data)


runner_state = _RunnerState()
