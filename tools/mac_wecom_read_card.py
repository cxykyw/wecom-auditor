"""读取右侧消息流中指定标题的审批卡片详情（AX 全窗口文本 + 窗口截图 OCR）。"""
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
from tools.mac_wecom_click_read import click_point
from tools.mac_wecom_dump_windows import SKIP_ROLES
from adapters.wecom_mac import mac_bridge
from core.config import load_config
from ingestion.ocr import TesseractOCR


def collect_window(w_el) -> list[dict]:
    items = []

    def walk(el, depth):
        if depth > 28:
            return
        role = str(ax_get(el, AS.kAXRoleAttribute) or "")
        if role in SKIP_ROLES:
            return
        bx, by, bw, bh = ax_point_size(el)
        node_texts = []
        for attr in (AS.kAXTitleAttribute, AS.kAXValueAttribute, AS.kAXDescriptionAttribute):
            v = ax_get(el, attr)
            if isinstance(v, str) and v.strip() and not v.startswith("http"):
                s = v.strip()
                if role == "AXStaticText" or attr == AS.kAXValueAttribute or len(s) < 80:
                    node_texts.append(s)
        if node_texts:
            items.append({"role": role, "bbox": [round(bx, 1), round(by, 1), round(bw, 1), round(bh, 1)], "texts": list(dict.fromkeys(node_texts))})
        for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:600]:
            walk(c, depth + 1)

    walk(w_el, 0)
    items.sort(key=lambda it: (round((it["bbox"][1] + it["bbox"][3] / 2) / 8.0), it["bbox"][0]))
    lines = []
    for it in items:
        joined = "  ".join(it["texts"])
        if not joined.replace(".", "", 1).isdigit():
            lines.append({"bbox": it["bbox"], "role": it["role"], "text": joined[:400]})
    return lines


def main():
    target = sys.argv[1]
    tag = sys.argv[2]
    out_file = OUT_DIR / f"{tag}_detail.json"
    out_file.unlink(missing_ok=True)

    subprocess.run(["open", "-a", "企业微信"], check=False)
    time.sleep(1.0)
    running = [a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"]
    pid = int(running[0].processIdentifier())
    app_el = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app_el, 5.0)

    # 先在主窗口里定位右侧消息流的卡片标题
    wins = ax_get(app_el, AS.kAXWindowsAttribute) or []
    main_w = None
    for w in wins:
        x, y, ww, wh = ax_point_size(w)
        if ww > 900:
            main_w = w
            break
    if main_w is None:
        raise RuntimeError("未找到企业微信主窗口")

    candidates = []
    def find_cards(el, depth=0):
        if depth > 26:
            return
        v = ax_get(el, AS.kAXValueAttribute) or ax_get(el, AS.kAXTitleAttribute)
        bx, by, bw, bh = ax_point_size(el)
        if isinstance(v, str) and v.strip() == target and bx > main_x(main_w) + 350:
            candidates.append((bx, by, bw, bh))
        for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:400]:
            find_cards(c, depth + 1)
    find_cards(main_w)
    if not candidates:
        raise RuntimeError(f"右侧消息流未找到标题为 {target} 的卡片，请先在企业微信里打开包含该卡片的会话")
    candidates.sort(key=lambda b: b[1])
    bx, by, bw, bh = candidates[0]
    click_point(bx + 40, by + bh / 2)
    print(f"已点击卡片标题 {target} @ ({bx + 40}, {by + bh / 2})", flush=True)
    time.sleep(3.5)

    # 重新枚举窗口，找到详情子窗口（非主窗口，且文本含“审批编号”或“申请编号”）
    wins = ax_get(app_el, AS.kAXWindowsAttribute) or []
    detail = None
    all_lines = {}
    for idx, w in enumerate(wins):
        x, y, ww, wh = ax_point_size(w)
        if ww < 300 or wh < 250 or ww > 1000:
            continue
        lines = collect_window(w)
        all_lines[idx] = {"bbox": [x, y, ww, wh], "lines": lines}
        texts = " ".join(l["text"] for l in lines)
        if w is not main_w and ("审批编号" in texts or "申请编号" in texts or "审批流程" in texts):
            detail = (idx, w, [x, y, ww, wh], lines)

    # CGWindowList 截图
    cg_list = mac_bridge.get_status().get("windows", [])
    shots = []
    ocr = TesseractOCR(load_config())
    for cw in cg_list:
        ww, wh = cw["width"], cw["height"]
        if ww < 300 or wh < 250 or ww > 1000:
            continue
        p = OUT_DIR / f"{tag}_win{cw['window_id']}_{int(time.time())}.png"
        r = subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(cw["window_id"]), str(p)], capture_output=True)
        if r.returncode == 0 and p.exists() and p.stat().st_size > 5000:
            blocks, conf = ocr.recognize(str(p))
            ocr_text = "\n".join(b["text"] for b in blocks)
            shots.append({"window_id": cw["window_id"], "bbox": [cw["x"], cw["y"], ww, wh], "path": str(p), "ocr_text": ocr_text, "mean_conf": conf, "hints": mac_bridge.extract_form_hints_from_text(ocr_text)})

    result = {"ok": True, "target": target, "detail_found": detail is not None, "all_windows": all_lines, "shots": shots}
    if detail:
        result["detail_window"] = {"bbox": detail[2], "lines": detail[3]}
        # 优先挑尺寸与详情窗口接近的截图
        match_shot = next((s for s in shots if abs(s["bbox"][2] - detail[2][2]) < 30 and abs(s["bbox"][3] - detail[2][3]) < 30), shots[0] if shots else None)
        result["detail_shot"] = match_shot
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"完成 detail_found={detail is not None} 截图数={len(shots)} -> {out_file}", flush=True)


def main_x(w):
    return ax_point_size(w)[0]


if __name__ == "__main__":
    main()
