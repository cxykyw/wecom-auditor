"""在终端（Terminal）宿主下只读读取真实企业微信当前窗口。

为什么放在 Terminal 里跑：macOS 按“责任进程”缓存辅助功能/屏幕录制权限，
Kimi 进程内缓存了未授权状态需重启 Kimi；交给终端读取可避免中断 Kimi 会话。
全程只读：只读取 AX 属性与窗口截图，不点击业务按钮、不发送 AXAction（除可选窗口聚焦外也不做）。
"""
from __future__ import annotations

import json
import os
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

from core.config import load_config

OUT_DIR = PROJECT_ROOT / "data" / "mac_bridge"
PROGRESS_FILE = OUT_DIR / "progress.json"
RESULT_FILE = OUT_DIR / "latest_result.json"


def write_progress(stage: str, message: str, **extra):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"stage": stage, "message": message, "ts": time.time(), **extra}
    PROGRESS_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def ax_get(el, attr):
    try:
        err, val = AS.AXUIElementCopyAttributeValue(el, attr, None)
        if err == 0:
            return val
    except Exception:
        pass
    return None


def ax_point_size(el):
    x = y = w = h = 0.0
    pos = ax_get(el, AS.kAXPositionAttribute)
    if pos is not None:
        try:
            ok, pt = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
            if ok:
                x, y = float(pt.x), float(pt.y)
        except Exception:
            pass
    size = ax_get(el, AS.kAXSizeAttribute)
    if size is not None:
        try:
            ok, sz = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
            if ok:
                w, h = float(sz.width), float(sz.height)
        except Exception:
            pass
    return x, y, w, h


def dump_wecom_ax(pid: int, max_nodes: int = 15000, max_depth: int = 24) -> tuple[dict, list[dict]]:
    app_el = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app_el, 5.0)
    state = {"count": 0}
    flat_texts: list[dict] = []

    def walk(el, depth):
        if state["count"] >= max_nodes or depth > max_depth:
            return None
        state["count"] += 1
        role = str(ax_get(el, AS.kAXRoleAttribute) or "")
        node = {"role": role}
        x, y, w, h = ax_point_size(el)
        node["bbox"] = [round(x, 1), round(y, 1), round(w, 1), round(h, 1)]
        texts_here = []
        for label, attr in [
            ("title", AS.kAXTitleAttribute),
            ("value", AS.kAXValueAttribute),
            ("desc", AS.kAXDescriptionAttribute),
            ("help", AS.kAXHelpAttribute),
        ]:
            v = ax_get(el, attr)
            if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                s = str(v).strip()
                if s and len(s) < 1000:
                    node[label] = s
                    if role not in ("AXStaticText",) or label in ("title", "value"):
                        texts_here.append(s)
        if texts_here:
            flat_texts.append({"role": role, "bbox": node["bbox"], "texts": list(dict.fromkeys(texts_here))})
        if depth < max_depth and state["count"] < max_nodes:
            children = ax_get(el, AS.kAXChildrenAttribute) or []
            if children and len(children) < 3000:
                kids = []
                for c in children[:400]:
                    k = walk(c, depth + 1)
                    if k:
                        kids.append(k)
                if kids:
                    node["children"] = kids
        return node

    tree = walk(app_el, 0)
    return tree or {}, flat_texts


def flatten_lines(flat_texts: list[dict]) -> list[str]:
    rows = []
    for item in flat_texts:
        t = "  ".join(item["texts"]).strip()
        x, y, w, h = item["bbox"]
        if t and w >= 0:
            rows.append((y + h / 2, x, t))
    rows.sort(key=lambda r: (round(r[0] / 9.0), r[1]))
    return [r[2] for r in rows]


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    RESULT_FILE.unlink(missing_ok=True)
    os.environ.setdefault("TERM_PROGRAM", "Apple_Terminal")

    running = [a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"]
    if not running:
        write_progress("failed", "未检测到正在运行的企业微信，请先打开并登录企业微信。")
        RESULT_FILE.write_text(json.dumps({"ok": False, "error": "企业微信未运行"}, ensure_ascii=False), encoding="utf-8")
        return
    pid = int(running[0].processIdentifier())

    # 1. 等待辅助功能权限
    AS.AXIsProcessTrustedWithOptions({str(AS.kAXTrustedCheckOptionPrompt): True})
    deadline = time.time() + 180
    warned = False
    while not AS.AXIsProcessTrusted() and time.time() < deadline:
        write_progress("waiting_ax", "正在等待你在系统设置中为「终端」开启【辅助功能】权限（系统弹窗若出现请点“允许”）...")
        if not warned:
            subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"], check=False)
            warned = True
        time.sleep(3)

    ax_ok = bool(AS.AXIsProcessTrusted())
    tree, flat_texts, lines = {}, [], []
    node_count = 0
    ax_file = OUT_DIR / "ax_tree.json"
    if ax_ok:
        write_progress("ax_granted", "辅助功能权限已生效！正在导出真实企业微信控件树...")
        tree, flat_texts = dump_wecom_ax(pid)
        lines = flatten_lines(flat_texts)
        ax_file.write_text(json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")
        node_count = sum(1 for _ in lines)
    else:
        write_progress("ax_timeout", "辅助功能权限暂未生效，将继续尝试截图与 AX 状态记录。若刚勾选完，系统可能对终端缓存了权限，重开终端再跑一次即可。")

    # 2. 屏幕录制权限与窗口截图
    screen_ok = bool(Quartz.CGPreflightScreenCaptureAccess())
    shot_path = ""
    if not screen_ok:
        write_progress("waiting_screen", "辅助功能已完成。现在请求【屏幕录制与系统录音】权限（用于窗口截图 OCR）；若提示重启终端，可先点“稍后”，等本次读取结束。")
        if hasattr(Quartz, "CGRequestScreenCaptureAccess"):
            Quartz.CGRequestScreenCaptureAccess()
        sub_deadline = time.time() + 60
        while not screen_ok and time.time() < sub_deadline:
            time.sleep(3)
            screen_ok = bool(Quartz.CGPreflightScreenCaptureAccess())

    from adapters.wecom_mac import mac_bridge

    st = mac_bridge.get_status()
    wins = st.get("windows", [])
    main_win = next((w for w in wins if w["width"] >= 500 and w["height"] >= 400), wins[0] if wins else None)

    ocr_text, mean_conf, ocr_hints = "", 0.0, {}
    if main_win:
        out_shot = OUT_DIR / f"wecom_real_{time.strftime('%Y%m%d_%H%M%S')}.png"
        proc = subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(main_win["window_id"]), str(out_shot)], capture_output=True, text=True)
        if proc.returncode == 0 and out_shot.exists() and out_shot.stat().st_size > 5000:
            shot_path = str(out_shot)
            screen_ok = True
            write_progress("ocr", "真实窗口截图成功！正在进行本地中文 OCR 识别...")
            try:
                from ingestion.ocr import TesseractOCR

                cfg = load_config()
                ocr = TesseractOCR(cfg)
                blocks, mean_conf = ocr.recognize(shot_path)
                ocr_text = "\n".join(b["text"] for b in blocks)
                ocr_hints = mac_bridge.extract_form_hints_from_text(ocr_text)
            except Exception as e:
                ocr_text = f"OCR 执行异常：{e}"
        else:
            shot_path = ""
            write_progress("screen_skipped", f"窗口截图未成功（{proc.stderr.strip() or '需屏幕录制权限'}），已保留 AX 读取结果。")

    ax_text_joined = "\n".join(lines)
    ax_hints = mac_bridge.extract_form_hints_from_text(ax_text_joined)
    merged_hints = {**ax_hints, **ocr_hints}  # OCR 命中的字段优先，缺项用 AX 补齐

    result = {
        "ok": bool(ax_ok or shot_path),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ax_trusted": ax_ok,
        "screen_trusted": screen_ok,
        "pid": pid,
        "windows": wins,
        "main_window": main_win,
        "ax_tree_path": str(ax_file) if ax_ok else "",
        "ax_text_lines": lines[:2000],
        "ax_text_line_count": len(lines),
        "screenshot_path": shot_path,
        "ocr_text": ocr_text,
        "ocr_mean_confidence": mean_conf,
        "hints_from_ax": ax_hints,
        "hints_from_ocr": ocr_hints,
        "hints_merged": merged_hints,
    }
    RESULT_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    write_progress("done", "真实企业微信读取完成！请回到 Kimi 对话查看解析与核验结果，本终端窗口可直接关闭。", result_file=str(RESULT_FILE), merged_hints=merged_hints)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback

        traceback.print_exc()
        write_progress("failed", f"读取脚本异常：{e}")
        RESULT_FILE.write_text(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False), encoding="utf-8")
