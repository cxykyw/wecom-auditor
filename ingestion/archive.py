from __future__ import annotations

import locale
import os
import shutil
import stat
import subprocess
import zipfile
from pathlib import Path, PurePosixPath


class ZipSecurityError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def expand_zip_safely(
    zip_path: str | Path,
    dest_dir: str | Path,
    *,
    depth: int,
    max_depth: int,
    max_single_mb: int,
    max_ratio: int,
    budget: dict,
    max_files: int,
    max_total_mb: int,
) -> list[tuple[str, str]]:
    """安全解压 ZIP：拒绝 Zip Slip、加密包、符号链接与超配额内容。

    返回 (成员相对路径, 解压后绝对路径) 列表。不会执行任何成员。
    """
    if depth >= max_depth:
        raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", f"嵌套压缩包深度超过上限 {max_depth} 层")

    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    out: list[tuple[str, str]] = []

    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise ZipSecurityError("ZIP_CORRUPT", "ZIP 文件损坏或不是有效 ZIP") from exc

    with zf:
        infos = zf.infolist()
        if len(budget["paths"]) + len([i for i in infos if not i.is_dir()]) > max_files:
            raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", f"单审批解压文件数超过上限 {max_files}")

        for info in infos:
            name = info.filename.replace("\\", "/")
            pp = PurePosixPath(name)
            if pp.is_absolute() or ".." in pp.parts or (pp.parts and ":" in pp.parts[0]):
                raise ZipSecurityError("ZIP_SLIP_REJECTED", f"拒绝路径穿越条目: {info.filename}")
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ZipSecurityError("ZIP_SYMLINK_REJECTED", f"拒绝符号链接条目: {info.filename}")
            if info.flag_bits & 0x1:
                raise ZipSecurityError("ZIP_ENCRYPTED", f"加密压缩包成员需人工处理: {info.filename}")
            if info.is_dir():
                continue

            target = (dest_root / Path(*pp.parts)).resolve()
            if target != dest_root and not target.is_relative_to(dest_root):
                raise ZipSecurityError("ZIP_SLIP_REJECTED", f"解压目标越界: {info.filename}")

            max_bytes = int(max_single_mb * 1024 * 1024)
            if info.file_size > max_bytes:
                raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", f"成员超过单文件上限: {info.filename}")
            ratio = (info.file_size / info.compress_size) if info.compress_size > 0 else (999999 if info.file_size > 0 else 1)
            if ratio > max_ratio and info.file_size > 1024 * 1024:
                raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", f"成员压缩比异常 ({ratio:.0f}x): {info.filename}")
            budget["bytes"] += info.file_size
            if budget["bytes"] > max_total_mb * 1024 * 1024:
                raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", "解压总字节数超过单审批上限")

            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(1024 * 256)
                    if not chunk:
                        break
                    dst.write(chunk)
            rel = str(PurePosixPath(*pp.parts))
            budget["paths"].append(rel)
            out.append((rel, str(target)))
    return out



def validate_archive_member_name(name: str) -> PurePosixPath:
    if any(c in (name or "") for c in ("\n", "\r", "\x00")):
        raise ZipSecurityError("ZIP_SLIP_REJECTED", "压缩包成员名包含非法控制字符")
    norm = (name or "").replace("\\", "/")
    pp = PurePosixPath(norm)
    if not norm or pp.is_absolute() or ".." in pp.parts or (pp.parts and ":" in pp.parts[0]):
        raise ZipSecurityError("ZIP_SLIP_REJECTED", f"拒绝路径穿越条目: {name}")
    return pp


def filter_rar_members(names: list[str]) -> list[str]:
    """校验并过滤 RAR 成员列表：拒绝路径穿越，忽略目录与 __MACOSX/._ 系统垃圾文件。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in names or []:
        n = raw.strip()
        if not n or n.endswith("/"):
            continue
        pp = validate_archive_member_name(n)
        parts = pp.parts
        if any(part in ("__MACOSX", ".DS_Store") or part.startswith("._") for part in parts):
            continue
        rel = str(PurePosixPath(*parts))
        if rel not in seen:
            seen.add(rel)
            out.append(rel)
    return out


def _decode_rar_listing(raw: bytes) -> str:
    """Windows bsdtar 对 RAR 成员名常按系统 ANSI/GBK 输出，先 UTF-8 严格解码再回退系统编码/GBK。"""
    for enc in ("utf-8", locale.getpreferredencoding(False), "gbk"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def expand_rar_safely(
    rar_path: str | Path,
    dest_dir: str | Path,
    *,
    depth: int,
    max_depth: int,
    max_single_mb: int,
    max_ratio: int,
    budget: dict,
    max_files: int,
    max_total_mb: int,
) -> list[tuple[str, str]]:
    """用系统 bsdtar 安全解压 RAR：仅提取校验过的文件成员，拒绝路径穿越/符号链接/超限配额。

    不执行任何解压出的内容；stdin 置空防止加密包交互卡死。
    """
    if depth >= max_depth:
        raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", f"嵌套压缩包深度超过上限 {max_depth} 层")
    rp = Path(rar_path)
    exe = "/usr/bin/tar" if Path("/usr/bin/tar").exists() else (shutil.which("bsdtar") or shutil.which("tar"))
    if not exe:
        raise ZipSecurityError("RAR_TOOL_MISSING", "系统缺少 bsdtar，无法解压 RAR")

    env = dict(os.environ, LC_ALL="en_US.UTF-8")
    try:
        lr = subprocess.run([exe, "-tf", str(rp)], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise ZipSecurityError("RAR_READ_TIMEOUT", "RAR 目录读取超时") from exc
    if lr.returncode != 0:
        raise ZipSecurityError("RAR_CORRUPT", "RAR 文件损坏、格式不受支持或目录已加密")

    try:
        members = filter_rar_members(_decode_rar_listing(lr.stdout).splitlines())
    except ZipSecurityError:
        raise

    if len(budget["paths"]) + len(members) > max_files:
        raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", f"单审批解压文件数超过上限 {max_files}")

    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    out: list[tuple[str, str]] = []
    try:
        if members:
            cmd = [exe, "--no-same-owner", "--no-same-permissions", "-xf", str(rp), "-C", str(dest_root), "--"] + members
            xr = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
            if xr.returncode != 0:
                raise ZipSecurityError("RAR_EXTRACT_FAILED", "RAR 成员解压失败（可能包含加密成员）")

        raw_root = Path(dest_dir).resolve()
        max_bytes = int(max_single_mb * 1024 * 1024)
        for rel in members:
            raw_target = raw_root / Path(rel)
            if raw_target.is_symlink():
                raise ZipSecurityError("ZIP_SYMLINK_REJECTED", f"拒绝符号链接成员: {rel}")
            target = raw_target.resolve()
            if not target.is_relative_to(raw_root) or not target.is_file():
                continue
            size = target.stat().st_size
            if size > max_bytes:
                raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", f"成员超过单文件上限: {rel}")
            budget["bytes"] += size
            if budget["bytes"] > max_total_mb * 1024 * 1024:
                raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", "解压总字节数超过单审批上限")
            budget["paths"].append(rel)
            out.append((rel, str(target)))
        if out and sum(size for _, p in out for size in [Path(p).stat().st_size]) > max_ratio * rp.stat().st_size and budget["bytes"] > 1024 * 1024:
            raise ZipSecurityError("ARCHIVE_LIMIT_EXCEEDED", "RAR 整体解压压缩比异常")
    except ZipSecurityError:
        shutil.rmtree(raw_root if 'raw_root' in locals() else str(dest_root), ignore_errors=True)
        raise
    return out
