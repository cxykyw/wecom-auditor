"""在终端宿主中打开企业微信指定审批卡片/入口并只读抓取详情。

用法（由 .command 在 Terminal 中调用）：
  python tools/mac_wecom_click_read.py "<要点击的卡片文字>" [标签]
"""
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
import Quartz

from tools.mac_wecom_reader import ax_get, ax_point_size, dump_wecom_ax, flatten_lines, OUT_DIR
from core.config import load_config


def click_point(x: float, y: float):
    pt = Quartz.CGPointMake(x, y)
    for ev_type in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
        ev = Quartz.CGEventCreateMouseEvent(None, ev_type, pt, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.06)


def find_text_nodes(el, needle: str, found: list, depth: int = 0, max_depth: int = 26):
    if depth > max_depth:
        return
    role = str(ax_get(el, AS.kAXRoleAttribute) or "")
    for attr in (AS.kAXTitleAttribute, AS.kAXValueAttribute, AS.kAXDescriptionAttribute):
        v = ax_get(el, attr)
        if isinstance(v, str) and needle in v:
            found.append((el, role, v.strip(), ax_point_size(el)))
            break
    children = ax_get(el, AS.kAXChildrenAttribute) or []
    if children and len(children) < 3000:
        for c in children[:500]:
            find_text_nodes(c, needle, found, depth + 1, max_depth)


def capture_and_ocr(tag: str) -> dict:
    from adapters.wecom_mac import mac_bridge
    from ingestion.ocr import TesseractOCR

    st = mac_bridge.get_status()
    wins = sorted(st.get("windows", []), key=lambda w: w["width"] * w["height"], reverse=True)
    ocr = TesseractOCR(load_config())
    shots = []
    for i, w in enumerate(wins[:3]):
        if w["width"] < 320 or w["height"] < 260:
            continue
        p = OUT_DIR / f"{tag}_{i}_{int(time.time())}.png"
        r = subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(w["window_id"]), str(p)], capture_output=True, text=True)
        if r.returncode == 0 and p.exists() and p.stat().st_size > 5000:
            blocks, conf = ocr.recognize(str(p))
            text = "\n".join(b["text"] for b in blocks)
            hints = mac_bridge.extract_form_hints_from_text(text)
            shots.append({"window": w, "path": str(p), "ocr_text": text, "mean_conf": conf, "hints": hints})
    return {"windows": wins, "shots": shots}


def main():
    target = sys.argv[1] if len(sys.argv) > 1 else "rick的报销申请"
    tag = sys.argv[2] if len(sys.argv) > 2 else "detail"
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_json = OUT_DIR / f"{tag}_result.json"
    out_json.unlink(missing_ok=True)

    subprocess.run(["open", "-a", "企业微信"], check=False)
    time.sleep(1.2)
    running = [a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"]
    if not running:
        raise RuntimeError("企业微信未运行")
    pid = int(running[0].processIdentifier())
    app_el = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app_el, 5.0)

    # 若已存在打开的审批详情窗口/页面且包含目标文字，可直接抓；否则先点击卡片文字打开
    found = []
    find_text_nodes(app_el, target, found)
    clicked = None
    if found:
        # 优先选可见尺寸合理的主窗口内匹配项
        el, role, text, (x, y, w, h) = found[0]
        click_point(x + min(max(w / 2, 10), 90), y + h / 2)
        clicked = {"text": text[:80], "role": role, "bbox": [round(x, 1), round(y, 1), round(w, 1), round(h, 1)]}
        print(f"已点击导航目标：{clicked}", flush=True)
        time.sleep(3.0)

    tree, flat = dump_wecom_ax(pid, max_nodes=20000, max_depth=26)
    lines = flatten_lines(flat)
    ax_path = OUT_DIR / f"{tag}_ax_tree.json"
    ax_path.write_text(json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")

    cap = capture_and_ocr(tag)
    from adapters.wecom_mac import mac_bridge

    ax_hints = mac_bridge.extract_form_hints_from_text("\n".join(lines))
    best_shot = next((s for s in cap["shots"] if s["hints"]), cap["shots"][0] if cap["shots"] else None)
    merged = {**ax_hints, **(best_shot["hints"] if best_shot else {})}

    result = {
        "ok": True,
        "target": target,
        "clicked": clicked,
        "windows": cap["windows"],
        "ax_text_lines": lines[:3000],
        "ax_hints": ax_hints,
        "best_shot_path": best_shot["path"] if best_shot else "",
        "best_shot_ocr_text": best_shot["ocr_text"] if best_shot else "",
        "best_shot_mean_conf": best_shot["mean_conf"] if best_shot else 0.0,
        "merged_hints": merged,
        "all_shots": [{"path": s["path"], "window_id": s["window"]["window_id"], "hints": s["hints"]} for s in cap["shots"]],
    }
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"完成：{out_json}，控件文本 {len(lines)} 行，合并字段 {merged}", flush=True)


if __name__ == "__main__":
    main()
