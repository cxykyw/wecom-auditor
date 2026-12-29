"""按 AXWindows 逐窗遍历企业微信控件树（跳过菜单栏，避免预算被菜单吃光）。"""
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
from adapters.wecom_mac import mac_bridge
from core.config import load_config

SKIP_ROLES = {"AXMenuBar", "AXMenu", "AXMenuItem", "AXMenuBarItem"}


def main():
    tag = sys.argv[1] if len(sys.argv) > 1 else "win_dump"
    subprocess.run(["open", "-a", "企业微信"], check=False)
    time.sleep(0.8)
    running = [a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"]
    pid = int(running[0].processIdentifier())
    app_el = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app_el, 5.0)

    windows = ax_get(app_el, AS.kAXWindowsAttribute) or []
    all_win_results = []
    for wi, w in enumerate(windows):
        x, y, ww, wh = ax_point_size(w)
        if ww < 200 or wh < 150:
            continue
        count = [0]
        items = []

        def walk(el, depth):
            if count[0] >= 12000 or depth > 28:
                return
            role = str(ax_get(el, AS.kAXRoleAttribute) or "")
            if role in SKIP_ROLES:
                return
            count[0] += 1
            bx, by, bw, bh = ax_point_size(el)
            node_texts = []
            for attr in (AS.kAXTitleAttribute, AS.kAXValueAttribute, AS.kAXDescriptionAttribute):
                v = ax_get(el, attr)
                if isinstance(v, str) and v.strip() and not v.startswith("http"):
                    s = v.strip()
                    if role == "AXStaticText" or attr == AS.kAXValueAttribute or len(s) < 80:
                        node_texts.append(s)
            if node_texts:
                uniq = list(dict.fromkeys(node_texts))
                items.append({"role": role, "bbox": [round(bx, 1), round(by, 1), round(bw, 1), round(bh, 1)], "texts": uniq})
            for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:600]:
                walk(c, depth + 1)

        walk(w, 0)
        items.sort(key=lambda it: (round((it["bbox"][1] + it["bbox"][3] / 2) / 8.0), it["bbox"][0]))
        lines = []
        for it in items:
            joined = "  ".join(it["texts"])
            if not joined.replace(".", "", 1).isdigit():
                lines.append({"bbox": it["bbox"], "role": it["role"], "text": joined[:400]})

        all_win_results.append({"index": wi, "bbox": [x, y, ww, wh], "node_count": count[0], "lines": lines})

    # 用 CGWindowList 的 window_id 做精确截图并 OCR
    from tools.mac_wecom_click_read import capture_and_ocr
    cap = capture_and_ocr(tag + "_shot")

    (OUT_DIR / f"{tag}.json").write_text(json.dumps({"ax_windows": all_win_results, "shots": cap["shots"]}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"完成：{len(all_win_results)} 个 AX 窗口，截图 {len(cap['shots'])} 张", flush=True)
    for wr in all_win_results:
        print(f"--- AX window {wr['index']} bbox={wr['bbox']} nodes={wr['node_count']} lines={len(wr['lines'])} ---", flush=True)
        if wr["bbox"][2] < 800 and wr["bbox"][3] < 800:
            for l in wr["lines"][:120]:
                print("   ", l["bbox"], l["text"][:100], flush=True)


if __name__ == "__main__":
    main()
