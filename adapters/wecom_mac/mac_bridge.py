from __future__ import annotations

import json
import plistlib
import re
import sys
import subprocess
import time
import uuid
from pathlib import Path

if sys.platform == "darwin":
    import AppKit
    import ApplicationServices as AS
    import Quartz
else:  # 非 macOS 平台允许导入纯文本解析函数（如 extract_form_hints_from_text）
    AppKit = AS = Quartz = None

BUNDLE_ID = "com.tencent.WeWorkMac"
APP_PATH = Path("/Applications/企业微信.app")


def _get_app_version() -> str:
    plist = APP_PATH / "Contents" / "Info.plist"
    if plist.exists():
        try:
            data = plistlib.loads(plist.read_bytes())
            return str(data.get("CFBundleShortVersionString", ""))
        except Exception:
            return ""
    return ""


def _require_darwin():
    if sys.platform != "darwin":
        raise RuntimeError("该桥接能力基于 macOS 专属 API，仅在 macOS 下可用。")


def get_status() -> dict:
    if sys.platform != "darwin":
        return {
            "installed": False,
            "version": "",
            "bundle_id": BUNDLE_ID,
            "running": False,
            "pids": [],
            "ax_trusted": False,
            "screen_trusted": False,
            "windows": [],
            "bridge_supported": False,
        }
    running_apps = [
        a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications()
        if a.bundleIdentifier() == BUNDLE_ID
    ]
    pids = [int(a.processIdentifier()) for a in running_apps]
    windows = []
    win_list = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    )
    for w in win_list or []:
        if int(w.get("kCGWindowOwnerPID", 0)) in pids and int(w.get("kCGWindowLayer", 1)) == 0:
            b = w.get("kCGWindowBounds", {})
            windows.append(
                {
                    "window_id": int(w.get("kCGWindowNumber", 0)),
                    "pid": int(w.get("kCGWindowOwnerPID", 0)),
                    "title": str(w.get("kCGWindowName", "") or ""),
                    "width": int(b.get("Width", 0) or 0),
                    "height": int(b.get("Height", 0) or 0),
                    "x": int(b.get("X", 0) or 0),
                    "y": int(b.get("Y", 0) or 0),
                }
            )
    windows.sort(key=lambda x: x["width"] * x["height"], reverse=True)
    ax_trusted = bool(AS.AXIsProcessTrusted())
    screen_trusted = bool(Quartz.CGPreflightScreenCaptureAccess()) if hasattr(Quartz, "CGPreflightScreenCaptureAccess") else False
    return {
        "installed": APP_PATH.exists(),
        "version": _get_app_version(),
        "bundle_id": BUNDLE_ID,
        "running": bool(running_apps),
        "pids": pids,
        "ax_trusted": ax_trusted,
        "screen_trusted": screen_trusted,
        "windows": windows,
    }


def prompt_or_open_settings(kind: str):
    _require_darwin()
    if kind == "ax_prompt":
        opts = {str(AS.kAXTrustedCheckOptionPrompt): True}
        AS.AXIsProcessTrustedWithOptions(opts)
        return "已触发 macOS 辅助功能授权弹窗，请在系统弹窗或「系统设置 → 隐私与安全性 → 辅助功能」中勾选对应程序（双击启动脚本时通常是「终端」，在 Kimi 内启动时是 Kimi/Python）。授权后请重启本地服务生效。"
    if kind == "screen_prompt":
        if hasattr(Quartz, "CGRequestScreenCaptureAccess"):
            Quartz.CGRequestScreenCaptureAccess()
        return "已请求屏幕录制权限；若系统设置已打开，请勾选对应程序后重启本地服务生效。"
    if kind == "settings_ax":
        subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"], check=False)
        return "已打开系统设置的「辅助功能」面板。"
    if kind == "settings_screen":
        subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"], check=False)
        return "已打开系统设置的「屏幕录制与系统录音」面板。"
    raise ValueError("未知的权限操作类型")


def find_main_window() -> dict:
    _require_darwin()
    st = get_status()
    if not st["running"]:
        raise RuntimeError("企业微信未在运行，请先启动并登录企业微信。")
    for w in st["windows"]:
        if w["width"] >= 500 and w["height"] >= 400:
            return w
    if st["windows"]:
        return st["windows"][0]
    raise RuntimeError("未找到企业微信可见主窗口；若窗口最小化，请先手动点开企业微信窗口。")


def capture_wecom_window(data_dir: str | Path) -> str:
    w = find_main_window()
    out_dir = Path(data_dir) / "diagnostics"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"wecom_window_{int(time.time())}_{uuid.uuid4().hex[:5]}.png"
    proc = subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(w["window_id"]), str(out)], capture_output=True)
    if proc.returncode != 0 or not out.exists() or out.stat().st_size < 5000:
        raise RuntimeError("窗口截图失败或被系统拒绝：请在「系统设置 → 隐私与安全性 → 屏幕录制与系统录音」授权后重启本地服务。也可直接用 Mac 自带 Cmd+Shift+4 截图后在本页上传截图识别。")
    return str(out)


def extract_form_hints_from_text(text: str) -> dict:
    hints: dict[str, str] = {}
    # 先按行去掉字间空格（中文 OCR 常把“法 务 合规部”拆开），避免跨行吞字
    compact_lines = [re.sub(r'[\s"“”‘’\']+', "", line) for line in text.splitlines()]
    compact_text = "\n".join(l for l in compact_lines if l)
    boundary = r"(?=$|[\n，。,；;]|申请人|所在部门|所属部门|部门|报销类型|报销事由|报销明细|申请类型|审批类型|申请金额|报销金额|费用金额|总费用金额|金额|审批编号|审批单号|单号|申请时间|提交时间|当前状态)"

    def first(patterns: list[str]) -> str:
        for p in patterns:
            m = re.search(p, compact_text)
            if m:
                return m.group(1).strip()
        return ""

    amt = first([
        r"(?:申请金额|报销金额|付款金额|总费用金额|费用金额|费用总额|预算金额|申请预算)[:：;；]?[¥￥]?([0-9][0-9,]*(?:\.\d{1,2})?)(?:元|$|[\n，。,（(])",
        r"(?:金额|合计)[:：;；][¥￥]?([0-9][0-9,]*(?:\.\d{1,2})?)(?:元|$|[\n，。,（(])",
    ])
    if amt:
        clean_amt = amt.replace(",", "")
        hints["amount"] = clean_amt if "." in clean_amt else clean_amt + ".00"
    ext = first([r"(?:审批编号|审批单号|单据编号|单号)[:：;；]?([A-Za-z0-9-]{5,40})"])
    if ext:
        hints["external_approval_id"] = ext
    applicant = first([rf"申请人[:：;；]([一-龥·]{{2,8}}){boundary}", rf"申请人([一-龥·]{{2,4}}){boundary}"])
    if applicant:
        hints["applicant"] = applicant
    dept = first([
        rf"(?:所在部门|所属部门|部门)[:：;；]([一-龥A-Za-z0-9]{{2,20}}?){boundary}",
        rf"(?:所在部门|所属部门|部门)([一-龥A-Za-z0-9]{{2,16}}?){boundary}",
    ])
    if dept:
        hints["department"] = dept
    if "费用报销" in text or "报销单" in text or "报销明细" in compact_text or "报销类型" in compact_text:
        hints["approval_type"] = "费用报销"
    elif "采购" in text:
        hints["approval_type"] = "采购申请"
    elif "出差申请" in compact_text or "差旅申请" in compact_text:
        hints["approval_type"] = "出差申请"
    return hints


def dump_ax_tree(data_dir: str | Path, max_nodes: int = 1600, max_depth: int = 7) -> dict:
    _require_darwin()
    if not AS.AXIsProcessTrusted():
        raise RuntimeError("尚未授予辅助功能权限。请点击「触发辅助功能授权」并在系统设置中勾选对应程序，重启本地服务后再导出。")
    st = get_status()
    if not st["pids"]:
        raise RuntimeError("企业微信未运行")
    pid = st["pids"][0]
    app_el = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app_el, 5.0)

    def ax_get(el, attr):
        try:
            err, val = AS.AXUIElementCopyAttributeValue(el, attr, None)
            if err == 0:
                return val
        except Exception:
            pass
        return None

    state = {"count": 0}
    roles: dict[str, int] = {}

    def walk(el, depth):
        if state["count"] >= max_nodes or depth > max_depth:
            return None
        state["count"] += 1
        role = str(ax_get(el, AS.kAXRoleAttribute) or "")
        roles[role] = roles.get(role, 0) + 1
        node = {"role": role}
        for label, attr in [
            ("title", AS.kAXTitleAttribute),
            ("value", AS.kAXValueAttribute),
            ("desc", AS.kAXDescriptionAttribute),
            ("id", AS.kAXIdentifierAttribute),
        ]:
            v = ax_get(el, attr)
            if isinstance(v, (str, int, float)):
                s = str(v).strip()
                if s and len(s) < 300:
                    node[label] = s
        if depth < max_depth and state["count"] < max_nodes:
            children = ax_get(el, AS.kAXChildrenAttribute) or []
            if children and len(children) < 500:
                kids = []
                for c in children[:80]:
                    k = walk(c, depth + 1)
                    if k:
                        kids.append(k)
                if kids:
                    node["children"] = kids
        return node

    tree = walk(app_el, 0)
    out_dir = Path(data_dir) / "diagnostics"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"wecom_ax_tree_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")
    top_roles = sorted(roles.items(), key=lambda x: -x[1])[:10]
    return {"path": str(out), "node_count": state["count"], "top_roles": top_roles, "truncated": state["count"] >= max_nodes}
