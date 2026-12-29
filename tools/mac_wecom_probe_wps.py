"""只读检查 WPS 窗口 AX 文本，以及企业微信详情页右上角图标的含义。"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import ApplicationServices as AS

from tools.mac_wecom_reader import ax_get, ax_point_size, OUT_DIR
from tools.mac_wecom_dump_windows import SKIP_ROLES

result = {"wps_lines": [], "wecom_top_icons": []}


def walk(el, depth, budget, collect):
    if budget[0] >= 4000 or depth > 20:
        return
    role = str(ax_get(el, AS.kAXRoleAttribute) or "")
    if role in SKIP_ROLES:
        return
    budget[0] += 1
    x, y, w, h = ax_point_size(el)
    parts = []
    for attr in (AS.kAXTitleAttribute, AS.kAXValueAttribute, AS.kAXDescriptionAttribute, AS.kAXHelpAttribute):
        v = ax_get(el, attr)
        if isinstance(v, str) and v.strip():
            parts.append(v.strip()[:120])
    if parts:
        collect.append({"role": role, "bbox": [round(x, 1), round(y, 1), round(w, 1), round(h, 1)], "text": " | ".join(dict.fromkeys(parts))[:200], "id": str(ax_get(el, AS.kAXIdentifierAttribute) or "")})
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:300]:
        walk(c, depth + 1, budget, collect)


# WPS 进程
wps_apps = subprocess.run(["pgrep", "-f", "MacOS/wpsoffice$"], capture_output=True, text=True).stdout.split()
if not wps_apps:
    wps_apps = ["31615"]
for pid_s in wps_apps[:1]:
    pid = int(pid_s)
    wps_el = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(wps_el, 3.0)
    out = []
    walk(wps_el, 0, [0], out)
    result["wps_lines"] = out

# 企业微信详情窗右上角图标
wx_el = AS.AXUIElementCreateApplication(24790)
AS.AXUIElementSetMessagingTimeout(wx_el, 3.0)
wins = ax_get(wx_el, AS.kAXWindowsAttribute) or []
for w in wins:
    x, y, ww, wh = ax_point_size(w)
    if 600 < ww < 750:
        all_nodes = []
        walk(w, 0, [0], all_nodes)
        for n in all_nodes:
            bx, by, bw, bh = n["bbox"]
            if by < 310 or n["role"] in ("AXButton", "AXImage"):
                result["wecom_top_icons"].append(n)

(OUT_DIR / "wps_probe.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"WPS nodes={len(result['wps_lines'])}, wecom icons/nodes={len(result['wecom_top_icons'])}", flush=True)
