"""Windows 傻瓜式启动器：自动准备环境、避免重复启动、自动打开浏览器。"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
RUNTIME_PY = ROOT / "runtime" / "python.exe"


def say(msg: str = ""):
    print(msg, flush=True)


def find_running_server(port: int) -> bool:
    """探测 8765 端口是否已经是本项目服务。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/bootstrap", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def port_in_use(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.8)
        return s.connect_ex(("127.0.0.1", port)) == 0


def stop_project_servers(port: int):
    """只结束本项目命令行的 python -m app.cli serve 进程，不动其他 Python 程序。"""
    if sys.platform != "win32":
        return
    script = (
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.CommandLine -like '*app.cli serve*' -and $_.ProcessId -ne " + str(os.getpid()) +
        " } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True)
    for _ in range(20):
        if not port_in_use(port):
            return
        time.sleep(0.25)


def ensure_venv():
    if VENV_PY.is_file() or RUNTIME_PY.is_file():
        return
    say("[1/4] 第一次运行，正在创建 Python 虚拟环境（只需这一次）…")
    if not (ROOT / ".venv").exists():
        try:
            subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True)
        except Exception:
            subprocess.run(["py", "-3", "-m", "venv", str(ROOT / ".venv")], check=True)


def ensure_deps():
    if RUNTIME_PY.is_file():
        return
    py = str(VENV_PY if VENV_PY.is_file() else sys.executable)
    check = "import sqlalchemy, docx, pptx, reportlab, PIL, yaml, openpyxl, pypdf"
    if sys.platform == "win32":
        check += ", win32gui, uiautomation, comtypes"
    r = subprocess.run([py, "-c", check], capture_output=True)
    if r.returncode == 0:
        return
    say("[2/4] 正在安装/补齐依赖包（首次约 1~3 分钟，请保持联网）…")
    subprocess.run([py, "-m", "pip", "install", "--upgrade", "pip"], check=False)
    subprocess.run([py, "-m", "pip", "install", "-r", str(ROOT / "requirements" / "base.txt")], check=True)


def main():
    os.chdir(ROOT)
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    url = f"http://127.0.0.1:{port}/"

    say("=" * 56)
    say("   企业微信审批核验平台 - 一键启动")
    say("=" * 56)

    if find_running_server(port):
        say(f"\n检测到服务已经在运行：{url}")
        ans = input("直接按回车打开网页（输入 R 再回车 = 重启服务并加载最新代码）：").strip().upper()
        if ans != "R":
            webbrowser.open(url)
            say("已在浏览器中打开网页，本窗口可以直接关闭。")
            time.sleep(3)
            return
        say("正在停止旧服务…")
        stop_project_servers(port)
    elif port_in_use(port):
        say(f"\n提示：端口 {port} 被其他程序占用，自动改用 {port + 1} 端口启动。")
        port += 1
        url = f"http://127.0.0.1:{port}/"

    ensure_venv()
    say("[1/4] Python 环境检查通过")
    ensure_deps()
    say("[2/4] 依赖包检查通过")

    py = str(RUNTIME_PY if RUNTIME_PY.is_file() else (VENV_PY if VENV_PY.is_file() else sys.executable))
    say("[3/4] 正在启动本地服务…")
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONPATH=str(ROOT))
    proc = subprocess.Popen(
        [py, "-m", "app.cli", "serve", "--port", str(port), "--open"],
        cwd=str(ROOT),
        env=env,
    )

    for _ in range(60):
        if find_running_server(port):
            break
        time.sleep(0.5)

    say("")
    say("=" * 56)
    say(f"[4/4] 启动成功！浏览器会自动打开：{url}")
    say("浏览器没自动弹出？手动复制上面的网址打开即可。")
    say("想关闭程序：直接关掉本窗口，或双击「停止服务.bat」。")
    say("=" * 56)
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        say(f"\n启动失败：{exc}")
        input("按回车键关闭窗口…")
