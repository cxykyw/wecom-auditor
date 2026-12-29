from __future__ import annotations

import csv
import re
import shutil
import subprocess
import uuid
import zipfile
from pathlib import Path

from docx import Document
from openpyxl import load_workbook
from pptx import Presentation
from pypdf import PdfReader

from audit.normalize import extract_candidates_from_blocks, fmt_money, parse_money, supplement_invoice_candidates
from core.platform_tools import resolve_pdftoppm_bin
from ingestion.files import sha256_file

PARSER_VERSION = "1.0.0"


def _pdf_pages(path: Path, out_dir: Path, ocr, cfg: dict) -> tuple[list[dict], bool, str]:
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as exc:
            raise RuntimeError("PDF 已加密，需人工处理") from exc
    pages: list[dict] = []
    ocr_used = False
    min_chars = int(cfg.get("ocr", {}).get("min_pdf_text_chars", 12))
    pdftoppm = resolve_pdftoppm_bin(cfg)
    for idx, page in enumerate(reader.pages):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            # 部分票据 PDF 字体描述符重复（FontFile2/FontFile3），pypdf 解析文本层抛错，改用渲染后 OCR。
            text = ""
        page_label = f"第{idx + 1}页"
        if len(text) >= min_chars:
            blocks = [
                {
                    "text": line.strip(),
                    "confidence": 1.0,
                    "bbox": [],
                    "locator": f"{page_label} 文本层 行{line_no + 1}",
                }
                for line_no, line in enumerate(text.splitlines())
                if line.strip()
            ]
            pages.append({"page_index": idx, "label": page_label, "text_blocks": blocks, "tables": []})
        else:
            ocr_used = True
            render_dir = out_dir / "page_renders"
            render_dir.mkdir(parents=True, exist_ok=True)
            prefix = render_dir / f"page_{idx + 1:03d}"
            cmd = [pdftoppm, "-png", "-r", "200", "-f", str(idx + 1), "-l", str(idx + 1), str(path), str(prefix)]
            proc = subprocess.run(cmd, capture_output=True, timeout=60)
            if proc.returncode != 0:
                raise RuntimeError("PDF 页面渲染失败: " + proc.stderr.decode("utf-8", errors="replace")[:200])
            candidates = sorted(render_dir.glob(f"page_{idx + 1:03d}*.png"))
            ocr_blocks = []
            if candidates:
                raw_blocks, _ = ocr.recognize(str(candidates[0]))
                for b in raw_blocks:
                    b["locator"] = f"{page_label} OCR 区域"
                    b["evidence_file"] = str(candidates[0])
                    ocr_blocks.append(b)
                joined_ocr = re.sub(r"\s+", "", " ".join(b["text"] for b in ocr_blocks))
                need_enhanced = (
                    "票价" in joined_ocr
                    or "客票" in joined_ocr
                    or "行程单" in joined_ocr
                    or bool(re.search(r"(?<!\d)2\d{19}(?!\d)", joined_ocr))
                    or len(joined_ocr) < 80
                )
                if need_enhanced and hasattr(ocr, "recognize_enhanced"):
                    try:
                        extra_blocks, _ = ocr.recognize_enhanced(str(candidates[0]))
                    except Exception:
                        extra_blocks = []
                    existing_compact = {re.sub(r"\s+", "", b["text"]) for b in ocr_blocks}
                    for eb in extra_blocks:
                        ec = re.sub(r"\s+", "", eb.get("text", ""))
                        if len(ec) < 4 or ec in existing_compact:
                            continue
                        if not (re.search(r"\d", ec) or "开票" in ec or "票价" in ec):
                            continue
                        existing_compact.add(ec)
                        ocr_blocks.append(
                            {
                                **eb,
                                "locator": f"{page_label} OCR 增强区域",
                                "evidence_file": str(candidates[0]),
                            }
                        )
            pages.append({"page_index": idx, "label": page_label + "（OCR）", "text_blocks": ocr_blocks, "tables": []})
    return pages, ocr_used, f"pdf_pages={len(reader.pages)}"


def _image_doc(path: Path, ocr) -> tuple[list[dict], bool, str]:
    blocks, _ = ocr.recognize(str(path))
    for b in blocks:
        b["locator"] = f"图片 OCR 区域 bbox={b.get('bbox')}"
        b["evidence_file"] = str(path)
    return [{"page_index": 0, "label": "图片", "text_blocks": blocks, "tables": []}], True, "image_ocr"


def _docx_doc(path: Path) -> tuple[list[dict], list[Path], str]:
    doc = Document(str(path))
    blocks: list[dict] = []
    for i, p in enumerate(doc.paragraphs):
        if p.text.strip():
            blocks.append({"text": p.text.strip(), "confidence": 1.0, "bbox": [], "locator": f"正文段落#{i + 1}"})
    tables = []
    for ti, table in enumerate(doc.tables):
        rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
        tables.append({"index": ti, "rows": rows})
        for ri, row in enumerate(rows):
            for ci, val in enumerate(row):
                if val:
                    blocks.append({
                        "text": val,
                        "confidence": 1.0,
                        "bbox": [],
                        "locator": f"表格#{ti + 1} R{ri + 1}C{ci + 1}",
                    })
    media = _extract_zip_media(path, "word/media/", out_name_prefix="docx_img")
    return [{"page_index": 0, "label": "Word 正文", "text_blocks": blocks, "tables": tables}], media, "python-docx"


def _xlsx_doc(path: Path) -> tuple[list[dict], list[Path], str]:
    wb = load_workbook(str(path), data_only=False, read_only=False)
    pages, media = [], []
    for si, ws in enumerate(wb.worksheets):
        blocks, rows = [], []
        numeric_cols: dict[int, list] = {}
        headers: dict[int, str] = {}
        for r_idx, row in enumerate(ws.iter_rows(values_only=False), start=1):
            vals = []
            for c_idx, cell in enumerate(row, start=1):
                v = cell.value
                vals.append(v)
                if v is None or v == "":
                    continue
                coord = cell.coordinate
                blocks.append({
                    "text": str(v),
                    "confidence": 1.0,
                    "bbox": [],
                    "locator": f"工作表「{ws.title}」单元格 {coord}",
                })
                if r_idx == 1 and isinstance(v, str):
                    headers[c_idx] = v
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    numeric_cols.setdefault(c_idx, []).append(v)
            rows.append(["" if v is None else str(v) for v in vals])
        # 对“金额/小计/价税合计”列做只读汇总，供跨文件核对参考。
        for c_idx, vals in numeric_cols.items():
            h = headers.get(c_idx, "")
            if any(k in h for k in ("金额", "小计", "价税合计")) and vals and r_idx_count(ws) > 2:
                total = sum(parse_money(str(x)) or 0 for x in vals[:-1]) if vals else 0
                blocks.append({
                    "text": f"{h}合计金额：{fmt_money(parse_money(str(total)))}",
                    "confidence": 0.98,
                    "bbox": [],
                    "locator": f"工作表「{ws.title}」{h}列求和参考",
                    "_derived_sum": True,
                })
        pages.append({"page_index": si, "label": f"工作表 {ws.title}", "text_blocks": blocks, "tables": [{"index": si, "rows": rows}]})
    media = _extract_zip_media(path, "xl/media/", out_name_prefix="xlsx_img")
    return pages, media, "openpyxl"


def r_idx_count(ws) -> int:
    return int(ws.max_row or 0)


def _pptx_doc(path: Path) -> tuple[list[dict], list[Path], str]:
    prs = Presentation(str(path))
    pages = []
    for si, slide in enumerate(prs.slides):
        blocks = []
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                for li, line in enumerate(shape.text_frame.text.splitlines()):
                    if line.strip():
                        blocks.append({"text": line.strip(), "confidence": 1.0, "bbox": [], "locator": f"幻灯片{si + 1} 文本行{li + 1}"})
            if shape.has_table:
                for ri, row in enumerate(shape.table.rows):
                    for ci, cell in enumerate(row.cells):
                        if cell.text.strip():
                            blocks.append({"text": cell.text.strip(), "confidence": 1.0, "bbox": [], "locator": f"幻灯片{si + 1} 表格R{ri + 1}C{ci + 1}"})
        pages.append({"page_index": si, "label": f"幻灯片 {si + 1}", "text_blocks": blocks, "tables": []})
    media = _extract_zip_media(path, "ppt/media/", out_name_prefix="pptx_img")
    return pages, media, "python-pptx"


def _extract_zip_media(path: Path, prefix: str, *, out_name_prefix: str) -> list[Path]:
    media: list[Path] = []
    if not zipfile.is_zipfile(path):
        return media
    media_dir = path.parent / f"{path.stem}_media"
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            if name.startswith(prefix) and not name.endswith("/"):
                ext = Path(name).suffix.lower()
                if ext in {".png", ".jpg", ".jpeg", ".tiff", ".bmp"}:
                    media_dir.mkdir(parents=True, exist_ok=True)
                    out = media_dir / f"{out_name_prefix}_{uuid.uuid4().hex[:8]}{ext}"
                    with zf.open(name) as src, open(out, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    media.append(out)
    return media


def _text_doc(path: Path) -> tuple[list[dict], list[Path], str]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    blocks = [
        {"text": line.strip(), "confidence": 1.0, "bbox": [], "locator": f"文本行#{i + 1}"}
        for i, line in enumerate(raw.splitlines())
        if line.strip()
    ]
    return [{"page_index": 0, "label": "文本", "text_blocks": blocks, "tables": []}], [], "text_plain"


def parse_file_to_ir(
    path: Path,
    fmt: str,
    out_dir: Path,
    ocr,
    cfg: dict,
) -> tuple[dict, list[Path]]:
    """解析单个非容器文件为 Document IR；内嵌图片返回给流水线作为子文件节点处理。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    embedded: list[Path] = []
    ocr_used = False
    parser_id = fmt
    status = "OK"

    if fmt == "pdf":
        pages, ocr_used, parser_id = _pdf_pages(path, out_dir, ocr, cfg)
    elif fmt in {"png", "jpg", "tiff"}:
        pages, ocr_used, parser_id = _image_doc(path, ocr)
    elif fmt == "docx":
        pages, embedded, parser_id = _docx_doc(path)
    elif fmt == "xlsx":
        pages, embedded, parser_id = _xlsx_doc(path)
    elif fmt == "pptx":
        pages, embedded, parser_id = _pptx_doc(path)
    elif fmt in {"txt", "csv"}:
        pages, embedded, parser_id = _text_doc(path)
    else:
        return (
            {
                "document_id": "doc_" + uuid.uuid4().hex[:16],
                "format": fmt,
                "parser": "unsupported",
                "parser_version": PARSER_VERSION,
                "status": "UNSUPPORTED",
                "pages": [],
                "field_candidates": [],
                "notes": "格式不在最小支持范围内，仅归档原件并转人工处理",
            },
            [],
        )

    candidates: list[dict] = []
    for p in pages:
        candidates.extend(
            extract_candidates_from_blocks(
                p["text_blocks"],
                locator_prefix=p.get("label", ""),
                page_index=p.get("page_index", 0),
            )
        )
    # 派生的列求和置信度略低，且避免与单据显式合计重复触发。
    candidates = [c for c in candidates if not (c["field_name"] == "quote_total" and "列求和参考" in c["source_locator"])]
    for p in pages:
        for b in p["text_blocks"]:
            if b.pop("_derived_sum", False):
                candidates.append(
                    {
                        "field_name": "table_sum",
                        "raw_value": b["text"],
                        "normalized_value": fmt_money(parse_money(b["text"])),
                        "confidence": b["confidence"],
                        "source_locator": b["locator"],
                        "excerpt": b["text"],
                        "evidence_file": str(path),
                        "bbox": [],
                    }
                )
    all_blocks = [b for p in pages for b in p["text_blocks"]]
    candidates.extend(supplement_invoice_candidates(all_blocks, candidates, filename=path.name))
    from audit.normalize import dedupe_fields

    ir = {
        "document_id": "doc_" + uuid.uuid4().hex[:16],
        "format": fmt,
        "parser": parser_id,
        "parser_version": PARSER_VERSION,
        "status": status,
        "ocr_used": ocr_used,
        "pages": pages,
        "field_candidates": dedupe_fields(candidates),
        "file_sha256": sha256_file(path),
    }
    ir_path = out_dir / "document_ir.json"
    import json

    ir_path.write_text(json.dumps(ir, ensure_ascii=False, indent=2), encoding="utf-8")
    ir["_ir_path"] = str(ir_path)
    return ir, embedded
