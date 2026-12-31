from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    Boolean,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def utc_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Base(DeclarativeBase):
    pass


class TaskRun(Base):
    __tablename__ = "task_runs"
    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    started_at: Mapped[str] = mapped_column(String(40))
    ended_at: Mapped[str] = mapped_column(String(40), default="")
    trigger: Mapped[str] = mapped_column(String(40), default="manual")
    status: Mapped[str] = mapped_column(String(32), default="CREATED", index=True)
    config_version: Mapped[str] = mapped_column(String(32), default="mvp-1.0")
    source_adapter: Mapped[str] = mapped_column(String(64), default="mock_wecom")
    summary_json: Mapped[str] = mapped_column(Text, default="{}")
    error_message: Mapped[str] = mapped_column(Text, default="")


class TaskStep(Base):
    __tablename__ = "task_steps"
    __table_args__ = (UniqueConstraint("run_id", "approval_id", "step_name"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    approval_id: Mapped[str] = mapped_column(String(64), default="")
    step_name: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="PENDING")
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[str] = mapped_column(String(40), default="")
    ended_at: Mapped[str] = mapped_column(String(40), default="")
    error_code: Mapped[str] = mapped_column(String(64), default="")
    error_message: Mapped[str] = mapped_column(Text, default="")
    evidence_path: Mapped[str] = mapped_column(Text, default="")


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (UniqueConstraint("source_app", "external_approval_id"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_app: Mapped[str] = mapped_column(String(64), index=True)
    external_approval_id: Mapped[str] = mapped_column(String(80), index=True)
    run_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    approval_type: Mapped[str] = mapped_column(String(64))
    applicant: Mapped[str] = mapped_column(String(80))
    department: Mapped[str] = mapped_column(String(80), default="")
    amount: Mapped[str] = mapped_column(String(40), default="")
    currency: Mapped[str] = mapped_column(String(16), default="CNY")
    status: Mapped[str] = mapped_column(String(32), default="审批中")
    pipeline_status: Mapped[str] = mapped_column(String(40), default="PENDING", index=True)
    created_at: Mapped[str] = mapped_column(String(40), default="")
    updated_at: Mapped[str] = mapped_column(String(40), default="")
    last_seen_at: Mapped[str] = mapped_column(String(40), default="")
    form_extra_json: Mapped[str] = mapped_column(Text, default="{}")
    raw_form_text: Mapped[str] = mapped_column(Text, default="")


class ApprovalField(Base):
    __tablename__ = "approval_fields"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id", ondelete="CASCADE"), index=True)
    field_key: Mapped[str] = mapped_column(String(64))
    raw_value: Mapped[str] = mapped_column(Text, default="")
    normalized_value: Mapped[str] = mapped_column(Text, default="")
    value_type: Mapped[str] = mapped_column(String(32), default="text")
    source_locator: Mapped[str] = mapped_column(String(120), default="")
    captured_at: Mapped[str] = mapped_column(String(40), default="")


class ApprovalFlow(Base):
    __tablename__ = "approval_flows"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id", ondelete="CASCADE"), index=True)
    node_index: Mapped[int] = mapped_column(Integer, default=0)
    node_name: Mapped[str] = mapped_column(String(80), default="")
    approver: Mapped[str] = mapped_column(String(80), default="")
    action: Mapped[str] = mapped_column(String(80), default="")
    comment: Mapped[str] = mapped_column(Text, default="")
    acted_at: Mapped[str] = mapped_column(String(40), default="")
    status: Mapped[str] = mapped_column(String(40), default="")


class Attachment(Base):
    __tablename__ = "attachments"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id", ondelete="CASCADE"), index=True)
    source_name: Mapped[str] = mapped_column(Text)
    source_ref: Mapped[str] = mapped_column(Text, default="")
    expected_size: Mapped[int] = mapped_column(Integer, default=0)
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="", index=True)
    detected_type: Mapped[str] = mapped_column(String(32), default="")
    storage_path: Mapped[str] = mapped_column(Text, default="")
    download_status: Mapped[str] = mapped_column(String(32), default="PENDING")
    version: Mapped[int] = mapped_column(Integer, default=1)
    source_order: Mapped[int] = mapped_column(Integer, default=0)
    download_count: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[str] = mapped_column(String(40), default="")


class FileNode(Base):
    __tablename__ = "file_nodes"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    parent_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    root_attachment_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    approval_id: Mapped[str] = mapped_column(String(64), index=True)
    relative_path: Mapped[str] = mapped_column(Text)
    format: Mapped[str] = mapped_column(String(32), default="")
    depth: Mapped[int] = mapped_column(Integer, default=0)
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    storage_path: Mapped[str] = mapped_column(Text, default="")
    extract_status: Mapped[str] = mapped_column(String(32), default="PENDING")
    error_code: Mapped[str] = mapped_column(String(64), default="")
    message: Mapped[str] = mapped_column(Text, default="")


class ExtractedDocument(Base):
    __tablename__ = "extracted_documents"
    __table_args__ = (UniqueConstraint("file_node_id"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    file_node_id: Mapped[str] = mapped_column(ForeignKey("file_nodes.id", ondelete="CASCADE"), index=True)
    approval_id: Mapped[str] = mapped_column(String(64), index=True)
    parser_id: Mapped[str] = mapped_column(String(64))
    parser_version: Mapped[str] = mapped_column(String(20), default="1.0.0")
    ir_path: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="OK")
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    ocr_used: Mapped[bool] = mapped_column(Boolean, default=False)
    full_text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(String(40), default="")


class ExtractedField(Base):
    __tablename__ = "extracted_fields"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(String(64), index=True)
    file_node_id: Mapped[str] = mapped_column(String(64), index=True)
    approval_id: Mapped[str] = mapped_column(String(64), index=True)
    field_name: Mapped[str] = mapped_column(String(64), index=True)
    raw_value: Mapped[str] = mapped_column(Text, default="")
    normalized_value: Mapped[str] = mapped_column(String(200), default="", index=True)
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    source_locator: Mapped[str] = mapped_column(Text, default="")
    excerpt: Mapped[str] = mapped_column(Text, default="")
    evidence_file: Mapped[str] = mapped_column(Text, default="")
    bbox_json: Mapped[str] = mapped_column(Text, default="")


class InvoiceNumber(Base):
    """发票号码台账：每次从票据中识别出发票号后登记，用于后续报销单查重校验。"""
    __tablename__ = "invoice_numbers"
    __table_args__ = (UniqueConstraint("invoice_no", "approval_id", "document_id", name="uq_invoice_no_approval_doc"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    invoice_no: Mapped[str] = mapped_column(String(80), index=True)
    approval_id: Mapped[str] = mapped_column(String(64), index=True)
    external_approval_id: Mapped[str] = mapped_column(String(80), default="", index=True)
    approval_type: Mapped[str] = mapped_column(String(64), default="")
    applicant: Mapped[str] = mapped_column(String(80), default="")
    document_id: Mapped[str] = mapped_column(String(64), default="")
    file_node_id: Mapped[str] = mapped_column(String(64), default="")
    file_name: Mapped[str] = mapped_column(String(300), default="")
    amount: Mapped[str] = mapped_column(String(40), default="")
    invoice_date: Mapped[str] = mapped_column(String(40), default="")
    first_seen_at: Mapped[str] = mapped_column(String(40), default="")
    last_seen_at: Mapped[str] = mapped_column(String(40), default="")


class AuditResult(Base):
    __tablename__ = "audit_results"
    __table_args__ = (UniqueConstraint("approval_id", "rule_id", "finding_key"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id", ondelete="CASCADE"), index=True)
    rule_id: Mapped[str] = mapped_column(String(64), index=True)
    rule_version: Mapped[str] = mapped_column(String(20), default="1.0.0")
    finding_key: Mapped[str] = mapped_column(String(80), default="")
    status: Mapped[str] = mapped_column(String(32), index=True)
    severity: Mapped[str] = mapped_column(String(16), default="INFO")
    message: Mapped[str] = mapped_column(Text)
    comparison_json: Mapped[str] = mapped_column(Text, default="{}")
    review_decision: Mapped[str] = mapped_column(String(40), default="")
    review_note: Mapped[str] = mapped_column(Text, default="")
    reviewer: Mapped[str] = mapped_column(String(80), default="")
    reviewed_at: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[str] = mapped_column(String(40), default="")


class AuditEvidence(Base):
    __tablename__ = "audit_evidence"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    audit_result_id: Mapped[str] = mapped_column(ForeignKey("audit_results.id", ondelete="CASCADE"), index=True)
    document_id: Mapped[str] = mapped_column(String(64), default="")
    file_node_id: Mapped[str] = mapped_column(String(64), default="")
    source_locator: Mapped[str] = mapped_column(Text, default="")
    excerpt: Mapped[str] = mapped_column(Text, default="")
    file_path: Mapped[str] = mapped_column(Text, default="")
    bbox_json: Mapped[str] = mapped_column(Text, default="")


class ReviewHistory(Base):
    __tablename__ = "review_history"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    audit_result_id: Mapped[str] = mapped_column(String(64), index=True)
    approval_id: Mapped[str] = mapped_column(String(64), index=True)
    decision: Mapped[str] = mapped_column(String(40))
    note: Mapped[str] = mapped_column(Text, default="")
    reviewer: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[str] = mapped_column(String(40), default="")


class SystemEvent(Base):
    __tablename__ = "system_events"
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    level: Mapped[str] = mapped_column(String(16), default="INFO")
    event_type: Mapped[str] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40), default="")


class SyncCursor(Base):
    __tablename__ = "sync_cursors"
    source_app: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    cursor_value: Mapped[str] = mapped_column(String(120), default="")
    last_success_at: Mapped[str] = mapped_column(String(40), default="")


_engines: dict[str, object] = {}


def get_engine(db_path: str | Path):
    key = str(Path(db_path).resolve())
    if key in _engines:
        return _engines[key]
    Path(key).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{key}", connect_args={"check_same_thread": False, "timeout": 30}, future=True)

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

    Base.metadata.create_all(engine)
    _engines[key] = engine
    return engine


def get_session_factory(db_path: str | Path):
    return sessionmaker(bind=get_engine(db_path), expire_on_commit=False, future=True)
