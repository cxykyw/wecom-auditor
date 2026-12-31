from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from audit.engine import run_audit_for_approval
from audit.invoice_registry import find_duplicate_invoice_numbers, sync_all_invoice_numbers
from core.config import load_config
from persistence.db import (
    Approval,
    Attachment,
    AuditResult,
    ExtractedDocument,
    ExtractedField,
    FileNode,
    InvoiceNumber,
    get_session_factory,
)


def _seed_approval(s, *, pk: str, ext: str, amount: str, docs: list[tuple[str, str, str, str]]):
    """docs: (file_name, invoice_no, invoice_total, relative_path)"""
    s.add(Approval(
        id=pk, source_app="wecom_win_live", external_approval_id=ext, run_id="run_inv_test",
        approval_type="费用报销", applicant="测试员工", department="测试部",
        amount=amount, status="审批中", pipeline_status="AUDIT_DONE",
    ))
    s.flush()
    for i, (fname, inv_no, amt, rel) in enumerate(docs):
        aid, fid, did = f"att_{pk}_{i}", f"fn_{pk}_{i}", f"doc_{pk}_{i}"
        s.add(Attachment(id=aid, approval_id=pk, source_name=fname, storage_path="", download_status="VERIFIED", detected_type="pdf"))
        s.flush()
        s.add(FileNode(id=fid, root_attachment_id=aid, approval_id=pk, relative_path=rel or fname, format="pdf", storage_path="", extract_status="OK"))
        s.flush()
        s.add(ExtractedDocument(id=did, file_node_id=fid, approval_id=pk, parser_id="pdf", full_text=f"发票 {inv_no}"))
        if inv_no:
            s.add(ExtractedField(document_id=did, file_node_id=fid, approval_id=pk, field_name="invoice_no", raw_value=inv_no, normalized_value=inv_no, confidence=0.99))
        if amt:
            s.add(ExtractedField(document_id=did, file_node_id=fid, approval_id=pk, field_name="invoice_total", raw_value=amt, normalized_value=amt, confidence=0.99))


def test_invoice_registry_sync_backfill_and_archive_exclusion(tmp_path: Path):
    S = get_session_factory(tmp_path / "invoice.db")
    with S() as s:
        _seed_approval(s, pk="ap_a", ext="BX-OLD-001", amount="100.00", docs=[
            ("发票A.pdf", "INV-1001", "100.00", ""),
        ])
        _seed_approval(s, pk="ap_b", ext="BX-NEW-002", amount="150.00", docs=[
            ("发票B1.pdf", "INV-1001", "100.00", ""),
            ("发票B2.pdf", "INV-2002", "50.00", ""),
            ("官方导出审批单.pdf", "INV-9999", "999.00", "官方导出审批单.pdf"),
        ])
        s.commit()

    total = sync_all_invoice_numbers(S)
    assert total == 3  # 2 张旧单票 + 1 张新单不重复票；归档官方导出单的 INV-9999 不入台账
    with S() as s:
        rows = list(s.scalars(select(InvoiceNumber).order_by(InvoiceNumber.invoice_no, InvoiceNumber.approval_id)).all())
        assert [(r.invoice_no, r.approval_id) for r in rows] == [
            ("INV-1001", "ap_a"), ("INV-1001", "ap_b"), ("INV-2002", "ap_b"),
        ]
        assert all(r.external_approval_id for r in rows)
        first_seen_a = next(r.first_seen_at for r in rows if r.approval_id == "ap_a")

        # 幂等：重复回填不产生重复行，也不改写首次登记时间
        assert sync_all_invoice_numbers(S) == 3
        rows2 = list(s.scalars(select(InvoiceNumber).where(InvoiceNumber.approval_id == "ap_a")).all())
        assert len(rows2) == 1 and rows2[0].first_seen_at == first_seen_a

        # 数据库检索：新单查重时能通过台账找到其他审批单的重复发票号
        hits = find_duplicate_invoice_numbers(s, ["INV-1001", "INV-2002"], "ap_b")
        assert [(h.invoice_no, h.external_approval_id) for h in hits] == [("INV-1001", "BX-OLD-001")]


def test_new_reimbursement_with_duplicate_invoice_raises_warning_not_mismatch(tmp_path: Path):
    S = get_session_factory(tmp_path / "invoice_audit.db")
    with S() as s:
        _seed_approval(s, pk="ap_old", ext="BX-OLD-777", amount="100.00", docs=[
            ("12月发票.pdf", "INV-7777", "100.00", ""),
        ])
        _seed_approval(s, pk="ap_new", ext="BX-NEW-888", amount="150.00", docs=[
            ("重复发票.pdf", "INV-7777", "100.00", ""),
            ("新发票.pdf", "INV-8888", "50.00", ""),
        ])
        s.commit()
    sync_all_invoice_numbers(S)  # 模拟服务启动/历史数据回填，老单据发票号已入台账
    cfg = load_config()
    run_audit_for_approval(S, "ap_new", cfg)
    with S() as s:
        rows = list(s.scalars(select(AuditResult).where(AuditResult.approval_id == "ap_new", AuditResult.rule_id == "DUPLICATE_VOUCHER")).all())
        dup = [r for r in rows if "INV-7777" in r.message]
        assert len(dup) == 1
        assert dup[0].status == "REVIEW"  # 只是警告，不判 MISMATCH 也不阻断流程
        assert "【警告】" in dup[0].message and "不阻断流程" in dup[0].message
        assert "BX-OLD-777" in dup[0].message
        assert not any("INV-8888" in r.message for r in rows)  # 唯一发票号不告警
        comp = json.loads(dup[0].comparison_json)
        assert comp["warning"] is True and comp["registry_matches"][0]["external_approval_id"] == "BX-OLD-777"
        # 本单重复票也已登记在发票台账表
        reg = {(r.invoice_no, r.approval_id) for r in s.scalars(select(InvoiceNumber)).all()}
        assert ("INV-7777", "ap_new") in reg and ("INV-8888", "ap_new") in reg


def test_internal_duplicate_invoice_in_same_approval_is_review_warning(tmp_path: Path):
    S = get_session_factory(tmp_path / "invoice_internal.db")
    with S() as s:
        _seed_approval(s, pk="ap_dup", ext="BX-DUP-999", amount="60.00", docs=[
            ("票1.pdf", "INV-3003", "30.00", ""),
            ("票2.pdf", "INV-3003", "30.00", ""),
        ])
        s.commit()
    run_audit_for_approval(S, "ap_dup", load_config())
    with S() as s:
        rows = list(s.scalars(select(AuditResult).where(AuditResult.approval_id == "ap_dup", AuditResult.rule_id == "DUPLICATE_VOUCHER")).all())
        assert rows and all(r.status == "REVIEW" for r in rows)
        assert any("同一审批单内重复附票" in r.message and "【警告】" in r.message for r in rows)
        # 同一审批单内两张文件各登记一行，便于追溯
        reg = list(s.scalars(select(InvoiceNumber).where(InvoiceNumber.approval_id == "ap_dup")).all())
        assert len(reg) == 2 and all(r.invoice_no == "INV-3003" for r in reg)
