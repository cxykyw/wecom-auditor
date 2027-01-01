"""付款申请物流凭证（货拉拉按订单号去重）与 Excel 分段/小计+附加项合计测试。"""
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook

from audit.payment_voucher import aggregate_logistics_vouchers, extract_logistics_vouchers_from_text
from audit.rules import AuditContext, AmountMatchRule
from persistence.db import Approval, ExtractedDocument, ExtractedField, FileNode


def _hll_receipt_pdf_text(records: list[tuple[str, str]]) -> str:
    parts = []
    for no, amt in records:
        # 模拟 PDF 文本层把 19 位订单号折成两行的情况
        parts.append(
            f"货物运输电子收款凭证\n申请日期：2026-12-28 19:03\n电子收款凭证号：{no[-9:]}\n"
            f"托运人名称：上海七条渔农业科技有限公司\n"
            f"订单编号 金额\n2026-12-26 10:24:22     {no[:13]}\n{no[13:]}\n{amt}\n"
            f"费用合计（大写）  贰佰元整   （小写）:   ¥ {amt}\n"
        )
    return "\nPowered by TCPDF\n".join(parts)


def test_logistics_receipt_dedup_by_order_no_across_pages():
    recs = [(f"36603037623733{i:05d}", f"{10 + i * 5}.00") for i in range(20)]
    # 前 8 页与第 9 页重复出现 2 笔（模拟多页重复导出）
    pdf_text = _hll_receipt_pdf_text(recs + recs[:2])
    agg = aggregate_logistics_vouchers([("d1", "收款凭证.pdf", pdf_text)])
    expected = sum(Decimal(10 + i * 5) for i in range(20))
    assert agg["order_count"] == 20
    assert Decimal(agg["dedup_total"]) == expected


def test_multi_section_excel_and_subtotal_add(tmp_path):
    # 1) 住宿 + 交通 分段 SUM，交通公式行无「合计」标签同行
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["F3"] = 450
    ws["F4"] = 289
    ws["A7"] = "合计："
    ws["F7"] = "=SUM(F3:F6)"
    ws["A9"] = "交通费"
    for i, v in enumerate([192, 48, 25, 218, 9.79, 192, 48, 48, 240, 12.94, 14.9], start=11):
        ws.cell(i, 7).value = v
    ws["G22"] = "=SUM(G11:G21)"
    p1 = tmp_path / "报销明细.xlsx"
    wb.save(p1)

    from audit.payment_voucher import extract_excel_sheet_totals
    info1 = extract_excel_sheet_totals(p1)
    assert info1["sheets"][0]["primary"] == "1787.63"  # 739 + 1048.63

    # 2) 主表小计+附加项（564.4）与副表小表合计（187.5）并存 -> 申请 564.4 时优先采信 564.4 而非底部小表
    wb2 = Workbook()
    w1 = wb2.active
    w1.title = "主表"
    w1["H96"] = "小计"
    w1["I96"] = "=SUBTOTAL(9,I2:I95)"
    w1["I97"] = 10
    w1["I98"] = 100
    w1["I99"] = 15
    w1["I100"] = 564.4
    w2 = wb2.create_sheet("Sheet1")
    w2["C5"] = "合计"
    w2["D5"] = 187.5
    p2 = tmp_path / "采购单.xlsx"
    wb2.save(p2)
    info2 = extract_excel_sheet_totals(p2)
    primaries = [s["primary"] for s in info2["sheets"]]
    assert "564.40" in primaries and "187.50" in primaries


def _make_fake_ctx(tmp_path, kind: str, form_amt: str, files: list[tuple[str, str, str]]) -> AuditContext:
    ap = Approval(id="app_t", external_approval_id="202612300099", approval_type=kind, applicant="测试", amount=form_amt, currency="CNY", status="已通过")

    class _Scalars:
        def __init__(self, items):
            self._items = items
        def all(self):
            return self._items

    class _S:
        def scalars(self, stmt):
            stmt_str = str(stmt)
            if "attachments" in stmt_str:
                return _Scalars([])
            if "file_nodes" in stmt_str:
                return _Scalars([n for n, _ in nodes])
            if "extracted_fields" in stmt_str:
                return _Scalars([f for _, fs in nodes for f in fs])
            if "extracted_documents" in stmt_str:
                return _Scalars([d for _, fs, d in docs_pack])
            return _Scalars([])

    nodes = []
    docs_pack = []
    from types import SimpleNamespace
    for i, (name, fmt, text) in enumerate(files):
        sp = tmp_path / name
        sp.write_text(text or " ", encoding="utf-8")
        n = SimpleNamespace(id=f"fn_{i}", format=fmt, relative_path=name, storage_path=str(sp), sha256="sha" + str(i))
        d = SimpleNamespace(id=f"doc_{i}", file_node_id=n.id, full_text=text, parser_id="test", ocr_used=False)
        nodes.append((n, []))
        docs_pack.append((n, [], d))

    ctx = AuditContext(_S(), ap, {}, {"rules": {"AMOUNT_MATCH": {"enabled": True, "tolerance": "0.01"}}})
    ctx.docs = [d for _, _, d in docs_pack]
    ctx.nodes = [n for n, _ in nodes]
    ctx.node_map = {n.id: n for n in ctx.nodes}
    ctx.fields = []
    ctx.by_name = {}
    ctx.biz_fields = []
    ctx.archive_doc_ids = set()
    return ctx


def test_payment_rule_uses_logistics_receipts_not_quote(tmp_path):
    recs = [(f"36603037623733{i:05d}", f"{10 + i * 5}.00") for i in range(20)]
    total = sum(Decimal(10 + i * 5) for i in range(20))
    ctx = _make_fake_ctx(tmp_path, "付款申请", fmt_s(total), [
        ("收款凭证.pdf", "pdf", _hll_receipt_pdf_text(recs)),
        ("行程单3416.pdf", "pdf", f"货拉拉行程单 共 20 条用车记录，总计{total}元"),
    ])
    findings = AmountMatchRule().evaluate(ctx)
    assert findings[0].status == "PASS"
    assert "物流收款凭证按订单号去重" in findings[0].message
    assert "报价单" not in findings[0].message


def test_partial_invoice_with_matching_list_returns_review_not_mismatch(tmp_path):
    ctx = _make_fake_ctx(tmp_path, "费用报销", "1787.63", [("报销明细12.21.xlsx", "xlsx", "住宿 交通")])
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws["F3"] = 450
    ws["F4"] = 289
    ws["A7"] = "合计："
    ws["F7"] = "=SUM(F3:F6)"
    for i, v in enumerate([192, 48, 25, 218, 9.79, 192, 48, 48, 240, 12.94, 14.9], start=11):
        ws.cell(i, 7).value = v
    ws["G22"] = "=SUM(G11:G21)"
    wb.save(tmp_path / "报销明细12.21.xlsx")

    # 模拟只识别到 459.79 发票
    from types import SimpleNamespace
    inv_f = SimpleNamespace(
        field_name="invoice_total", normalized_value="459.79", document_id="doc_0", file_node_id="fn_0",
        confidence=0.99, source_locator="测试发票行", excerpt="价税合计459.79", raw_value="459.79", evidence_file="", bbox_json="[]",
    )
    ctx.by_name = {"invoice_total": [inv_f]}
    ctx.by_doc = {"doc_0": [inv_f]}
    ctx.biz_fields = [inv_f]
    ctx.fields = [inv_f]

    findings = AmountMatchRule().evaluate(ctx)
    f = findings[0]
    assert f.status == "REVIEW"
    assert f.comparison.get("basis_type") == "partial_invoice_with_list"
    assert f.comparison.get("list_total") == "1787.63"
    assert "尚缺" in f.message


def fmt_s(d: Decimal) -> str:
    return f"{d:.2f}"


def test_filtered_hidden_rows_are_excluded_from_excel_totals(tmp_path):
    """Excel AutoFilter 隐藏行（如筛选某供应商后剩余3行各80元，SUBTOTAL(9,M2:M37)）必须只按可见行求和，不能把隐藏行算进去。"""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "物流表"
    ws["M1"] = "业务费用金额"
    # 第 2~37 行：大部分隐藏，只有 3 行各 80 可见
    for r in range(2, 38):
        ws.cell(r, 13).value = 500  # 隐藏行大单金额
        ws.row_dimensions[r].hidden = True
    for r_vis in (2, 10, 12):
        ws.cell(r_vis, 13).value = 80
        ws.row_dimensions[r_vis].hidden = False
    ws["L38"] = "合计"
    ws["M38"] = "=SUBTOTAL(9,M2:M37)"

    # 第二个文件：9 行隐藏 + 9 行可见，显式公式无 SUBTOTAL 但明细求和也只算可见行
    p = tmp_path / "筛选测试.xlsx"
    wb.save(p)

    from audit.payment_voucher import extract_excel_sheet_totals
    info = extract_excel_sheet_totals(p)
    vals = [s["primary"] for s in info["sheets"] if s["primary"]]
    assert "240.00" in vals  # 只算 3*80=240，绝不算隐藏的 33*500

