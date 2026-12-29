from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Iterable

from core.config import PROJECT_ROOT


def platform_name() -> str:
    if sys.platform == "win32":
        return "Windows"
    if sys.platform == "darwin":
        return "macOS"
    return sys.platform


def _expand(value: str | Path) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(value))))


def resolve_binary(configured: str | None, name: str, extra_candidates: Iterable[str | Path] = ()) -> str:
    """优先用配置路径（存在时），其次查 PATH，再回退到各平台常见安装目录。"""
    if configured:
        exp = _expand(configured)
        if exp.is_file():
            return str(exp)
        found = shutil.which(str(configured))
        if found:
            return found
    found = shutil.which(name)
    if found:
        return found
    for cand in extra_candidates:
        p = _expand(cand)
        if p.is_file():
            return str(p)
    return str(configured) if configured else name


def resolve_tesseract_bin(cfg: dict) -> str:
    candidates = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Tesseract-OCR", "tesseract.exe"),
        "/opt/homebrew/bin/tesseract",
        "/usr/local/bin/tesseract",
    ]
    return resolve_binary(cfg.get("ocr", {}).get("tesseract_bin"), "tesseract", candidates)


def resolve_pdftoppm_bin(cfg: dict) -> str:
    candidates: list[str | Path] = []
    for root in [PROJECT_ROOT / "vendor" / "poppler", PROJECT_ROOT / "data" / "tools" / "poppler"]:
        if root.is_dir():
            candidates.extend(sorted(root.rglob("pdftoppm.exe")))
            candidates.extend(sorted(root.rglob("pdftoppm")))
    candidates.extend(
        [
            r"C:\Program Files\poppler\Library\bin\pdftoppm.exe",
            r"C:\Program Files\poppler\bin\pdftoppm.exe",
            r"C:\Program Files (x86)\poppler\Library\bin\pdftoppm.exe",
            "/opt/homebrew/bin/pdftoppm",
            "/usr/local/bin/pdftoppm",
        ]
    )
    return resolve_binary(cfg.get("ocr", {}).get("pdftoppm_bin"), "pdftoppm", candidates)


def valid_traineddata(path: Path) -> bool:
    # 真实 traineddata 至少数百 KB；过滤仓库里指向 Mac 路径的 44 字节占位文件。
    return path.is_file() and path.stat().st_size > 10240


def resolve_tessdata_dir(ocr_cfg: dict, tesseract_bin: str, data_dir: str | Path | None = None) -> str:
    """确保 chi_sim+eng 等所需语言包可用：优先原目录，缺有效文件时合并到数据目录下的 tessdata。"""
    raw_dir = ocr_cfg.get("tessdata_dir") or str(PROJECT_ROOT / "vendor" / "tessdata")
    configured = _expand(raw_dir)
    if not configured.is_absolute():
        configured = PROJECT_ROOT / configured
    langs = [l for l in str(ocr_cfg.get("languages", "chi_sim+eng")).split("+") if l]
    if langs and all(valid_traineddata(configured / f"{l}.traineddata") for l in langs):
        return str(configured)

    exe_dir = _expand(tesseract_bin).parent if tesseract_bin else Path()
    search_dirs = [
        configured,
        exe_dir / "tessdata",
        exe_dir.parent / "tessdata",
        exe_dir / "share" / "tessdata",
        exe_dir.parent / "share" / "tessdata",
        Path(r"C:\Program Files\Tesseract-OCR\tessdata"),
        Path(r"C:\Program Files (x86)\Tesseract-OCR\tessdata"),
        Path("/opt/homebrew/share/tessdata"),
        Path("/usr/local/share/tessdata"),
        Path("/usr/share/tesseract-ocr/5/tessdata"),
    ]
    target_dir = Path(data_dir or PROJECT_ROOT / "data") / "tessdata"
    copied_any = False
    for lang in dict.fromkeys(list(langs) + ["osd"]):
        fname = f"{lang}.traineddata"
        if valid_traineddata(target_dir / fname):
            continue
        for d in search_dirs:
            src = d / fname
            if valid_traineddata(src):
                target_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target_dir / fname)
                copied_any = True
                break
    if langs and all(valid_traineddata(target_dir / f"{l}.traineddata") for l in langs):
        return str(target_dir)
    if copied_any:
        return str(target_dir)
    return str(configured)
