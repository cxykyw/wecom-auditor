from __future__ import annotations

import hashlib
import os
import re
import shutil
import zipfile
from pathlib import Path

OOXML_MARKERS = {"docx": "word/", "xlsx": "xl/", "pptx": "ppt/"}
DANGEROUS_EXTS = {
    ".exe", ".bat", ".cmd", ".ps1", ".js", ".vbs", ".msi", ".com", ".scr", ".sh",
    ".command", ".applescript", ".lnk", ".dll", ".jar", ".app",
}


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_name(name: str, max_len: int = 140) -> str:
    base = os.path.basename(name.replace("\\", "/")).strip()
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", base)
    return (base or "unnamed")[:max_len]


def detect_type(path: str | Path) -> str:
    p = Path(path)
    if not p.exists() or p.stat().st_size == 0:
        return "empty"
    with open(p, "rb") as f:
        head = f.read(64)
    ext = p.suffix.lower()
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    if head.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if head.startswith(b"MZ"):
        return "exe"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole_legacy"
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        if zipfile.is_zipfile(p):
            try:
                with zipfile.ZipFile(p) as zf:
                    names = zf.namelist()
                for kind, marker in OOXML_MARKERS.items():
                    if any(n.startswith(marker) for n in names):
                        return kind
            except Exception:
                pass
        return "zip"
    if ext in {".txt", ".csv", ".md", ".log", ".json"}:
        decoded = head.decode("utf-8", errors="ignore")
        if b"\x00" not in head and len(decoded.strip()) >= max(1, len(head.strip()) // 3):
            return "csv" if ext == ".csv" else "txt"
    try:
        head.decode("utf-8")
        if b"\x00" not in head and len(head.strip()) > 0:
            return "txt"
    except UnicodeDecodeError:
        pass
    return ext.lstrip(".") if ext else "unknown"


def expected_type_matches(source_name: str, detected: str) -> bool:
    ext = Path(source_name).suffix.lower().lstrip(".")
    if detected in {"unknown", "empty"}:
        return True
    if ext in {"doc", "xls", "ppt"} and detected == "ole_legacy":
        return True
    if ext == "jpeg" and detected == "jpg":
        return True
    if ext in {"md", "log", "json"} and detected == "txt":
        return True
    return ext == detected


def copy_verified_atomic(src: str | Path, dst: str | Path) -> tuple[int, str]:
    src_p, dst_p = Path(src), Path(dst)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_p.with_name(dst_p.name + ".part")
    shutil.copyfile(src_p, tmp)
    size = tmp.stat().st_size
    digest = sha256_file(tmp)
    os.replace(tmp, dst_p)
    return size, digest
