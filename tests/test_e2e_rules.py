from __future__ import annotations

from pathlib import Path

from openpyxl import load_workbook
from sqlalchemy import select

from persistence.db import Approval, Attachment, AuditResult, ExtractedField, FileNode, ReviewHistory, utc_now
from audit.engine import run_audit_for_approval


def _by_ext(session_factory, ext_id: str) -> Approval:
    with session_factory() as s:
        return s.scalar(select(Approval).where(Approval.external_approval_id == ext_id))


def _results_for(session_factory, ext_id: str, status=None, rule_id=None):
    ap = _by_ext(session_factory, ext_id)
    with session_factory() as s:
        rows = s.scalars(select(AuditResult).where(AuditResult.approval_id == ap.id)).all()
    return [r for r in rows if (status is None or r.status == status) and (rule_id is None or r.rule_id == rule_id)]


def test_list_completeness_and_report(full_run):
    S = full_run["runner"].Session
    with S() as s:
        aps = s.scalars(select(Approval).where(Approval.run_id == full_run["result"]["run_id"])).all()
        assert len(aps) == 12
        assert len({a.external_approval_id for a in aps}) == 12
    report = Path(full_run["result"]["report_path"])
    assert report.exists()
    wb = load_workbook(report)
    for name in ["运行总览", "审批汇总", "审批字段", "审批流程", "附件清单", "文件解析", "核验异常与复核", "系统失败与日志"]:
        assert name in wb.sheetnames
    assert wb["审批汇总"].max_row == 13


def test_amount_and_retry_and_duplicates(full_run):
    S = full_run["runner"].Session
    assert len(_results_for(S, "BX-2026-0001", "PASS", "AMOUNT_MATCH")) == 1

    ap1 = _by_ext(S, "BX-2026-0001")
    with S() as s:
        atts = s.scalars(select(Attachment).where(Attachment.approval_id == ap1.id)).all()
        # 首张附件注入过 1 次超时后重试成功，但成功下载计数仍为 1（无重复落盘）。
        assert all(a.download_count == 1 for a in atts)

    assert len(_results_for(S, "BX-2026-0002", "MISMATCH", "AMOUNT_MATCH")) == 1

    # 扫描图片 OCR 发票号与 PDF 文本层发票号跨审批重复识别一致。
    for ext in ("BX-2026-0003", "BX-2026-0004"):
        dups = _results_for(S, ext, "REVIEW", "DUPLICATE_VOUCHER")
        assert any("24312000000666666666" in r.message and "警告" in r.message for r in dups)

    # 字节级 SHA-256 重复。
    sha_dups = _results_for(S, "BX-2026-0005", "MISMATCH", "DUPLICATE_VOUCHER")
    assert any("SHA-256" in r.message for r in sha_dups)


def test_missing_nested_security_and_travel_rules(full_run):
    S = full_run["runner"].Session
    assert len(_results_for(S, "BX-2026-0006", "MISSING", "ATTACHMENT_REQUIRED")) == 1

    # 0007 嵌套 ZIP + Word 内嵌图片 OCR + 第二层 ZIP 内 txt 正常解析。
    ap7 = _by_ext(S, "BX-2026-0007")
    with S() as s:
        nodes = s.scalars(select(FileNode).where(FileNode.approval_id == ap7.id)).all()
        assert max(n.depth for n in nodes) >= 2
        assert all(n.extract_status == "OK" for n in nodes)
        invs = s.scalars(select(ExtractedField).where(ExtractedField.approval_id == ap7.id, ExtractedField.field_name == "invoice_total")).all()
        assert any(i.normalized_value == "1500.00" for i in invs)
    assert len(_results_for(S, "BX-2026-0007", "PASS", "AMOUNT_MATCH")) == 1

    # 0008 正常采购 PASS；0009 采购超预算 + 跨文件不一致。
    assert _by_ext(S, "BX-2026-0008").pipeline_status == "AUDIT_DONE"
    assert len(_results_for(S, "BX-2026-0009", "MISMATCH", "AMOUNT_MATCH")) == 1
    assert len(_results_for(S, "BX-2026-0009", "MISMATCH", "CROSS_FILE_AMOUNT")) == 1

    # 0010 出差预算不强制相等。
    assert len(_results_for(S, "BX-2026-0010", "PASS", "AMOUNT_MATCH")) == 1

    # 0011 安全边界：Zip Slip 拒绝、伪装扩展名隔离、bat 仅登记不执行。
    ap11 = _by_ext(S, "BX-2026-0011")
    with S() as s:
        nodes = s.scalars(select(FileNode).where(FileNode.approval_id == ap11.id)).all()
        by_status = {}
        for n in nodes:
            by_status.setdefault(n.extract_status, []).append(n)
        assert "REJECTED_SECURITY" in by_status
        assert "QUARANTINED" in by_status
        assert any(n.error_code == "DANGEROUS_FILE_IGNORED" for n in nodes)
        root_att_nodes = [n for n in nodes if n.depth == 0]
        zip_root = next(n for n in root_att_nodes if n.format == "zip")
        # 在解压根目录的父级没有 evil_outside.txt
        assert not (Path(zip_root.storage_path).parent / "evil_outside.txt").exists()
    assert len(_results_for(S, "BX-2026-0011", "PASS", "AMOUNT_MATCH")) == 1

    # 0012 出差超预算只给 REVIEW 不给 MISMATCH，进入人工复核状态。
    assert len(_results_for(S, "BX-2026-0012", "REVIEW", "AMOUNT_MATCH")) == 1
    assert len(_results_for(S, "BX-2026-0012", "MISMATCH", "AMOUNT_MATCH")) == 0
    assert _by_ext(S, "BX-2026-0012").pipeline_status == "MANUAL_REVIEW"


def test_review_decision_preserved_and_recalculated(full_run):
    S = full_run["runner"].Session
    r = _results_for(S, "BX-2026-0012", "REVIEW", "AMOUNT_MATCH")[0]
    with S() as s:
        row = s.get(AuditResult, r.id)
        row.review_decision = "误报/不适用"
        row.review_note = "已确认存在部门特批预算调整"
        row.reviewer = "测试复核人"
        row.reviewed_at = utc_now()
        s.commit()
        aid = row.approval_id
        # 模拟复核后流水状态重算。
        from sqlalchemy import select as sel
        all_rev = s.scalars(sel(AuditResult).where(AuditResult.approval_id == aid, AuditResult.status.in_(["REVIEW", "ERROR"]))).all()
        ap = s.get(Approval, aid)
        if all(x.review_decision == "误报/不适用" for x in all_rev):
            ap.pipeline_status = "AUDIT_DONE"
        s.commit()

    # 重跑规则引擎后复核结论仍保留，不被 OCR 或规则覆盖。
    run_audit_for_approval(S, ap.id, full_run["cfg"])
    with S() as s:
        rows = s.scalars(select(AuditResult).where(AuditResult.approval_id == ap.id, AuditResult.rule_id == "AMOUNT_MATCH")).all()
        assert len(rows) == 1
        assert rows[0].review_decision == "误报/不适用"
        assert rows[0].review_note == "已确认存在部门特批预算调整"
        assert s.get(Approval, ap.id).pipeline_status == "AUDIT_DONE"
