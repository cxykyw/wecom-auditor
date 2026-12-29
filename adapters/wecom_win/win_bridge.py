"""Windows 企业微信只读桥接：进程/窗口状态检测 + 窗口截图（用于本地 OCR）。

只读红线与 Mac 桥一致：不注入进程、不读取令牌、不点击任何业务审批按钮。
窗口截图使用 Pillow ImageGrab（底层为系统屏幕抓取 API），无需 macOS 式辅助功能授权。
"""
from __future__ import annotations

import ctypes
import csv
import io
import subprocess
import time
import uuid
import winreg
from pathlib import Path

from PIL import ImageGrab

PROCESS_NAME = "WXWork.exe"


def _process_exe_path(pid: int) -> Path | None:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_ulong(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value)
        return None
    finally:
        kernel32.CloseHandle(handle)


def _uninstall_info() -> tuple[str, str, Path | None]:
    """返回 (版本号, 安装目录, exe 路径)。"""
    roots = [
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", 0),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", winreg.KEY_WOW64_64KEY),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", winreg.KEY_WOW64_32KEY),
    ]
    for hive, sub, flags in roots:
        try:
            with winreg.OpenKey(hive, sub, 0, winreg.KEY_READ | flags) as key:
                count = winreg.QueryInfoKey(key)[0]
                for i in range(count):
                    try:
                        sub_name = winreg.EnumKey(key, i)
                        with winreg.OpenKey(hive, f"{sub}\\{sub_name}", 0, winreg.KEY_READ | flags) as sk:
                            try:
                                name = str(winreg.QueryValueEx(sk, "DisplayName")[0])
                            except OSError:
                                continue
                            if "企业微信" not in name:
                                continue
                            version = ""
                            icon = ""
                            loc = ""
                            for field, idx in (("DisplayVersion", 1), ("DisplayIcon", 2), ("InstallLocation", 3)):
                                try:
                                    val = str(winreg.QueryValueEx(sk, field)[0]).strip().strip('"')
                                    if idx == 1:
                                        version = val
                                    elif idx == 2:
                                        icon = val
                                    else:
                                        loc = val
                                except OSError:
                                    pass
                            exe = None
                            if icon and Path(icon).is_file():
                                exe = Path(icon)
                            elif loc and (Path(loc) / PROCESS_NAME).is_file():
                                exe = Path(loc) / PROCESS_NAME
                            return version, str(exe.parent) if exe else loc, exe
                    except OSError:
                        continue
        except OSError:
            continue
    return "", "", None


def _running_pids() -> list[int]:
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {PROCESS_NAME}", "/FO", "CSV", "/NH"],
            capture_output=True,
            timeout=10,
        )
    except Exception:
        return []
    pids: list[int] = []
    text = proc.stdout.decode("gbk", errors="replace")
    for row in csv.reader(io.StringIO(text)):
        if len(row) >= 2 and row[0].upper() == PROCESS_NAME.upper():
            try:
                pids.append(int(row[1]))
            except ValueError:
                continue
    return sorted(set(pids))


def _enum_windows_for_pids(pids: set[int]) -> list[dict]:
    user32 = ctypes.windll.user32
    results: list[dict] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def callback(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) not in pids:
            return True
        rect = (ctypes.c_long * 4)()
        if not user32.GetWindowRect(hwnd, rect):
            return True
        x, y, right, bottom = rect[0], rect[1], rect[2], rect[3]
        w, h = right - x, bottom - y
        if w <= 0 or h <= 0:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(max(1, length + 1))
        user32.GetWindowTextW(hwnd, buf, len(buf))
        results.append(
            {
                "window_id": int(hwnd),
                "pid": int(pid.value),
                "title": buf.value or "",
                "x": x,
                "y": y,
                "width": w,
                "height": h,
                "minimized": bool(user32.IsIconic(hwnd)),
            }
        )
        return True

    cb = WNDENUMPROC(callback)
    user32.EnumWindows(cb, 0)
    results.sort(key=lambda x: (x["minimized"], -(x["width"] * x["height"])))
    return results


def get_status() -> dict:
    pids = _running_pids()
    version, install_dir, reg_exe = _uninstall_info()
    exe_path = None
    for pid in pids:
        exe_path = _process_exe_path(pid)
        if exe_path:
            break
    if not exe_path and reg_exe:
        exe_path = reg_exe
    if not exe_path:
        for cand in [
            Path(r"C:\Program Files (x86)\WXWork\WXWork.exe"),
            Path(r"C:\Program Files\WXWork\WXWork.exe"),
        ]:
            if cand.is_file():
                exe_path = cand
                break
    windows = _enum_windows_for_pids(set(pids)) if pids else []
    return {
        "platform": "Windows",
        "installed": bool(exe_path and exe_path.is_file()) or bool(pids),
        "version": version,
        "bundle_id": PROCESS_NAME,
        "install_dir": install_dir or (str(exe_path.parent) if exe_path else ""),
        "running": bool(pids),
        "pids": pids,
        "windows": windows,
        "bridge_supported": True,
        "auto_fetch_supported": True,
    }


def find_main_window() -> dict:
    st = get_status()
    if not st["running"]:
        raise RuntimeError("企业微信未在运行，请先启动并登录企业微信。")
    usable = [w for w in st["windows"] if not w["minimized"] and w["width"] >= 500 and w["height"] >= 400]
    if not usable:
        raise RuntimeError("未找到企业微信可见主窗口（可能处于最小化状态），请先在任务栏点开企业微信主窗口再截取。")
    titled = [w for w in usable if "企业微信" in w["title"]]
    return (titled or usable)[0]


def _set_dpi_aware():
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def capture_wecom_window(data_dir: str | Path) -> str:
    _set_dpi_aware()
    w = find_main_window()
    out_dir = Path(data_dir) / "diagnostics"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"wecom_window_{int(time.time())}_{uuid.uuid4().hex[:5]}.png"
    bbox = (w["x"], w["y"], w["x"] + w["width"], w["y"] + w["height"])
    im = ImageGrab.grab(bbox=bbox, all_screens=True)
    im.save(out)
    if not out.exists() or out.stat().st_size < 1000:
        raise RuntimeError("窗口截图失败，请确认企业微信窗口未被最小化或完全遮挡。")
    return str(out)


def is_wecom_installed() -> bool:
    if _running_pids():
        return True
    _, _, exe = _uninstall_info()
    return bool(exe and exe.is_file())
