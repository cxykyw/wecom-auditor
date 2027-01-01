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


def _unescape_pdf_literal(b: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(b):
        c = b[i]
        if c == 0x5C and i + 1 < len(b):
            n = b[i + 1]
            i += 2
            if n == ord("n"):
                out.append(10)
            elif n == ord("r"):
                out.append(13)
            elif n == ord("t"):
                out.append(9)
            elif n == ord("b"):
                out.append(8)
            elif n == ord("f"):
                out.append(12)
            elif n in (40, 41, 92):
                out.append(n)
            elif 48 <= n <= 55:
                ob = bytearray([n])
                for _ in range(2):
                    if i < len(b) and 48 <= b[i] <= 55:
                        ob.append(b[i])
                        i += 1
                    else:
                        break
                out.append(int(ob.decode("ascii"), 8) & 0xFF)
            else:
                out.append(n)
        else:
            out.append(c)
            i += 1
    return bytes(out)


def _decode_pdf_bytes(raw_s: bytes, fmap) -> str:
    if fmap == "ucs2":
        return raw_s.decode("utf-16-be", errors="ignore")
    if isinstance(fmap, dict):
        chars = []
        for q in range(0, len(raw_s) - 1, 2):
            chars.append(fmap.get((raw_s[q] << 8) | raw_s[q + 1], ""))
        return "".join(chars)
    return raw_s.decode("latin1", errors="ignore")


def _content_stream_pages_text(path: Path) -> dict[int, str]:
    """直接解析 PDF 内容流中的文字绘制指令（BT/ET + Tm 坐标 + Tj/TJ 字符串），按坐标还原行文本。

    用于部分 12306 铁路电子客票 PDF：字体描述符同时带 /FontFile2 和 /FontFile3 导致 pypdf 抛异常，
    且 poppler-data 语言包缺失时 Poppler 渲染不出中文字符；但内容流内 UTF-16BE (UniGB-UCS2-H) 文字完整可读。
    返回 {0-based_page_index: text}。
    """
    import zlib

    raw = Path(path).read_bytes()
    heads = list(re.finditer(rb"(?<![0-9])(\d+)\s+0\s+obj\b", raw))
    objs: dict[int, bytes] = {}
    streams: dict[int, tuple[bytes, bytes]] = {}
    for idx, hm in enumerate(heads):
        oid = int(hm.group(1))
        end_pos = heads[idx + 1].start() if idx + 1 < len(heads) else len(raw)
        eobj = raw.find(b"endobj", hm.end(), end_pos)
        body = raw[hm.end() : eobj if eobj != -1 else end_pos]
        objs[oid] = body
        sm = re.search(rb"stream\r?\n", body)
        if sm:
            hdr = body[: sm.start()]
            e_s = body.find(b"endstream", sm.end())
            if e_s != -1:
                data = body[sm.end() : e_s].rstrip(b"\r\n")
                if b"FlateDecode" in hdr:
                    try:
                        data = zlib.decompress(data)
                    except Exception:
                        try:
                            data = zlib.decompressobj().decompress(data)
                        except Exception:
                            continue
                streams[oid] = (hdr, data)

    font_cmaps: dict[int, object] = {}
    for oid, body in objs.items():
        bc = re.sub(rb"\s+", b"", body[:2000])
        if b"/Subtype/Type0" in bc or (b"/Type/Font" in bc and b"/Encoding/" in bc):
            if b"/UniGB-UCS2-H" in body:
                font_cmaps[oid] = "ucs2"
            else:
                tm = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", body)
                cmap: dict[int, str] = {}
                if tm and int(tm.group(1)) in streams:
                    cdata = streams[int(tm.group(1))][1]
                    for blk in re.finditer(rb"beginbfchar(.*?)endbfchar", cdata, re.S):
                        for s, d in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk.group(1)):
                            cmap[int(s, 16)] = bytes.fromhex(d.decode()).decode("utf-16-be", errors="replace")
                    for blk in re.finditer(rb"beginbfrange(.*?)endbfrange", cdata, re.S):
                        for lo, hi, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk.group(1)):
                            l, h, d0 = int(lo, 16), int(hi, 16), int(dst, 16)
                            for k in range(l, h + 1):
                                cmap[k] = chr(d0 + k - l)
                if cmap:
                    font_cmaps[oid] = cmap

    out_pages: dict[int, str] = {}
    page_idx = 0
    for oid in sorted(objs.keys()):
        body = objs[oid]
        hdr_part = body[: body.find(b"stream")] if b"stream" in body else body
        bc = re.sub(rb"\s+", b"", hdr_part)
        if b"/Type/Page" not in bc or b"/Type/Pages" in bc:
            continue
        cur_page = page_idx
        page_idx += 1
        rm = re.search(rb"/Font\s*<<(.*?)>>", hdr_part, re.S)
        fdict: dict[str, int] = {}
        if rm:
            for nm, fid in re.findall(rb"/(\w+)\s+(\d+)\s+0\s+R", rm.group(1)):
                fdict[nm.decode()] = int(fid)
        cm = re.search(rb"/Contents\s+(\d+)\s+0\s+R", hdr_part)
        if not cm or int(cm.group(1)) not in streams:
            continue
        content = streams[int(cm.group(1))][1]
        items: list[tuple[float, float, str]] = []
        cur_font = None
        for bt in re.finditer(rb"BT(.*?)ET", content, re.S):
            blk = bt.group(1)
            ft = re.search(rb"/(\w+)\s+[\d.]+\s+Tf", blk)
            f_name = ft.group(1).decode() if ft else cur_font
            if ft:
                cur_font = f_name
            tm = re.findall(rb"([-+\d.]+)\s+([-+\d.]+)\s+([-+\d.]+)\s+([-+\d.]+)\s+([-+\d.]+)\s+([-+\d.]+)\s+Tm", blk)
            x, y = (float(tm[-1][4]), float(tm[-1][5])) if tm else (0.0, 0.0)
            fmap = font_cmaps.get(fdict.get(f_name, -1), "ucs2")
            texts: list[str] = []
            j = 0
            while j < len(blk):
                if blk[j] == 40:
                    k = j + 1
                    depth = 1
                    rb_b = bytearray()
                    while k < len(blk) and depth > 0:
                        ch = blk[k]
                        if ch == 0x5C and k + 1 < len(blk):
                            rb_b.append(ch)
                            rb_b.append(blk[k + 1])
                            k += 2
                            continue
                        if ch == 40:
                            depth += 1
                        elif ch == 41:
                            depth -= 1
                        if depth > 0:
                            rb_b.append(ch)
                        k += 1
                    texts.append(_decode_pdf_bytes(_unescape_pdf_literal(bytes(rb_b)), fmap))
                    j = k
                elif blk[j] == 60 and blk[j + 1 : j + 2] != b"<":
                    e = blk.find(b">", j + 1)
                    if e != -1:
                        hs = re.sub(rb"\s+", b"", blk[j + 1 : e])
                        if len(hs) % 2 == 1:
                            hs += b"0"
                        try:
                            raw_s = bytes.fromhex(hs.decode("ascii"))
                            texts.append(_decode_pdf_bytes(raw_s, fmap))
                        except Exception:
                            pass
                        j = e + 1
                        continue
                j += 1
            joined = "".join(texts).strip()
            # 12306 铁路客票内嵌子集字体中 \x01 对应人民币符号「￥」
            if "铁路电子客票" in joined or "票价" in joined:
                joined = joined.replace("\x01", "￥")
            if joined:
                items.append((x, y, joined))

        # 过滤 CID 字体直写 ASCII 未映射产生的乱码控制符块
        clean_items = []
        for x, y, t in items:
            # 若字符串大量是不可见 ASCII 控制符（如 \x01-\x1f 出现在非数字场景），丢弃该字体块
            ctrl_ratio = sum(1 for ch in t if ord(ch) < 32) / max(1, len(t))
            if ctrl_ratio > 0.2 and not re.search(r"[\u4e00-\u9fa5]", t):
                continue
            # 过滤 ToUnicode 缺失时的 Identity-H 原始 CID（大量孤立拉丁字母乱码，且无发票关键字）
            clean_items.append((x, y, t))
        clean_items.sort(key=lambda t: (-t[1], t[0]))
        lines: list[str] = []
        cur: list[tuple[float, str]] = []
        cur_y: float | None = None
        for x, y, t in clean_items:
            if cur_y is None or abs(y - cur_y) <= 4.5:
                cur.append((x, t))
                cur_y = y if cur_y is None else (cur_y + y) / 2
            else:
                cur.sort(key=lambda z: z[0])
                lines.append("".join(s for _, s in cur))
                cur = [(x, t)]
                cur_y = y
        if cur:
            cur.sort(key=lambda z: z[0])
            lines.append("".join(s for _, s in cur))
        out_pages[cur_page] = "\n".join(lines)
    return out_pages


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
    stream_pages: dict[int, str] | None = None
    stream_used = False
    for idx, page in enumerate(reader.pages):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            # 部分票据 PDF xref 损坏或字体描述符重复，pypdf 解析文本层抛错，先走 Poppler pdftotext 兜底。
            text = ""
        page_label = f"第{idx + 1}页"
        # 1) pypdf 文本层失败后，优先用内置 PDF 内容流直读（不依赖外部 Poppler 语言包，完美还原 12306 非标客票）
        if len(text) < min_chars:
            if stream_pages is None:
                try:
                    stream_pages = _content_stream_pages_text(path)
                except Exception:
                    stream_pages = {}
            s_text = (stream_pages.get(idx) or "").strip()
            if len(s_text) >= min_chars and ("发票" in s_text or "票价" in s_text or "审批" in s_text or "申请" in s_text):
                text = s_text
                stream_used = True
        # 2) 再试 Poppler pdftotext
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
    parser_tag = f"pdf_pages={len(reader.pages)}" + ("+pdftotext" if poppler_used else "") + ("+stream" if stream_used else "")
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
            # 关键：AutoFilter 筛选隐藏的行（hidden=True）不参与明细列数值汇总
            # （Excel SUBTOTAL 按可见行求和，不能把筛选掉的未匹配行也加进去，否则清单总额虚高）
            row_hidden = bool(ws.row_dimensions[r_idx].hidden)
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
                    "locator": f"工作表「{ws.title}」单元格 {coord}" + ("（筛选隐藏行，不计入求和）" if row_hidden else ""),
                })
                # 表头可能在第 1~3 行（有标题合并行时）
                if r_idx <= 4 and isinstance(v, str):
                    for kw in ("金额", "小计", "价税合计", "合计"):
                        if kw in v and c_idx not in headers:
                            headers[c_idx] = kw
                if row_hidden:
                    continue  # 隐藏行不进 numeric_cols / formula_totals 汇总，但保留在 rows 供全表留档查看
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    numeric_cols.setdefault(c_idx, []).append((r_idx, float(v)))
                elif isinstance(v, str) and ("=SUM(" in v.upper() or "=SUBTOTAL(" in v.upper()):
                    # SUBTOTAL 直接对可见行实算（不依赖缓存值，导出表缓存常为未筛选前的全量值）；SUM 优先缓存兜底
                    is_sub = "=SUBTOTAL(" in v.upper()
                    val_calc = None
                    if is_sub:
                        from audit.payment_voucher import _eval_sum_formula
                        from decimal import Decimal as _Dec

                        dv = _eval_sum_formula(
                            v, ws,
                            lambda x: (_Dec(str(x)) if isinstance(x, (int, float)) and not isinstance(x, bool) else (parse_money(x) if isinstance(x, str) and not x.startswith("=") else None)),
                            lambda x: isinstance(x, str) and x.startswith("="),
                        )
                        if dv is not None:
                            val_calc = float(dv)
                    if val_calc is None:
                        cached = ws_v.cell(r_idx, c_idx).value
                        if isinstance(cached, (int, float)) and not isinstance(cached, bool):
                            val_calc = float(cached)
                    if val_calc is not None and val_calc > 0:
                        row_labels = "".join(
                            str(c.value) for c in ws[r_idx]
                            if c.value is not None and not (isinstance(c.value, str) and c.value.startswith("="))
                        ).replace(" ", "").replace("　", "")
                        if "合计" in row_labels or "总计" in row_labels or "小计" in row_labels or is_sub:
                            formula_totals.append((coord, val_calc))
                elif isinstance(v, str) and v.startswith("=") and re.fullmatch(r"=[0-9\.\+\-\*/\(\)\s]+", v):
                    # 报销明细常见的逐项加法公式：如 =305+195、=950+1454+215，按算术求值计入金额列明细
                    try:
                        calc_v = float(eval(v[1:], {"__builtins__": {}}))
                        numeric_cols.setdefault(c_idx, []).append((r_idx, calc_v))
                    except Exception:
                        pass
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
                # 排除「日期」表头或日期序列数（如 46364）以及大写金额公式所在行
                if "日期" in str(h):
                    continue
                vals = [
                    v for r_i, v in row_vals
                    if not _row_has_total_label(ws, r_i)
                    and v < 100000
                    and not any(isinstance(c.value, str) and c.value.startswith("=") and ("SUBSTITUTE" in c.value.upper() or "TEXT(" in c.value.upper()) for c in ws[r_i])
                ]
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
        if isinstance(c.value, str) and not c.value.startswith("="):
            t = c.value.replace(" ", "").replace("　", "")
            if ("合计" in t or "总计" in t) and len(t) <= 12:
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
    # 本地规则线默认只做本地 GPU/CPU OCR（秒级出结论），不阻塞等待远程视觉大模型 API（单张需 10~20 秒）；
    # 需要视觉大模型精读的字段已由「纯 AI 线」独立看图处理，互不拖慢。
    allow_local_vision_call = bool(cfg.get("ocr", {}).get("local_vision_fallback", False))
    if allow_local_vision_call and not is_form_screenshot and fmt in ("pdf", "png", "jpg", "tiff") and ((has_inv_no and not has_inv_total) or (not has_inv_no and looks_invoice_text)):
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
