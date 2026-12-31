from __future__ import annotations

from pathlib import Path

from app.cleanup import execute_cleanup, list_cleanup_overview, preview_cleanup
from persistence.db import (
    Approval, ApprovalField, Attachment, AuditEvidence, AuditResult, ExtractedDocument, ExtractedField,
    FileNode, ReviewHistory, SystemEvent, TaskRun, TaskStep, get_session_factory,
)


def _make_approval_graph(Session, data_root: Path, pk: str, ext: str, run_id: str, source_app: str):
    with Session() as s:
        if not s.get(TaskRun, run_id):
            s.add(TaskRun(run_id=run_id, started_at="2026-12-29T10:00:00+08:00", status="COMPLETED", source_adapter=source_app))
        s.add(Approval(
            id=pk, source_app=source_app, external_approval_id=ext, run_id=run_id,
            approval_type="费用报销", applicant="测试", pipeline_status="AUDIT_DONE",
        ))
        s.add(Attachment(id=f"att_{pk}", approval_id=pk, source_name=f"{ext}.pdf", download_status="VERIFIED"))
        s.add(FileNode(id=f"fn_{pk}", approval_id=pk, relative_path="a.pdf"))
        s.flush()
        s.add(ExtractedDocument(id=f"doc_{pk}", file_node_id=f"fn_{pk}", approval_id=pk, parser_id="pdf"))
        s.flush()
        s.add(ExtractedField(approval_id=pk, file_node_id=f"fn_{pk}", document_id=f"doc_{pk}", field_name="金额", raw_value="10"))
        s.add(ApprovalField(approval_id=pk, field_key="金额", raw_value="10"))
        res_id = f"res_{pk}"
        s.add(AuditResult(id=res_id, approval_id=pk, rule_id="AMOUNT_MATCH", status="PASS", message="ok"))
        s.flush()
        s.add(AuditEvidence(id=f"ev_{pk}", audit_result_id=res_id, document_id=f"doc_{pk}"))
        s.add(ReviewHistory(audit_result_id=res_id, approval_id=pk, decision="补充说明"))
        s.add(TaskStep(run_id=run_id, approval_id=pk, step_name="DETAIL_CAPTURE", status="OK"))
        s.add(SystemEvent(event_id=f"evt_{pk}", run_id=run_id, event_type="DOWNLOAD_OK", message="ok"))
        s.commit()

    # 模拟真实磁盘文件分布
    (data_root / "extracted" / pk / "fn").mkdir(parents=True, exist_ok=True)
    (data_root / "extracted" / pk / "fn" / "ir.json").write_text("{}", encoding="utf-8")
    (data_root / "quarantine" / pk).mkdir(parents=True, exist_ok=True)
    (data_root / "quarantine" / pk / "bad.pdf").write_bytes(b"x")
    (data_root / "ai_reviews").mkdir(parents=True, exist_ok=True)
    (data_root / "ai_reviews" / f"{pk}.json").write_text("{}", encoding="utf-8")
    (data_root / "ai_full_parse").mkdir(parents=True, exist_ok=True)
    (data_root / "ai_full_parse" / f"{pk}.json").write_text("{}", encoding="utf-8")
    (data_root / "ai_full_parse" / f"{pk}_cross.json").write_text("{}", encoding="utf-8")
    (data_root / "compare_cache").mkdir(parents=True, exist_ok=True)
    (data_root / "compare_cache" / f"fn_{pk}.json").write_text("{}", encoding="utf-8")
    # 配置文件必须被保留
    (data_root / "schedule_config.json").write_text('{"enabled": true}', encoding="utf-8")
    (data_root / "token_usage.json").write_text('{"days": {}}', encoding="utf-8")
    raw_dir = data_root / "raw" / "2026" / "12" / ext
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_file = raw_dir / "att_file.pdf"
    raw_file.write_bytes(b"%PDF fake")
    with Session() as s:
        a = s.get(Attachment, f"att_{pk}")
        a.storage_path = str(raw_file)
        s.commit()


def test_cleanup_single_approval_keeps_others(tmp_path):
    data_root = tmp_path / "data"
    Session = get_session_factory(data_root / "database" / "auditor.db")
    _make_approval_graph(Session, data_root, "app_a", "202612290001", "run_1", "wecom_win_live")
    _make_approval_graph(Session, data_root, "app_b", "202612290002", "run_1", "wecom_win_live")

    # 模拟 run_1 的 fetch_jobs 留档目录（关联两个单据）
    fj = data_root / "mac_bridge" / "fetch_jobs" / "winfetch_1"
    (fj / "shots").mkdir(parents=True)
    (fj / "shots" / "202612290001_part_01.png").write_bytes(b"png1")
    (fj / "shots" / "202612290002_part_01.png").write_bytes(b"png2")
    (fj / "status.json").write_text('{"run_id":"run_1","running":false}', encoding="utf-8")

    plan = preview_cleanup(Session, data_root, approval_ids=["app_a"])
    assert plan["counts"]["approvals"] == 1
    assert plan["counts"]["audit_results"] == 1
    assert plan["counts"]["task_runs"] == 0  # run_1 还有 app_b 引用，不删 run 壳
    assert plan["fs"]["total_bytes"] > 0

    res = execute_cleanup(Session, data_root, approval_ids=["app_a"])
    assert res["ok"] and res["deleted_approvals"] == 1

    with Session() as s:
        assert s.get(Approval, "app_a") is None
        assert s.get(Approval, "app_b") is not None
        assert s.get(TaskRun, "run_1") is not None
        assert s.query(AuditResult).filter_by(approval_id="app_a").count() == 0
        assert s.query(AuditResult).filter_by(approval_id="app_b").count() == 1
        assert s.query(AuditEvidence).filter_by(id="ev_app_a").count() == 0
        assert s.query(ReviewHistory).filter_by(approval_id="app_a").count() == 0

    # 数据库文件本身没有被删
    assert (data_root / "database" / "auditor.db").exists()
    # app_a 的文件被删，app_b 的文件保留
    assert not (data_root / "extracted" / "app_a").exists()
    assert not (data_root / "ai_reviews" / "app_a.json").exists()
    assert not (data_root / "ai_full_parse" / "app_a.json").exists()
    assert not (data_root / "ai_full_parse" / "app_a_cross.json").exists()
    assert not (data_root / "compare_cache" / "fn_app_a.json").exists()
    # 未删除单据的新缓存和配置文件必须保留
    assert (data_root / "ai_full_parse" / "app_b.json").exists()
    assert (data_root / "compare_cache" / "fn_app_b.json").exists()
    assert (data_root / "schedule_config.json").exists()
    assert (data_root / "token_usage.json").exists()
    assert not (data_root / "raw" / "2026" / "12" / "202612290001").exists()
    assert (data_root / "extracted" / "app_b" / "fn" / "ir.json").exists()
    assert (data_root / "raw" / "2026" / "12" / "202612290002").exists()
    # fetch_jobs 中只删 app_a 的截图，保留 app_b 的
    assert not (fj / "shots" / "202612290001_part_01.png").exists()
    assert (fj / "shots" / "202612290002_part_01.png").exists()

    # 再把该批次剩下的 app_b 也删掉 -> 空批次 run_1 的记录与报告应一并清理
    rep = data_root / "reports" / "2026-12-29" / "run_1"
    rep.mkdir(parents=True)
    (rep / "approval_audit.xlsx").write_bytes(b"xlsx")
    res2 = execute_cleanup(Session, data_root, approval_ids=["app_b"])
    assert res2["deleted_runs"] == 1
    assert not rep.exists()
    assert (data_root / "database" / "auditor.db").exists()


def test_cleanup_also_removes_preexisting_orphan_runs_and_ai_cache(tmp_path):
    """清理单据时，顺带清掉历史遗留的空批次壳记录、孤儿 task_steps、以及清理期间写入的孤儿 AI 缓存 JSON。"""
    data_root = tmp_path / "data"
    Session = get_session_factory(data_root / "database" / "auditor.db")
    # 建两个历史空批次（没有任何审批单引用）
    with Session() as s:
        s.add(TaskRun(run_id="run_old_empty_1", started_at="2026-12-29T08:00:00+08:00", status="COMPLETED", source_adapter="wecom_win_live"))
        s.add(TaskRun(run_id="run_old_empty_2", started_at="2026-12-29T09:00:00+08:00", status="COMPLETED", source_adapter="mock_wecom"))
        s.add(TaskStep(run_id="run_old_empty_1", approval_id="", step_name="CONNECT", status="OK"))
        s.add(SystemEvent(event_id="ev_old_1", run_id="run_old_empty_1", event_type="RPA", message="x"))
        s.commit()
    rep = data_root / "reports" / "2026-12-29" / "run_old_empty_1"
    rep.mkdir(parents=True)
    (rep / "approval_audit.xlsx").write_bytes(b"xlsx")

    _make_approval_graph(Session, data_root, "app_keep", "K001", "run_k", "wecom_win_live")
    _make_approval_graph(Session, data_root, "app_del", "D001", "run_d", "wecom_win_live")

    execute_cleanup(Session, data_root, approval_ids=["app_del"])

    with Session() as s:
        assert s.get(TaskRun, "run_old_empty_1") is None
        assert s.get(TaskRun, "run_old_empty_2") is None
        assert s.get(SystemEvent, "ev_old_1") is None
        assert s.get(Approval, "app_keep") is not None  # 未选中的单据保留
    assert not (data_root / "reports" / "2026-12-29" / "run_old_empty_1").exists()

    # 模拟清理后后台又写入了一个已删单据的孤儿 AI JSON
    orphan_json = data_root / "ai_reviews" / "app_deleted_later.json"
    orphan_json.write_text('{"summary":"ghost"}', encoding="utf-8")
    execute_cleanup(Session, data_root, approval_ids=[])
    assert not orphan_json.exists()


def test_cleanup_by_run_deletes_orphaned_batch(tmp_path):
    data_root = tmp_path / "data"
    Session = get_session_factory(data_root / "database" / "auditor.db")
    _make_approval_graph(Session, data_root, "app_m1", "BX-1", "run_mock", "mock_wecom")
    _make_approval_graph(Session, data_root, "app_m2", "BX-2", "run_mock", "mock_wecom")
    rep = data_root / "reports" / "2026-12-29" / "run_mock"
    rep.mkdir(parents=True)
    (rep / "approval_audit.xlsx").write_bytes(b"xlsx")

    plan = preview_cleanup(Session, data_root, run_ids=["run_mock"])
    assert plan["counts"]["approvals"] == 2 and plan["counts"]["task_runs"] == 1

    execute_cleanup(Session, data_root, run_ids=["run_mock"])
    with Session() as s:
        assert s.get(TaskRun, "run_mock") is None
        assert s.query(Approval).count() == 0
        assert s.query(SystemEvent).count() == 0
    assert not rep.exists()
    assert (data_root / "database" / "auditor.db").exists()
