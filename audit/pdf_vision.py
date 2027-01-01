"""把 PDF 票据渲染成供视觉模型阅读的页图（按文件哈希缓存，只转一次）。

分档策略（与业务确认）：
- 1 页：只转第 1 页 -> 1 张图；
- 2~5 页：全部页转成独立页图（一次请求多图同发，让 AI 当成同一份文档读，避免多页行程单/清单重复计数）；
- 6~20 页：最多转前 8 页看图，超出部分走文本补充；
- >20 页：只转第 1 页看首页要素，全文文本照旧提供。

缓存放在 data/pdf_page_cache/ 下，数据清理时保留（重抓秒出）。
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from core.platform_tools import resolve_pdftoppm_bin

MAX_PDF_VISION_PAGES = 8


def pdf_vision_page_plan(total_pages: int) -> int:
    """返回需要渲染给视觉模型看的页数（上限 MAX_PDF_VISION_PAGES）。"""
    if total_pages <= 1:
        return 1 if total_pages == 1 else 0
    if total_pages <= 5:
        return total_pages
    if total_pages <= 20:
        return min(total_pages, MAX_PDF_VISION_PAGES)
    return 1


def _page_count(path: Path) -> int:
    try:
        from pypdf import PdfReader

        r = PdfReader(str(path))
        if r.is_encrypted:
            r.decrypt("")
        return len(r.pages)
    except Exception:
        return 1


def render_pdf_pages_for_vision(path: str | Path, cfg: dict, max_pages_cap: int | None = None) -> list[dict[str, Any]]:
    """渲染 PDF 页图（带 sha256 缓存）。

    返回 [{'page': 1, 'total_pages': N, 'path': '...jpg', 'cached': bool}, ...]；失败返回空列表。
    """
    p = Path(path)
    if not p.is_file():
        return []
    try:
        raw = p.read_bytes()
    except OSError:
        return []
    sha = hashlib.sha256(raw).hexdigest()[:32]
    data_dir = Path(cfg.get("app", {}).get("data_dir", "./data"))
    cache_dir = data_dir / "pdf_page_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    total_pages = _page_count(p)
    n_render = pdf_vision_page_plan(total_pages)
    if max_pages_cap is not None:
        n_render = min(n_render, max_pages_cap)
    if n_render <= 0:
        return []

    out_files: list[Path] = [cache_dir / f"{sha}_p{i:02d}.jpg" for i in range(1, n_render + 1)]
    if all(f.is_file() and f.stat().st_size > 1024 for f in out_files):
        return [{"page": i + 1, "total_pages": total_pages, "path": str(out_files[i]), "cached": True} for i in range(n_render)]

    pdftoppm = resolve_pdftoppm_bin(cfg)
    if not pdftoppm:
        return []
    prefix = cache_dir / f"_tmp_{sha}"
    cmd = [str(pdftoppm), "-jpeg", "-jpegopt", "quality=88", "-r", "150", "-f", "1", "-l", str(n_render), str(p.resolve()), str(prefix)]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=60)
    except Exception:
        # 若 xref 报错非零退出但已产出文件，尽量使用已生成的文件
        pass

    rendered = sorted(cache_dir.glob(f"_tmp_{sha}-*.jpg"))
    if not rendered:
        rendered = sorted(cache_dir.glob(f"_tmp_{sha}-*.ppm"))
    results: list[dict[str, Any]] = []
    for idx, src in enumerate(rendered[:n_render], start=1):
        dst = cache_dir / f"{sha}_p{idx:02d}.jpg"
        try:
            if src.suffix.lower() != ".jpg":
                from PIL import Image

                with Image.open(src) as im:
                    im.convert("RGB").save(dst, format="JPEG", quality=88)
            else:
                shutil.move(str(src), str(dst))
            results.append({"page": idx, "total_pages": total_pages, "path": str(dst), "cached": False})
        except Exception:
            continue

    # 清理本次临时前缀残留文件（不碰其他缓存）
    for tmp in cache_dir.glob(f"_tmp_{sha}-*"):
        try:
            tmp.unlink()
        except OSError:
            pass
    return results


def render_many_pdfs_for_vision(paths: list[str], cfg: dict, workers: int = 3) -> dict[str, list[dict[str, Any]]]:
    """并发渲染多个 PDF（pdftoppm 子进程独立，线程安全且不吃 GPU），返回 {pdf_path: pages}。"""
    out: dict[str, list[dict[str, Any]]] = {}
    if not paths:
        return out
    uniq = list(dict.fromkeys(str(x) for x in paths if x))
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(uniq)))) as pool:
        for p_str, pages in zip(uniq, pool.map(lambda x: render_pdf_pages_for_vision(x, cfg), uniq)):
            if pages:
                out[p_str] = pages
    return out
