from __future__ import annotations

import json
import time
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import select

from core.config import ensure_data_dirs
from persistence.db import (
    Approval,
    ApprovalField,
    ApprovalFlow,
    Attachment,
    AuditEvidence,
    AuditResult,
    ExtractedDocument,
    ExtractedField,
    FileNode,
    ReviewHistory,
    TaskRun,
    TaskStep,
)

HEADER_FILL = PatternFill("solid", fgColor="1F4E78")
HEADER_FONT = Font(color="FFFFFF", bold=True, name="PingFang SC")
STATUS_FILLS = {
    "MISMATCH": PatternFill("solid", fgColor="FCE4D6"),
    "MISSING": PatternFill("solid", fgColor="F8CBAD"),
    "REVIEW": PatternFill("solid", fgColor="FFF2CC"),
    "ERROR": PatternFill("solid", fgColor="F4B084"),
    "MANUAL_REVIEW": PatternFill("solid", fgColor="FFF2CC"),
    "PASS": PatternFill("solid", fgColor="E2EFDA"),
    "COMPLETED": PatternFill("solid", fgColor="E2EFDA"),
    "AUDIT_DONE": PatternFill("solid", fgColor="E2EFDA"),
    "PARTIAL": PatternFill("solid", fgColor="FFF2CC"),
    "FAILED": PatternFill("solid", fgColor="F8CBAD"),
}


def _style_sheet(ws, status_cols: list[int] | None = None):
    if ws.max_row >= 1:
        for c in ws[1]:
            c.fill = HEADER_FILL
            c.font = HEADER_FONT
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
    status_cols = status_cols or []
    for r in range(2, ws.max_row + 1):
        for c in range(1, ws.max_column + 1):
            cell = ws.cell(r, c)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.font = Font(name="PingFang SC", size=10)
            if isinstance(cell.value, str) and cell.value.startswith("/"):
                try:
                    cell.hyperlink = Path(cell.value).as_uri()
                    cell.font = Font(color="0563C1", underline="single", size=10)
                except ValueError:
                    pass
        for sc in status_cols:
            v = ws.cell(r, sc).value
            if v in STATUS_FILLS:
                ws.cell(r, sc).fill = STATUS_FILLS[v]
    for col_idx in range(1, ws.max_column + 1):
        max_len = 10
        for r in range(1, min(ws.max_row + 1, 80)):
            v = ws.cell(r, col_idx).value
            if v is not None:
                s = str(v)
                width = sum(2 if ord(ch) > 127 else 1 for ch in s[:80])
                max_len = max(max_len, min(width, 60))
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max_len + 4, 62)


def generate_report(
    session_factory,
    run_id: str,
    cfg: dict,
    approval_ids: list[str] | None = None,
    scope_label: str = "",
) -> dict:
    """生成审批核验 Excel 报告。

    - 默认按 run_id 导出该批次单据；
    - 若传入 approval_ids（非空列表），则导出指定的一组审批单（用于工作台跨批次合并展示导出）；
    - 若 approval_ids 显式传入空列表 []，表示当前范围确实无单据，导出空表头报表。
    """
    dirs = ensure_data_dirs(cfg)
    day = time.strftime("%Y-%m-%d")
    safe_tag = run_id or f"export_{int(time.time())}"
    out_dir = dirs["reports"] / day / safe_tag
    out_dir.mkdir(parents=True, exist_ok=True)
    xlsx_path = out_dir / "approval_audit.xlsx"
    summary_path = out_dir / "run_summary.json"

    with session_factory() as s:
        run = s.get(TaskRun, run_id) if run_id else None
        if approval_ids is not None:
            approvals = list(s.scalars(select(Approval).where(Approval.id.in_(approval_ids))).all()) if approval_ids else []
            # 按外部审批编号去重（同一编号多次抓取只保留最新一条）
            seen_ext = set()
            uniq = []
            for a in sorted(approvals, key=lambda x: (x.updated_at or ""), reverse=True):
                if a.external_approval_id in seen_ext:
                    continue
                seen_ext.add(a.external_approval_id)
                uniq.append(a)
            approvals = sorted(uniq, key=lambda x: x.external_approval_id)
        else:
            approvals = list(s.scalars(select(Approval).where(Approval.run_id == run_id).order_by(Approval.external_approval_id)).all())
        approval_pks = [a.id for a in approvals]
        ext_map = {a.id: a.external_approval_id for a in approvals}
        results = list(s.scalars(select(AuditResult).where(AuditResult.approval_id.in_(approval_pks))).all()) if approval_pks else []
        attachments = list(s.scalars(select(Attachment).where(Attachment.approval_id.in_(approval_pks))).all()) if approval_pks else []
        steps = list(s.scalars(select(TaskStep).where(TaskStep.run_id == run_id)).all())

        active_results = [r for r in results if r.status in {"MISMATCH", "MISSING"}]
        review_results = [r for r in results if r.status in {"REVIEW", "ERROR"}]
        reviewed_count = sum(1 for r in results if r.review_decision)
        summary = {
            "run_id": run_id,
            "scope_label": scope_label or (f"批次 {run_id}" if run_id else "工作台当前范围"),
            "status": run.status if run else ("CROSS_BATCH" if approval_ids is not None else ""),
            "started_at": run.started_at if run else "",
            "ended_at": run.ended_at if run else "",
            "total_approvals": len(approvals),
            "audit_done": sum(1 for a in approvals if a.pipeline_status == "AUDIT_DONE"),
            "manual_review": sum(1 for a in approvals if a.pipeline_status == "MANUAL_REVIEW"),
            "failed_items": sum(1 for a in approvals if a.pipeline_status in {"FAILED", "BLOCKED", "RETRYABLE"}),
            "mismatch_or_missing_findings": len(active_results),
            "review_findings": len(review_results),
            "reviewed_findings": reviewed_count,
            "report_path": str(xlsx_path),
            "summary_path": str(summary_path),
        }

        wb = Workbook()
        ws = wb.active
        ws.title = "运行总览"
        ws.append(["项目", "内容"])
        for k, label in [
            ("scope_label", "导出范围"), ("run_id", "关联批次编号"), ("status", "批次状态"), ("started_at", "开始时间"), ("ended_at", "结束时间"),
            ("total_approvals", "采集审批数"), ("audit_done", "核验完成（无待复核项）"), ("manual_review", "需人工复核审批数"),
            ("failed_items", "采集/下载失败审批数"), ("mismatch_or_missing_findings", "明确异常与缺失发现数"),
            ("review_findings", "待人工复核提示数"), ("reviewed_findings", "已人工处理发现数"),
        ]:
            ws.append([label, summary[k]])
        ws.append(["安全边界", "只读采集与核验；不自动审批/驳回；不执行附件；压缩包防 Zip Slip；所有数据与 OCR 均在本机处理"])
        ws.append(["Mac MVP 边界", "本报告由模拟适配器或本地导入生成；真实企业微信客户端的 UIA 驱动需在 Windows 11 实测验收"])
        _style_sheet(ws)

        ws = wb.create_sheet("审批汇总")
        ws.append(["审批编号", "类型", "申请人", "部门", "申请金额", "核对票据/清单合计", "金额差额", "金额核对结论", "币种", "业务状态", "采集流水线状态", "附件数", "更新时间", "本地附件目录"])
        for a in approvals:
            rs = [r for r in results if r.approval_id == a.id]
            am_row = next((r for r in rs if r.rule_id == "AMOUNT_MATCH"), None)
            am_st = am_row.status if am_row else "PENDING"
            try:
                am_comp = json.loads(am_row.comparison_json or "{}") if am_row else {}
            except Exception:
                am_comp = {}
            other_sum = am_comp.get("list_total") or am_comp.get("receipt_sum") or am_comp.get("payment_amount") or ""
            am_diff = am_comp.get("diff") or ""
            am_st_label = {"PASS": "金额一致（通过）", "MISMATCH": "金额不一致", "REVIEW": "待确认", "PENDING": "待核验"}.get(am_st, am_st)
            atts = [x for x in attachments if x.approval_id == a.id and x.storage_path]
            folder = str(Path(atts[0].storage_path).parent) if atts else ""
            ws.append([a.external_approval_id, a.approval_type, a.applicant, a.department, a.amount, other_sum, am_diff, am_st_label, a.currency, a.status, a.pipeline_status, len(atts), a.updated_at, folder])
        _style_sheet(ws, [8])

        ws = wb.create_sheet("审批字段")
        ws.append(["审批编号", "字段名", "原始值", "标准值", "类型", "来源定位", "采集时间"])
        for f in s.scalars(select(ApprovalField).where(ApprovalField.approval_id.in_(approval_pks))).all() if approval_pks else []:
            ws.append([ext_map.get(f.approval_id, ""), f.field_key, f.raw_value, f.normalized_value, f.value_type, f.source_locator, f.captured_at])
        _style_sheet(ws)

        ws = wb.create_sheet("审批流程")
        ws.append(["审批编号", "节点序号", "节点名称", "审批人", "动作", "意见", "操作时间", "状态"])
        for f in s.scalars(select(ApprovalFlow).where(ApprovalFlow.approval_id.in_(approval_pks))).all() if approval_pks else []:
            ws.append([ext_map.get(f.approval_id, ""), f.node_index, f.node_name, f.approver, f.action, f.comment, f.acted_at, f.status])
        _style_sheet(ws)

        ws = wb.create_sheet("附件清单")
        ws.append(["审批编号", "原附件名", "大小(字节)", "SHA-256", "下载状态", "真实格式", "下载次数", "存储路径", "错误码"])
        for a in sorted(attachments, key=lambda x: (ext_map.get(x.approval_id, ""), x.source_order)):
            ws.append([ext_map.get(a.approval_id, ""), a.source_name, a.size, a.sha256, a.download_status, a.detected_type, a.download_count, a.storage_path, a.error_code])
        _style_sheet(ws, [5])

        ws = wb.create_sheet("文件解析")
        ws.append(["审批编号", "文件树路径", "父节点ID", "层级", "格式", "大小", "解析状态", "解析器", "页/表数", "OCR", "提取字段数", "IR JSON 路径", "备注"])
        docs_by_node = {d.file_node_id: d for d in s.scalars(select(ExtractedDocument).where(ExtractedDocument.approval_id.in_(approval_pks))).all()} if approval_pks else {}
        fnodes = list(s.scalars(select(FileNode).where(FileNode.approval_id.in_(approval_pks)).order_by(FileNode.root_attachment_id, FileNode.depth)).all()) if approval_pks else []
        for n in sorted(fnodes, key=lambda x: (ext_map.get(x.approval_id, ""), x.root_attachment_id, x.relative_path)):
            d = docs_by_node.get(n.id)
            fcnt = len(s.scalars(select(ExtractedField.id).where(ExtractedField.file_node_id == n.id)).all())
            ws.append([ext_map.get(n.approval_id, ""), ("  " * n.depth) + n.relative_path, n.parent_id, n.depth, n.format, n.size, n.extract_status, d.parser_id if d else "-", d.page_count if d else 0, "是" if d and d.ocr_used else "否", fcnt, d.ir_path if d else "", n.message])
        _style_sheet(ws, [7])

        ws = wb.create_sheet("核验异常与复核")
        ws.append(["审批编号", "规则编号", "规则版本", "结论状态", "级别", "核验说明", "比较字段/原始标准值", "证据定位与摘录", "人工复核结论", "复核备注", "复核人", "复核时间"])
        interesting = [r for r in results if r.status in {"MISMATCH", "MISSING", "REVIEW", "ERROR"}]
        interesting.sort(key=lambda r: (ext_map.get(r.approval_id, ""), {"MISMATCH": 0, "MISSING": 1, "ERROR": 2, "REVIEW": 3}.get(r.status, 4)))
        for r in interesting:
            evs = s.scalars(select(AuditEvidence).where(AuditEvidence.audit_result_id == r.id)).all()
            ev_text = "\n".join(f"[{e.source_locator}] {e.excerpt}" for e in evs[:6])
            comp = json.loads(r.comparison_json or "{}")
            comp_text = "；".join(f"{k}={v}" for k, v in comp.items() if not isinstance(v, (list, dict)))
            ws.append([ext_map.get(r.approval_id, ""), r.rule_id, r.rule_version, r.status, r.severity, r.message, comp_text, ev_text, r.review_decision, r.review_note, r.reviewer, r.reviewed_at])
        _style_sheet(ws, [4])

        ws = wb.create_sheet("全部规则结果")
        ws.append(["审批编号", "规则编号", "版本", "状态", "说明"])
        for r in sorted(results, key=lambda x: (ext_map.get(x.approval_id, ""), x.rule_id)):
            ws.append([ext_map.get(r.approval_id, ""), r.rule_id, r.rule_version, r.status, r.message])
        _style_sheet(ws, [4])

        ws = wb.create_sheet("系统失败与日志")
        ws.append(["审批编号", "步骤", "状态", "重试/尝试次数", "错误码", "错误信息", "诊断截图/证据", "结束时间"])
        for st in steps:
            if approval_ids is not None and st.approval_id not in approval_pks:
                continue
            if st.status == "FAILED" or st.error_code:
                ws.append([ext_map.get(st.approval_id, st.approval_id), st.step_name, st.status, st.attempt, st.error_code, st.error_message, st.evidence_path, st.ended_at])
        _style_sheet(ws, [3])

        wb.save(xlsx_path)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return summary
