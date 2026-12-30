from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from ingestion.archive import ZipSecurityError, expand_zip_safely
from ingestion.files import detect_type, expected_type_matches, sha256_file
from ingestion.ocr import RapidOCRLocal
from audit.normalize import extract_candidates_from_blocks, normalize_date, normalize_invoice_no, parse_money
from core.config import load_config


def test_magic_bytes_and_utf8_boundary(tmp_path):
    p = tmp_path / "fake.pdf"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
    assert detect_type(p) == "png"
    assert expected_type_matches("fake.pdf", "png") is False

    # 构造 64 字节边界落在多字节汉字中间的 UTF-8 文本。
    t = tmp_path / "行程说明.txt"
    t.write_text("酒店住宿费两晚，行程日期 2026-12-13 至 2026-12-14，费用合计：1500.00元" * 2, encoding="utf-8")
    assert detect_type(t) == "txt"


def test_zip_slip_rejected_and_nothing_escapes(tmp_path):
    z = tmp_path / "evil.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("../../escaped.txt", "bad")
        zf.writestr("ok.txt", "fine")
    dest = tmp_path / "unpack"
    budget = {"paths": [], "bytes": 0}
    with pytest.raises(ZipSecurityError) as exc:
        expand_zip_safely(z, dest, depth=0, max_depth=5, max_single_mb=10, max_ratio=500, budget=budget, max_files=100, max_total_mb=50)
    assert exc.value.code == "ZIP_SLIP_REJECTED"
    assert not (tmp_path.parent / "escaped.txt").exists()
    assert list(dest.rglob("*.txt")) == []


def test_zip_normal_extract_with_chinese_path(tmp_path):
    z = tmp_path / "normal.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("报销材料/发票一.txt", "金额 100.00")
    dest = tmp_path / "unpack_ok"
    budget = {"paths": [], "bytes": 0}
    out = expand_zip_safely(z, dest, depth=0, max_depth=5, max_single_mb=10, max_ratio=500, budget=budget, max_files=100, max_total_mb=50)
    assert len(out) == 1
    assert Path(out[0][1]).is_file()
    assert Path(out[0][1]).read_text(encoding="utf-8") == "金额 100.00"


def test_local_ocr_invoice_fields():
    from samples.generator import make_invoice_png

    png = Path("data_test_ocr_invoice.png")
    try:
        make_invoice_png(png, invoice_no="24312000000999888777", date_cn="2026年12月18日", total="2580.00")
        blocks, mean_conf = RapidOCRLocal(load_config()).recognize(str(png.resolve()))
        cands = extract_candidates_from_blocks(blocks, locator_prefix="测试图片")
        values = {(c["field_name"], c["normalized_value"]) for c in cands}
        assert ("invoice_no", "24312000000999888777") in values
        assert ("invoice_total", "2580.00") in values
        assert ("invoice_date", "2026-12-18") in values
        assert mean_conf > 0.75
    finally:
        png.unlink(missing_ok=True)


def test_money_normalization_decimal():
    from decimal import Decimal

    assert parse_money("¥2,580.00") == Decimal("2580.00")
    assert normalize_invoice_no(" 2431 2000 ") == "24312000"
    assert normalize_date("2026年12月18日") == "2026-12-18"


def test_rar_listing_gbk_fallback_decode():
    from ingestion.archive import _decode_rar_listing, filter_rar_members

    raw = "新建文件夹/发票A.pdf\r\n新建文件夹/\r\n".encode("gbk")
    names = filter_rar_members(_decode_rar_listing(raw).splitlines())
    assert names == ["新建文件夹/发票A.pdf"]


def test_rar_member_filter_and_magic(tmp_path):
    import pytest
    from ingestion.archive import filter_rar_members, ZipSecurityError
    from ingestion.files import detect_type

    names = [
        "新建文件夹/",
        "新建文件夹/发票A.pdf",
        "新建文件夹\\发票B.xlsx",
        "__MACOSX/新建文件夹/._发票A.pdf",
        "新建文件夹/._发票B.xlsx",
        ".DS_Store",
    ]
    got = filter_rar_members(names)
    assert got == ["新建文件夹/发票A.pdf", "新建文件夹/发票B.xlsx"]
    with pytest.raises(ZipSecurityError):
        filter_rar_members(["../evil.pdf"])
    with pytest.raises(ZipSecurityError):
        filter_rar_members(["/abs/a.pdf"])

    fake = tmp_path / "a.rar"
    fake.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"\x00" * 32)
    assert detect_type(fake) == "rar"


def test_supplement_invoice_candidates_separated_lines():
    from audit.normalize import extract_candidates_from_blocks, supplement_invoice_candidates

    texts = [
        "电子发票（普通发票） 发票号码：",
        "开票日期：",
        "名称： 名称：",
        "价税合计（大写） （小写）",
        "26312000007946000001",
        "2026年12月09日",
        "示例(上海)国际贸易有限公司",
        "上海乡音农家乐餐饮有限公司",
        "壹仟叁佰壹拾捌圆捌角整 ¥1318.80",
    ]
    blocks = [{"text": t, "confidence": 1.0, "locator": f"行{i}"} for i, t in enumerate(texts)]
    existing = extract_candidates_from_blocks(blocks, locator_prefix="p1")
    sup = supplement_invoice_candidates(blocks, existing, "invoice.pdf")
    merged = {}
    for c in existing + sup:
        merged.setdefault(c["field_name"], c["normalized_value"])
    assert merged["invoice_no"] == "26312000007946000001"
    assert merged["invoice_total"] == "1318.80"
    assert merged["invoice_date"] == "2026-12-09"
    assert merged["buyer_title"] == "示例(上海)国际贸易有限公司"


def test_supplement_invoice_candidates_excludes_itinerary_and_no_number():
    from audit.normalize import supplement_invoice_candidates

    trip_blocks = [
        {"text": "滴滴出行-行程单", "confidence": 1.0},
        {"text": "共3笔行程， 合计76.70元", "confidence": 1.0},
    ]
    assert supplement_invoice_candidates(trip_blocks, [], "滴滴出行行程报销单A.pdf") == []
    no_no_blocks = [{"text": "发票备注说明 金额 100.00", "confidence": 1.0}]
    res = supplement_invoice_candidates(no_no_blocks, [], "说明.pdf")
    assert all(c["field_name"] != "invoice_total" for c in res)


def test_pdf_pages_extract_text_exception_uses_ocr(monkeypatch, tmp_path):
    import ingestion.extractors as ex

    class FakePage:
        def extract_text(self):
            raise ValueError("More than one /FontFile found")

    class FakeReader:
        is_encrypted = False
        pages = [FakePage()]

    monkeypatch.setattr(ex, "PdfReader", lambda _: FakeReader())
    monkeypatch.setattr(ex, "_pdftotext_pages", lambda path, cfg: None)

    def fake_run(cmd, **kwargs):
        prefix = cmd[-1]
        from pathlib import Path
        Path(prefix + "-1.png").write_bytes(b"fake-png")
        return type("P", (), {"returncode": 0, "stderr": b""})()

    monkeypatch.setattr(ex.subprocess, "run", fake_run)

    class FakeOCR:
        def recognize(self, path):
            return [{"text": "电子发票", "confidence": 0.9, "bbox": []}], 0.9

        def recognize_enhanced(self, path):
            return [{"text": "票价:¥94,50", "confidence": 0.88, "bbox": []}], 0.88

    pages, ocr_used, _ = ex._pdf_pages(tmp_path / "t.pdf", tmp_path, FakeOCR(), {"ocr": {}})
    assert ocr_used is True
    joined = " ".join(b["text"] for b in pages[0]["text_blocks"])
    assert "电子发票" in joined and "94,50" in joined


def test_pdf_pages_broken_xref_uses_pdftotext_before_ocr(monkeypatch, tmp_path):
    """铁路客票 PDF xref 损坏导致 pypdf 抛 FontFile 异常时，先用 pdftotext 读文本层，不丢文字。"""
    import ingestion.extractors as ex

    class FakePage:
        def extract_text(self):
            raise ValueError("More than one /FontFile found")

    class FakeReader:
        is_encrypted = False
        pages = [FakePage()]

    monkeypatch.setattr(ex, "PdfReader", lambda _: FakeReader())
    ticket_text = (
        "电子发票（铁路电子客票）\n"
        "发票号码:26349119423008891915 开票日期:2026年12月20日\n"
        "票价:￥240.00\n"
        "购买方名称:上海七条渔农业科技有限公司\n"
    )
    monkeypatch.setattr(ex, "_pdftotext_pages", lambda path, cfg: [ticket_text])

    class ShouldNotRunOCR:
        def recognize(self, path):
            raise AssertionError("pdftotext 已提取到完整文本层，不应再走 OCR")

    pages, ocr_used, parser_id = ex._pdf_pages(tmp_path / "t.pdf", tmp_path, ShouldNotRunOCR(), {"ocr": {}})
    assert ocr_used is False
    assert "+pdftotext" in parser_id
    cands = extract_candidates_from_blocks(pages[0]["text_blocks"], locator_prefix="t")
    from audit.normalize import supplement_invoice_candidates
    cands += supplement_invoice_candidates(pages[0]["text_blocks"], cands, "合肥-上海.pdf")
    fmap = {c["field_name"]: c["normalized_value"] for c in cands}
    assert fmap["invoice_no"] == "26349119423008891915"
    assert fmap["invoice_total"] == "240.00"



def test_pdf_content_stream_fallback_for_nonstandard_ticket_pdf(tmp_path):
    """模拟字体描述符损坏（pypdf 读不出且禁用 pdftotext）的铁路客票，验证内容流直读还原 UTF-16BE 文字。"""
    import zlib
    from ingestion.extractors import _content_stream_pages_text

    def hex_u16(s: str) -> bytes:
        return ("<" + s.encode("utf-16-be").hex().upper() + ">").encode("ascii")

    chars = "发票号码:26349119423008891915票价:240.00"
    # Put each character in its own BT block with distinct x coordinates (like 12306 PDF)
    parts = []
    for i, ch in enumerate(chars):
        x = 10 + i * 8
        hex_s = ch.encode("utf-16-be").hex().upper()
        parts.append(f"BT /FXF1 10 Tf 1 0 0 1 {x} 100 Tm <{hex_s}> Tj ET\n".encode("latin1"))
    content = b"".join(parts)
    comp = zlib.compress(content)
    pdf_bytes = (
        b"%PDF-1.7\n"
        b"5 0 obj\n<< /Type /Page /Resources << /Font << /FXF1 13 0 R >> >> /Contents 6 0 R >>\nendobj\n"
        + f"6 0 obj\n<< /Length {len(comp)} /Filter /FlateDecode >>\nstream\n".encode("latin1")
        + comp + b"\nendstream\nendobj\n"
        + b"13 0 obj\n<< /Type /Font /Subtype /Type0 /Encoding /UniGB-UCS2-H >>\nendobj\n"
        + b"trailer << >>\n%%EOF"
    )
    p = tmp_path / "fake_ticket.pdf"
    p.write_bytes(pdf_bytes)
    out = _content_stream_pages_text(p)
    assert 0 in out
    assert "发票号码:26349119423008891915" in out[0].replace(" ", "")
