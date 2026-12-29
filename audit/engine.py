from __future__ import annotations

import json
import uuid

from sqlalchemy import delete, select

from audit.rules import AuditContext, DEFAULT_RULES, Finding
from core.config import load_rules_config
from persistence.db import AuditEvidence, AuditResult, Approval, utc_now


def run_audit_for_approval(session_factory, approval_id: str, cfg: dict) -> dict:
    rules_cfg = load_rules_config(cfg.get("audit", {}).get("rules_file"))
    counts = {"PASS": 0, "MISMATCH": 0, "MISSING": 0, "REVIEW": 0, "NOT_APPLICABLE": 0, "ERROR": 0}
    with session_factory() as s:
        approval = s.get(Approval, approval_id)
        if not approval:
            raise ValueError(f"审批不存在: {approval_id}")
        ctx = AuditContext(s, approval, cfg, rules_cfg)

        existing = list(s.scalars(select(AuditResult).where(AuditResult.approval_id == approval_id)).all())
        review_map = {
            (r.rule_id, r.finding_key): (r.review_decision, r.review_note, r.reviewer, r.reviewed_at)
            for r in existing
            if r.review_decision
        }
        old_ids = [r.id for r in existing]
        if old_ids:
            s.execute(delete(AuditEvidence).where(AuditEvidence.audit_result_id.in_(old_ids)))
        s.execute(delete(AuditResult).where(AuditResult.approval_id == approval_id))
        s.flush()

        active_review = False
        pending_evidence: list[tuple[str, dict]] = []
        for rule in DEFAULT_RULES:
            if not rule.supports(ctx):
                continue
            try:
                findings = rule.evaluate(ctx)
            except Exception as exc:
                findings = [Finding(rule.rule_id, "1.0.0", "engine_error", "ERROR", "HIGH", f"规则执行异常：{exc}")]
            for f in findings:
                rid = "ar_" + uuid.uuid4().hex[:16]
                row = AuditResult(
                    id=rid,
                    approval_id=approval_id,
                    rule_id=f.rule_id,
                    rule_version=f.rule_version,
                    finding_key=f.finding_key,
                    status=f.status,
                    severity=f.severity,
                    message=f.message,
                    comparison_json=json.dumps(f.comparison, ensure_ascii=False),
                    created_at=utc_now(),
                )
                if (f.rule_id, f.finding_key) in review_map:
                    row.review_decision, row.review_note, row.reviewer, row.reviewed_at = review_map[(f.rule_id, f.finding_key)]
                s.add(row)
                for ev in f.evidence:
                    pending_evidence.append((rid, ev))
                counts[f.status] = counts.get(f.status, 0) + 1
                if f.status == "REVIEW" and row.review_decision not in {"误报/不适用"}:
                    active_review = True
                if f.status == "ERROR":
                    active_review = True

        s.flush()
        for rid, ev in pending_evidence:
            s.add(
                AuditEvidence(
                    id="ev_" + uuid.uuid4().hex[:16],
                    audit_result_id=rid,
                    document_id=ev.get("document_id", ""),
                    file_node_id=ev.get("file_node_id", ""),
                    source_locator=ev.get("source_locator", ""),
                    excerpt=ev.get("excerpt", ""),
                    file_path=ev.get("file_path", ""),
                    bbox_json=ev.get("bbox_json", "[]"),
                )
            )

        if approval.pipeline_status not in {"FAILED", "BLOCKED", "RETRYABLE"}:
            approval.pipeline_status = "MANUAL_REVIEW" if active_review else "AUDIT_DONE"
        s.commit()
    return counts
