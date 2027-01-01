"""定时自动抓取调度器：支持每天定点、间隔循环、每周指定星期执行真实只读抓取。

配置持久化在当前数据目录的 schedule_config.json 中（迁移数据目录时跟随数据目录）。
调度循环内嵌在本地服务进程中，无需打开浏览器也会按设定时间触发。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "mode": "daily",          # daily | interval | weekly
    "times": ["09:00"],       # 每天/每周执行的 HH:MM 列表
    "interval_minutes": 60,   # interval 模式间隔分钟数（最小 10 分钟，防止频繁打扰企微）
    "weekdays": [0, 1, 2, 3, 4],  # weekly 模式：0=周一 ... 6=周日
    "max_cards": 10,          # 单次最多抓取审批数（1~50）
    "scope": "pending_only",  # 抓取范围：pending_only 仅新待审 | history_done 历史已处理 | all_status 不限状态
    "retry_minutes": 2,       # 遇到正在执行其他抓取时顺延重试分钟数
}


def _validate_time_str(value: str) -> str:
    s = str(value or "").strip()
    parts = s.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"时间格式不正确：{s}（应为 HH:MM，如 09:30）")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"时间超出有效范围：{s}")
    return f"{hh:02d}:{mm:02d}"


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if raw:
        cfg.update({k: v for k, v in raw.items() if k in DEFAULT_CONFIG or k in ("last_run", "history")})
    mode = str(cfg.get("mode") or "daily")
    if mode not in ("daily", "interval", "weekly"):
        raise ValueError("执行周期模式仅支持 daily / interval / weekly")
    cfg["mode"] = mode
    cfg["enabled"] = bool(cfg.get("enabled", False))

    raw_times = cfg.get("times")
    if raw_times is None:
        raw_times = ["09:00"]
    if isinstance(raw_times, str):
        raw_times = [x.strip() for x in raw_times.replace("，", ",").split(",") if x.strip()]
    times = sorted({_validate_time_str(t) for t in raw_times})
    if mode in ("daily", "weekly"):
        if not times:
            raise ValueError("请至少填写一个执行时间点（如 09:00）")
        if len(times) > 24:
            raise ValueError("每天执行时间点最多 24 个")
    cfg["times"] = times

    interval = int(cfg.get("interval_minutes", 60) or 60)
    if interval < 10 or interval > 1440:
        raise ValueError("间隔执行分钟数需在 10 ~ 1440 分钟之间（间隔小于 10 分钟容易频繁操作企业微信）")
    cfg["interval_minutes"] = interval

    wd_raw = cfg.get("weekdays") or []
    weekdays = sorted({int(x) for x in wd_raw if str(x).lstrip("-").isdigit() and 0 <= int(x) <= 6})
    if mode == "weekly" and not weekdays:
        raise ValueError("每周模式请至少选择一个星期几")
    cfg["weekdays"] = weekdays

    mc = int(cfg.get("max_cards", 10) or 10)
    if mc < 1 or mc > 50:
        raise ValueError("单次最多抓取单据数需在 1 ~ 50 张之间")
    cfg["max_cards"] = mc
    sc = str(cfg.get("scope") or "pending_only")
    if sc not in ("pending_only", "history_done", "all_status"):
        sc = "pending_only"
    cfg["scope"] = sc
    cfg["retry_minutes"] = max(1, min(int(cfg.get("retry_minutes", 2) or 2), 30))

    history = cfg.get("history") or []
    cfg["history"] = list(history)[-30:]
    return cfg


def compute_next_run_at(cfg: dict[str, Any], now: datetime | None = None) -> datetime | None:
    """计算下一次计划执行时刻（不计算因运行中冲突顺延的临时时刻）。"""
    if not cfg.get("enabled"):
        return None
    now = now or datetime.now()
    mode = cfg.get("mode", "daily")
    if mode == "interval":
        mins = max(10, int(cfg.get("interval_minutes", 60) or 60))
        # 以当天 00:00 为基准的整点对齐间隔（例如 30 分钟 -> 08:00, 08:30...；90 分钟 -> 00:00, 01:30...）
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        elapsed_min = (now - midnight).total_seconds() / 60.0
        slots = int(elapsed_min // mins) + 1
        nxt = midnight + timedelta(minutes=slots * mins)
        if nxt <= now:
            nxt += timedelta(minutes=mins)
        return nxt

    times = cfg.get("times") or ["09:00"]
    for day_offset in range(0, 8):
        day = (now + timedelta(days=day_offset)).date()
        if mode == "weekly" and day.weekday() not in (cfg.get("weekdays") or []):
            continue
        for t in times:
            hh, mm = map(int, t.split(":"))
            cand = datetime(day.year, day.month, day.day, hh, mm, 0)
            if cand > now:
                return cand
    return None


def describe_schedule(cfg: dict[str, Any]) -> str:
    if not cfg.get("enabled"):
        return "未开启定时抓取"
    mode = cfg.get("mode", "daily")
    if mode == "interval":
        m = int(cfg.get("interval_minutes", 60))
        if m % 60 == 0:
            return f"每隔 {m // 60} 小时执行一次"
        return f"每隔 {m} 分钟执行一次"
    tstr = "、".join(cfg.get("times") or [])
    if mode == "weekly":
        days = "、".join(WEEKDAY_NAMES[d] for d in (cfg.get("weekdays") or []))
        return f"每{days} {tstr}"
    return f"每天 {tstr}"


class ScheduleStore:
    """轻量 JSON 配置存储，写临时文件后原子替换，带锁保证线程安全。"""

    def __init__(self, root_dir: Path | Callable[[], Path]):
        self._root_dir = root_dir
        self._lock = threading.RLock()
        self._cache: dict[str, Any] | None = None
        self._cache_path: Path | None = None

    def path(self) -> Path:
        base = self._root_dir() if callable(self._root_dir) else self._root_dir
        return Path(base) / "schedule_config.json"

    def load(self) -> dict[str, Any]:
        with self._lock:
            p = self.path()
            if self._cache is not None and self._cache_path == p:
                return json.loads(json.dumps(self._cache, ensure_ascii=False))
            if p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    data = normalize_config(data)
                    self._cache = data
                    self._cache_path = p
                    return json.loads(json.dumps(data, ensure_ascii=False))
                except Exception:
                    pass
            data = normalize_config({})
            self._cache = data
            self._cache_path = p
            return json.loads(json.dumps(data, ensure_ascii=False))

    def save(self, data: dict[str, Any]) -> dict[str, Any]:
        clean = normalize_config(data)
        with self._lock:
            p = self.path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(p)
            self._cache = clean
            self._cache_path = p
        return json.loads(json.dumps(clean, ensure_ascii=False))


class AutoFetchScheduler:
    """后台定时调度器：负责到点触发抓取、跟踪子任务状态、刷新 AI 复核和记录执行历史。"""

    def __init__(
        self,
        store: ScheduleStore,
        trigger_fetch: Callable[..., dict[str, Any]],
        check_busy: Callable[[], str],
        check_wecom_ready: Callable[[], tuple[bool, str]],
        on_fetch_done: Callable[[str], None] | None = None,
        poll_interval_sec: float = 5.0,
    ):
        self.store = store
        self.trigger_fetch = trigger_fetch
        self.check_busy = check_busy
        self.check_wecom_ready = check_wecom_ready
        self.on_fetch_done = on_fetch_done
        self.on_outcome: Callable[[dict[str, Any]], None] | None = None
        self.poll_interval_sec = poll_interval_sec
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_job_id = ""
        self._active_run_id = ""
        self._active_started_ts = 0.0
        self._next_due_override: float | None = None  # 运行中顺延重试的临时时间戳
        self._last_slot_key = ""
        self._tick_lock = threading.Lock()
        self._external_job_id = ""
        self._last_managed_jobs: set[str] = set()
        self.on_external_job_done: Callable[[dict[str, Any]], None] | None = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="auto-fetch-scheduler")
        self._thread.start()

    def stop(self):
        self._stop.set()

    def update_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        cur = self.store.load()
        for k in DEFAULT_CONFIG:
            if k in body:
                cur[k] = body[k]
        clean = self.store.save(cur)
        # 修改计划后清空顺延计时，按新计划重新计算
        self._next_due_override = None
        self._last_slot_key = ""
        return self.view()

    def trigger_now(self) -> dict[str, Any]:
        """手动立即执行一次定时抓取（不改变原有计划时间）。"""
        cfg = self.store.load()
        return self._attempt_run(cfg, source="manual_now")

    def view(self) -> dict[str, Any]:
        cfg = self.store.load()
        nxt = compute_next_run_at(cfg)
        if self._next_due_override and (nxt is None or self._next_due_override < nxt.timestamp()):
            from datetime import datetime as _dt
            nxt = _dt.fromtimestamp(self._next_due_override)
        return {
            "config": cfg,
            "summary": describe_schedule(cfg),
            "next_run_at": nxt.strftime("%Y-%m-%d %H:%M:%S") if nxt else "",
            "next_run_in_sec": max(0, int(nxt.timestamp() - time.time())) if nxt else None,
            "running_job": self._active_job_id,
            "history": list(cfg.get("history") or [])[-15:][::-1],
            "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _loop(self):
        while not self._stop.wait(self.poll_interval_sec):
            try:
                self._tick()
            except Exception:
                # 调度线程绝不因单次异常退出
                continue

    def _slot_key(self, cfg: dict[str, Any], now: datetime) -> str:
        mode = cfg.get("mode", "daily")
        if mode == "interval":
            mins = max(10, int(cfg.get("interval_minutes", 60)))
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            slot = int(((now - midnight).total_seconds() / 60.0) // mins)
            return f"interval:{now.date().isoformat()}:{slot}"
        return f"{mode}:{now.strftime('%Y-%m-%d %H:%M')}"

    def _tick(self):
        with self._tick_lock:
            self._poll_active_job()
            self._watch_external_job()

            cfg = self.store.load()
            if not cfg.get("enabled"):
                return
            if self._active_job_id:
                return

            now = datetime.now()
            # 顺延重试计时优先
            if self._next_due_override is not None:
                if time.time() < self._next_due_override:
                    return
                self._next_due_override = None
                self._attempt_run(cfg, source="auto", is_retry=True)
                return

            # 定点类模式：到点（分钟精度匹配，且该分钟尚未触发过）执行；服务刚启动时若当前时刻已过则等下一计划点，不盲目补跑
            mode = cfg.get("mode", "daily")
            if mode in ("daily", "weekly"):
                cur_hm = now.strftime("%H:%M")
                if cur_hm in (cfg.get("times") or []):
                    if mode == "weekly" and now.weekday() not in (cfg.get("weekdays") or []):
                        return
                    slot_key = self._slot_key(cfg, now)
                    if slot_key == self._last_slot_key:
                        return
                    self._last_slot_key = slot_key
                    self._attempt_run(cfg, source="auto")
            else:
                # 间隔模式：以跨重启持久化的「上次执行时间」为准，避免重启后立刻无意义重跑
                last_ts = float((cfg.get("last_run") or {}).get("started_ts") or 0)
                interval_sec = int(cfg.get("interval_minutes", 60)) * 60
                # 如果从未执行过，记录启动时间，到第一个间隔后再执行（避免用户刚开启就连环抓）
                if not last_ts:
                    started_ts = time.time()
                    cfg["last_run"] = {"started_ts": started_ts}
                    self.store.save(cfg)
                    return
                if time.time() - last_ts >= interval_sec:
                    self._attempt_run(cfg, source="auto")

    def _attempt_run(self, cfg: dict[str, Any], source: str, is_retry: bool = False) -> dict[str, Any]:
        # 1) 企业微信进程检查
        ok_wx, msg_wx = self.check_wecom_ready()
        if not ok_wx:
            msg = f"企业微信未运行或未登录（{msg_wx}），本次跳过"
            res = self._record_skip(cfg, msg)
            self._emit_outcome({"status_kind": "skipped", "skip_note": msg, "trigger": "scheduled"})
            return res

        # 2) 并发冲突检查：已有抓取/批次正在跑则顺延 retry_minutes 后重试
        busy_reason = self.check_busy()
        if busy_reason:
            if is_retry:
                self._next_due_override = None
                return self._record_skip(cfg, f"顺延重试后仍有任务在执行（{busy_reason}），本次跳过")
            self._next_due_override = time.time() + max(1, int(cfg.get("retry_minutes", 2))) * 60
            self._record_history(cfg, "DEFERRED", f"{busy_reason}，将于 {cfg.get('retry_minutes', 2)} 分钟后自动重试", save=True)
            return {"started": False, "deferred": True, "message": busy_reason}

        try:
            trig_val = "scheduled_fetch" if source == "auto" else "scheduled_manual"
            try:
                res = self.trigger_fetch(int(cfg.get("max_cards", 10)), trig_val, scope=str(cfg.get("scope") or "pending_only"))
            except TypeError:
                # 兼容测试桩只接收 (max_cards, trigger) 两个位置参数的回调
                res = self.trigger_fetch(int(cfg.get("max_cards", 10)), trig_val)
            job_id = str(res.get("job_id") or "")
            if job_id:
                self._last_managed_jobs.add(job_id)
            run_id = str(res.get("run_id") or "")
            if res.get("status") == "RUNNING" and job_id:
                self._active_job_id = job_id
                self._active_run_id = run_id
                self._active_started_ts = time.time()
                self._record_history(cfg, "RUNNING", f"已开始定时抓取（任务 {job_id}）", job_id=job_id, run_id=run_id, started_ts=self._active_started_ts, save=True)
                return {"started": True, "job_id": job_id, "run_id": run_id}
            if not job_id:
                msg = res.get("message") or "抓取任务启动后立即结束"
                self._record_history(cfg, "OK", msg, started_ts=time.time(), finished_ts=time.time(), save=True)
                return {"started": False, "message": msg}
            self._active_job_id = job_id
            self._active_run_id = run_id
            self._active_started_ts = time.time()
            return {"started": True, "job_id": job_id, "run_id": run_id}
        except Exception as exc:
            msg = f"启动定时抓取失败：{exc}"
            self._record_history(cfg, "ERROR", msg, started_ts=time.time(), finished_ts=time.time(), save=True)
            self._emit_outcome({"status_kind": "failed", "error_message": msg, "trigger": "scheduled"})
            return {"started": False, "message": msg}

    def _emit_outcome(self, info: dict[str, Any]):
        if self.on_outcome is not None:
            try:
                self.on_outcome(info)
            except Exception:
                pass

    def _record_skip(self, cfg: dict[str, Any], msg: str) -> dict[str, Any]:
        self._record_history(cfg, "SKIPPED", msg, started_ts=time.time(), finished_ts=time.time(), save=True)
        return {"started": False, "skipped": True, "message": msg}

    def _record_history(self, cfg: dict[str, Any], status: str, message: str, job_id: str = "", run_id: str = "", started_ts: float | None = None, finished_ts: float | None = None, save: bool = False):
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rec = {
            "status": status,
            "message": message,
            "job_id": job_id,
            "run_id": run_id,
            "time": now_s,
            "started_ts": started_ts or time.time(),
            "finished_ts": finished_ts or 0,
        }
        latest = self.store.load()
        hist = list(latest.get("history") or [])
        # 若存在同 job_id 的 RUNNING 记录则原地更新
        replaced = False
        if job_id:
            for i in range(len(hist) - 1, -1, -1):
                if hist[i].get("job_id") == job_id:
                    rec["started_ts"] = hist[i].get("started_ts") or rec["started_ts"]
                    rec["time"] = hist[i].get("time") or rec["time"]
                    hist[i] = rec
                    replaced = True
                    break
        if not replaced:
            hist.append(rec)
        latest["history"] = hist[-30:]
        latest["last_run"] = {"started_ts": rec["started_ts"], "finished_ts": rec["finished_ts"], "status": status}
        self.store.save(latest)

    def _watch_external_job(self):
        """监听非调度器发起的抓取任务（如用户在网页手动点击开始抓取但随后关闭浏览器的情况）。"""
        if not self._external_job_id:
            status_provider = getattr(self, "status_provider", None)
            if status_provider is None:
                return
            try:
                st = status_provider("") or {}
            except Exception:
                return
            jid = str(st.get("job_id") or "")
            if jid and st.get("running") and jid not in self._last_managed_jobs and jid != (self._active_job_id or ""):
                self._external_job_id = jid
            return
        status_provider = getattr(self, "status_provider", None)
        if status_provider is None:
            return
        try:
            st = status_provider(self._external_job_id) or {}
        except Exception:
            return
        if st.get("running") or not st.get("done", False):
            return
        jid = self._external_job_id
        self._external_job_id = ""
        if jid not in self._last_managed_jobs and self.on_external_job_done is not None:
            try:
                self.on_external_job_done(st)
            except Exception:
                pass

    def _poll_active_job(self):
        if not self._active_job_id:
            return
        # 超时兜底：单轮抓取超过 30 分钟强制判定结束，避免卡死后续定时计划
        if time.time() - self._active_started_ts > 30 * 60:
            cfg = self.store.load()
            err_msg = "抓取超过 30 分钟未完成，已释放定时调度（请检查企业微信窗口是否有弹窗遮挡）"
            timeout_jid = self._active_job_id
            self._record_history(cfg, "ERROR", err_msg, job_id=self._active_job_id, run_id=self._active_run_id, finished_ts=time.time(), save=True)
            self._emit_outcome({"status_kind": "failed", "error_message": err_msg, "trigger": "scheduled", "run_id": self._active_run_id, "job_id": timeout_jid})
            self._active_job_id = ""
            self._active_run_id = ""
            return

        status_provider = getattr(self, "status_provider", None)
        if status_provider is None:
            # 超时仍未接入状态回调时不做操作
            return
        try:
            st = status_provider(self._active_job_id) or {}
        except Exception:
            return
        if st.get("running") or not st.get("done", False):
            return

        count = int(st.get("count") or 0)
        ok = bool(st.get("ok"))
        msg = str(st.get("message") or "")
        if ok:
            summary = f"完成：新采集 {count} 张" + (f" · {msg[:60]}" if count else "")
            st_code = "OK"
        else:
            summary = f"未完成：{msg[:120]}"
            st_code = "ERROR"
        cfg = self.store.load()
        self._record_history(cfg, st_code, summary, job_id=self._active_job_id, run_id=self._active_run_id or st.get("run_id", ""), finished_ts=time.time(), save=True)
        done_run_id = self._active_run_id or str(st.get("run_id") or "")
        done_job_id = self._active_job_id
        self._active_job_id = ""
        self._active_run_id = ""
        self._next_due_override = None
        self._emit_outcome({
            "status_kind": "done" if ok else "failed",
            "error_message": msg if not ok else "",
            "count": count,
            "message": msg,
            "run_id": done_run_id,
            "job_id": done_job_id or st.get("job_id") or "",
            "trigger": "scheduled",
        })
        if ok and self.on_fetch_done:
            try:
                self.on_fetch_done(done_run_id)
            except Exception:
                pass
