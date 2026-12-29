from __future__ import annotations

import time
from pathlib import Path

from sqlalchemy import select

from core.errors import AuditorError
from persistence.db import SystemEvent, utc_now


class MockDesktopDriver:
    """模拟桌面驱动：记录窗口动作、焦点与诊断快照，不调用 Pywinauto。

    通过统一 DesktopDriver 接口供 ApplicationAdapter 使用，未来 Windows 端替换为
    PywinautoDriver 时，业务编排层无需改动。
    """

    def __init__(self, session_factory, run_id: str, action_delay_ms: int = 0):
        self.Session = session_factory
        self.run_id = run_id
        self.action_delay_ms = action_delay_ms
        self.connected = False
        self.current_window = ""
        self.current_page = "未连接"
        self.actions: list[str] = []

    def _delay(self):
        if self.action_delay_ms > 0:
            time.sleep(min(self.action_delay_ms, 500) / 1000.0)

    def log_event(self, event_type: str, message: str, level: str = "INFO"):
        import uuid

        with self.Session() as s:
            s.add(
                SystemEvent(
                    event_id="ev_" + uuid.uuid4().hex[:16],
                    run_id=self.run_id,
                    level=level,
                    event_type=event_type,
                    message=message,
                    created_at=utc_now(),
                )
            )
            s.commit()

    def connect(self) -> None:
        self.connected = True
        self.current_window = "企业微信（模拟）- 已登录"
        self.actions.append("connect: 企业微信模拟客户端")
        self.log_event("RPA_CONNECT", "已连接模拟企业微信客户端，当前账号登录态正常")

    def find_window(self, title_or_process: str):
        if not self.connected:
            raise AuditorError("桌面驱动未连接", error_code="RPA_WINDOW_NOT_FOUND")
        return {"title": self.current_window or title_or_process, "handle": "mock-hwnd-001"}

    def click(self, control) -> None:
        self._delay()
        label = control.get("label", str(control)) if isinstance(control, dict) else str(control)
        self.actions.append(f"click: {label}")

    def set_text(self, control, value: str) -> None:
        self._delay()
        label = control.get("label", str(control)) if isinstance(control, dict) else str(control)
        self.actions.append(f"type: {label} <- {value}")

    def read_text(self, control) -> str:
        return control.get("text", "") if isinstance(control, dict) else ""

    def wait_until(self, predicate, timeout: float) -> bool:
        deadline = time.time() + min(timeout, 2.0)
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.03)
        return bool(predicate())

    def screenshot(self, path: str) -> str:
        # MVP 模拟驱动输出可读的 HTML 诊断快照（Windows 真实驱动替换为 PNG 截图）。
        p = Path(path).with_suffix(".html")
        p.parent.mkdir(parents=True, exist_ok=True)
        rows = "".join(f"<li>{a}</li>" for a in self.actions[-30:])
        p.write_text(
            f"<html><meta charset='utf-8'><body><h3>诊断快照（模拟）</h3><p>窗口：{self.current_window}</p><p>页面：{self.current_page}</p><ul>{rows}</ul></body></html>",
            encoding="utf-8",
        )
        return str(p)

    def dump_tree(self, path: str) -> str:
        p = Path(path).with_suffix(".json")
        import json

        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"window": self.current_window, "page": self.current_page, "actions": self.actions[-50:]}, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(p)
