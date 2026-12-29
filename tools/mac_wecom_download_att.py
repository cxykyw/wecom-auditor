"""在终端宿主中点击审批详情里的附件并尝试获取 PDF 原文件（只读下载，不碰审批按钮）。"""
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
from tools.mac_wecom_click_read import click_point
from tools.mac_wecom_dump_windows import SKIP_ROLES


def collect_clickable_texts(el, depth=0, out=None):
    if out is None:
        out = []
    if depth > 26:
        return out
    role = str(ax_get(el, AS.kAXRoleAttribute) or "")
    if role in SKIP_ROLES:
        return out
    title = ax_get(el, AS.kAXTitleAttribute)
    val = ax_get(el, AS.kAXValueAttribute)
    desc = ax_get(el, AS.kAXDescriptionAttribute)
    label = next((str(v).strip() for v in (title, val, desc) if isinstance(v, str) and v.strip()), "")
    x, y, w, h = ax_point_size(el)
    if label:
        out.append({"role": role, "label": label, "bbox": [round(x, 1), round(y, 1), round(w, 1), round(h, 1)], "el": el})
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:500]:
        collect_clickable_texts(c, depth + 1, out)
    return out


def find_existing_pdfs() -> list[str]:
    roots = [Path.home() / "Downloads", Path.home() / "Library/Containers/com.tencent.WeWorkMac/Data"]
    found = set()
    for root in roots:
        try:
            r = subprocess.run(["find", str(root), "-type", "f", "-name", "*.pdf", "-mmin", "-30"], capture_output=True, text=True, timeout=20)
            for line in r.stdout.splitlines():
                if line.strip():
                    found.add(line.strip())
        except Exception:
            pass
    r2 = subprocess.run(["mdfind", "-name", "付款申请单.pdf"], capture_output=True, text=True, timeout=15)
    for line in r2.stdout.splitlines():
        if line.endswith(".pdf"):
            found.add(line.strip())
    return sorted(found)


def press_node(node_el, fallback_pt):
    # 优先对节点本身或最近祖先发 AXPress（不会触发坐标错位）；若不支持则坐标点击
    cur = node_el
    for _ in range(4):
        if cur is None:
            break
        err, names = AS.AXUIElementCopyActionNames(cur, None)
        if err == 0 and names and "AXPress" in list(names):
            AS.AXUIElementPerformAction(cur, "AXPress")
            return f"AXPress:{AS.AXUIElementCopyRole(cur, None)[1]}"
        cur = ax_get(cur, AS.kAXParentAttribute)
    click_point(*fallback_pt)
    return f"click:{fallback_pt}"


def main():
    dest_dir = OUT_DIR / "downloads"
    dest_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["open", "-a", "企业微信"], check=False)
    time.sleep(1.0)
    running = [a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"]
    pid = int(running[0].processIdentifier())
    app_el = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app_el, 5.0)

    # 1. 找到包含 PDF 附件名的窗口；找不到则提示需先打开详情
    wins = ax_get(app_el, AS.kAXWindowsAttribute) or []
    pdf_node = None
    for w in wins:
        x, y, ww, wh = ax_point_size(w)
        if ww < 300 or wh < 250:
            continue
        nodes = collect_clickable_texts(w)
        for n in nodes:
            if ".pdf" in n["label"].lower() and n["bbox"][2] < 450:
                pdf_node = n
                break
        if pdf_node:
            break

    log = {"steps": [], "found_files": [], "copied_files": [], "new_window_texts": {}}
    if not pdf_node:
        log["steps"].append("未在当前打开的窗口中找到 .pdf 附件行，未做任何点击")
        (OUT_DIR / "att_result.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
        return

    bx, by, bw, bh = pdf_node["bbox"]
    method = press_node(pdf_node["el"], (bx + 80, by + bh / 2))
    log["steps"].append(f"点击 PDF 附件行：{method} @ {pdf_node['label'][:60]}")
    time.sleep(5.0)

    # 2. 检查是否弹出了带「下载」按钮的预览窗
    win_list = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID) or []
    candidate_windows = []
    for cw in win_list:
        owner = str(cw.get("kCGWindowOwnerName", "") or "")
        wid = int(cw.get("kCGWindowNumber", 0))
        b = cw.get("kCGWindowBounds", {})
        ww, wh = float(b.get("Width", 0)), float(b.get("Height", 0))
        if ww >= 350 and wh >= 300 and any(k in owner for k in ("企业微信", "WeWork", "预览", "Preview")):
            candidate_windows.append((wid, owner, int(ww), int(wh)))

    # 重新读取企业微信当前所有 AX 窗口，找下载按钮
    wins_after = ax_get(app_el, AS.kAXWindowsAttribute) or []
    clicked_download = False
    for w in wins_after:
        x, y, ww, wh = ax_point_size(w)
        if ww < 250 or wh < 200:
            continue
        nodes = collect_clickable_texts(w)
        labels_preview = [n["label"][:50] for n in nodes if n["label"] and not n["label"].replace(".", "", 1).isdigit()]
        log["new_window_texts"][f"{int(ww)}x{int(wh)}@{int(x)},{int(y)}"] = labels_preview[:80]
        # 只在没有业务审批按钮混杂的情况下精确点击名为“下载”的按钮
        for n in nodes:
            lbl = n["label"].strip()
            if n["role"] in ("AXButton", "AXLink") and lbl in ("下载", "下载文件", "保存到本地", "下载原文件") and 15 <= n["bbox"][2] <= 200:
                log["steps"].append(f"发现预览窗下载按钮，点击：{lbl} bbox={n['bbox']}")
                press_node(n["el"], (n["bbox"][0] + n["bbox"][2] / 2, n["bbox"][1] + n["bbox"][3] / 2))
                clicked_download = True
                time.sleep(4.0)
                break

    # 3. 搜索落盘的 PDF（下载完成前可能存在 .download / .tmp，轮询等待最多 20 秒）
    deadline = time.time() + 20
    found = []
    while time.time() < deadline:
        found = find_existing_pdfs()
        # 过滤掉非本次附件名字且大小为 0 的文件
        if found:
            stable = True
            for f in found:
                try:
                    s1 = Path(f).stat().st_size
                    time.sleep(0.3)
                    s2 = Path(f).stat().st_size
                    if s1 != s2 or s2 == 0:
                        stable = False
                except Exception:
                    pass
            if stable:
                break
        time.sleep(2.0)

    log["found_files"] = found
    log["cg_windows"] = candidate_windows
    log["clicked_download"] = clicked_download
    for f in found:
        src = Path(f)
        try:
            dst = dest_dir / src.name
            shutil.copy2(src, dst)
            log["copied_files"].append({"original": str(src), "copy": str(dst), "size": dst.stat().st_size})
        except Exception as e:
            log["steps"].append(f"复制 {src} 失败：{e}")

    # 对下载相关窗口或主窗口补截图留证
    from adapters.wecom_mac import mac_bridge
    st = mac_bridge.get_status()
    log["wecom_windows"] = st.get("windows", [])
    (OUT_DIR / "att_result.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    print("附件抓取结果：", json.dumps({k: log[k] for k in ("steps", "found_files", "copied_files")}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
