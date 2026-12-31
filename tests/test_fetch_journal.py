from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from adapters.wecom_win.live_collector import _FetchJournal
from app.server import _calc_duration_sec, _run_list_note
from persistence.db import SystemEvent, TaskRun, get_session_factory


def test_fetch_journal_records_full_lifecycle_in_one_task_run(tmp_path: Path):
    db_path = tmp_path / "database" / "auditor.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    journal = _FetchJournal(db_path, "run_fetch_test_001", "winfetch_test_001", 10)
    journal.start()
    journal.log("正在定位企业微信主窗口…")
    journal.log("正在定位企业微信主窗口…")  # 连续重复消息去重
    journal.log("已通过官方「待处理」列表打开审批详情（待办 5 张）")
    journal.update_stats(official_pending_total=5, seen_pending_count=5)
    journal.finish("COMPLETED", "本次没有新单据需要抓取，已结束。", "no_new")

    S = get_session_factory(db_path)
    with S() as s:
        runs = list(s.scalars(select(TaskRun)).all())
        assert len(runs) == 1
        run = runs[0]
        assert run.run_id == "run_fetch_test_001"
        assert run.status == "COMPLETED"
        assert run.trigger == "manual_fetch"
        assert run.started_at and run.ended_at
        assert run.error_message == ""
        summary = json.loads(run.summary_json)
        assert summary["outcome"] == "no_new"
        assert summary["official_pending_total"] == 5
        assert summary["result_note"].startswith("本次没有新单据")

        events = list(s.scalars(select(SystemEvent).where(SystemEvent.run_id == run.run_id)).all())
        types = [e.event_type for e in events]
        assert types == ["FETCH_START", "FETCH_PROGRESS", "FETCH_PROGRESS", "FETCH_DONE"]
        assert _run_list_note(run, summary, True) == "本次没有新单据需要抓取，已结束。"
        assert _calc_duration_sec(run.started_at, run.ended_at) is not None


def test_fetch_journal_failure_marks_error_and_note(tmp_path: Path):
    db_path = tmp_path / "database" / "auditor.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    journal = _FetchJournal(db_path, "run_fetch_test_002", "winfetch_test_002", 10)
    journal.start()
    journal.finish("FAILED", "检测到安全验证窗口，已停止", "error", level="ERROR", is_error=True)

    S = get_session_factory(db_path)
    with S() as s:
        run = s.get(TaskRun, "run_fetch_test_002")
        assert run.status == "FAILED"
        assert run.error_message.startswith("检测到安全验证窗口")
        summary = json.loads(run.summary_json)
        assert _run_list_note(run, summary, True).startswith("检测到安全验证窗口")
        assert _calc_duration_sec(run.started_at, "", "RUNNING") is not None  # 运行中时也能算已运行时长
