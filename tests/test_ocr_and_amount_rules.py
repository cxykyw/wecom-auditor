from __future__ import annotations

from decimal import Decimal

from audit.normalize import extract_candidates_from_blocks, parse_money, supplement_invoice_candidates
from audit.rules import AuditContext, AmountMatchRule, CrossFileAmountRule, InvoiceFieldsRule
from core.config import load_rules_config
from persistence.db import Approval, ExtractedDocument, ExtractedField, FileNode, get_session_factory


def _ctx(tmp_path, form_amount: str, kind: str = "费用报销"):
    db = tmp_path / "db" / "auditor.db"
    S = get_session_factory(db)
    ap = Approval(
        id="ap1", source_app="wecom_win_live", external_approval_id="T001", run_id="r1",
        approval_type=kind, applicant="张三", amount=form_amount,
    )
    return S, ap


def _add_doc(S, ap, did, label, fields: dict, is_archive: bool = False):
    with S() as s:
        node = FileNode(
            id="fn_" + did, parent_id="", root_attachment_id="att_" + did, approval_id=ap.id,
            relative_path=label, format="pdf" if label.endswith(".pdf") else "png",
            depth=0, size=1000, sha256="sha_" + did, storage_path=str(tmp := label), extract_status="OK",
        )
        doc = ExtractedDocument(
            id=did, file_node_id=node.id, approval_id=ap.id, parser_id="pdf",
            full_text=" ".join(f"{k} {v}" for k, v in fields.items()), page_count=1,
        )
        s.add(node)
        s.flush()
        s.add(doc)
        s.flush()
        for k, v in fields.items():
            s.add(ExtractedField(
                approval_id=ap.id, file_node_id=node.id, document_id=did, field_name=k,
                raw_value=v, normalized_value=v, confidence=1.0,
            ))
        s.commit()
        s.expunge_all()


def test_price_tax_total_with_xiaoxie_regex():
    # 1) 同一行带（小写）
    blocks = [{"text": "价税合计（大写）壹佰肆拾肆圆整（小写）¥144.00", "confidence": 1.0, "bbox": []}]
    c = extract_candidates_from_blocks(blocks, locator_prefix="t")
    assert any(x["field_name"] == "invoice_total" and x["normalized_value"] == "144.00" for x in c)

    # 2) 标签与（小写）跨行（pypdf 文本层典型断行）
    blocks2 = [
        {"text": "价税合计（大写）", "confidence": 1.0, "bbox": []},
        {"text": "壹佰肆拾肆圆整 （小写）¥144.00", "confidence": 1.0, "bbox": []},
        {"text": "发票号码：26927000000289821582", "confidence": 1.0, "bbox": []},
    ]
    c2 = extract_candidates_from_blocks(blocks2, locator_prefix="t")
    c2.extend(supplement_invoice_candidates(blocks2, c2))
    vals = [x["normalized_value"] for x in c2 if x["field_name"] == "invoice_total"]
    assert vals and vals[0] == "144.00"


def test_parse_money_rejects_excel_formula():
    assert parse_money("=SUM(F3:F6)") is None
    assert parse_money("¥1,704.06元") == Decimal("1704.06")


def test_archive_screenshots_excluded_from_amount_and_invoice_rules(tmp_path):
    S, ap = _ctx(tmp_path, "846.48")
    with S() as s:
        s.add(ap)
        s.commit()
    _add_doc(S, ap, "doc_real_inv", "真实发票.pdf", {"invoice_no": "26312000007266577111", "invoice_total": "96.00", "invoice_date": "2026-11-01", "buyer_title": "京鲔（上海）国际贸易有限公司"})
    _add_doc(S, ap, "doc_shot1", "审批单详情截图(2)_T001.png", {"invoice_no": "26312000007266577111"})
    _add_doc(S, ap, "doc_shot2", "审批单详情截图(3)_T001.png", {"invoice_no": "26312000007266577111"})

    with S() as s:
        ctx = AuditContext(s, s.get(Approval, "ap1"), {}, load_rules_config())
        inv_f = InvoiceFieldsRule().evaluate(ctx)
        # 只有真实发票进入票据要素检查；截图产生的“缺少开票日期”必须消失
        assert len(inv_f) == 1 and inv_f[0].status == "PASS"


def test_missing_invoice_amount_downgrades_mismatch_to_review(tmp_path):
    S, ap = _ctx(tmp_path, "846.48")
    with S() as s:
        s.add(ap)
        s.commit()
    # 有发票号但没识别到 invoice_total（如那张 144 元漏金额的发票）
    _add_doc(S, ap, "d1", "发票A.pdf", {"invoice_no": "26927000000289821582", "invoice_date": "2026-11-28", "buyer_title": "京鲔（上海）国际贸易有限公司"})
    _add_doc(S, ap, "d2", "发票B.pdf", {"invoice_no": "26342000003839976541", "invoice_total": "281.00", "invoice_date": "2026-12-01", "buyer_title": "京鲔（上海）国际贸易有限公司"})
    with S() as s:
        ctx = AuditContext(s, s.get(Approval, "ap1"), {}, load_rules_config())
        res = AmountMatchRule().evaluate(ctx)
        assert len(res) == 1 and res[0].status == "REVIEW", res[0]
        assert "未识别到价税合计" in res[0].message


def test_excel_detail_sheet_total_cross_check(tmp_path):
    S, ap = _ctx(tmp_path, "846.48")
    with S() as s:
        s.add(ap)
        s.commit()
    _add_doc(S, ap, "d_sheet", "明细报销.xlsx", {"detail_sheet_total": "846.48"})
    with S() as s:
        ctx = AuditContext(s, s.get(Approval, "ap1"), {}, load_rules_config())
        res = CrossFileAmountRule().evaluate(ctx)
        assert len(res) == 1 and res[0].status == "PASS"
        assert "明细表合计" in res[0].message
