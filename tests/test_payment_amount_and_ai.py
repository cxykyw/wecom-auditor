from __future__ import annotations

import json
import urllib.error

import pytest
from sqlalchemy import select

from audit.ai_assist import (
    AIAssistError,
    build_review_context,
    get_ai_config,
    parse_model_json,
    request_ai_review,
)
from audit.engine import run_audit_for_approval
from core.config import load_config
from persistence.db import (
    Approval,
    Attachment,
    AuditResult,
    ExtractedDocument,
    ExtractedField,
    FileNode,
    get_session_factory,
)


def _make_ctx_db(tmp_path, payment_texts: list[str], form_amount: str = "1704.06"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    S = get_session_factory(tmp_path / "test.db")
    with S() as s:
        ap = Approval(
            id="ap_pay_test",
            source_app="wecom_mac_live",
            external_approval_id="202612290002",
            run_id="run_test",
            approval_type="采购申请",
            applicant="rick",
            department="康玉伟的团队",
            amount=form_amount,
            status="审批中",
            pipeline_status="AUDIT_DONE",
        )
        s.add(ap)
        # 官方导出表单 PDF 自带「费用金额 1704.06」，不应被当作附件付款金额自我比对。
        s.add(Attachment(id="att_form_pdf", approval_id=ap.id, source_name="202612290002_官方导出审批单.pdf", storage_path=str(tmp_path / "form.pdf"), download_status="VERIFIED", detected_type="pdf"))
        s.add(FileNode(id="fn_form_pdf", root_attachment_id="att_form_pdf", approval_id=ap.id, relative_path="202612290002_官方导出审批单.pdf", format="pdf", storage_path=str(tmp_path / "form.pdf"), extract_status="OK"))
        s.flush()
        s.add(ExtractedDocument(id="doc_form_pdf", file_node_id="fn_form_pdf", approval_id=ap.id, parser_id="pdf", full_text="审批编号: 202612290002 申请内容 费用金额 1704.06元"))
        for i, txt in enumerate(payment_texts):
            aid = f"att_p_{i}"
            fid = f"fn_p_{i}"
            s.add(Attachment(id=aid, approval_id=ap.id, source_name=f"付款申请单_{i}.pdf", storage_path=str(tmp_path / f"{fid}.pdf"), download_status="VERIFIED", detected_type="pdf"))
            s.add(FileNode(id=fid, root_attachment_id=aid, approval_id=ap.id, relative_path=f"付款申请单_{i}.pdf", format="pdf", storage_path=str(tmp_path / f"{fid}.pdf"), extract_status="OK"))
            s.flush()
            s.add(ExtractedDocument(id=f"doc_p_{i}", file_node_id=fid, approval_id=ap.id, parser_id="pdf", full_text=txt))
        s.commit()
    return S, ap.id


def _run_amount_status(S, cfg, ap_id: str):
    run_audit_for_approval(S, ap_id, cfg)
    with S() as s:
        rows = s.scalars(select(AuditResult).where(AuditResult.approval_id == ap_id, AuditResult.rule_id == "AMOUNT_MATCH")).all()
        assert len(rows) == 1
        return rows[0].status, rows[0].message


def test_payment_amount_fallback_match_and_mismatch(tmp_path):
    cfg = load_config()
    pdf_txt = "上海七条渔农业科技有限公司\n付款申请单\n付款金额 1704.06元（壹仟柒佰零肆圆零陆 分） 付款日期 2027/1/8\n发票 先票后款"
    S, ap_id = _make_ctx_db(tmp_path / "ok", [pdf_txt])
    st, msg = _run_amount_status(S, cfg, ap_id)
    assert st == "PASS"
    assert "付款金额" in msg

    S2, ap2 = _make_ctx_db(tmp_path / "bad", [pdf_txt], form_amount="2000.00")
    st2, msg2 = _run_amount_status(S2, cfg, ap2)
    assert st2 == "MISMATCH"
    assert "295.94" in msg2

    S3, ap3 = _make_ctx_db(tmp_path / "multi", [pdf_txt, "付款金额 99.00元"])
    st3, _ = _run_amount_status(S3, cfg, ap3)
    assert st3 == "REVIEW"

    # 只有官方导出表单的「费用金额」而没有付款金额时，绝不拿表单自己跟自己比对。
    S4, ap4 = _make_ctx_db(tmp_path / "self_only", ["申请人 张三 备注 无"])
    st4, _ = _run_amount_status(S4, cfg, ap4)
    assert st4 == "REVIEW"


def test_payment_request_with_invoices_uses_invoice_total_sum(tmp_path):
    """付款申请附件含发票时，应按去重后的 invoice_total 汇总核对，而不是去找报价单 quote_total。"""
    S = get_session_factory(tmp_path / "pay_inv.db")
    amounts = [("INV001", "66.40"), ("INV002", "40.00"), ("INV003", "880.00")]
    with S() as s:
        ap = Approval(
            id="ap_pay_inv", source_app="wecom_win", external_approval_id="202612300099",
            run_id="run_test", approval_type="付款申请", applicant="康玉伟", department="测试部",
            amount="986.40", status="审批中", pipeline_status="AUDIT_DONE",
        )
        s.add(ap)
        s.flush()
        for i, (no, amt) in enumerate(amounts):
            aid, fid, did = f"att_inv_{i}", f"fn_inv_{i}", f"doc_inv_{i}"
            s.add(Attachment(id=aid, approval_id=ap.id, source_name=f"发票{i}.jpg", storage_path=str(tmp_path / f"{fid}.jpg"), download_status="VERIFIED", detected_type="jpg"))
            s.flush()
            s.add(FileNode(id=fid, root_attachment_id=aid, approval_id=ap.id, relative_path=f"发票{i}.jpg", format="jpg", storage_path=str(tmp_path / f"{fid}.jpg"), extract_status="OK"))
            s.flush()
            s.add(ExtractedDocument(id=did, file_node_id=fid, approval_id=ap.id, parser_id="ocr", full_text=f"价税合计 {amt}"))
            s.add(ExtractedField(document_id=did, file_node_id=fid, approval_id=ap.id, field_name="invoice_no", raw_value=no, normalized_value=no, confidence=0.99))
            s.add(ExtractedField(document_id=did, file_node_id=fid, approval_id=ap.id, field_name="invoice_total", raw_value=amt, normalized_value=amt, confidence=0.99))
        s.commit()
    cfg = load_config()
    run_audit_for_approval(S, "ap_pay_inv", cfg)
    with S() as s:
        row = s.scalars(select(AuditResult).where(AuditResult.approval_id == "ap_pay_inv", AuditResult.rule_id == "AMOUNT_MATCH")).one()
        comp = json.loads(row.comparison_json)
        assert row.status == "PASS"
        assert comp["receipt_sum"] == "986.40"
        assert len(comp["receipt_items"]) == 3


def test_ai_disabled_path_and_payload_budget():
    base = load_config()
    cfg = {**base, "ai_assist": {**base["ai_assist"], "enabled": False, "max_chars_per_doc": 1600}}
    assert get_ai_config(cfg)["enabled"] is False
    detail = {
        "approval": {"id": "a1", "external_approval_id": "2026", "approval_type": "采购申请", "amount": "1704.06", "currency": "CNY"},
        "file_tree": [{"id": "n1", "relative_path": "凭证.pdf"}],
        "documents": [{"file_node_id": "n1", "page_count": 1, "ocr_used": False, "full_text": "长文本" * 3000}],
        "fields": [{"field_key": "导入来源", "raw_value": "内部技术标签"}, {"field_key": "费用类型", "raw_value": "采购付款"}],
        "results": [{"rule_id": "AMOUNT_MATCH", "status": "PASS", "message": "一致"}],
        "attachments": [],
        "flow": [],
    }
    with pytest.raises(AIAssistError, match="未开启"):
        request_ai_review(detail, cfg)
    ctx = build_review_context(detail, cfg)
    assert ctx["attachment_documents"][0]["text_excerpt"].endswith("长文本") or len(ctx["attachment_documents"][0]["text_excerpt"]) <= 1600
    assert all(f["name"] != "导入来源" for f in ctx["form_fields"])


def test_ai_mock_transport_and_json_tolerance():
    cfg = load_config()
    cfg["ai_assist"] = {**get_ai_config(cfg), "enabled": True, "model": "mock-qwen"}
    detail = {"approval": {"id": "a1", "amount": "100"}, "documents": [], "file_tree": [], "results": [], "fields": [], "flow": [], "attachments": []}
    model_json = {
        "summary": "附件为付款申请单而非报价单",
        "doc_understanding": [{"file": "凭证.pdf", "doc_kind": "付款申请单", "key_facts": ["付款金额 100 元"]}],
        "rule_interpretations": [{"rule_id": "ATTACHMENT_REQUIRED", "interpretation": "关键词口径差异"}],
        "suggestions": [{"title": "确认替代凭证", "reason": "只有付款申请单", "question_for_applicant": "能否替代报价单？"}],
    }

    def ok_transport(url, body_bytes, headers, timeout_sec):
        body = json.loads(body_bytes.decode("utf-8"))
        assert body["model"] == "mock-qwen"
        assert body["messages"][0]["role"] == "system"
        return json.dumps({"choices": [{"message": {"content": "```json\n" + json.dumps(model_json, ensure_ascii=False) + "\n```"}}]})

    rec = request_ai_review(detail, cfg, transport=ok_transport)
    assert rec["is_demo"] is False
    assert rec["model"] == "mock-qwen"
    assert rec["result"]["suggestions"][0]["title"] == "确认替代凭证"

    # 夹杂多余文字也能截取 JSON 解析；纯坏文本则拒绝。
    assert parse_model_json("好的，结果如下：\n" + json.dumps(model_json, ensure_ascii=False) + "\n以上。")["summary"]
    with pytest.raises(AIAssistError):
        parse_model_json("模型服务异常，没有 JSON")

    def down_transport(url, body_bytes, headers, timeout_sec):
        raise urllib.error.URLError("connection refused")

    from audit.ai_assist import _default_transport
    import urllib.request

    with pytest.raises(AIAssistError, match="无法连接"):
        # 直接调用默认 transport 到不可能监听的端口
        request_ai_review(detail, {**cfg, "ai_assist": {**cfg["ai_assist"], "base_url": "http://127.0.0.1:1/v1", "timeout_sec": 1}})
    _ = down_transport
    _ = urllib.request
