"""点击右侧消息流中的审批卡片标题进入详情页并只读抓取。"""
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

from tools.mac_wecom_reader import ax_get, ax_point_size, dump_wecom_ax, flatten_lines, OUT_DIR
from tools.mac_wecom_click_read import click_point, capture_and_ocr


def main():
    tag = "detail_full"
    subprocess.run(["open", "-a", "企业微信"], check=False)
    time.sleep(1.0)
    running = [a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"]
    pid = int(running[0].processIdentifier())
    app_el = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app_el, 5.0)

    matches = []
    def find(el, depth=0):
        if depth > 26:
            return
        v = ax_get(el, AS.kAXValueAttribute) or ax_get(el, AS.kAXTitleAttribute)
        x, y, w, h = ax_point_size(el)
        if isinstance(v, str) and v.strip() == "rick的报销申请" and x > 700 and 280 < y < 360:
            matches.append((el, (x, y, w, h)))
        for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:400]:
            find(c, depth + 1)
    find(app_el)

    clicked = None
    if matches:
        el, (x, y, w, h) = matches[0]
        click_point(x + 40, y + h / 2)
        clicked = [x + 40, y + h / 2]
        print(f"已点击右侧卡片标题坐标 {clicked}", flush=True)
    else:
        print("未在预期坐标找到右侧卡片标题，尝试固定坐标点击", flush=True)
        click_point(860, 307)
        clicked = [860, 307]
    time.sleep(3.5)

    # 如果打开了新窗口，可能属于 WeCom 的另一个 PID（如 WeWorkWeb / 企业微信）
    tree, flat = dump_wecom_ax(pid, max_nodes=20000, max_depth=28)
    lines = flatten_lines(flat)
    ax_path = OUT_DIR / f"{tag}_ax_tree.json"
    ax_path.write_text(json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")

    # 同时检查所有企业微信相关进程是否有新窗口
    from adapters.wecom_mac import mac_bridge
    st = mac_bridge.get_status()
    cap = capture_and_ocr(tag)
    ax_hints = mac_bridge.extract_form_hints_from_text("\n".join(lines))
    best_shot = next((s for s in cap["shots"] if s["hints"]), cap["shots"][0] if cap["shots"] else None)
    merged = {**ax_hints, **(best_shot["hints"] if best_shot else {})}

    result = {
        "ok": True,
        "clicked_point": clicked,
        "windows": cap["windows"],
        "ax_text_lines": lines[:4000],
        "ax_hints": ax_hints,
        "best_shot_path": best_shot["path"] if best_shot else "",
        "best_shot_ocr_text": best_shot["ocr_text"] if best_shot else "",
        "best_shot_mean_conf": best_shot["mean_conf"] if best_shot else 0.0,
        "merged_hints": merged,
        "all_shots": [{"path": s["path"], "window_id": s["window"]["window_id"], "hints": s["hints"], "ocr_text": s["ocr_text"][:1500]} for s in cap["shots"]],
    }
    (OUT_DIR / f"{tag}_result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"完成：lines={len(lines)} hints={merged} shots={len(cap['shots'])}", flush=True)


if __name__ == "__main__":
    main()
