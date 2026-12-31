from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from app.scheduler import (
    AutoFetchScheduler,
    ScheduleStore,
    compute_next_run_at,
    describe_schedule,
    normalize_config,
)


def test_normalize_config_validation():
    c = normalize_config({"mode": "daily", "times": ["9:05", "18:30", "9:05"]})
    assert c["times"] == ["09:05", "18:30"]
    with pytest.raises(ValueError):
        normalize_config({"mode": "daily", "times": []})
    with pytest.raises(ValueError):
        normalize_config({"mode": "interval", "interval_minutes": 2})
    with pytest.raises(ValueError):
        normalize_config({"mode": "weekly", "weekdays": []})
    with pytest.raises(ValueError):
        normalize_config({"times": ["25:00"]})


def test_compute_next_run_at_daily_weekly_interval():
    # 周三 2026-12-30
    now = datetime(2026, 12, 30, 8, 50, 0)
    d = normalize_config({"enabled": True, "mode": "daily", "times": ["09:00", "18:00"]})
    assert compute_next_run_at(d, now) == datetime(2026, 12, 30, 9, 0, 0)

    now2 = datetime(2026, 12, 30, 9, 0, 0)  # 刚好到点（9:00:00 不重复），下一个应是 18:00
    assert compute_next_run_at(d, now2) == datetime(2026, 12, 30, 18, 0, 0)

    # 周五 2027-01-01 12:00，每周一、三 09:30 -> 下周一 2027-01-04 09:30
    now3 = datetime(2027, 1, 1, 12, 0, 0)
    w = normalize_config({"enabled": True, "mode": "weekly", "weekdays": [0, 2], "times": ["09:30"]})
    assert compute_next_run_at(w, now3) == datetime(2027, 1, 4, 9, 30, 0)

    # 间隔 30 分钟：08:20 -> 08:30
    iv = normalize_config({"enabled": True, "mode": "interval", "interval_minutes": 30})
    assert compute_next_run_at(iv, datetime(2026, 12, 30, 8, 20)) == datetime(2026, 12, 30, 8, 30)

    off = normalize_config({"enabled": False})
    assert compute_next_run_at(off, now) is None
    assert describe_schedule(d) == "每天 09:00、18:00"


def test_schedule_store_persists(tmp_path):
    store = ScheduleStore(tmp_path)
    saved = store.save({"enabled": True, "mode": "daily", "times": ["08:30", "12:00"], "max_cards": 8})
    assert saved["max_cards"] == 8
    # 新实例重新读取文件
    store2 = ScheduleStore(Path(tmp_path))
    loaded = store2.load()
    assert loaded["enabled"] is True
    assert loaded["times"] == ["08:30", "12:00"]


def _make_scheduler(tmp_path, wecom_ok=True, busy="", fetch_res=None):
    calls = []
    store = ScheduleStore(tmp_path)
    store.save({"enabled": True, "mode": "daily", "times": ["09:00"], "max_cards": 10})

    def fake_fetch(mc, trigger):
        calls.append((mc, trigger))
        return fetch_res or {"job_id": "job_test_1", "run_id": "run_test_1", "status": "STARTED"}

    sched = AutoFetchScheduler(
        store=store,
        trigger_fetch=fake_fetch,
        check_busy=lambda: busy,
        check_wecom_ready=lambda: (wecom_ok, "mock"),
        poll_interval_sec=999,
    )
    sched.status_provider = lambda job_id: {"running": False, "done": True, "ok": True, "count": 2, "message": "ok"}
    return sched, calls


def test_scheduler_skips_when_wecom_not_running(tmp_path):
    sched, calls = _make_scheduler(tmp_path, wecom_ok=False)
    res = sched.trigger_now()
    assert res["skipped"] is True
    assert calls == []
    hist = sched.view()["history"]
    assert hist[0]["status"] == "SKIPPED"


def test_scheduler_defers_and_completes(tmp_path):
    sched, calls = _make_scheduler(tmp_path, busy="已有一轮抓取正在执行")
    r1 = sched.trigger_now()
    assert r1["deferred"] is True
    assert sched._next_due_override is not None
    assert calls == []
    # 模拟顺延时间到达且忙碌解除后再跑一次
    sched.check_busy = lambda: ""
    sched._next_due_override = 0  # 过期
    sched._tick()
    assert calls == [(10, "scheduled_fetch")]
    # 模拟子任务完成后写入成功记录并触发 on_fetch_done
    done_ids = []
    sched.on_fetch_done = lambda rid: done_ids.append(rid)
    sched._poll_active_job()
    view = sched.view()
    assert view["running_job"] == ""
    assert view["history"][0]["status"] == "OK"
    assert "新采集 2 张" in view["history"][0]["message"]
    assert done_ids == ["run_test_1"]
