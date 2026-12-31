"""发票号码台账（invoice_numbers）的同步与查重服务。

票据解析每识别出发票号码就写入台账；新报销单核验时按台账检索是否有重复。
台账只排除官方导出审批单/详情截图等留档材料，避免把表单自身文字误当发票。
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import delete, select

from persistence.db import (
    Approval,
    ExtractedField,
    FileNode,
    InvoiceNumber,
    utc_now,
)

ARCHIVE_LABELS = ("官方导出审批单", "审批单详情", "审批单详情截图", "控件树原文")


def is_archive_label(label: str) -> bool:
    return any(k in (label or "") for k in ARCHIVE_LABELS)


def _short_name(relative_path: str) -> str:
    name = (relative_path or "").split(" -> ")[-1].replace("\\", "/").split("/")[-1]
    return name[:300]


def sync_invoice_registry_for_approval(session, approval_id: str, commit: bool = False) -> int:
    """按当前已提取字段重建指定审批单的发票台账行。

    同一审批单重新采集/重解析时先删旧行再按最新票据写入（保留同票同文档首次登记时间），
    不会影响其他审批单的历史发票号。返回该审批单当前登记的发票数。
    """
    approval = session.get(Approval, approval_id)
    if not approval:
        return 0
    old_rows = list(session.scalars(select(InvoiceNumber).where(InvoiceNumber.approval_id == approval_id)).all())
    first_seen = {(r.invoice_no, r.document_id): r.first_seen_at for r in old_rows}
    fields = list(session.scalars(select(ExtractedField).where(ExtractedField.approval_id == approval_id)).all())
    if not fields and not old_rows:
        return 0
    by_doc: dict[str, dict[str, str]] = defaultdict(dict)
    node_of_doc: dict[str, str] = {}
    for f in fields:
        by_doc[f.document_id][f.field_name] = (f.normalized_value or "").strip()
        node_of_doc.setdefault(f.document_id, f.file_node_id)
    node_ids = {f.file_node_id for f in fields}
    rel_map = {}
    if node_ids:
        for n in session.scalars(select(FileNode).where(FileNode.id.in_(node_ids))).all():
            rel_map[n.id] = n.relative_path or ""
    now = utc_now()
    new_rows: dict[tuple[str, str], InvoiceNumber] = {}
    for doc_id, fmap in by_doc.items():
        invoice_no = (fmap.get("invoice_no") or "").strip()
        if not invoice_no:
            continue
        node_id = node_of_doc.get(doc_id, "")
        rel = rel_map.get(node_id, "")
        if is_archive_label(rel):
            continue
        key = (invoice_no, doc_id)
        if key in new_rows:
            continue
        new_rows[key] = InvoiceNumber(
            invoice_no=invoice_no,
            approval_id=approval.id,
            external_approval_id=approval.external_approval_id or "",
            approval_type=approval.approval_type or "",
            applicant=approval.applicant or "",
            document_id=doc_id,
            file_node_id=node_id,
            file_name=_short_name(rel),
            amount=(fmap.get("invoice_total") or "")[:40],
            invoice_date=(fmap.get("invoice_date") or "")[:40],
            first_seen_at=first_seen.get(key) or now,
            last_seen_at=now,
        )
    if old_rows:
        session.execute(delete(InvoiceNumber).where(InvoiceNumber.approval_id == approval_id))
    if new_rows:
        session.add_all(list(new_rows.values()))
        session.flush()
    if commit:
        session.commit()
    return len(new_rows)


def sync_all_invoice_numbers(session_factory) -> int:
    """启动或清库后全量回填/校正台账（幂等）。"""
    total = 0
    with session_factory() as s:
        approval_ids = list(s.scalars(select(Approval.id)).all())
        for aid in approval_ids:
            total += sync_invoice_registry_for_approval(s, aid)
        s.commit()
    return total


def find_duplicate_invoice_numbers(session, invoice_nos: list[str], exclude_approval_id: str) -> list[InvoiceNumber]:
    """在发票台账中检索除本单外是否已存在这些发票号码。"""
    wanted = sorted({str(x).strip() for x in invoice_nos if str(x or "").strip()})
    if not wanted:
        return []
    return list(
        session.scalars(
            select(InvoiceNumber)
            .where(InvoiceNumber.invoice_no.in_(wanted), InvoiceNumber.approval_id != exclude_approval_id)
            .order_by(InvoiceNumber.invoice_no, InvoiceNumber.first_seen_at)
        ).all()
    )
