"""点击详情窗口右上角第 3 个 AXLink（导出/下载图标）观察系统行为（不确认任何业务动作）。"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import AppKit
import ApplicationServices as AS

from tools.mac_wecom_reader import ax_get, ax_point_size, OUT_DIR

app_el = AS.AXUIElementCreateApplication(24790)
AS.AXUIElementSetMessagingTimeout(app_el, 4.0)

target = None
wins = ax_get(app_el, AS.kAXWindowsAttribute) or []
for w in wins:
    x, y, ww, wh = ax_point_size(w)
    if 600 < ww < 750 and 550 < ww and wh < 700:
        def find_link(el, d=0):
            global target
            if target is not None or d > 16:
                return
            role = ax_get(el, AS.kAXRoleAttribute)
            bx, by, bw, bh = ax_point_size(el)
            if role == "AXLink" and abs(bx - 1096.0) < 4 and abs(by - 295.0) < 5:
                target = el
                return
            for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]:
                find_link(c, d + 1)
        find_link(w)
        break

log = {"pressed": False, "snapshot": {}}
if target is not None:
    AS.AXUIElementPerformAction(target, "AXPress")
    log["pressed"] = True
    time.sleep(4.0)

    # 检查是否弹出 Sheet / 对话框 / 新窗口，并截屏详情窗口及弹窗
    p = OUT_DIR / f"after_export_click_{int(time.time())}.png"
    # 找所有当前窗口（含 dialog）
    ax_wins_after = ax_get(app_el, AS.kAXWindowsAttribute) or []
    snaps = []
    from adapters.wecom_mac import mac_bridge
    cg_wins = mac_bridge.get_status().get("windows", [])
    for cw in cg_wins:
        if cw["pid"] == 24790:
            op = OUT_DIR / f"wecom_win_{cw['window_id']}_{int(time.time())}.png"
            subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(cw["window_id"]), str(op)], capture_output=True)
            # 收集窗口内文本/按钮
            texts = []
            def collect_t(el, d=0):
                if d > 16:
                    return
                for a in (AS.kAXTitleAttribute, AS.kAXValueAttribute):
                    v = ax_get(el, a)
                    if isinstance(v, str) and v.strip() and len(v) < 100:
                        texts.append(v.strip())
                        break
                for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]:
                    collect_t(c, d + 1)
            for aw in ax_wins_after:
                xx, yy, aww, ahh = ax_point_size(aw)
                if abs(xx - cw["x"]) < 5 and abs(yy - cw["y"]) < 5:
                    collect_t(aw)
            snaps.append({"window": cw, "path": str(op), "texts": list(dict.fromkeys(texts))[:120]})
    log["snapshot"] = snaps

# 下载目录最新文件
dl = subprocess.run(["ls", "-lt", str(Path.home() / "Downloads")], capture_output=True, text=True).stdout
log["downloads_head"] = dl.splitlines()[:8]
(OUT_DIR / "export_click_result.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
print("done pressed=", log["pressed"], flush=True)
