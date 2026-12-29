"""带遮挡自检的真实附件点击抓取：确保点击坐标最上层窗口就是目标窗口本身。"""
from __future__ import annotations

import json
import shutil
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

from tools.mac_wecom_reader import ax_get, ax_point_size, OUT_DIR
from tools.mac_wecom_download_att import find_existing_pdfs


def post_click(pt, click_state=1, button="left"):
    x, y = pt
    cgpt = Quartz.CGPointMake(x, y)
    if button == "left":
        down_t, up_t, btn = Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGMouseButtonLeft
    else:
        down_t, up_t, btn = Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGMouseButtonRight
    for t in (down_t, up_t):
        ev = Quartz.CGEventCreateMouseEvent(None, t, cgpt, btn)
        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, click_state)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.08)


def press_escape():
    for t in (Quartz.kCGEventKeyDown, Quartz.kCGEventKeyUp):
        ev = Quartz.CGEventCreateKeyboardEvent(None, 53, True if t == Quartz.kCGEventKeyDown else False)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)


def top_window_at(pt):
    x, y = pt
    wl = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID) or []
    for w in wl:
        if int(w.get("kCGWindowLayer", 1)) != 0:
            continue
        b = w.get("kCGWindowBounds", {})
        bx, by, bw, bh = float(b.get("X", 0)), float(b.get("Y", 0)), float(b.get("Width", 0)), float(b.get("Height", 0))
        if bx <= x <= bx + bw and by <= y <= by + bh:
            return int(w.get("kCGWindowNumber", 0)), str(w.get("kCGWindowOwnerName", "") or "")
    return None, None


def all_large_windows():
    wl = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID) or []
    out = []
    for w in wl:
        b = w.get("kCGWindowBounds", {})
        ww, wh = int(b.get("Width", 0)), int(b.get("Height", 0))
        if int(w.get("kCGWindowLayer", 1)) == 0 and ww >= 300 and wh >= 200:
            out.append({"id": int(w.get("kCGWindowNumber", 0)), "pid": int(w.get("kCGWindowOwnerPID", 0)), "owner": str(w.get("kCGWindowOwnerName", "") or ""), "title": str(w.get("kCGWindowName", "") or ""), "bbox": [int(b.get("X", 0)), int(b.get("Y", 0)), ww, wh]})
    return out


def find_pdf_node_and_win(app_el):
    wins = ax_get(app_el, AS.kAXWindowsAttribute) or []
    for w in wins:
        x, y, ww, wh = ax_point_size(w)
        if ww < 300 or wh < 250:
            continue
        stack = [(w, 0)]
        while stack:
            el, d = stack.pop()
            if d > 25:
                continue
            v = ax_get(el, AS.kAXTitleAttribute) or ax_get(el, AS.kAXValueAttribute)
            if isinstance(v, str) and ".pdf" in v.lower():
                bx, by, bw, bh = ax_point_size(el)
                if bw < 450:
                    return el, w, (bx, by, bw, bh)
            for c in reversed((ax_get(el, AS.kAXChildrenAttribute) or [])[:500]):
                stack.append((c, d + 1))
    return None, None, None


def ensure_unobstructed(app, win_el, pt, target_wid):
    app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
    for _ in range(8):
        AS.AXUIElementPerformAction(win_el, "AXRaise")
        time.sleep(0.5)
        top_id, top_owner = top_window_at(pt)
        if top_id == target_wid:
            return True, top_id, top_owner
    return False, top_id, top_owner


def main():
    log = {"steps": [], "found_files": [], "copied_files": [], "windows_after": [], "menu_items": []}
    dest_dir = OUT_DIR / "downloads"
    dest_dir.mkdir(parents=True, exist_ok=True)

    app = next((a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"), None)
    if not app:
        raise RuntimeError("企业微信未运行")
    pid = int(app.processIdentifier())
    app_el = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app_el, 5.0)

    pdf_el, win_el, bbox = find_pdf_node_and_win(app_el)
    if not pdf_el:
        log["steps"].append("未找到打开的 PDF 附件详情窗口")
        (OUT_DIR / "pdf_open2.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
        return

    bx, by, bw, bh = bbox
    pt = (bx + 60, by + bh / 2)
    # 获取详情窗口对应的 CGWindowID（按位置和尺寸匹配）
    cg_wins = all_large_windows()
    win_rects = [w for w in cg_wins if w["pid"] == pid and abs(w["bbox"][0] - (ax_point_size(win_el)[0])) < 3 and abs(w["bbox"][1] - ax_point_size(win_el)[1]) < 3]
    target_wid = win_rects[0]["id"] if win_rects else None
    log["steps"].append(f"目标详情窗口 CGWindowID={target_wid} 点击点={pt}")

    before_ids = {w["id"] for w in cg_wins}

    def download_and_collect(tag):
        found = find_existing_pdfs()
        for f in found:
            src = Path(f)
            try:
                dst = dest_dir / src.name
                shutil.copy2(src, dst)
                if not any(c["copy"] == str(dst) for c in log["copied_files"]):
                    log["copied_files"].append({"original": str(src), "copy": str(dst), "size": dst.stat().st_size})
            except Exception as e:
                log["steps"].append(f"复制失败 {src}: {e}")
        log["windows_after"] = all_large_windows()
        log["after_tag"] = tag

    # 1. 遮挡自检后单击
    ok, tid, towner = ensure_unobstructed(app, win_el, pt, target_wid)
    log["steps"].append(f"单击前遮挡自检：top_id={tid} ({towner}) ok={ok}")
    if ok:
        post_click(pt)
        time.sleep(5.0)
        log["steps"].append("单击后窗口列表变化：" + json.dumps([w for w in all_large_windows() if w["id"] not in before_ids], ensure_ascii=False))
        download_and_collect("after_single_click")

    # 2. 若仍无文件且无新窗口，做标准双击
    new_after_single = [w for w in all_large_windows() if w["id"] not in before_ids]
    if not log["copied_files"] and not new_after_single:
        ok, tid, towner = ensure_unobstructed(app, win_el, pt, target_wid)
        log["steps"].append(f"双击前遮挡自检：ok={ok} top_owner={towner}")
        if ok:
            post_click(pt, click_state=1)
            time.sleep(0.08)
            post_click(pt, click_state=2)
            time.sleep(5.0)
            log["steps"].append("双击后新增窗口：" + json.dumps([w for w in all_large_windows() if w["id"] not in before_ids], ensure_ascii=False))
            download_and_collect("after_double_click")

    # 3. 若有新窗口，在其 AX 树中找“下载”按钮并点击
    for w in all_large_windows():
        if w["owner"] in ("企业微信",) and w["id"] != target_wid:
            # 尝试定位新窗口的 AX 树
            for ax_w in (ax_get(app_el, AS.kAXWindowsAttribute) or []):
                xx, yy, ww, hh = ax_point_size(ax_w)
                if abs(xx - w["bbox"][0]) < 5 and abs(yy - w["bbox"][1]) < 5:
                    stack = [(ax_w, 0)]
                    while stack:
                        el, d = stack.pop()
                        if d > 22:
                            continue
                        role = str(ax_get(el, AS.kAXRoleAttribute) or "")
                        lbl = ax_get(el, AS.kAXTitleAttribute) or ax_get(el, AS.kAXValueAttribute) or ax_get(el, AS.kAXDescriptionAttribute)
                        if role in ("AXButton", "AXLink") and isinstance(lbl, str) and lbl.strip() in ("下载", "下载文件", "保存", "保存到本地"):
                            b2 = ax_point_size(el)
                            p2 = (b2[0] + b2[2] / 2, b2[1] + b2[3] / 2)
                            log["steps"].append(f"新窗口中找到下载按钮 {lbl}，点击 {p2}")
                            post_click(p2)
                            time.sleep(6.0)
                            download_and_collect("after_preview_download")
                            stack = []
                            break
                        for c in reversed((ax_get(el, AS.kAXChildrenAttribute) or [])[:400]):
                            stack.append((c, d + 1))

    # 4. 仍无文件则试 AXShowMenu 右键菜单（只读看菜单项，发现下载/另存为才点，否则 Escape 关闭）
    if not log["copied_files"]:
        app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        time.sleep(0.5)
        AS.AXUIElementPerformAction(pdf_el, AS.kAXShowMenuAction)
        time.sleep(1.5)
        menus = ax_get(app_el, AS.kAXChildrenAttribute) or []
        m_items = []
        def walk_menu(el, depth=0):
            if depth > 5:
                return
            role = str(ax_get(el, AS.kAXRoleAttribute) or "")
            if role == "AXMenuItem":
                t = ax_get(el, AS.kAXTitleAttribute)
                if isinstance(t, str) and t.strip():
                    m_items.append((t.strip(), el))
            for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:100]:
                walk_menu(c, depth + 1)
        for m in menus:
            if str(ax_get(m, AS.kAXRoleAttribute) or "") == "AXMenu":
                walk_menu(m)
        log["menu_items"] = [t for t, _ in m_items]
        target_m = next(((t, e) for t, e in m_items if any(k in t for k in ("下载", "另存为", "保存")) and not any(bad in t for bad in ("审批", "同意", "驳回"))), None)
        if target_m:
            log["steps"].append(f"右键菜单点击：{target_m[0]}")
            AS.AXUIElementPerformAction(target_m[1], "AXPress")
            time.sleep(6.0)
            download_and_collect("after_menu_download")
        else:
            press_escape()
            log["steps"].append("右键菜单无下载项（或仅有通用复制项），已按 Escape 关闭菜单")

    (OUT_DIR / "pdf_open2.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: log[k] for k in ("steps", "found_files", "copied_files", "menu_items")}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
