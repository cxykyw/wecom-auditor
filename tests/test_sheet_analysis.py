from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import openpyxl
from sqlalchemy import select

from audit.ai_full_parse import apply_sheet_warning_to_cross_result, apply_sheet_warning_to_pure_result
from audit.engine import run_audit_for_approval
from audit.sheet_analysis import analyze_workbook_sheets, find_clean_sheet_match
from core.config import load_config
from persistence.db import (
    Approval,
    Attachment,
    AuditResult,
    FileNode,
    get_session_factory,
)


def _make_workbook(path: Path, history_rows: list[float], detail_rows: list[float]) -> None:
    wb = openpyxl.Workbook()
    ws_hist = wb.active
    ws_hist.title = "历史费用汇总"
    ws_hist.append(["单据编号", "费用总额", "备注"])
    for i, v in enumerate(history_rows):
        ws_hist.append([f"H-{i + 1}", v, "历史物流费"])
    ws_hist.append(["", "小计", sum(history_rows)])

    ws_det = wb.create_sheet("本次报销明细")
    ws_det.append(["单号", "商品", "金额", "反馈"])
    for i, v in enumerate(detail_rows):
        ws_det.append([f"PO-{i + 1}", f"商品{i + 1}", v, "测试"])
    ws_det.append(["", "合计", sum(detail_rows), ""])
    wb.save(path)


def test_sheet_analysis_detects_dirty_extra_sheet(tmp_path: Path):
    p = tmp_path / "报销附件.xlsx"
    _make_workbook(p, history_rows=[100.0, 200.0], detail_rows=[77.5, 70.0, 40.0])
    sheets = analyze_workbook_sheets(p)
    assert [s["name"] for s in sheets] == ["历史费用汇总", "本次报销明细"]
    assert sheets[0]["explicit_totals"][0]["value"] == 300.0
    assert sheets[1]["explicit_totals"][0]["value"] == 187.5

    reports = [{"file": p.name, "sheet_count": len(sheets), "sheets": sheets}]
    warn = find_clean_sheet_match(reports, Decimal("187.50"))
    assert warn is not None
    assert warn["matched_sheets"] == [{"name": "本次报销明细", "total": "187.50"}]
    assert [s["name"] for s in warn["other_sheets"]] == ["历史费用汇总"]
    assert "可能是历史记录" in warn["message"] and "请人工确认" in warn["message"]
    assert "未计入本次金额核对" in warn["message"]

    # 多个表都匹配、没有表匹配、或单表工作簿都不触发“脏数据”警告
    assert find_clean_sheet_match([{"file": "x.xlsx", "sheet_count": 2, "sheets": [
        {"name": "A", "has_amounts": True, "explicit_totals": [{"value": 187.5}]},
        {"name": "B", "has_amounts": True, "explicit_totals": [{"value": 187.5}]},
    ]}], Decimal("187.50")) is None
    assert find_clean_sheet_match(reports, Decimal("999.00")) is None
    assert find_clean_sheet_match([{"file": p.name, "sheet_count": 1, "sheets": [sheets[1]]}], Decimal("187.50")) is None


def test_amount_rule_passes_with_sheet_warning_and_ai_arbitration(tmp_path: Path):
    p = tmp_path / "报销附件.xlsx"
    _make_workbook(p, history_rows=[100.0, 200.0], detail_rows=[77.5, 70.0, 40.0])
    S = get_session_factory(tmp_path / "sheet_rule.db")
    with S() as s:
        ap = Approval(
            id="ap_sheet", source_app="wecom_win_live", external_approval_id="202612319999",
            run_id="run_sheet_test", approval_type="付款申请", applicant="测试员工", department="测试部",
            amount="187.5", status="审批中", pipeline_status="AUDIT_DONE",
        )
        s.add(ap)
        s.flush()
        s.add(Attachment(id="att_x", approval_id=ap.id, source_name=p.name, storage_path=str(p), download_status="VERIFIED", detected_type="xlsx"))
        s.flush()
        s.add(FileNode(id="fn_x", root_attachment_id="att_x", approval_id=ap.id, relative_path=p.name, format="xlsx", storage_path=str(p), extract_status="OK"))
        s.commit()
    run_audit_for_approval(S, "ap_sheet", load_config())
    with S() as s:
        row = s.scalars(select(AuditResult).where(AuditResult.approval_id == "ap_sheet", AuditResult.rule_id == "AMOUNT_MATCH")).one()
        comp = json.loads(row.comparison_json)
        assert row.status == "PASS"
        assert comp["list_total"] == "187.50" and comp["diff"] == "0.00"
        assert comp["warning"] is True
        assert comp["sheet_warning"]["matched_sheets"][0]["name"] == "本次报销明细"
        assert comp["sheet_warning"]["other_sheets"][0]["name"] == "历史费用汇总"
        assert "脏数据" in row.message or "历史" in row.message
        assert "请人工确认" in row.message

    sheet_warn = comp["sheet_warning"]
    pure_bad = {
        "form_amount": "187.50", "receipt_total": "736.90", "receipt_total_raw": "736.90",
        "diff": "-549.40", "verdict": "mismatch", "summary": "流水合计736.90与申请187.50不符", "issues": [],
    }
    fixed = apply_sheet_warning_to_pure_result(dict(pure_bad), sheet_warn)
    assert fixed["verdict"] == "match" and fixed["warning"] is True
    assert fixed["receipt_total"] == "187.50" and fixed["diff"] == "0.00"
    assert fixed["ai_original"]["receipt_total"] == "736.90"
    assert "脏数据" in fixed["multi_sheet_warning"] or "历史" in fixed["multi_sheet_warning"]
    assert any(it["title"] == "工作表警告" for it in fixed["issues"])

    cross_bad = {
        "agreement": "conflict", "recommended_verdict": "mismatch", "trusted_amount": "736.90",
        "trusted_diff": "-549.40", "trust_side": "ai", "summary": "采信B金额", "analysis": "A漏核流水", "next_actions": ["x"],
    }
    fixed_cross = apply_sheet_warning_to_cross_result(dict(cross_bad), pure_bad, sheet_warn)
    assert fixed_cross["recommended_verdict"] == "match" and fixed_cross["warning"] is True
    assert fixed_cross["trusted_amount"] == "187.50" and fixed_cross["trusted_diff"] == "0.00"
    assert fixed_cross["ai_original"]["trusted_amount"] == "736.90"
    assert "工作表" in fixed_cross["summary"]
