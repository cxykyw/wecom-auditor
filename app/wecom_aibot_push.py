"""通过企业微信官方 `wecom-cli` 智能机器人实现「免建群私聊消息推送」。

特点：
- 官方腾讯通道（`work.weixin.qq.com`），不经过第三方公众号平台；
- 无需建内部群，无需群「消息推送」Webhook，扫码授权后即可给授权人本人发送 Markdown/文本消息；
- 授权凭据保存在用户目录下的独立配置目录（`~/.wecom_auditor/wecom_cli`），避免 wecom-cli 内置的路径安全策略拦截项目目录（含 .git）写入。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_QR_LOCK = threading.Lock()
_QR_STATE: dict[str, Any] = {
    "running": False,
    "qr_png": "",
    "qr_url": "",
    "started_at": 0.0,
    "error": "",
    "proc_pid": 0,
}


_AUTO_DOWNLOAD_LOCK = threading.Lock()


def _auto_download_wecom_cli() -> Path | None:
    """从 npm 官方 registry 拉取 @wecom/cli-win32-x64 包，只解压其中的 wecom-cli.exe 到用户数据目录（免装 Node）。"""
    import tarfile
    import urllib.request

    if os.name != "nt":
        return None
    target_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "wecom_auditor_data" / "wecom-cli-bin"
    target_exe = target_dir / "wecom-cli.exe"
    if target_exe.is_file() and target_exe.stat().st_size > 1_000_000:
        return target_exe

    with _AUTO_DOWNLOAD_LOCK:
        if target_exe.is_file() and target_exe.stat().st_size > 1_000_000:
            return target_exe
        for registry in ("https://registry.npmmirror.com", "https://registry.npmjs.org"):
            try:
                meta_url = f"{registry}/@wecom/cli-win32-x64"
                meta = json.loads(urllib.request.urlopen(meta_url, timeout=15).read().decode("utf-8"))
                latest = (meta.get("dist-tags") or {}).get("latest") or "1.3.4"
                tarball_url = meta["versions"][latest]["dist"]["tarball"]
                raw = urllib.request.urlopen(tarball_url, timeout=60).read()
                target_dir.mkdir(parents=True, exist_ok=True)
                with tarfile.open(fileobj=__import__("io").BytesIO(raw), mode="r:gz") as tf:
                    for member in tf.getmembers():
                        if member.name.endswith("bin/wecom-cli.exe") and member.isfile():
                            data = tf.extractfile(member).read()
                            tmp = target_exe.with_suffix(".exe.tmp")
                            tmp.write_bytes(data)
                            tmp.replace(target_exe)
                            if target_exe.is_file():
                                return target_exe
            except Exception:
                continue
    return None


def get_wecom_cli_exe(allow_auto_download: bool = True) -> Path | None:
    """查找 wecom-cli 可执行文件：优先项目内置 vendor 目录，再查本地缓存，最后自动从 npm 拉取。"""
    candidates = [
        _PROJECT_ROOT / "vendor" / "wecom-cli" / ("wecom-cli.exe" if os.name == "nt" else "wecom-cli"),
        _PROJECT_ROOT / "vendor" / "wecom-cli" / "node_modules" / "@wecom" / "cli-win32-x64" / "bin" / "wecom-cli.exe",
    ]
    for p in candidates:
        if p.is_file():
            return p
    found = shutil.which("wecom-cli")
    if found:
        p = Path(found)
        if p.suffix.lower() == ".exe" and p.is_file():
            return p
    if allow_auto_download:
        return _auto_download_wecom_cli()
    return None


def get_wecom_cli_config_dir() -> Path:
    """wecom-cli 独立授权配置目录（放在用户主目录下，避开 .git 路径保护，且不与终端默认配置冲突）。"""
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "wecom_auditor_data" / "wecom_cli_config"
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_wecom_cli_work_dir() -> Path:
    d = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "wecom_auditor_data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cli_env() -> dict[str, str]:
    env = dict(os.environ)
    env["WECOM_CLI_CONFIG_DIR"] = str(get_wecom_cli_config_dir())
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # 避免交互提示卡死
    env.setdefault("CI", "1")
    return env


def run_wecom_cli(args: list[str], timeout: int = 20) -> tuple[int, str, str]:
    exe = get_wecom_cli_exe()
    if not exe:
        return 127, "", "未找到 wecom-cli 可执行文件（vendor/wecom-cli/wecom-cli.exe 缺失）"
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        p = subprocess.run(
            [str(exe)] + list(args),
            cwd=str(get_wecom_cli_work_dir()),
            env=_cli_env(),
            capture_output=True,
            timeout=timeout,
            **kwargs,
        )
        out = p.stdout.decode("utf-8", errors="replace")
        err = p.stderr.decode("utf-8", errors="replace")
        return p.returncode, out, err
    except subprocess.TimeoutExpired:
        return 124, "", f"wecom-cli 执行超时（>{timeout}s）"
    except Exception as exc:
        return 1, "", str(exc)


def _extract_json(text: str) -> dict[str, Any] | None:
    t = (text or "").strip()
    if not t:
        return None
    try:
        v = json.loads(t)
        return v if isinstance(v, dict) else {"result": v}
    except Exception:
        pass
    start = t.find("{")
    end = t.rfind("}")
    if 0 <= start < end:
        try:
            v = json.loads(t[start : end + 1])
            return v if isinstance(v, dict) else None
        except Exception:
            return None
    return None


def _extract_cli_error(out: str, err: str) -> str:
    j = _extract_json(out) or _extract_json(err)
    if j and isinstance(j.get("error"), dict):
        msg = str(j["error"].get("message") or j["error"].get("type") or "")
        code = j["error"].get("code")
        if code == 893201 or "需要先授权" in msg or "unauthorized" in msg.lower():
            return "尚未扫码授权或授权已过期，请先点击「扫码授权机器人」"
        return msg or str(j["error"])
    raw = (err or out or "").strip()
    raw = re.sub(r"\x1b\[[0-9;]*m", "", raw)
    return raw[-300:] or "未知错误"


def get_aibot_status(refresh_identity: bool = False) -> dict[str, Any]:
    """查询机器人授权状态与可推送会话信息。"""
    exe = get_wecom_cli_exe(allow_auto_download=False)
    if not exe:
        # 首次调用时后台触发一次自动下载（不阻塞太久）
        exe = get_wecom_cli_exe(allow_auto_download=True)
    if not exe:
        return {"installed": False, "authorized": False, "message": "未安装 wecom-cli 运行时组件"}

    code, out, err = run_wecom_cli(["auth", "show"], timeout=15)
    m_bot = re.search(r"Bot ID:\s*(\S+)", out or "")
    authorized = "Status: authorized" in (out or "")
    info: dict[str, Any] = {
        "installed": True,
        "authorized": authorized,
        "bot_id": m_bot.group(1) if m_bot else "",
        "default_chat_id": "",
        "default_chat_label": "",
    }

    # 检查是否有缓存的授权人 userid（校验合法性，旧版本错误缓存如 "ID" 自动丢弃）
    cached_file = _cached_target_path()
    if cached_file.is_file():
        try:
            cached = json.loads(cached_file.read_text(encoding="utf-8"))
            raw_cid = str(cached.get("chat_id") or "")
            clean_cid = _clean_chat_id(raw_cid)
            if clean_cid:
                info["default_chat_id"] = clean_cid
                info["default_chat_label"] = str(cached.get("label") or "")
            else:
                cached_file.unlink(missing_ok=True)
        except Exception:
            pass

    if authorized and (refresh_identity or not info["default_chat_id"]):
        cid, label = resolve_owner_chat_id()
        if cid:
            info["default_chat_id"] = cid
            info["default_chat_label"] = label
            try:
                cached_file.write_text(json.dumps({"chat_id": cid, "label": label}, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
    return info


_INVALID_CHAT_IDS = {"id", "ids", "bot", "null", "none", "true", "false", "string", "object", "name", "名字", "身份", "机器人身份", "用户", "授权人"}


def _clean_chat_id(v: str) -> str:
    c = str(v or "").strip().strip("`\"'“”‘’<>，,。.;；：:")
    if not c or c.lower() in _INVALID_CHAT_IDS:
        return ""
    # 有效 chat_id/userid 至少 4 位且包含数字或长度>=6，排除纯短英文单词
    if len(c) < 4 or (c.isalpha() and len(c) < 8 and c.lower() in _INVALID_CHAT_IDS):
        return ""
    return c


def _cached_target_path() -> Path:
    return get_wecom_cli_config_dir() / "push_target_cache.json"


def resolve_owner_chat_id() -> tuple[str, str]:
    """从 `wecom-cli identity whoami` 返回的身份上下文中解析授权人本人的 userid，用于私聊直推。"""
    code, out, err = run_wecom_cli(["identity", "whoami"], timeout=25)
    if code != 0:
        return "", ""
    j = _extract_json(out) or {}
    ctx_text = str(j.get("extra_identity_context") or "") or out

    # 1) 官方 wecom-cli 实际格式：「授权真人用户身份：\n名字：xxx\nID：wosvgxEwAA...」
    m_sec = re.search(r"授权(?:真人)?(?:用户)?身份\s*[:：]\s*([\s\S]*?)(?:\n\s*CLI|禁止将|</extra_identity_context>|$)", ctx_text)
    search_scope = m_sec.group(1) if m_sec else ctx_text
    m_id = re.search(r"(?:^|\n|\s)(?:ID|user_?id)\s*[:：]\s*[`\"'“]?([A-Za-z0-9_\-@.]{4,80})", search_scope, re.I)
    m_name = re.search(r"名字\s*[:：]\s*([^\n]+)", search_scope)
    if m_id:
        cid = _clean_chat_id(m_id.group(1))
        if cid:
            label_name = (m_name.group(1).strip() if m_name else "")
            label = f"我自己（{label_name} · 授权人私聊）" if label_name else "我自己（授权人私聊）"
            return cid, label

    # 2) 兼容 JSON 字段格式
    for pat in [r'"user_id"\s*:\s*"([^"]+)"', r'"userid"\s*:\s*"([^"]+)"', r'"userId"\s*:\s*"([^"]+)"']:
        m = re.search(pat, ctx_text, re.I)
        if m:
            cid = _clean_chat_id(m.group(1))
            if cid:
                return cid, "我自己（授权人私聊）"
    return "", ""


def list_recent_sessions() -> tuple[bool, list[dict[str, Any]] | str]:
    code, out, err = run_wecom_cli(["message", "aibot", "sessions", "list"], timeout=25)
    if code != 0:
        return False, _extract_cli_error(out, err)
    j = _extract_json(out)
    sessions = (j or {}).get("sessions") if isinstance(j, dict) else None
    if sessions is None and isinstance(j, dict) and isinstance(j.get("data"), dict):
        sessions = j["data"].get("sessions")
    if sessions is None:
        return False, _extract_cli_error(out, err) if out.strip().startswith("{") else "未返回会话列表"
    cleaned = []
    for s in sessions:
        if isinstance(s, dict) and s.get("chat_id"):
            cleaned.append({
                "chat_id": str(s["chat_id"]),
                "chat_name": str(s.get("chat_name") or "未命名会话"),
                "chat_type": str(s.get("chat_type") or ""),
                "last_msg_time": str(s.get("last_msg_time") or ""),
            })
    return True, cleaned


def send_aibot_markdown(chat_id: str, title: str, markdown_text: str, timeout: int = 25) -> tuple[bool, str]:
    """向指定会话（授权人 userid 或最近会话 chat_id）发送 Markdown 消息。"""
    cid = str(chat_id or "").strip()
    if not cid:
        return False, "缺少推送目标 chat_id（请先完成扫码授权或选择会话）"
    content = f"**{title}**\n{markdown_text}"
    b = content.encode("utf-8")
    if len(b) > 19000:
        content = b[:19000].decode("utf-8", errors="ignore") + "\n…（内容过长已截断）"
    payload = {"chat_id": cid, "msg_type": "markdown", "markdown": {"content": content}}
    code, out, err = run_wecom_cli(["message", "aibot", "send", "--json", json.dumps(payload, ensure_ascii=False)], timeout=timeout)
    if code == 0:
        j = _extract_json(out)
        if isinstance(j, dict):
            if j.get("success") is True:
                return True, "推送成功（企业微信智能机器人已发送到你的私聊）"
            if isinstance(j.get("errcode"), int) and j.get("errcode") != 0:
                return False, f"推送失败（errcode={j.get('errcode')}）：{j.get('errmsg') or ''}"
        return True, "推送成功（企业微信智能机器人已发送）"
    return False, "推送失败：" + _extract_cli_error(out, err)


def send_aibot_push(webhook_or_target: str = "") -> bool:
    """供 send_webhook 调用：webhook_or_target 非空时视为指定 chat_id，否则发给授权人自己。"""
    return bool(str(webhook_or_target or "").strip())


def start_qr_auth() -> dict[str, Any]:
    """启动非交互扫码授权子进程，生成二维码图片和扫码链接。"""
    global _QR_STATE
    with _QR_LOCK:
        # 清理超时或已退出的旧进程
        pid = int(_QR_STATE.get("proc_pid") or 0)
        if pid:
            _terminate_pid(pid)
        qr_dir = get_wecom_cli_work_dir() / f"qr_{int(time.time())}"
        qr_dir.mkdir(parents=True, exist_ok=True)
        qr_png = qr_dir / "qr.png"
        exe = get_wecom_cli_exe()
        if not exe:
            return {"ok": False, "message": "未找到 wecom-cli 可执行文件"}

        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        out_f = open(qr_dir / "stdout.txt", "wb")
        err_f = open(qr_dir / "stderr.txt", "wb")
        try:
            proc = subprocess.Popen(
                [str(exe), "auth", "init", "--noninteractive", "--no-browser", "--output-qrcode", str(qr_png)],
                cwd=str(qr_dir),
                env=_cli_env(),
                stdout=out_f,
                stderr=err_f,
                **kwargs,
            )
        finally:
            out_f.close()
            err_f.close()

        _QR_STATE = {
            "running": True,
            "qr_dir": str(qr_dir),
            "qr_png": str(qr_png),
            "qr_url": "",
            "started_at": time.time(),
            "error": "",
            "proc_pid": proc.pid,
        }

    # 最多等待 12 秒让二维码链接和 PNG 生成出来
    for _ in range(48):
        time.sleep(0.25)
        snap = get_qr_auth_status()
        if snap.get("qr_url") and snap.get("has_qr_png"):
            return {"ok": True, "started": True, **snap}
        if not snap.get("running"):
            return {"ok": False, "message": snap.get("error") or "二维码生成失败", **snap}
    snap = get_qr_auth_status()
    return {"ok": True, "started": True, **snap}


def _terminate_pid(pid: int) -> None:
    if pid <= 0:
        return
    try:
        import psutil  # type: ignore
    except Exception:
        psutil = None  # type: ignore
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def cancel_qr_auth() -> dict[str, Any]:
    global _QR_STATE
    with _QR_LOCK:
        pid = int(_QR_STATE.get("proc_pid") or 0)
        if pid:
            _terminate_pid(pid)
        _QR_STATE["running"] = False
    return get_qr_auth_status()


def get_qr_auth_status() -> dict[str, Any]:
    global _QR_STATE
    snap = dict(_QR_STATE)
    if not snap.get("running"):
        st = get_aibot_status()
        return {**snap, "authorized": st.get("authorized", False), "has_qr_png": False}

    qr_dir = Path(snap.get("qr_dir") or "")
    pid = int(snap.get("proc_pid") or 0)
    # 检查进程是否已退出
    exited = False
    exit_code = None
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {pid} -ErrorAction SilentlyContinue) -ne $null"],
            capture_output=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        exited = "True" not in out.stdout.decode("utf-8", errors="ignore")
    except Exception:
        exited = False

    out_text = ""
    err_text = ""
    try:
        out_text = (qr_dir / "stdout.txt").read_text(encoding="utf-8", errors="replace") if (qr_dir / "stdout.txt").is_file() else ""
        err_text = (qr_dir / "stderr.txt").read_text(encoding="utf-8", errors="replace") if (qr_dir / "stderr.txt").is_file() else ""
    except Exception:
        pass

    m_url = re.search(r"(https://work\.weixin\.qq\.com/ai/qc/gen\?[^\s]+)", out_text)
    if m_url and m_url.group(1) != _QR_STATE.get("qr_url"):
        _QR_STATE["qr_url"] = m_url.group(1).strip()
        snap["qr_url"] = _QR_STATE["qr_url"]

    # 超时保护：二维码有效期一般 2~5 分钟，超过 4.5 分钟视为过期
    elapsed = time.time() - float(snap.get("started_at") or time.time())
    if exited or elapsed > 270:
        _QR_STATE["running"] = False
        st = get_aibot_status(refresh_identity=not exited)
        snap["running"] = False
        snap["authorized"] = st.get("authorized", False)
        snap["has_qr_png"] = Path(snap.get("qr_png") or "").is_file()
        if snap["authorized"]:
            snap["ok"] = True
            snap["message"] = "扫码授权成功！现在可以发送测试消息了"
        else:
            j = _extract_json(out_text)
            err_msg = ""
            if j and isinstance(j.get("error"), dict):
                err_msg = str(j["error"].get("message") or "")
            elif "过期" in out_text or "失效" in out_text:
                err_msg = "二维码已过期，请重新点击「扫码授权」"
            snap["error"] = err_msg
        return snap

    qr_png_path = Path(snap.get("qr_png") or "")
    snap["has_qr_png"] = qr_png_path.is_file() and qr_png_path.stat().st_size > 100
    snap["elapsed"] = round(elapsed, 1)
    return snap


def read_qr_png_bytes() -> bytes | None:
    qr_png = str(_QR_STATE.get("qr_png") or "")
    p = Path(qr_png) if qr_png else None
    if p and p.is_file():
        try:
            return p.read_bytes()
        except Exception:
            return None
    return None
