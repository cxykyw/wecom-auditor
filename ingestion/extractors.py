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

from audit.normalize import extract_candidates_from_blocks, fmt_money, normalize_invoice_no, parse_money, supplement_invoice_candidates
from core.platform_tools import resolve_pdftoppm_bin, resolve_binary
from ingestion.files import sha256_file

PARSER_VERSION = "1.0.0"


def resolve_pdftotext_bin(cfg: dict) -> str:
    pdftoppm = Path(resolve_pdftoppm_bin(cfg))
    sibling = pdftoppm.with_name("pdftotext.exe" if pdftoppm.suffix.lower() == ".exe" else "pdftotext")
    candidates = [sibling] if sibling.is_file() else []
    return resolve_binary(cfg.get("ocr", {}).get("pdftotext_bin"), "pdftotext", candidates)


def _pdftotext_pages(path: Path, cfg: dict) -> list[str] | None:
    """用 Poppler pdftotext 按页提取文本层。

    部分铁路电子客票 PDF 的 xref 交叉引用表偏移损坏，pypdf 不会自动重建而抛出
    More than one /FontFile found 等异常，导致文本层被误判为空；pdftotext 会自动重建 xref。
    """
    pdftotext = resolve_pdftotext_bin(cfg)
    if not pdftotext or not Path(pdftotext).is_file():
        return None
    try:
        proc = subprocess.run(
            [pdftotext, "-enc", "UTF-8", "-layout", str(path), "-"],
            capture_output=True,
            timeout=60,
        )
    except Exception:
        return None
    if proc.returncode != 0 or not getattr(proc, "stdout", b""):
        return None
    out_bytes = proc.stdout if isinstance(proc.stdout, bytes) else str(proc.stdout).encode("utf-8")
    raw = out_bytes.decode("utf-8", errors="replace")
    parts = raw.split("\x0c")
    if parts and not parts[-1].strip():
        parts.pop()
    return parts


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
    poppler_pages: list[str] | None = None
    poppler_used = False
    for idx, page in enumerate(reader.pages):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            # 部分票据 PDF xref 损坏或字体描述符重复，pypdf 解析文本层抛错，先走 Poppler pdftotext 兜底。
            text = ""
        page_label = f"第{idx + 1}页"
        if len(text) < min_chars:
            if poppler_pages is None:
                poppler_pages = _pdftotext_pages(path, cfg)
            if poppler_pages and idx < len(poppler_pages):
                p_text = poppler_pages[idx].strip()
                if len(p_text) >= min_chars:
                    text = p_text
                    poppler_used = True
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
    parser_tag = f"pdf_pages={len(reader.pages)}" + ("+pdftotext" if poppler_used else "")
    return pages, ocr_used, parser_tag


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
    # 同时读取公式文本与缓存的计算值（WPS/Excel 保存过公式缓存时 data_only=True 可拿到正确结果）
    wb_val = load_workbook(str(path), data_only=True, read_only=False)
    wb = load_workbook(str(path), data_only=False, read_only=False)
    pages, media = [], []
    for si, ws in enumerate(wb.worksheets):
        ws_v = wb_val[ws.title]
        blocks, rows = [], []
        numeric_cols: dict[int, list] = {}
        headers: dict[int, str] = {}
        formula_totals: list[tuple[str, float]] = []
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
                # 表头可能在第 1~3 行（有标题合并行时）
                if r_idx <= 4 and isinstance(v, str):
                    for kw in ("金额", "小计", "价税合计", "合计"):
                        if kw in v and c_idx not in headers:
                            headers[c_idx] = kw
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    numeric_cols.setdefault(c_idx, []).append((r_idx, float(v)))
                elif isinstance(v, str) and v.upper().startswith("=SUM("):
                    cached = ws_v.cell(r_idx, c_idx).value
                    if isinstance(cached, (int, float)) and not isinstance(cached, bool):
                        # 只收集所在行或左邻标签带“合计/总计”语义的 SUM 公式，排除中间小计重复加总
                        row_labels = " ".join(str(c.value or "") for c in ws[r_idx])
                        if "合计" in row_labels or "总计" in row_labels:
                            formula_totals.append((coord, float(cached)))
            rows.append(["" if v is None else str(v) for v in vals])

        if formula_totals:
            # 有明确分段合计公式：取各分段合计之和（排除完全为 0 的空模板分段不影响总和）
            sheet_total = sum(v for _, v in formula_totals)
            cells_desc = ",".join(f"{coord}" for coord, _ in formula_totals)
            blocks.append({
                "text": f"明细表合计金额：{fmt_money(parse_money(str(sheet_total)))}（合计公式单元格 {cells_desc}）",
                "confidence": 0.98,
                "bbox": [],
                "locator": f"工作表「{ws.title}」合计公式汇总",
                "_derived_sum": True,
            })
        else:
            # 无 SUM 公式时回退到金额列求和（只取数值最多的那个金额列，避免多列口径混乱）
            best_col = None
            best_vals: list[float] = []
            for c_idx, row_vals in numeric_cols.items():
                h = headers.get(c_idx, "")
                if not any(k in h for k in ("金额", "小计", "价税合计")):
                    continue
                vals = [v for r_i, v in row_vals if not _row_has_total_label(ws, r_i)]
                if len(vals) > len(best_vals):
                    best_vals = vals
                    best_col = h
            if best_vals:
                total = sum(parse_money(str(x)) or 0 for x in best_vals)
                blocks.append({
                    "text": f"{best_col}合计金额：{fmt_money(parse_money(str(total)))}",
                    "confidence": 0.9,
                    "bbox": [],
                    "locator": f"工作表「{ws.title}」{best_col}列数值求和",
                    "_derived_sum": True,
                })
        pages.append({"page_index": si, "label": f"工作表 {ws.title}", "text_blocks": blocks, "tables": [{"index": si, "rows": rows}]})
    media = _extract_zip_media(path, "xl/media/", out_name_prefix="xlsx_img")
    return pages, media, "openpyxl"


def r_idx_count(ws) -> int:
    return int(ws.max_row or 0)


def _row_has_total_label(ws, r_idx: int) -> bool:
    for c in ws[r_idx]:
        if isinstance(c.value, str) and ("合计" in c.value or "总计" in c.value) and len(c.value.strip()) <= 10:
            return True
    return False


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
            if b.get("_derived_sum"):
                b.pop("_derived_sum", None)
                is_sheet_detail = "明细表合计" in b["text"] or any(k in path.name for k in ("明细", "报销", "费用清单"))
                candidates.append(
                    {
                        "field_name": "detail_sheet_total" if is_sheet_detail else "table_sum",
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

    candidates = dedupe_fields(candidates)
    # 同一 Excel 若存在多个工作表各自产生 detail_sheet_total，只保留主明细表（非零最大值）一项，避免歧义
    d_totals = [c for c in candidates if c["field_name"] == "detail_sheet_total"]
    if len(d_totals) > 1:
        best_dt = max(d_totals, key=lambda c: parse_money(c["normalized_value"]) or 0)
        candidates = [c for c in candidates if c["field_name"] != "detail_sheet_total"] + [best_dt]
    # 视觉大模型兜底：非截图留档的票据类文档（PDF 或图片），若识别出发票号但缺价税合计，自动读原图补全金额
    has_inv_no = any(c["field_name"] == "invoice_no" for c in candidates)
    has_inv_total = any(c["field_name"] == "invoice_total" for c in candidates)
    looks_invoice_text = "发票" in (path.name or "") or any("发票" in (b.get("text") or "") for b in all_blocks)
    is_form_screenshot = "审批单详情截图" in (path.name or "") or "官方导出" in (path.name or "")
    if not is_form_screenshot and fmt in ("pdf", "png", "jpg", "tiff") and ((has_inv_no and not has_inv_total) or (not has_inv_no and looks_invoice_text)):
        v_img: Path | None = None
        if fmt in ("png", "jpg", "tiff"):
            v_img = path
        else:
            render_dir = out_dir / "page_renders"
            render_dir.mkdir(parents=True, exist_ok=True)
            prefix = render_dir / "vision_page_001"
            pdftoppm = resolve_pdftoppm_bin(cfg)
            subprocess.run([pdftoppm, "-png", "-r", "200", "-f", "1", "-l", "1", str(path), str(prefix)], capture_output=True, timeout=60)
            pngs = sorted(render_dir.glob("vision_page_001*.png"))
            v_img = pngs[0] if pngs else None
        if v_img and hasattr(ocr, "vision_extract_invoice_fields"):
            vfields = ocr.vision_extract_invoice_fields(str(v_img), file_key_hint=str(path.name))
            name_map = {"invoice_no": "发票号码（视觉识别）", "invoice_total": "价税合计（视觉识别）", "invoice_date": "开票日期（视觉识别）", "buyer_title": "购买方名称（视觉识别）"}
            for k, val in (vfields or {}).items():
                if not val:
                    continue
                existing_same = [c for c in candidates if c["field_name"] == k and str(c["normalized_value"]).strip()]
                if existing_same:
                    # 若本地已有合法非空值则跳过；但若本地发票号位数可疑（如误把发票代码/电话当发票号），且视觉给出合法 8/20 位号，则替换
                    if k == "invoice_no":
                        vlen = len(re.sub(r"\D", "", str(val)))
                        valid_local = any(len(re.sub(r"\D", "", str(c["normalized_value"]))) in (20, 8) for c in existing_same)
                        if valid_local or vlen not in (20, 8):
                            continue
                        for c in existing_same:
                            candidates.remove(c)
                    else:
                        continue
                candidates.append({
                    "field_name": k,
                    "raw_value": val,
                    "normalized_value": normalize_invoice_no(val) if k == "invoice_no" else val,
                    "confidence": 0.95,
                    "source_locator": name_map.get(k, k),
                    "excerpt": f"视觉模型识别：{k} = {val}",
                    "evidence_file": str(v_img),
                    "bbox": [],
                })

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
