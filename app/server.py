from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from typing import Any

from sqlalchemy import func, or_, select

from core.config import PROJECT_ROOT, ensure_data_dirs
from core.platform_tools import (
    platform_name,
    resolve_pdftoppm_bin,
    resolve_tessdata_dir,
    resolve_tesseract_bin,
    valid_traineddata,
)
from orchestration.runner import BatchRunner, RunnerManager
from orchestration.state import runner_state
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
    SystemEvent,
    TaskRun,
    TaskStep,
    get_session_factory,
    utc_now,
)
from reporting.excel_report import generate_report
from samples.generator import build_sample_catalog

REVIEW_DECISIONS = {"确认异常", "误报/不适用", "信息不足", "补充说明"}
WEB_DIR = Path(__file__).resolve().parent / "web"
_FETCH_CLOSED_JOBS: set[str] = set()
_NOTIFIED_DONE_JOBS: set[str] = set()
_NOTIFY_LOCK = threading.Lock()
DEFAULT_NOTIFY_KEYS = {
    "enabled", "webhook_url", "channel", "on_scheduled", "on_manual",
    "only_when_issues", "notify_skipped", "mention_mobiles", "keyword",
}


def _notify_store():
    from app.notify import NotifyStore

    return NotifyStore(lambda: CTX.dirs["root"])


def _build_workbench_url() -> str:
    host = "127.0.0.1"
    try:
        host = CTX.cfg.get("server", {}).get("host", "127.0.0.1") or "127.0.0.1"
    except Exception:
        pass
    return f"http://{host}:8765/"


def _collect_run_amount_summary(run_id: str) -> tuple[list[dict], list[dict], int]:
    """汇总一轮新抓取单据的金额不一致、金额待核对明细。返回 (mismatches, reviews, total_new)。"""
    mismatches: list[dict] = []
    reviews: list[dict] = []
    if not run_id:
        return mismatches, reviews, 0
    with CTX.Session() as s:
        aps = list(s.scalars(select(Approval).where(Approval.run_id == run_id)).all())
        if not aps:
            return mismatches, reviews, 0
        pks = [a.id for a in aps]
        am_rs = list(s.scalars(select(AuditResult).where(AuditResult.approval_id.in_(pks), AuditResult.rule_id == "AMOUNT_MATCH")).all())
        am_map = {r.approval_id: r for r in am_rs}
    for a in aps:
        r = am_map.get(a.id)
        if not r:
            continue
        comp = json.loads(r.comparison_json or "{}")
        diff = comp.get("diff") or ""
        msg = r.message or ""
        # 差额写得更直白
        if diff and r.status == "MISMATCH":
            try:
                msg = f"少票 ¥{abs(float(diff)):.2f}" if float(diff) > 0 else f"超票据 ¥{abs(float(diff)):.2f}"
            except Exception:
                msg = f"差额 ¥{diff}"
        item = {"applicant": a.applicant or "", "amount": str(a.amount or "-"), "diff": (f"{abs(float(diff)):.2f}" if diff else ""), "msg": msg}
        if r.status == "MISMATCH" and r.review_decision != "误报/不适用":
            mismatches.append(item)
        elif r.status == "REVIEW":
            reviews.append(item)
    return mismatches, reviews, len(aps)


def _notify_push_result(run_id: str = "", trigger: str = "scheduled", status_kind: str = "done", error_message: str = "", skip_note: str = "") -> dict[str, Any]:
    """按推送设置组装摘要并发送 Webhook。返回 {sent, skipped_by_rule, message}。"""
    from app.notify import build_run_summary_message, send_webhook

    cfg = _notify_store().load()
    if not cfg.get("enabled") or (not cfg.get("webhook_url") and cfg.get("channel") != "wecom_aibot"):
        return {"sent": False, "skipped_by_rule": True, "message": "消息推送未开启或未配置 Webhook"}

    is_manual = trigger in ("manual_fetch",)
    if is_manual and not cfg.get("on_manual"):
        return {"sent": False, "skipped_by_rule": True, "message": "已设置手动抓取不推送"}
    if not is_manual and not cfg.get("on_scheduled"):
        return {"sent": False, "skipped_by_rule": True, "message": "已设置定时抓取不推送"}
    if status_kind == "skipped" and not cfg.get("notify_skipped"):
        return {"sent": False, "skipped_by_rule": True, "message": "已设置跳过时静默不推送"}

    mismatches, reviews, total_new = _collect_run_amount_summary(run_id) if run_id else ([], [], 0)
    if status_kind == "done" and cfg.get("only_when_issues") and total_new == 0 and not mismatches and not reviews:
        return {"sent": False, "skipped_by_rule": True, "message": "已设置「无新单/无异常时静默」，本轮跳过推送"}

    trigger_label = {"manual_fetch": "手动点击「开始抓取」", "scheduled_fetch": "定时自动抓取", "scheduled_manual": "定时任务「立即执行」"}.get(trigger, trigger or "定时自动抓取")
    from datetime import datetime as _dt
    info = {
        "status_kind": status_kind,
        "new_count": total_new,
        "amount_mismatches": mismatches,
        "amount_reviews": reviews,
        "error_message": error_message,
        "skip_note": skip_note,
        "trigger_label": trigger_label,
        "time": _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
        "workbench_url": _build_workbench_url(),
    }
    title, md, plain = build_run_summary_message(info)
    ok, detail = send_webhook(
        cfg["webhook_url"], cfg.get("channel", "auto"), title, md, plain, timeout=10,
        mention_mobiles=cfg.get("mention_mobiles", ""), keyword=cfg.get("keyword", "审批"),
    )
    _write_notify_status({"last_ok": ok, "last_detail": detail, "last_time": info["time"], "last_title": title})
    return {"sent": ok, "message": detail, "title": title}


def _write_notify_status(st: dict[str, Any]):
    try:
        p = CTX.dirs["root"] / "notify_status.json"
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def _read_notify_status() -> dict[str, Any]:
    try:
        p = CTX.dirs["root"] / "notify_status.json"
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _maybe_push_completed_fetch_job(st: dict[str, Any]):
    """一轮抓取子任务结束时的统一推送入口：按 job_id 去重，自动区分定时或手动来源。"""
    if not st or not (st.get("done") or not st.get("running")):
        return
    job_id = str(st.get("job_id") or "")
    run_id = str(st.get("run_id") or "")
    if not job_id:
        return
    with _NOTIFY_LOCK:
        if job_id in _NOTIFIED_DONE_JOBS:
            return
        _NOTIFIED_DONE_JOBS.add(job_id)
        # 防止长期运行内存集合无限增长
        if len(_NOTIFIED_DONE_JOBS) > 500:
            for old in list(_NOTIFIED_DONE_JOBS)[:200]:
                _NOTIFIED_DONE_JOBS.discard(old)

    # 查任务 trigger 以判断手动还是定时
    trigger = ""
    if run_id:
        try:
            with CTX.Session() as s:
                run_row = s.get(TaskRun, run_id)
                trigger = run_row.trigger if run_row else ""
        except Exception:
            pass
    if not trigger:
        trigger = "scheduled_fetch" if _is_scheduler_managed_job(job_id) else "manual_fetch"
    ok = bool(st.get("ok"))
    _notify_push_result(
        run_id=run_id,
        trigger=trigger,
        status_kind="done" if ok else "failed",
        error_message="" if ok else (st.get("message") or "抓取未完成"),
    )


def _is_scheduler_managed_job(job_id: str) -> bool:
    try:
        return bool(CTX and CTX.scheduler and getattr(CTX.scheduler, "_last_managed_jobs", None) and job_id in CTX.scheduler._last_managed_jobs)
    except Exception:
        return False


def _close_fetch_terminal_windows(job_id: str):
    """从终端外部关闭本次抓取窗口（已 exit 的 shell 直接关，不会留僵尸窗口或弹确认框）。"""
    if sys.platform != "darwin" or not job_id or job_id in _FETCH_CLOSED_JOBS:
        return
    _FETCH_CLOSED_JOBS.add(job_id)
    if len(_FETCH_CLOSED_JOBS) > 200:
        _FETCH_CLOSED_JOBS.clear()
        _FETCH_CLOSED_JOBS.add(job_id)
    script = (
        'tell application "Terminal"\n'
        "repeat with w in (every window)\n"
        "try\n"
        f'if name of w contains "{job_id}" then close w\n'
        "end try\n"
        "end repeat\n"
        "end tell\n"
    )
    try:
        subprocess.Popen(["/usr/bin/osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _close_stale_fetch_windows(exclude: str = ""):
    """清理历史遗留的 fetch_ 终端窗口（排除当前刚启动的任务）。"""
    if sys.platform != "darwin":
        return
    script = (
        'tell application "Terminal"\n'
        "repeat with w in (every window)\n"
        "try\n"
        f'set n to name of w\nif n contains "fetch_" and n does not contain "{exclude}" then\n'
        'if n contains ".command" or n contains "进程已完成" then close w\n'
        "end if\n"
        "end if\n"
        "end try\n"
        "end repeat\n"
        "end tell\n"
    )
    try:
        subprocess.Popen(["/usr/bin/osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


class AppContext:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.dirs = ensure_data_dirs(cfg)
        self.db_path = self.dirs["database"] / "auditor.db"
        self.Session = get_session_factory(self.db_path)
        try:
            from audit.invoice_registry import sync_all_invoice_numbers

            sync_all_invoice_numbers(self.Session)
        except Exception:
            pass
        self.manager = RunnerManager(cfg)
        self.catalog = build_sample_catalog(force=False)
        self.scheduler = None  # AutoFetchScheduler，在 serve() 中初始化并启动
        from app.compare import CompareManager

        self.compare = CompareManager(self.Session, self.dirs["root"] / "compare_cache", lambda: CTX.cfg)
        from audit.ai_full_parse import PureAIParser

        self.pure_ai = PureAIParser(self.Session, self.dirs["root"], self.compare, lambda: CTX.cfg)
        from app.token_usage import init_token_usage
        init_token_usage(self.dirs["root"] / "token_usage.json")

    def db_path_for_run_import(self, run_id: str) -> Path:
        return self.dirs["imports"] / run_id / "catalog.json"


CTX: AppContext | None = None


def _read_fetch_job_status_dict(job_id: str = "") -> dict:
    """直接读取抓取任务状态字典（不依赖 HTTP 请求上下文）。"""
    root = CTX.dirs["root"] / "mac_bridge" / "fetch_jobs"
    job_dir = None
    if job_id:
        cand = root / job_id
        if cand.is_dir():
            job_dir = cand
    else:
        dirs = [p for p in root.iterdir() if p.is_dir() and p.name.startswith(("fetch_", "winfetch_"))] if root.is_dir() else []
        if dirs:
            dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            job_dir = dirs[0]
    if job_dir is None or not (job_dir / "status.json").is_file():
        return {"running": False, "done": True, "ok": False, "message": ""}
    try:
        st = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        if st.get("running") and time.time() - float(st.get("updated_at", 0)) > (900 if sys.platform == "win32" else 360):
            st.update({"running": False, "done": True, "ok": False, "message": "抓取超时未完成"})
        return st
    except Exception:
        return {"running": True, "done": False, "message": "正在读取状态"}


def _scheduler_fetch_busy_reason() -> str:
    if CTX is None:
        return "本地服务未就绪"
    if CTX.manager.is_running():
        return "已有核验批次正在处理中"
    st = _read_fetch_job_status_dict()
    if st.get("running"):
        return "已有一轮抓取正在执行"
    return ""


def _scheduler_wecom_ready() -> tuple[bool, str]:
    try:
        if sys.platform == "win32":
            from adapters.wecom_win import win_bridge

            st = win_bridge.get_status()
            return bool(st.get("running")), ("已检测到企业微信进程" if st.get("running") else "未检测到 WXWork 进程")
        if sys.platform == "darwin":
            from adapters.wecom_mac import mac_bridge

            st = mac_bridge.get_status()
            return bool(st.get("running")), ("企业微信运行中" if st.get("running") else "企业微信未运行")
    except Exception as exc:
        return False, str(exc)
    return False, "当前平台不支持自动抓取"


def _scheduler_trigger_fetch(max_cards: int, trigger: str, scope: str | None = None) -> dict:
    proxy = Handler.__new__(Handler)
    if sys.platform == "win32":
        return proxy._start_win_fetch_job({"max_cards": max_cards, **({"scope": scope} if scope else {})}, trigger=trigger)
    return proxy._start_mac_fetch_job({"max_cards": max_cards}, trigger=trigger)


def _scheduler_on_fetch_done(run_id: str):
    """定时抓取完成后，不依赖浏览器打开，直接在服务端为本次新单据触发 AI 复核。"""
    if not run_id or CTX is None:
        return
    with CTX.Session() as s:
        ids = list(s.scalars(select(Approval.id).where(Approval.run_id == run_id)).all())
    for aid in ids:
        CTX.pure_ai.ensure_auto(aid)


def _scheduler_on_outcome(info: dict[str, Any]):
    """调度器结果回调：正常完成/失败也在这里直接推送（保证浏览器未打开时同样收到通知）。"""
    kind = info.get("status_kind", "")
    if kind == "skipped":
        _notify_push_result(trigger="scheduled_fetch", status_kind="skipped", skip_note=info.get("skip_note") or "")
    elif kind in ("done", "failed") and (info.get("job_id") or info.get("run_id")):
        job_id = info.get("job_id") or ""
        st = {
            "job_id": job_id,
            "run_id": info.get("run_id") or "",
            "done": True,
            "running": False,
            "ok": kind == "done",
            "message": info.get("error_message") or info.get("message") or "",
        }
        if not job_id and st["run_id"]:
            st["job_id"] = f"runjob_{st['run_id']}"
        _maybe_push_completed_fetch_job(st)
    elif kind == "failed":
        _notify_push_result(trigger="scheduled_fetch", status_kind="failed", error_message=info.get("error_message") or "")


def _on_any_fetch_done_for_notify(st: dict[str, Any]):
    _maybe_push_completed_fetch_job(st)


def _init_scheduler(cfg: dict) -> "AutoFetchScheduler":
    from app.scheduler import AutoFetchScheduler, ScheduleStore

    # 启动时把历史已结束的任务标记为已处理，避免服务重启后把很久以前的旧任务再推送一遍
    try:
        jobs_root = CTX.dirs["root"] / "mac_bridge" / "fetch_jobs"
        if jobs_root.is_dir():
            for d in jobs_root.iterdir():
                sf = d / "status.json"
                if d.is_dir() and sf.is_file():
                    try:
                        st_old = json.loads(sf.read_text(encoding="utf-8"))
                        if not st_old.get("running") or time.time() - float(st_old.get("updated_at", 0)) > 3600:
                            _NOTIFIED_DONE_JOBS.add(d.name)
                    except Exception:
                        pass
    except Exception:
        pass

    store = ScheduleStore(lambda: CTX.dirs["root"])
    sched = AutoFetchScheduler(
        store=store,
        trigger_fetch=_scheduler_trigger_fetch,
        check_busy=_scheduler_fetch_busy_reason,
        check_wecom_ready=_scheduler_wecom_ready,
        on_fetch_done=_scheduler_on_fetch_done,
        poll_interval_sec=5.0,
    )
    sched.status_provider = _read_fetch_job_status_dict
    sched.on_outcome = _scheduler_on_outcome
    sched.on_external_job_done = _on_any_fetch_done_for_notify
    CTX.scheduler = sched
    sched.start()
    return sched


def _require_scheduler():
    if CTX is None or CTX.scheduler is None:
        raise RuntimeError("定时调度服务尚未初始化")
    return CTX.scheduler


def _row_dict(obj) -> dict:
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


def build_excel_preview(target: Path, max_rows: int = 300, max_cols: int = 30) -> dict:
    """读取 Excel 原表格结构（工作表、行列、合并单元格、日期格式化与公式值），用于网页表格预览。"""
    import datetime as _dt
    import openpyxl
    from openpyxl.utils import get_column_letter
    from openpyxl.utils.datetime import from_excel

    # 先用 data_only=True 取公式计算结果（若 Excel 保存时未缓存公式值则回退公式字符串）
    wb_val = openpyxl.load_workbook(str(target), data_only=True, read_only=False)
    wb_f = openpyxl.load_workbook(str(target), data_only=False, read_only=False)

    sheets_out = []
    for ws_f in wb_f.worksheets:
        ws_v = wb_val[ws_f.title]
        mr = min(ws_f.max_row or 0, max_rows)
        mc = min(ws_f.max_column or 0, max_cols)
        if mr <= 0 or mc <= 0:
            continue
        # 跳过完全为空的尾部行/列
        merges = []
        covered = set()
        for rng in ws_f.merged_cells.ranges:
            r1, c1, r2, c2 = rng.min_row, rng.min_col, rng.max_row, rng.max_col
            if r1 > mr or c1 > mc:
                continue
            r2 = min(r2, mr)
            c2 = min(c2, mc)
            merges.append({"r1": r1, "c1": c1, "r2": r2, "c2": c2})
            for rr in range(r1, r2 + 1):
                for cc in range(c1, c2 + 1):
                    if (rr, cc) != (r1, c1):
                        covered.add((rr, cc))

        grid: list[list[dict]] = []
        nonempty_rows: set[int] = set()
        nonempty_cols: set[int] = set()
        for r in range(1, mr + 1):
            row_items = []
            for c in range(1, mc + 1):
                val = ws_v.cell(r, c).value
                fval = ws_f.cell(r, c).value
                if val is None and isinstance(fval, str) and fval.startswith("="):
                    val = fval
                fmt = ws_f.cell(r, c).number_format or ""
                display = ""
                if val is not None:
                    if isinstance(val, (_dt.datetime, _dt.date)):
                        display = val.strftime("%Y-%m-%d")
                    elif isinstance(val, (int, float)) and any(k in fmt.lower() for k in ("yy", "mm", "dd")):
                        try:
                            display = from_excel(val).strftime("%Y-%m-%d")
                        except Exception:
                            display = str(val)
                    elif isinstance(val, float):
                        display = str(round(val, 4)).rstrip("0").rstrip(".") if "." in str(round(val, 4)) else str(int(val)) if val.is_integer() else str(val)
                        if "0.00" in fmt:
                            display = f"{val:,.2f}"
                    else:
                        display = str(val)
                if display.strip():
                    nonempty_rows.add(r)
                    nonempty_cols.add(c)
                row_items.append({"v": display, "covered": (r, c) in covered})

            # 合并区域的 colspan 写入左上角格
            for m in merges:
                if m["r1"] == r and m["c1"] <= mc:
                    row_items[m["c1"] - 1]["colspan"] = m["c2"] - m["c1"] + 1
                    row_items[m["c1"] - 1]["rowspan"] = m["r2"] - m["r1"] + 1
            grid.append(row_items)

        # 裁剪到实际非空的最大行/列（保留中间空行以保证表格对齐）
        eff_r = max(nonempty_rows) if nonempty_rows else 0
        eff_c = max(nonempty_cols) if nonempty_cols else 0
        grid = grid[:eff_r]
        for row in grid:
            del row[eff_c:]
        for m in merges:
            # 若合并单元格超出有效列数则收缩
            pass
        sheets_out.append({
            "title": ws_f.title,
            "row_count": eff_r,
            "col_count": eff_c,
            "headers": [get_column_letter(i + 1) for i in range(eff_c)],
            "rows": grid,
            "truncated": (ws_f.max_row or 0) > max_rows or (ws_f.max_column or 0) > max_cols,
        })
    return {"file_name": target.name, "sheets": sheets_out}


_IMG_SIZE_CACHE: dict[str, tuple[int, int] | None] = {}


def _enrich_evidence_img(ev: dict) -> dict:
    fp = ev.get("file_path", "")
    if fp and fp.lower().endswith((".png", ".jpg", ".jpeg")):
        if fp not in _IMG_SIZE_CACHE:
            try:
                from PIL import Image

                with Image.open(fp) as im:
                    _IMG_SIZE_CACHE[fp] = im.size
            except Exception:
                _IMG_SIZE_CACHE[fp] = None
        size = _IMG_SIZE_CACHE.get(fp)
        if size:
            ev = dict(ev)
            ev["image_width"], ev["image_height"] = size
    return ev


def _amount_brief(results) -> dict:
    """左侧列表用的金额核对摘要：状态 + 差额 + 申请/票据金额。"""
    am = next((r for r in results if r["rule_id"] == "AMOUNT_MATCH"), None) if results and isinstance(results[0], dict) else next((r for r in results if r.rule_id == "AMOUNT_MATCH"), None)
    if not am:
        return {"amount_status": "PENDING", "amount_diff": "", "amount_receipt_sum": ""}
    get = (lambda k: am.get(k)) if isinstance(am, dict) else (lambda k: getattr(am, k))
    try:
        comp = json.loads(get("comparison_json") or "{}")
    except Exception:
        comp = {}
    return {
        "amount_status": get("status"),
        "amount_diff": comp.get("diff", ""),
        "amount_form": comp.get("form_amount") or comp.get("budget_amount") or "",
        "amount_receipt_sum": comp.get("receipt_sum") or comp.get("quote_amount") or comp.get("payment_amount") or comp.get("list_total") or "",
        "amount_sheet_warning": bool(comp.get("sheet_warning") or comp.get("warning")),
        "amount_warning_text": (comp.get("sheet_warning") or {}).get("message", "") if isinstance(comp.get("sheet_warning"), dict) else "",
    }


def _receipt_items_from_fields(ex_fields, nodes, biz_doc_ids) -> list[dict]:
    """与 AmountMatchRule 相同的去重口径汇总票据明细，保证历史已审单据也能看到差额构成。"""
    from audit.normalize import fmt_money, parse_money

    node_map = {n.id: n for n in nodes}
    by_doc: dict[str, list] = {}
    inv_fields = []
    for f in ex_fields:
        if f.document_id not in biz_doc_ids:
            continue
        by_doc.setdefault(f.document_id, []).append(f)
        if f.field_name == "invoice_total":
            inv_fields.append(f)
    by_key = {}
    for f in inv_fields:
        dfs = by_doc.get(f.document_id, [])
        no_f = next((x for x in dfs if x.field_name == "invoice_no"), None)
        node = node_map.get(f.file_node_id)
        node_sha = node.sha256 if node and node.sha256 else ""
        key = no_f.normalized_value if no_f and no_f.normalized_value else (f"sha:{node_sha}" if node_sha else f"doc:{f.document_id}")
        val = parse_money(f.normalized_value)
        if val is not None and (key not in by_key or f.confidence > by_key[key][0].confidence):
            by_key[key] = (f, val)
    items = []
    for f, val in sorted(by_key.values(), key=lambda kv: kv[1], reverse=True):
        node = node_map.get(f.file_node_id)
        rel = node.relative_path if node else ""
        no_f = next((x for x in by_doc.get(f.document_id, []) if x.field_name == "invoice_no"), None)
        short_name = (rel.split("!/")[-1] if rel else "").replace("\\", "/").split("/")[-1] or f.document_id
        items.append({
            "name": short_name,
            "amount": fmt_money(val),
            "invoice_no": (no_f.normalized_value or "") if no_f else "",
            "file_node_id": f.file_node_id,
            "document_id": f.document_id,
        })
    return items


def collect_approval_detail(ctx: AppContext, approval_id: str) -> dict | None:
    with ctx.Session() as s:
        a = s.get(Approval, approval_id)
        if not a:
            return None
        fields = s.scalars(select(ApprovalField).where(ApprovalField.approval_id == approval_id)).all()
        flows = s.scalars(select(ApprovalFlow).where(ApprovalFlow.approval_id == approval_id).order_by(ApprovalFlow.node_index)).all()
        atts = s.scalars(select(Attachment).where(Attachment.approval_id == approval_id).order_by(Attachment.source_order)).all()
        nodes = s.scalars(select(FileNode).where(FileNode.approval_id == approval_id)).all()
        node_map = {n.id: n for n in nodes}
        docs = s.scalars(select(ExtractedDocument).where(ExtractedDocument.approval_id == approval_id)).all()
        ex_fields = s.scalars(select(ExtractedField).where(ExtractedField.approval_id == approval_id)).all()
        results = list(s.scalars(select(AuditResult).where(AuditResult.approval_id == approval_id)).all())
        order_rank = {"MISMATCH": 0, "MISSING": 1, "ERROR": 2, "REVIEW": 3, "PASS": 4, "NOT_APPLICABLE": 5}
        results.sort(key=lambda r: (order_rank.get(r.status, 9), r.review_decision != "", r.rule_id))
        rids = [r.id for r in results]
        evs = s.scalars(select(AuditEvidence).where(AuditEvidence.audit_result_id.in_(rids))).all() if rids else []
        ev_by_r = {}
        for e in evs:
            ev_by_r.setdefault(e.audit_result_id, []).append(_row_dict(e))
        out_results = []
        archive_doc_ids = {
            d.id for d in docs
            if (node_map[d.file_node_id].relative_path if d.file_node_id in node_map else "")
            and any(k in node_map[d.file_node_id].relative_path for k in ("官方导出审批单", "审批单详情", "审批单详情截图", "控件树原文"))
        }
        biz_doc_ids = {d.id for d in docs if d.id not in archive_doc_ids}
        for r in results:
            d = _row_dict(r)
            d["comparison"] = json.loads(r.comparison_json or "{}")
            d["evidence"] = [_enrich_evidence_img(e) for e in ev_by_r.get(r.id, [])]
            if r.rule_id == "AMOUNT_MATCH" and not d["comparison"].get("receipt_items"):
                d["comparison"]["receipt_items"] = _receipt_items_from_fields(ex_fields, nodes, biz_doc_ids)
            out_results.append(d)

        tree_sorted = sorted(nodes, key=lambda n: (n.root_attachment_id, n.depth, n.relative_path))
        node_rows = []
        for n in tree_sorted:
            nd = _row_dict(n)
            nd["doc_status"] = next((d.status for d in docs if d.file_node_id == n.id), "")
            node_rows.append(nd)

        return {
            "approval": {**_row_dict(a), "form_extra": json.loads(a.form_extra_json or "{}")},
            "fields": [_row_dict(f) for f in fields],
            "flow": [_row_dict(f) for f in flows],
            "attachments": [_row_dict(x) for x in atts],
            "file_tree": node_rows,
            "documents": [
                {
                    "id": d.id,
                    "file_node_id": d.file_node_id,
                    "parser_id": d.parser_id,
                    "status": d.status,
                    "page_count": d.page_count,
                    "ocr_used": d.ocr_used,
                    "full_text": d.full_text[:3000],
                    "ir_path": d.ir_path,
                }
                for d in docs
            ],
            "extracted_fields": [
                {
                    **_row_dict(f),
                    "file_label": node_map[f.file_node_id].relative_path if f.file_node_id in node_map else "",
                }
                for f in ex_fields
            ],
            "results": out_results,
        }


def _calc_duration_sec(started_at: str, ended_at: str, status: str = "") -> int | None:
    try:
        from datetime import datetime, timezone

        t1 = datetime.fromisoformat((started_at or "").replace("Z", "+00:00"))
        if ended_at:
            t2 = datetime.fromisoformat(ended_at.replace("Z", "+00:00"))
        elif status in ("RUNNING", "CREATED", "PROCESSING", "CONNECTING", "DISCOVERING"):
            t2 = datetime.now(t1.tzinfo or timezone.utc)
        else:
            return None
        return max(0, int((t2 - t1).total_seconds()))
    except Exception:
        return None


def _run_list_note(r: TaskRun, summary: dict, is_fetch: bool) -> str:
    if r.error_message and r.status in ("FAILED", "PARTIAL"):
        return r.error_message
    if is_fetch:
        outcome = summary.get("outcome", "")
        if outcome in ("no_new", "empty_pending") and summary.get("result_note"):
            return summary["result_note"]
        parts = []
        if summary.get("new_collected") is not None:
            parts.append(f"新采集 {summary['new_collected']} 张")
        if summary.get("official_pending_total"):
            parts.append(f"官方待办 {summary['official_pending_total']} 张")
        if summary.get("inactive_marked"):
            parts.append(f"归档完结旧单 {summary['inactive_marked']} 张")
        if summary.get("mismatch_or_missing_findings") is not None:
            parts.append(f"异常/缺失 {summary['mismatch_or_missing_findings']} · 待复核 {summary.get('review_findings', 0)}")
        if parts:
            return " · ".join(parts)
        if r.status in ("RUNNING", "CREATED", "PROCESSING", "CONNECTING", "DISCOVERING"):
            return "正在后台执行，点击查看实时过程"
        return summary.get("result_note") or "执行结束"
    if r.error_message:
        return r.error_message
    if summary.get("mismatch_or_missing_findings") is not None:
        return f"异常/缺失 {summary['mismatch_or_missing_findings']} · 待复核 {summary.get('review_findings', 0)}"
    return "执行中"


class Handler(BaseHTTPRequestHandler):
    server_version = "WeComAuditorMVP/1.0"

    def log_message(self, fmt, *args):
        # 仅打印错误与关键请求，避免刷屏。
        if args and isinstance(args[1], str) and args[1].startswith("4"):
            super().log_message(fmt, *args)

    def _send_json(self, data, status: int = 200):
        payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _send_file(self, path: Path, download_name: str | None = None, inline: bool = True, web_asset: bool = False, force_download: bool = False):
        if not path.exists() or not path.is_file():
            self._send_json({"error": "文件不存在"}, 404)
            return
        ext = path.suffix.lower()
        if web_asset:
            ctype = {
                ".html": "text/html; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".svg": "image/svg+xml",
            }.get(ext, mimetypes.guess_type(str(path))[0] or "application/octet-stream")
        else:
            ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            if ext in {".pdf", ".png", ".jpg", ".jpeg", ".txt", ".html"} and inline:
                if ext in {".html", ".txt"}:
                    ctype = "text/plain; charset=utf-8"
            else:
                ctype = ctype if ext == ".xlsx" else "application/octet-stream"
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if web_asset:
            self.send_header("Cache-Control", "no-store")
        if download_name or force_download:
            from urllib.parse import quote

            fname = quote(download_name or path.name)
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{fname}")
        else:
            self.send_header("Content-Disposition", "inline")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 260 * 1024 * 1024:
            raise ValueError("请求体过大（上限 260MB）")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def _query(self) -> dict:
        q = parse_qs(urlparse(self.path).query)
        return {k: v[0] for k, v in q.items()}

    def _allowed_file(self, raw_path: str) -> Path | None:
        if not raw_path:
            return None
        try:
            p = Path(raw_path).resolve()
        except Exception:
            return None
        allowed_root = Path(CTX.cfg["app"]["data_dir"]).resolve()
        if str(p).startswith(str(allowed_root) + os.sep) and p.is_file():
            return p
        return None

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            q = self._query()

            if path == "/":
                self._send_file(WEB_DIR / "index.html", web_asset=True)
            elif path == "/compare.html":
                self._send_file(WEB_DIR / "compare.html", web_asset=True)
            elif path.startswith("/static/"):
                name = path[len("/static/") :]
                target = (WEB_DIR / name).resolve()
                if str(target).startswith(str(WEB_DIR.resolve())) and target.is_file():
                    self._send_file(target, web_asset=True)
                else:
                    self._send_json({"error": "not found"}, 404)
            elif path == "/api/bootstrap":
                self._api_bootstrap()
            elif path == "/api/runs":
                self._api_runs()
            elif path.startswith("/api/runs/") and path.endswith("/execution"):
                run_id = path[len("/api/runs/") : -len("/execution")].strip("/")
                self._api_run_execution(run_id)
            elif path == "/api/overview":
                self._api_overview(q.get("run_id", ""))
            elif path == "/api/approvals":
                self._api_approvals(q)
            elif path == "/api/ai-assist/status":
                from audit.ai_assist import public_ai_status

                self._send_json(public_ai_status(CTX.cfg))
            elif path.startswith("/api/approvals/") and path.endswith("/ai-review"):
                aid = path[len("/api/approvals/") : -len("/ai-review")].strip("/")
                self._api_get_ai_review(aid)
            elif path.startswith("/api/approvals/") and path.endswith("/pure-ai"):
                aid = path[len("/api/approvals/") : -len("/pure-ai")].strip("/")
                self._send_json(CTX.pure_ai.get_status(aid))
            elif path.startswith("/api/approvals/"):
                self._api_approval_detail(path.rsplit("/", 1)[1])
            elif path == "/api/sim/list":
                self._api_sim_list(q)
            elif path.startswith("/api/sim/detail/"):
                self._api_sim_detail(path.rsplit("/", 1)[1])
            elif path == "/api/sim/download":
                self._api_sim_download(q.get("att_id", ""))
            elif path == "/api/mac-wecom/status":
                if sys.platform == "win32":
                    from adapters.wecom_win import win_bridge

                    self._send_json(win_bridge.get_status())
                else:
                    from adapters.wecom_mac import mac_bridge

                    self._send_json(mac_bridge.get_status())
            elif path == "/api/mac-wecom/fetch/status":
                self._api_mac_fetch_status(q.get("job_id", ""))
            elif path == "/api/cleanup/overview":
                from app.cleanup import list_cleanup_overview

                self._send_json(list_cleanup_overview(CTX.Session, CTX.dirs["root"]))
            elif path == "/api/data-dir":
                self._send_json({
                    "data_dir": str(CTX.cfg["app"]["data_dir"]),
                    "project_root": str(PROJECT_ROOT),
                })
            elif path == "/api/ai-settings":
                from app.ai_settings import get_ai_settings_view

                self._send_json(get_ai_settings_view(CTX.cfg))
            elif path == "/api/schedule":
                self._send_json(_require_scheduler().view())
            elif path == "/api/fetch-config":
                from app.fetch_config import load_fetch_config

                self._send_json({"config": load_fetch_config(CTX.cfg)})
            elif path == "/api/notify":
                from app.notify import CHANNEL_NAMES, mask_url

                cfg = _notify_store().load()
                out = dict(cfg)
                out["webhook_masked"] = mask_url(cfg.get("webhook_url", ""))
                out["last_status"] = _read_notify_status()
                out["channels"] = CHANNEL_NAMES
                self._send_json(out)
            elif path == "/api/notify/aibot-status":
                from app.wecom_aibot_push import get_aibot_status, get_qr_auth_status

                st = get_aibot_status(refresh_identity=False)
                self._send_json({**st, "qr": get_qr_auth_status()})
            elif path == "/api/notify/aibot-sessions":
                from app.wecom_aibot_push import list_recent_sessions

                ok_s, data_s = list_recent_sessions()
                self._send_json({"ok": ok_s, "sessions": data_s if ok_s else [], "message": "" if ok_s else str(data_s)})
            elif path == "/api/notify/aibot-qr.png":
                from app.wecom_aibot_push import read_qr_png_bytes

                png = read_qr_png_bytes()
                if not png:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
            elif path == "/api/compare/approvals":
                self._send_json({"approvals": CTX.compare.list_approvals()})
            elif path == "/api/compare/samples":
                self._send_json(CTX.compare.get_samples(q.get("approval_id", "")))
            elif path == "/api/compare/job":
                self._send_json(CTX.compare.job_status(q.get("job_id", "")))
            elif path == "/api/compare/image":
                p = self._allowed_file(q.get("path", ""))
                if p and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".tiff"):
                    ctype = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
                    data = p.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "max-age=3600")
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self._send_json({"error": "图片不存在或路径不在数据目录内"}, 404)
            elif path == "/api/report":
                self._api_report(q.get("run_id", ""), download=True, query=q)
            elif path == "/api/file":
                target = self._allowed_file(q.get("path", ""))
                if target:
                    self._send_file(target, force_download=q.get("download") == "1")
                else:
                    self._send_json({"error": "文件路径不在允许的本地数据目录内"}, 403)
            elif path == "/api/file/open-local":
                target = self._allowed_file(q.get("path", ""))
                if not target:
                    self._send_json({"error": "文件不存在或不在允许的本地数据目录内"}, 404)
                    return
                if sys.platform == "win32":
                    os.startfile(str(target))  # noqa: S606
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(target)])
                else:
                    subprocess.Popen(["xdg-open", str(target)])
                self._send_json({"ok": True})
            elif path == "/api/file/excel-html":
                target = self._allowed_file(q.get("path", ""))
                if not target:
                    self._send_json({"error": "文件不存在或不在允许的本地数据目录内"}, 404)
                    return
                self._send_json(build_excel_preview(target))
            else:
                self._send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, 500)

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            body = self._read_json()
            if path == "/api/run/start":
                interrupt_after = body.get("interrupt_after")
                run_id = CTX.manager.start_background(CTX.catalog, source_app="mock_wecom", interrupt_after=interrupt_after)
                self._send_json({"run_id": run_id, "status": "STARTED"})
            elif path == "/api/run/resume":
                run_id = body.get("run_id", "")
                self._api_resume(run_id)
            elif path == "/api/import/local":
                self._api_import_local(body)
            elif path.startswith("/api/approvals/") and path.endswith("/ai-review"):
                aid = path[len("/api/approvals/") : -len("/ai-review")].strip("/")
                self._api_post_ai_review(aid, body)
            elif path.startswith("/api/approvals/") and path.endswith("/pure-ai"):
                aid = path[len("/api/approvals/") : -len("/pure-ai")].strip("/")
                job_id = CTX.pure_ai.start(aid, force=bool(body.get("force", True)), skip_vision_cache=bool(body.get("skip_vision_cache", False)))
                self._send_json({"job_id": job_id, "started": True})
            elif path.startswith("/api/results/") and path.endswith("/review"):
                result_id = path[len("/api/results/") : -len("/review")].strip("/")
                self._api_review(result_id, body)
            elif path == "/api/mac-wecom/permission":
                if sys.platform != "darwin":
                    raise ValueError("系统权限授权仅适用于 macOS；Windows 截图 OCR 无需额外授权。")
                from adapters.wecom_mac import mac_bridge

                msg = mac_bridge.prompt_or_open_settings(body.get("kind", ""))
                self._send_json({"message": msg, "status": mac_bridge.get_status()})
            elif path == "/api/mac-wecom/capture-ocr":
                self._api_capture_wecom_ocr()
            elif path == "/api/mac-wecom/ocr-upload":
                self._api_upload_form_shot_ocr(body)
            elif path == "/api/mac-wecom/dump-ax":
                if sys.platform != "darwin":
                    raise ValueError("控件树导出（AX）为 macOS 专属能力，Windows 暂不支持。")
                from adapters.wecom_mac import mac_bridge

                info = mac_bridge.dump_ax_tree(CTX.cfg["app"]["data_dir"])
                self._send_json(info)
            elif path == "/api/mac-wecom/fetch":
                self._api_mac_fetch_start(body)
            elif path == "/api/cleanup/preview":
                from app.cleanup import preview_cleanup

                self._send_json(preview_cleanup(CTX.Session, CTX.dirs["root"], body.get("run_ids") or [], body.get("approval_ids") or []))
            elif path == "/api/cleanup/execute":
                if CTX.manager.is_running():
                    raise RuntimeError("当前有核验批次正在运行，请等待运行结束后再清理")
                from app.cleanup import execute_cleanup

                self._send_json(execute_cleanup(CTX.Session, CTX.dirs["root"], body.get("run_ids") or [], body.get("approval_ids") or []))
            elif path == "/api/data-dir":
                from app.data_dir import rebind_data_dir

                res = rebind_data_dir(CTX, str(body.get("data_dir") or ""), bool(body.get("migrate", True)))
                self._send_json(res)
            elif path == "/api/ai-settings":
                from app.ai_settings import save_ai_settings

                self._send_json(save_ai_settings(CTX.cfg, body or {}))
            elif path == "/api/ai-settings/test":
                from app.ai_settings import run_ai_connection_test

                self._send_json(run_ai_connection_test(body or {}))
            elif path == "/api/schedule":
                self._send_json(_require_scheduler().update_settings(body or {}))
            elif path == "/api/fetch-config":
                from app.fetch_config import save_fetch_config

                clean_fc = save_fetch_config(CTX.cfg, body or {})
                # 同步定时任务的默认 max_cards（若传了），保持两边默认一致；scope 只同步到定时任务配置
                sc_patch = {}
                if "max_cards" in (body or {}):
                    sc_patch["max_cards"] = clean_fc["max_cards"]
                if "scope" in (body or {}):
                    sc_patch["scope"] = clean_fc["scope"]
                if sc_patch:
                    try:
                        _require_scheduler().update_settings(sc_patch)
                    except Exception:
                        pass
                self._send_json({"ok": True, "config": clean_fc})
            elif path == "/api/schedule/run-now":
                self._send_json(_require_scheduler().trigger_now())
            elif path == "/api/notify":
                from app.notify import normalize_notify_config

                cur = _notify_store().load()
                merged = dict(cur)
                for k, v in (body or {}).items():
                    if k in DEFAULT_NOTIFY_KEYS:
                        merged[k] = v
                # 前端留空 webhook_url 表示保留原地址；若显式传 clear_url 或切换到智能机器人私聊模式则允许清空
                is_aibot = (body.get("channel") or cur.get("channel")) == "wecom_aibot"
                if body.get("webhook_url") == "" and (not body.get("clear_url")) and not is_aibot:
                    merged["webhook_url"] = cur.get("webhook_url", "")
                clean = normalize_notify_config(merged)
                _notify_store().save(clean)
                self._send_json({"ok": True, "enabled": clean["enabled"]})
            elif path == "/api/notify/aibot-qr-start":
                from app.wecom_aibot_push import start_qr_auth

                r = start_qr_auth()
                self._send_json(r)
            elif path == "/api/notify/aibot-qr-cancel":
                from app.wecom_aibot_push import cancel_qr_auth

                self._send_json({"ok": True, **cancel_qr_auth()})
            elif path == "/api/notify/test":
                from app.notify import build_run_summary_message, send_webhook

                cur = _notify_store().load()
                channel = str(body.get("channel") or cur.get("channel") or "auto")
                if channel == "wecom_aibot":
                    # 测试时优先用前端传入的 chat_id，未传则读已保存的 chat_id，都没有则发给授权人自己
                    url = str(body.get("webhook_url") or "").strip()
                else:
                    url = str(body.get("webhook_url") or "").strip() or cur.get("webhook_url", "")
                if not url and channel != "wecom_aibot":
                    raise ValueError("请先填写群机器人的 Webhook 地址再测试推送")
                from datetime import datetime as _dt
                title, md, plain = build_run_summary_message({
                    "status_kind": "done",
                    "new_count": 2,
                    "amount_mismatches": [{"applicant": "示例员工", "amount": "6157.99", "diff": "16.59"}],
                    "amount_reviews": [],
                    "trigger_label": "测试消息（这是一条预览，非真实新单）",
                    "time": _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "workbench_url": _build_workbench_url(),
                })
                m_mob = str(body.get("mention_mobiles") or cur.get("mention_mobiles") or "")
                ok, detail = send_webhook(
                    url, channel, "【测试】" + title, md, plain, timeout=12,
                    mention_mobiles=m_mob, keyword=cur.get("keyword", "审批"),
                )
                self._send_json({"ok": ok, "message": detail})
            elif path == "/api/compare/run":
                aid = str(body.get("approval_id") or "")
                keys = body.get("keys") or []
                force = bool(body.get("force", False))
                job_id = CTX.compare.start_job(aid, list(keys), force=force)
                self._send_json({"job_id": job_id, "started": True})
            elif path == "/api/compare/ground-truth":
                gt = CTX.compare.save_ground_truth(str(body.get("key") or ""), body.get("values") or {})
                self._send_json({"ok": True, "saved": gt.get(str(body.get("key") or ""))})
            else:
                self._send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, 400)

    # ---------------- GET handlers ----------------

    def _api_bootstrap(self):
        with CTX.Session() as s:
            latest = s.scalar(select(TaskRun).order_by(TaskRun.started_at.desc()).limit(1))
        poppler_bin = resolve_pdftoppm_bin(CTX.cfg)
        rapid_ok = True
        try:
            import rapidocr_onnxruntime  # noqa: F401
        except Exception:
            rapid_ok = False
        pdftoppm_ok = Path(poppler_bin).is_file() or shutil.which("pdftoppm") is not None
        plat = platform_name()
        if plat == "Windows":
            from adapters.wecom_win.win_bridge import is_wecom_installed

            wecom_installed = is_wecom_installed()
        else:
            wecom_installed = Path("/Applications/企业微信.app").exists()
        self._send_json(
            {
                "runner": runner_state.snapshot(),
                "latest_run_id": latest.run_id if latest else "",
                "mock_count": len(CTX.catalog),
                "doctor": {
                    "rapidocr_ok": rapid_ok,
                    "pdftoppm_ok": pdftoppm_ok,
                    "pdftoppm_bin": poppler_bin,
                    "data_dir": CTX.cfg["app"]["data_dir"],
                    "project_root": str(PROJECT_ROOT),
                    "platform": plat,
                    "wecom_pc_installed": wecom_installed,
                },
            }
        )

    def _api_runs(self):
        with CTX.Session() as s:
            runs = s.scalars(select(TaskRun).order_by(TaskRun.started_at.desc()).limit(100)).all()
            out = []
            for r in runs:
                summary = json.loads(r.summary_json or "{}")
                is_fetch = summary.get("execution_kind") == "fetch" or r.trigger in ("manual_fetch", "scheduled_fetch", "scheduled_manual")
                out.append(
                    {
                        "run_id": r.run_id,
                        "status": r.status,
                        "source_adapter": r.source_adapter,
                        "trigger": r.trigger,
                        "is_fetch": is_fetch,
                        "started_at": r.started_at,
                        "ended_at": r.ended_at,
                        "duration_sec": _calc_duration_sec(r.started_at, r.ended_at, r.status),
                        "error_message": r.error_message,
                        "summary": summary,
                        "note": _run_list_note(r, summary, is_fetch),
                        "has_report": bool(summary.get("report_path") and Path(str(summary.get("report_path"))).is_file()),
                        "resumable": (not is_fetch) and r.source_adapter not in ("wecom_win_live", "wecom_mac_live") and r.status not in ("COMPLETED", "RUNNING"),
                    }
                )
            self._send_json({"runs": out})

    def _api_run_execution(self, run_id: str):
        with CTX.Session() as s:
            run = s.get(TaskRun, run_id)
            if not run:
                self._send_json({"error": "执行记录不存在"}, 404)
                return
            summary = json.loads(run.summary_json or "{}")
            is_fetch = summary.get("execution_kind") == "fetch" or run.trigger in ("manual_fetch", "scheduled_fetch", "scheduled_manual")
            from sqlalchemy import literal_column

            events = list(s.scalars(select(SystemEvent).where(SystemEvent.run_id == run_id).order_by(literal_column("rowid"))).all())
            steps = list(s.scalars(select(TaskStep).where(TaskStep.run_id == run_id).order_by(TaskStep.started_at)).all())
            approvals = list(s.scalars(select(Approval).where(Approval.run_id == run_id).order_by(Approval.created_at)).all())
            pks = [a.id for a in approvals]
            amt_map = {}
            att_total: dict[str, int] = {}
            att_verified: dict[str, int] = {}
            if pks:
                for ar in s.scalars(select(AuditResult).where(AuditResult.approval_id.in_(pks), AuditResult.rule_id == "AMOUNT_MATCH")).all():
                    amt_map[ar.approval_id] = ar.status
                for att in s.scalars(select(Attachment).where(Attachment.approval_id.in_(pks))).all():
                    att_total[att.approval_id] = att_total.get(att.approval_id, 0) + 1
                    if att.download_status == "VERIFIED":
                        att_verified[att.approval_id] = att_verified.get(att.approval_id, 0) + 1
            self._send_json({
                "run": {
                    "run_id": run.run_id, "status": run.status, "source_adapter": run.source_adapter,
                    "trigger": run.trigger, "is_fetch": is_fetch, "started_at": run.started_at,
                    "ended_at": run.ended_at, "duration_sec": _calc_duration_sec(run.started_at, run.ended_at, run.status),
                    "error_message": run.error_message, "summary": summary,
                    "has_report": bool(summary.get("report_path") and Path(str(summary.get("report_path"))).is_file()),
                },
                "events": [
                    {"time": e.created_at, "level": e.level, "event_type": e.event_type, "message": e.message}
                    for e in events
                ],
                "steps": [
                    {
                        "step_name": st.step_name, "status": st.status, "started_at": st.started_at,
                        "ended_at": st.ended_at, "error_message": st.error_message,
                    }
                    for st in steps
                ],
                "items": [
                    {
                        "id": a.id, "external_approval_id": a.external_approval_id,
                        "approval_type": a.approval_type, "applicant": a.applicant,
                        "amount": a.amount, "status": a.status, "pipeline_status": a.pipeline_status,
                        "amount_status": amt_map.get(a.id, ""),
                        "att_total": att_total.get(a.id, 0), "att_verified": att_verified.get(a.id, 0),
                    }
                    for a in approvals
                ],
            })

    def _api_overview(self, run_id: str):
        with CTX.Session() as s:
            if not run_id:
                latest = s.scalar(select(TaskRun).order_by(TaskRun.started_at.desc()).limit(1))
                run_id = latest.run_id if latest else ""
            run = s.get(TaskRun, run_id) if run_id else None
            approvals = s.scalars(select(Approval).where(Approval.run_id == run_id)).all() if run_id else []
            pks = [a.id for a in approvals]
            results = s.scalars(select(AuditResult).where(AuditResult.approval_id.in_(pks))).all() if pks else []
            by_status = {}
            for r in results:
                by_status[r.status] = by_status.get(r.status, 0) + 1
            unresolved_review = sum(1 for r in results if r.status in {"REVIEW", "ERROR"} and r.review_decision != "误报/不适用")
            reviewed = sum(1 for r in results if r.review_decision)
            pipeline_counts = {}
            for a in approvals:
                pipeline_counts[a.pipeline_status] = pipeline_counts.get(a.pipeline_status, 0) + 1
            events = list(s.scalars(select(SystemEvent).where(SystemEvent.run_id == run_id).order_by(SystemEvent.created_at.desc()).limit(12)).all()) if run_id else []
            self._send_json(
                {
                    "run_id": run_id,
                    "run": _row_dict(run) if run else None,
                    "runner": runner_state.snapshot(),
                    "counts": {
                        "approvals": len(approvals),
                        "mismatch": by_status.get("MISMATCH", 0),
                        "missing": by_status.get("MISSING", 0),
                        "review": unresolved_review,
                        "pass": by_status.get("PASS", 0),
                        "not_applicable": by_status.get("NOT_APPLICABLE", 0),
                        "reviewed": reviewed,
                        "pipeline": pipeline_counts,
                    },
                    "events": [_row_dict(e) for e in events],
                }
            )

    def _api_approvals(self, q: dict):
        run_id = q.get("run_id", "")
        filt = q.get("filter", "all")
        search = q.get("q", "").strip().lower()
        pending_only = q.get("pending_only", "") == "1"
        done_only = q.get("done_only", "") == "1"
        with CTX.Session() as s:
            if not run_id:
                latest = s.scalar(select(TaskRun).order_by(TaskRun.started_at.desc()).limit(1))
                run_id = latest.run_id if latest else ""
            if pending_only:
                # 跨批次汇总所有仍处于「审批中」的真实审批单（只展示待办，排除已通过/已驳回）
                aps = list(
                    s.scalars(
                        select(Approval)
                        .where(Approval.source_app == "wecom_win_live", Approval.status == "审批中")
                        .order_by(Approval.external_approval_id.desc())
                    ).all()
                )
            elif done_only:
                # 跨批次汇总已完结（非「审批中」）的真实采集单据：同一审批编号若被多次抓取，只取最新更新的一条
                all_done = list(
                    s.scalars(
                        select(Approval)
                        .where(Approval.source_app == "wecom_win_live", Approval.status != "审批中")
                        .order_by(Approval.external_approval_id.desc(), Approval.updated_at.desc())
                        .limit(300)
                    ).all()
                )
                seen_done_ext: set[str] = set()
                aps = []
                for a_row in all_done:
                    if a_row.external_approval_id in seen_done_ext:
                        continue
                    seen_done_ext.add(a_row.external_approval_id)
                    aps.append(a_row)
                    if len(aps) >= 60:
                        break
            else:
                aps = list(s.scalars(select(Approval).where(Approval.run_id == run_id).order_by(Approval.external_approval_id)).all()) if run_id else []
            pks = [a.id for a in aps]
            results = list(s.scalars(select(AuditResult).where(AuditResult.approval_id.in_(pks))).all()) if pks else []
            atts = list(s.scalars(select(Attachment).where(Attachment.approval_id.in_(pks))).all()) if pks else []
            sub_rows = list(s.scalars(select(ApprovalField).where(ApprovalField.approval_id.in_(pks), ApprovalField.field_key.in_(("提交时间", "申请时间")))).all()) if pks else []
            submit_map = {}
            for f in sub_rows:
                if f.raw_value and f.approval_id not in submit_map:
                    submit_map[f.approval_id] = f.raw_value.strip()
            created_map = {a.id: (a.created_at or "") for a in aps}
            out = []
            for a in aps:
                if search and not any(search in x for x in (a.external_approval_id.lower(), a.applicant.lower(), a.department.lower())):
                    continue
                rs = [r for r in results if r.approval_id == a.id]
                ab = _amount_brief(rs)
                amount_status = ab.get("amount_status") or "PENDING"
                mm = sum(1 for r in rs if r.status in {"MISMATCH", "MISSING"} and r.review_decision != "误报/不适用")
                rv = sum(1 for r in rs if r.status in {"REVIEW", "ERROR"} and r.review_decision != "误报/不适用")
                sec = sum(1 for r in rs if r.rule_id == "FILE_SECURITY" and r.status in {"REVIEW", "MISMATCH"} and r.review_decision != "误报/不适用")
                inv_warns = [
                    r for r in rs
                    if r.rule_id == "DUPLICATE_VOUCHER" and r.status == "REVIEW" and "发票号码" in (r.message or "")
                    and r.review_decision != "误报/不适用"
                ]
                if filt == "exception" and amount_status not in ("MISMATCH", "REVIEW", "ERROR", "PENDING"):
                    continue
                if filt == "review" and not (rv > 0 or a.pipeline_status == "MANUAL_REVIEW"):
                    continue
                if filt == "clean" and not (mm == 0 and rv == 0 and a.pipeline_status == "AUDIT_DONE"):
                    continue
                if filt == "security" and sec == 0:
                    continue
                ab = _amount_brief(rs)
                amount_status = ab.get("amount_status")
                # 左侧列表标签口径统一跟随「金额核对」结果（与详情页金额卡片一致），
                # 缺票提醒、重复附件、要素复核等非金额提示不改变左侧颜色标签（详情卡片及展开项中展示）。
                if a.pipeline_status in ("PENDING", "DOWNLOADING", "DOWNLOAD_VERIFIED", "EXTRACTION_RUNNING", "DETAIL_CAPTURED") and amount_status not in ("PASS", "MISMATCH"):
                    code, label, reason = "gray", "解析中", "附件 OCR 解析中，解析完立即出金额结论"
                elif amount_status == "MISMATCH":
                    code, label = "red", "金额不一致"
                    d = ab.get("amount_diff") or ""
                    reason = f"金额差异（差额 ¥{d}）" if d else "申请金额与核对金额不一致"
                elif amount_status == "PASS":
                    code, label, reason = "green", "金额一致", "申请金额与核对金额一致"
                elif amount_status == "NOT_APPLICABLE":
                    code, label, reason = "yellow", "待确认", "金额不适用或待确认"
                else:
                    code, label, reason = "yellow", "待确认", "金额待核对"
                out.append(
                    {
                        "id": a.id,
                        "external_approval_id": a.external_approval_id,
                        "approval_type": a.approval_type,
                        "applicant": a.applicant,
                        "department": a.department,
                        "amount": a.amount,
                        "status": a.status,
                        "pipeline_status": a.pipeline_status,
                        "submit_time": submit_map.get(a.id, ""),
                        "exception_count": mm,
                        "review_count": rv,
                        "security_count": sec,
                        "invoice_warning": bool(inv_warns),
                        "invoice_warning_text": (inv_warns[0].message if inv_warns else ""),
                        "list_status": {"code": code, "label": label, "reason": reason},
                        **ab,
                        "attachment_count": sum(1 for x in atts if x.approval_id == a.id),
                    }
                )

            def _ts_key(item):
                raw = (item.get("submit_time") or "").replace("T", " ")
                m = re.search(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s+(\d{1,2}):(\d{2})", raw)
                if m:
                    return tuple(int(x) for x in m.groups())
                m2 = re.search(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", raw)
                if m2:
                    return tuple(int(x) for x in m2.groups()) + (0, 0)
                iso = (created_map.get(item["id"]) or "").replace("T", " ").replace("-", "/")
                m3 = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})", iso)
                return tuple(int(x) for x in m3.groups()) if m3 else (0, 0, 0, 0, 0)

            out.sort(key=_ts_key, reverse=True)
            # 触发「纯 AI 独立线」后台自动解析（不读代码结论；与代码核验并行互不干扰）
            # 不在 1 秒轮询接口里无条件重扫已完成的；仅对内存中尚未排队的触发入队检查（内部有指纹去重，极轻量）
            try:
                for x in out[:8]:
                    CTX.pure_ai.ensure_auto(x["id"])
            except Exception:
                pass
            self._send_json({"run_id": run_id, "approvals": out})

    def _collect_approval_detail(self, approval_id: str) -> dict | None:
        return collect_approval_detail(CTX, approval_id)

    def _api_approval_detail(self, approval_id: str):
        detail = self._collect_approval_detail(approval_id)
        if not detail:
            self._send_json({"error": "审批不存在"}, 404)
            return
        # 代码线由本地规则独立完成；打开详情时同时确保纯AI独立线自动解析，并在两边就绪后做交叉验证
        CTX.pure_ai.ensure_auto(approval_id)
        self._send_json(detail)

    def _ai_review_file(self, approval_id: str) -> Path:
        safe = re.sub(r"[^0-9A-Za-z_-]", "_", approval_id)[:80] or "unknown"
        ai_dir = CTX.dirs["root"] / "ai_reviews"
        ai_dir.mkdir(parents=True, exist_ok=True)
        return ai_dir / f"{safe}.json"

    def _api_get_ai_review(self, approval_id: str):
        from audit import ai_auto
        from audit.ai_assist import public_ai_status

        with CTX.Session() as s:
            if not s.get(Approval, approval_id):
                self._send_json({"error": "审批不存在"}, 404)
                return
        fp = self._ai_review_file(approval_id)
        saved = None
        if fp.is_file():
            try:
                saved = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                saved = None
        self._send_json({
            "saved": saved if saved and not saved.get("is_demo") else saved,
            "pending": ai_auto.is_pending(approval_id),
            "error": ai_auto.get_error(approval_id),
            "ai_config": public_ai_status(CTX.cfg),
        })

    def _api_post_ai_review(self, approval_id: str, body: dict):
        from audit import ai_auto
        from audit.ai_assist import build_demo_review, public_ai_status, request_ai_review

        detail = self._collect_approval_detail(approval_id)
        if not detail:
            self._send_json({"error": "审批不存在"}, 404)
            return
        if body.get("demo"):
            record = build_demo_review(detail)
        else:
            record = request_ai_review(detail, CTX.cfg)
            fp = self._ai_review_file(approval_id)
            tmp = fp.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(fp)
            if ai_auto.GLOBAL is not None:
                ai_auto.GLOBAL.clear_error(approval_id)
        self._send_json({"saved": record, "ai_config": public_ai_status(CTX.cfg)})

    def _api_sim_list(self, q: dict):
        page = max(1, int(q.get("page", "1")))
        size = max(1, int(q.get("size", "3")))
        search = q.get("q", "").strip().lower()
        items = sorted(CTX.catalog.values(), key=lambda x: x["approval_id"])
        if search:
            items = [x for x in items if search in (x["approval_id"] + x["applicant"] + x["approval_type"]).lower()]
        total = len(items)
        pages = max(1, (total + size - 1) // size)
        page = min(page, pages)
        chunk = items[(page - 1) * size : page * size]
        self._send_json({"page": page, "size": size, "total": total, "pages": pages, "items": [{k: v for k, v in x.items() if k != "attachments"} | {"attachment_count": len(x.get("attachments", []))} for x in chunk]})

    def _api_sim_detail(self, external_id: str):
        item = CTX.catalog.get(external_id)
        if not item:
            self._send_json({"error": "审批不存在"}, 404)
            return
        self._send_json(item)

    def _api_sim_download(self, att_id: str):
        for item in CTX.catalog.values():
            for a in item.get("attachments", []):
                if a["attachment_id"] == att_id:
                    self._send_file(Path(a["source_path"]), download_name=a["name"], inline=False)
                    return
        self._send_json({"error": "附件不存在"}, 404)

    def _api_report(self, run_id: str, download: bool = True, query: dict | None = None):
        query = query or {}
        pending_only = query.get("pending_only", "") == "1"
        done_only = query.get("done_only", "") == "1"
        scope_filter = query.get("scope_filter", "")
        # 工作台跨批次导出模式：只要前端传了 pending_only=1 或 done_only=1，就导出当前列表同口径的全部单据
        cross_batch = pending_only or done_only or bool(query.get("scope_filter"))
        if cross_batch:
            with CTX.Session() as s:
                if done_only:
                    all_rows = list(s.scalars(
                        select(Approval)
                        .where(Approval.source_app == "wecom_win_live", Approval.status != "审批中")
                        .order_by(Approval.external_approval_id.desc(), Approval.updated_at.desc())
                        .limit(600)
                    ).all())
                    seen, picked = set(), []
                    for a in all_rows:
                        if a.external_approval_id in seen:
                            continue
                        seen.add(a.external_approval_id)
                        picked.append(a)
                    aps = picked[:200]
                    scope_label = "工作台「已处理」跨批次汇总"
                else:
                    aps = list(s.scalars(
                        select(Approval)
                        .where(Approval.source_app == "wecom_win_live", Approval.status == "审批中")
                        .order_by(Approval.external_approval_id.desc())
                    ).all())
                    # 去重同一编号
                    seen, picked = set(), []
                    for a in sorted(aps, key=lambda x: x.updated_at or "", reverse=True):
                        if a.external_approval_id in seen:
                            continue
                        seen.add(a.external_approval_id)
                        picked.append(a)
                    aps = sorted(picked, key=lambda x: x.external_approval_id)
                    scope_label = "工作台「待处理」跨批次汇总"
                pks = [a.id for a in aps]
                if scope_filter == "exception" and pks:
                    am_rows = list(s.scalars(select(AuditResult).where(AuditResult.approval_id.in_(pks), AuditResult.rule_id == "AMOUNT_MATCH")).all())
                    ok_map = {r.approval_id for r in am_rows if r.status == "PASS"}
                    aps = [a for a in aps if a.id not in ok_map]
                    scope_label = "工作台「金额异常/待确认」跨批次汇总"
                approval_ids = [a.id for a in aps]
            tag = f"pending_{int(time.time())}" if not done_only else f"done_{int(time.time())}"
            info = generate_report(CTX.Session, tag, CTX.cfg, approval_ids=approval_ids, scope_label=scope_label)
            path = info["report_path"]
        else:
            with CTX.Session() as s:
                run = s.get(TaskRun, run_id)
                path = ""
                if run:
                    summary = json.loads(run.summary_json or "{}")
                    path = summary.get("report_path", "")
                if not path or not Path(path).exists():
                    info = generate_report(CTX.Session, run_id, CTX.cfg)
                    path = info["report_path"]
        fname = f"审批核验报告_{time.strftime('%Y%m%d_%H%M')}.xlsx" if cross_batch else f"{run_id}_approval_audit.xlsx"
        self._send_file(Path(path), download_name=fname if download else None, inline=not download, force_download=True)

    # ---------------- POST handlers ----------------

    def _api_resume(self, run_id: str):
        if not run_id:
            raise ValueError("缺少 run_id")
        with CTX.Session() as s:
            run = s.get(TaskRun, run_id)
            if not run:
                raise ValueError(f"批次不存在: {run_id}")
            source_app = run.source_adapter
        if source_app == "local_import":
            cat_file = CTX.db_path_for_run_import(run_id)
            if not cat_file.exists():
                raise ValueError("本地导入批次的原始材料清单不存在，无法续跑")
            catalog = json.loads(cat_file.read_text(encoding="utf-8"))
            new_run = CTX.manager.start_background(catalog, source_app=source_app, run_id=run_id, resume=True)
        else:
            new_run = CTX.manager.start_background(CTX.catalog, source_app=source_app, run_id=run_id, resume=True)
        self._send_json({"run_id": new_run, "status": "RESUMING"})

    def _fetch_jobs_root(self) -> Path:
        root = CTX.dirs["root"] / "mac_bridge" / "fetch_jobs"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _latest_fetch_job_dir(self) -> Path | None:
        root = self._fetch_jobs_root()
        dirs = [p for p in root.iterdir() if p.is_dir() and p.name.startswith(("fetch_", "winfetch_"))]
        if not dirs:
            return None
        # 优先返回仍在运行的任务，否则取最新目录
        running_dirs = []
        for d in dirs:
            try:
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                if st.get("running") and time.time() - float(st.get("updated_at", 0)) < 360:
                    running_dirs.append(d)
            except Exception:
                pass
        if running_dirs:
            running_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return running_dirs[0]
        dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return dirs[0]

    def _api_mac_fetch_start(self, body: dict):
        if sys.platform == "win32":
            self._api_win_fetch_start(body)
            return
        self._send_json(self._start_mac_fetch_job(body, trigger="manual_fetch"))

    def _start_mac_fetch_job(self, body: dict, trigger: str = "manual_fetch") -> dict:
        if sys.platform != "darwin":
            raise ValueError("当前系统不支持自动抓取；请使用本地材料导入。")
        import threading

        lock = getattr(type(self), "_mac_fetch_lock", None)
        if lock is None:
            lock = threading.Lock()
            type(self)._mac_fetch_lock = lock
        with lock:
            if CTX.manager.is_running():
                raise RuntimeError("已有批次正在处理，请稍后再抓取")
            latest_dir = self._latest_fetch_job_dir()
            if latest_dir and (latest_dir / "status.json").exists():
                try:
                    st = json.loads((latest_dir / "status.json").read_text(encoding="utf-8"))
                    if st.get("running") and time.time() - float(st.get("updated_at", 0)) < 360:
                        return {"job_id": st.get("job_id") or latest_dir.name, "run_id": st.get("run_id", ""), "status": "RUNNING", "already_running": True}
                except Exception:
                    pass

            max_cards = max(1, min(int(body.get("max_cards", 15) or 15), 30))
            job_id = "fetch_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
            run_id = "run_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            job_dir = self._fetch_jobs_root() / job_id
            job_dir.mkdir(parents=True, exist_ok=True)
            trigger_label = "定时自动抓取" if trigger in ("scheduled_fetch", "scheduled_manual") else "手动点击「开始抓取」"
            with CTX.Session() as s:
                s.add(TaskRun(
                    run_id=run_id, started_at=utc_now(), trigger=trigger, status="RUNNING",
                    source_adapter="wecom_mac_live",
                    summary_json=json.dumps({
                        "execution_kind": "fetch", "job_id": job_id, "max_cards": max_cards,
                        "outcome": "running", "result_note": "", "new_collected": 0,
                    }, ensure_ascii=False),
                ))
                s.add(SystemEvent(
                    event_id="ev_" + uuid.uuid4().hex[:16], run_id=run_id, level="INFO",
                    event_type="FETCH_CLICK", message=f"{trigger_label}（任务编号 {job_id}）",
                    created_at=utc_now(),
                ))
                s.commit()
            (job_dir / "status.json").write_text(json.dumps({
                "job_id": job_id, "running": True, "done": False, "ok": False,
                "stage": "LAUNCH", "message": "正在后台启动采集（无需操作，请勿遮挡企业微信窗口）…",
                "processed": 0, "total": 0, "count": 0, "run_id": run_id, "updated_at": time.time(),
            }, ensure_ascii=False), encoding="utf-8")

            # 顺便清理历史已完成但仍挂着的 fetch_ 窗口
            _close_stale_fetch_windows(exclude=job_id)

            minimize_osascript = (
                "/usr/bin/osascript "
                "-e 'tell application \"Terminal\"' "
                "-e 'repeat with w in windows' "
                "-e 'try' "
                f"-e 'if name of w contains \"{job_id}\" then set miniaturized of w to true' "
                "-e 'end try' "
                "-e 'end repeat' "
                "-e 'end tell' >/dev/null 2>&1 || true"
            )
            cmd_path = job_dir / f"{job_id}.command"
            script = (
                "#!/bin/bash\n"
                + minimize_osascript + "\n"
                + f'cd "{PROJECT_ROOT}"\n'
                + 'export PYTHONPATH="$PWD"\n'
                + f'.venv/bin/python tools/live_collect_job.py --job-dir "{job_dir}" --job-id "{job_id}" --max-cards {max_cards} > "{job_dir}/run.log" 2>&1\n'
                + "exit\n"
            )
            cmd_path.write_text(script, encoding="utf-8")
            cmd_path.chmod(0o755)
            subprocess.Popen(["open", "-g", "-a", "Terminal", str(cmd_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"job_id": job_id, "run_id": run_id, "status": "STARTED"}

    def _start_win_fetch_job(self, body: dict, trigger: str = "manual_fetch") -> dict:
        """启动一次 Windows 只读抓取（供 HTTP 接口与定时调度器共同调用，返回 job_id/run_id 状态）。"""
        lock = getattr(type(self), "_win_fetch_lock", None)
        if lock is None:
            import threading

            lock = threading.Lock()
            type(self)._win_fetch_lock = lock
        with lock:
            if CTX.manager.is_running():
                raise RuntimeError("已有批次正在处理，请稍后再抓取")
            latest_dir = self._latest_fetch_job_dir()
            if latest_dir and (latest_dir / "status.json").exists():
                try:
                    st = json.loads((latest_dir / "status.json").read_text(encoding="utf-8"))
                    if st.get("running") and time.time() - float(st.get("updated_at", 0)) < 360:
                        return {"job_id": st.get("job_id") or latest_dir.name, "run_id": st.get("run_id", ""), "status": "RUNNING", "already_running": True}
                except Exception:
                    pass

            from app.fetch_config import load_fetch_config, save_fetch_config

            saved_fc = load_fetch_config(CTX.cfg)
            # 请求体显式传了 max_cards/scope 则优先使用（并同步保存为默认配置，方便下次「开始抓取」沿用）；
            # 未传（如旧页面缓存调用）时读取持久化配置。
            req_body = dict(body or {})
            if trigger == "manual_fetch" and ("max_cards" in req_body or "scope" in req_body):
                fc_use = save_fetch_config(CTX.cfg, req_body)
            else:
                merged_fc = {
                    "max_cards": req_body.get("max_cards", saved_fc["max_cards"]),
                    "scope": req_body.get("scope", saved_fc["scope"]),
                }
                from app.fetch_config import normalize_fetch_config
                fc_use = normalize_fetch_config(merged_fc)
            max_cards = int(fc_use["max_cards"])
            scope = str(fc_use["scope"])
            job_id = "winfetch_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
            run_id = "run_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            job_dir = self._fetch_jobs_root() / job_id
            job_dir.mkdir(parents=True, exist_ok=True)
            trigger_label = "定时自动抓取" if trigger == "scheduled_fetch" else ("定时任务「立即执行」" if trigger == "scheduled_manual" else "手动点击「开始抓取」")
            # 点击抓取即预建一条执行记录，保证「无新单 / 中途失败 / 采到新单」都能在运行记录里查到本次完整过程
            with CTX.Session() as s:
                s.add(TaskRun(
                    run_id=run_id, started_at=utc_now(), trigger=trigger, status="RUNNING",
                    source_adapter="wecom_win_live",
                    summary_json=json.dumps({
                        "execution_kind": "fetch", "job_id": job_id, "max_cards": max_cards, "scope": scope,
                        "outcome": "running", "result_note": "", "new_collected": 0,
                    }, ensure_ascii=False),
                ))
                s.add(SystemEvent(
                    event_id="ev_" + uuid.uuid4().hex[:16], run_id=run_id, level="INFO",
                    event_type="FETCH_CLICK", message=f"{trigger_label}（任务编号 {job_id}，抓取范围 {scope}，单次上限 {max_cards} 张）",
                    created_at=utc_now(),
                ))
                s.commit()
            (job_dir / "status.json").write_text(json.dumps({
                "job_id": job_id, "running": True, "done": False, "ok": False, "scope": scope,
                "stage": "LAUNCH", "message": "正在后台启动只读采集（请勿操作企业微信窗口）…",
                "processed": 0, "total": max_cards, "count": 0, "run_id": run_id, "updated_at": time.time(),
            }, ensure_ascii=False), encoding="utf-8")

            env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONPATH=str(PROJECT_ROOT))
            log_fp = open(job_dir / "run.log", "wb")
            try:
                subprocess.Popen(
                    [
                        sys.executable, "-X", "utf8", "-m", "adapters.wecom_win.live_collector",
                        "--job-dir", str(job_dir), "--job-id", job_id, "--max-cards", str(max_cards),
                        "--run-id", run_id, "--trigger", trigger, "--scope", scope,
                    ],
                    cwd=str(PROJECT_ROOT),
                    env=env,
                    stdout=log_fp,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            finally:
                log_fp.close()
            return {"job_id": job_id, "run_id": run_id, "status": "STARTED"}

    def _api_win_fetch_start(self, body: dict):
        self._send_json(self._start_win_fetch_job(body, trigger="manual_fetch"))

    def _api_mac_fetch_status(self, job_id: str):
        job_dir = None
        if job_id:
            cand = self._fetch_jobs_root() / job_id
            if cand.is_dir():
                job_dir = cand
        else:
            job_dir = self._latest_fetch_job_dir()
        if job_dir is None:
            self._send_json({"job_id": "", "running": False, "done": False, "ok": False, "message": ""})
            return

        status_file = job_dir / "status.json"
        if not status_file.exists():
            age = time.time() - job_dir.stat().st_mtime
            if age < 45:
                self._send_json({"job_id": job_dir.name, "running": True, "done": False, "ok": False, "message": "正在启动采集脚本…"})
            else:
                _close_fetch_terminal_windows(job_dir.name)
                self._send_json({"job_id": job_dir.name, "running": False, "done": True, "ok": False, "message": "采集脚本未启动成功，请检查「终端」是否被允许打开"})
            return
        st = None
        for _ in range(4):
            try:
                st = json.loads(status_file.read_text(encoding="utf-8"))
                break
            except Exception:
                time.sleep(0.05)
        if st is None:
            self._send_json({"job_id": job_dir.name, "running": True, "done": False, "ok": False, "message": "正在读取进度…"})
            return

        stale_limit = 900 if sys.platform == "win32" else 360
        if st.get("running") and time.time() - float(st.get("updated_at", 0)) > stale_limit:
            st.update({"running": False, "done": True, "ok": False, "message": "抓取超时未完成，请确认企业微信窗口未被卡住的弹窗挡住后重试"})
        if st.get("done") or not st.get("running"):
            _close_fetch_terminal_windows(st.get("job_id") or job_dir.name)
        if st.get("done") and st.get("ok") and st.get("run_id"):
            with CTX.Session() as s:
                ids = list(s.scalars(select(Approval.id).where(Approval.run_id == st["run_id"])).all())
            for aid in ids:
                CTX.pure_ai.ensure_auto(aid)
        if st.get("done") or not st.get("running"):
            _maybe_push_completed_fetch_job(st)
        self._send_json(st)

    def _api_import_local(self, body: dict):
        if CTX.manager.is_running():
            raise RuntimeError("已有批次正在运行，请等待完成后再导入")
        run_id = "run_import_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
        import_root = CTX.dirs["imports"] / run_id
        upload_dir = import_root / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)

        kind = body.get("approval_type", "费用报销")
        ext_id = (body.get("external_approval_id") or "").strip() or f"LOCAL-{time.strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"
        amount = str(body.get("amount") or "0")
        applicant = (body.get("applicant") or "导入用户").strip()
        department = (body.get("department") or "本地导入").strip()
        status = body.get("status") or "审批中"

        src_files: list[Path] = []
        folder_path = (body.get("folder_path") or "").strip()
        if folder_path:
            fp = Path(folder_path).expanduser().resolve()
            if not fp.is_dir():
                raise ValueError(f"本地文件夹不存在：{fp}")
            src_files = sorted([p for p in fp.iterdir() if p.is_file() and not p.name.startswith(".")])
        for f in body.get("files", []):
            raw = base64.b64decode(f["content_base64"])
            safe = Path(f["name"]).name
            target = upload_dir / f"{uuid.uuid4().hex[:4]}_{safe}"
            target.write_bytes(raw)
            src_files.append(target)

        # 审批单截图（OCR 预览或窗口截取生成）作为表单证据附件一并归档核验。
        extra_paths = body.get("extra_source_paths") or []
        diag_root = (CTX.dirs["root"] / "diagnostics").resolve()
        for ep in extra_paths:
            p = Path(ep).resolve()
            if str(p).startswith(str(diag_root) + os.sep) and p.is_file():
                src_files.append(p)

        # 去重且保持顺序。
        seen_src = set()
        dedup_files = []
        for p in src_files:
            rp = str(p.resolve())
            if rp not in seen_src:
                seen_src.add(rp)
                dedup_files.append(p)
        src_files = dedup_files

        if not src_files and not body.get("allow_empty"):
            raise ValueError("请至少选择一个附件文件，或填写包含材料的本地文件夹路径")

        entry = {
            "approval_id": ext_id,
            "approval_type": kind,
            "applicant": applicant,
            "department": department,
            "amount": amount,
            "currency": "CNY",
            "status": status,
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "fields": {"事由说明": body.get("note", ""), "导入来源": folder_path or "网页上传文件"},
            "flow": [{"node_name": "本地材料导入", "approver": applicant, "action": "导入", "comment": "由用户在本机手动导出并授权导入", "acted_at": utc_now(), "status": "已完成"}],
            "raw_form_text": f"{ext_id} {kind} {applicant} 金额 {amount}",
            "attachments": [
                {"attachment_id": f"att_local_{i:03d}_{uuid.uuid4().hex[:6]}", "name": p.name, "source_path": str(p), "size": p.stat().st_size}
                for i, p in enumerate(src_files)
            ],
        }
        catalog = {ext_id: entry}
        (CTX.db_path_for_run_import(run_id)).write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
        new_run = CTX.manager.start_background(catalog, source_app="local_import", run_id=run_id)
        self._send_json({"run_id": new_run, "approval_external_id": ext_id, "file_count": len(src_files)})

    def _run_form_ocr(self, image_path: str) -> dict:
        from adapters.wecom_mac.mac_bridge import extract_form_hints_from_text
        from ingestion.ocr import HybridOCR

        ocr = HybridOCR(CTX.cfg)
        blocks, mean_conf = ocr.recognize(image_path)
        text = "\n".join(b["text"] for b in blocks)
        return {
            "image_path": image_path,
            "ocr_text": text,
            "mean_confidence": mean_conf,
            "hints": extract_form_hints_from_text(text),
        }

    def _api_capture_wecom_ocr(self):
        if sys.platform == "win32":
            from adapters.wecom_win import win_bridge

            image_path = win_bridge.capture_wecom_window(CTX.cfg["app"]["data_dir"])
        else:
            from adapters.wecom_mac import mac_bridge

            image_path = mac_bridge.capture_wecom_window(CTX.cfg["app"]["data_dir"])
        self._send_json(self._run_form_ocr(image_path))

    def _api_upload_form_shot_ocr(self, body: dict):
        b64 = body.get("content_base64", "")
        if not b64:
            raise ValueError("缺少截图内容")
        raw = base64.b64decode(b64)
        diag_dir = CTX.dirs["root"] / "diagnostics"
        diag_dir.mkdir(parents=True, exist_ok=True)
        out = diag_dir / f"form_shot_{uuid.uuid4().hex[:10]}.png"
        out.write_bytes(raw)
        self._send_json(self._run_form_ocr(str(out)))

    def _api_review(self, result_id: str, body: dict):
        decision = body.get("decision", "")
        if decision not in REVIEW_DECISIONS:
            raise ValueError(f"复核结论必须是以下之一：{' / '.join(sorted(REVIEW_DECISIONS))}")
        note = str(body.get("note", ""))[:2000]
        reviewer = str(body.get("reviewer", "复核人"))[:80] or "复核人"
        now = utc_now()
        with CTX.Session() as s:
            r = s.get(AuditResult, result_id)
            if not r:
                self._send_json({"error": "核验结果不存在"}, 404)
                return
            r.review_decision = decision
            r.review_note = note
            r.reviewer = reviewer
            r.reviewed_at = now
            s.add(ReviewHistory(audit_result_id=r.id, approval_id=r.approval_id, decision=decision, note=note, reviewer=reviewer, created_at=now))
            s.flush()
            # 重算该审批是否仍有未闭环的 REVIEW 项。
            remaining = s.scalars(select(AuditResult).where(AuditResult.approval_id == r.approval_id, AuditResult.status.in_(["REVIEW", "ERROR"]))).all()
            unresolved = sum(1 for x in remaining if x.review_decision != "误报/不适用")
            ap = s.get(Approval, r.approval_id)
            if ap and ap.pipeline_status == "MANUAL_REVIEW" and unresolved == 0:
                ap.pipeline_status = "AUDIT_DONE"
            s.add(SystemEvent(event_id="ev_" + uuid.uuid4().hex[:16], run_id=ap.run_id if ap else "", level="INFO", event_type="MANUAL_REVIEW", message=f"{r.rule_id} 人工复核：{decision}（{reviewer}）", created_at=now))
            s.commit()
            self._send_json({"ok": True, "review_decision": r.review_decision, "pipeline_status": ap.pipeline_status if ap else ""})


def serve(cfg: dict, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True):
    global CTX
    CTX = AppContext(cfg)

    from audit import ai_auto

    ai_auto.init_global(cfg, lambda aid: collect_approval_detail(CTX, aid), CTX.dirs["root"] / "ai_reviews")

    def _warmup_ai():
        try:
            with CTX.Session() as s:
                latest = s.scalar(select(Approval).order_by(Approval.external_approval_id.desc()).limit(1))
            # 预热最新批次单据的「纯 AI 独立线 + 交叉验证线」（已跑过且指纹未变会自动跳过）
            with CTX.Session() as s:
                recent = list(s.scalars(select(Approval.id).where(Approval.pipeline_status.in_(("AUDIT_DONE", "MANUAL_REVIEW"))).limit(30)).all())
            for aid in recent_ids_merge(latest, recent):
                CTX.pure_ai.ensure_auto(aid)
        except Exception as exc:
            print(f"[纯AI 预热跳过] {exc}")

    def recent_ids_merge(one_row, ids):
        out = list(ids)
        if one_row:
            out.insert(0, one_row.id)
        seen, res = set(), []
        for x in out:
            if x and x not in seen:
                seen.add(x)
                res.append(x)
        return res[:25]

    import threading

    threading.Timer(1.5, _warmup_ai).start()
    _init_scheduler(cfg)
    httpd = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}/"
    print(f"\n企业微信审批核验平台 · {platform_name()} MVP 已启动：{url}")
    print(f"本地数据目录：{cfg['app']['data_dir']}")
    print("规则核验与 OCR 本地运行；AI 辅助意见按 config/app.yaml 的 ai_assist 配置自动生成。\n")
    if open_browser:
        import threading

        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止本地服务。")
    finally:
        httpd.server_close()
