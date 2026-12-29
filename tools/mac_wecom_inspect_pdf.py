"""诊断 PDF 附件节点的 AX 角色/父链/动作/URL，并列出系统所有可见大窗口与实时截图。"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import AppKit
import ApplicationServices as AS
import Quartz

PROJECT_ROOT = Path(__file__).resolve().parent.parent
import sys
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.mac_wecom_reader import ax_get, ax_point_size, OUT_DIR

running = [a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"]
pid = int(running[0].processIdentifier())
app_el = AS.AXUIElementCreateApplication(pid)
AS.AXUIElementSetMessagingTimeout(app_el, 5.0)

report = {"pdf_chain": [], "all_cg_windows": [], "all_running_apps": []}
for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications():
    if a.bundleIdentifier() and any(k in a.bundleIdentifier().lower() for k in ("we", "qq", "tencent", "preview", "quick")):
        report["all_running_apps"].append({"bundle": a.bundleIdentifier(), "pid": int(a.processIdentifier()), "name": a.localizedName()})

win_list = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID) or []
for w in win_list:
    b = w.get("kCGWindowBounds", {})
    ww, wh = int(b.get("Width", 0)), int(b.get("Height", 0))
    if int(w.get("kCGWindowLayer", 1)) == 0 and ww >= 300 and wh >= 200:
        report["all_cg_windows"].append({"id": int(w.get("kCGWindowNumber", 0)), "pid": int(w.get("kCGWindowOwnerPID", 0)), "owner": str(w.get("kCGWindowOwnerName", "")), "title": str(w.get("kCGWindowName", "") or ""), "w": ww, "h": wh, "x": int(b.get("X", 0)), "y": int(b.get("Y", 0))})

def walk(el, depth=0):
    if depth > 25:
        return False
    for attr in (AS.kAXTitleAttribute, AS.kAXValueAttribute):
        v = ax_get(el, attr)
        if isinstance(v, str) and ".pdf" in v.lower():
            # 向上追溯父链
            chain = []
            cur = el
            for _ in range(7):
                if cur is None:
                    break
                role = str(ax_get(cur, AS.kAXRoleAttribute) or "")
                err, acts = AS.AXUIElementCopyActionNames(cur, None)
                actions = list(acts) if err == 0 and acts else []
                url = ax_get(cur, AS.kAXURLAttribute)
                url_s = str(url)[:200] if url else None
                attrs = ax_get(cur, "AXAttributeNames")
                extra_keys = []
                if isinstance(attrs, list):
                    extra_keys = [str(k) for k in attrs if any(s in str(k).lower() for s in ("url", "file", "path", "link", "action"))]
                chain.append({"role": role, "bbox": [round(v, 1) for v in ax_point_size(cur)], "actions": actions, "url": url_s, "extra_attrs": extra_keys})
                cur = ax_get(cur, AS.kAXParentAttribute)
            report["pdf_chain"].append({"matched": v, "chain": chain})
            return True
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:500]:
        if walk(c, depth + 1):
            return True
    return False

walk(app_el)
p = OUT_DIR / "pdf_inspect_now.png"
subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", "3027", str(p)], capture_output=True)
report["screenshot"] = str(p) if p.exists() else ""
(OUT_DIR / "pdf_inspect.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
print("done", json.dumps(report["all_cg_windows"], ensure_ascii=False), flush=True)
