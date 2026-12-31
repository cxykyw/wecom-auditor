from __future__ import annotations

import json
import os
import shutil
import threading
import time
import traceback
import uuid
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select

from adapters.mock_wecom import MockWeComAdapter
from audit.engine import run_audit_for_approval
from automation.drivers import MockDesktopDriver
from core.config import ensure_data_dirs
from core.errors import AuditorError
from core.state_machine import ITEM_TRANSITIONS, advance
from ingestion.files import detect_type, safe_name, sha256_file
from ingestion.pipeline import IngestionPipeline
from orchestration.state import runner_state
from persistence.db import (
    Approval,
    ApprovalField,
    ApprovalFlow,
    Attachment,
    AuditResult,
    SyncCursor,
    SystemEvent,
    TaskRun,
    TaskStep,
    get_session_factory,
    utc_now,
)
from reporting.excel_report import generate_report

TERMINAL_ITEM_STATES = {"AUDIT_DONE", "MANUAL_REVIEW"}


class SimulatedInterrupt(Exception):
    pass


def _uuid_id(prefix: str, key: str) -> str:
    return prefix + "_" + uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:20]


class BatchRunner:
    def __init__(self, cfg: dict, catalog: dict[str, dict], *, source_app: str = "mock_wecom", ocr=None):
        self.cfg = cfg
        self.catalog = catalog
        self.source_app = source_app
        self.dirs = ensure_data_dirs(cfg)
        self.Session = get_session_factory(Path(cfg["app"]["data_dir"]) / "database" / "auditor.db")
        from ingestion.ocr import HybridOCR

        self.ocr = ocr or HybridOCR(cfg)
        self.pipeline = IngestionPipeline(self.Session, cfg, self.ocr)

    def _set_run_status(self, run_id: str, status: str, extra: dict | None = None):
        with self.Session() as s:
            run = s.get(TaskRun, run_id)
            if not run:
                run = TaskRun(run_id=run_id, started_at=utc_now(), trigger="manual", status=status)
                s.add(run)
            run.status = status
            if extra:
                summary = json.loads(run.summary_json or "{}")
                summary.update(extra)
                run.summary_json = json.dumps(summary, ensure_ascii=False)
            s.commit()

    def _event(self, run_id: str, event_type: str, message: str, level: str = "INFO"):
        with self.Session() as s:
            s.add(SystemEvent(event_id="ev_" + uuid.uuid4().hex[:16], run_id=run_id, level=level, event_type=event_type, message=message, created_at=utc_now()))
            s.commit()

    def _step_start(self, run_id: str, approval_id: str, step_name: str) -> TaskStep:
        with self.Session() as s:
            st = s.scalar(select(TaskStep).where(TaskStep.run_id == run_id, TaskStep.approval_id == approval_id, TaskStep.step_name == step_name))
            if not st:
                st = TaskStep(run_id=run_id, approval_id=approval_id, step_name=step_name, status="RUNNING", attempt=0, started_at=utc_now())
                s.add(st)
            else:
                st.status = "RUNNING"
                if not st.started_at:
                    st.started_at = utc_now()
            st.attempt = (st.attempt or 0) + 1
            s.commit()
            s.refresh(st)
            return TaskStep(**{c.name: getattr(st, c.name) for c in st.__table__.columns})

    def _step_end(self, run_id: str, approval_id: str, step_name: str, status: str, error_code: str = "", error_message: str = "", evidence_path: str = ""):
        with self.Session() as s:
            st = s.scalar(select(TaskStep).where(TaskStep.run_id == run_id, TaskStep.approval_id == approval_id, TaskStep.step_name == step_name))
            if st:
                st.status = status
                st.ended_at = utc_now()
                st.error_code = error_code
                st.error_message = error_message
                st.evidence_path = evidence_path
                s.commit()

    def _update_pipeline_status(self, approval_pk: str, target: str):
        with self.Session() as s:
            ap = s.get(Approval, approval_pk)
            if ap:
                try:
                    ap.pipeline_status = advance(ap.pipeline_status, target, ITEM_TRANSITIONS)
                except ValueError:
                    ap.pipeline_status = target
                s.commit()

    def run(
        self,
        run_id: str | None = None,
        *,
        resume: bool = False,
        trigger: str = "manual",
        page_size: int | None = None,
        max_retries: int | None = None,
        interrupt_after: int | None = None,
        inject_transient_fault: bool = True,
        progress_listener=None,
    ) -> dict:
        run_id = run_id or ("run_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6])
        aut = self.cfg.get("automation", {})
        page_size = page_size or int(self.cfg.get("source", {}).get("page_size", 3))
        max_retries = max_retries if max_retries is not None else int(aut.get("max_retry_per_step", 3))
        backoff = float(aut.get("retry_backoff_sec", 0.4))
        delay_ms = int(aut.get("simulate_action_delay_ms", 100))

        fault_map = {}
        if inject_transient_fault and self.source_app == "mock_wecom" and not resume:
            # 演示“瞬时下载失败后自动恢复”：对第一条有附件的审批注入 1 次超时。
            for item in sorted(self.catalog.values(), key=lambda x: x["approval_id"]):
                if item.get("attachments"):
                    fault_map[item["attachments"][0]["attachment_id"]] = 1
                    break

        driver = MockDesktopDriver(self.Session, run_id, action_delay_ms=delay_ms)
        adapter = MockWeComAdapter(
            self.catalog,
            driver,
            page_size=page_size,
            fault_map=fault_map,
            max_retries=max_retries,
            backoff=backoff,
            source_app=self.source_app,
        )

        with self.Session() as s:
            run = s.get(TaskRun, run_id)
            if not run:
                run = TaskRun(run_id=run_id, started_at=utc_now(), trigger=trigger, status="CREATED", source_adapter=self.source_app)
                s.add(run)
            run.source_adapter = self.source_app
            s.commit()

        runner_state.begin(run_id, resume=resume)
        try:
            # 1. 连接客户端
            runner_state.update(phase="CONNECTING", action="正在检查客户端窗口与登录状态")
            self._set_run_status(run_id, "CONNECTING")
            self._step_start(run_id, "", "CONNECT")
            adapter.connect()
            adapter.navigate_to_approvals()
            self._step_end(run_id, "", "CONNECT", "OK")

            # 2. 分页发现审批（列表快照先落库）
            self._set_run_status(run_id, "DISCOVERING")
            runner_state.update(phase="DISCOVERING", action="正在分页读取审批列表")
            self._step_start(run_id, "", "DISCOVER_LIST")
            token, page_guard = None, set()
            discovered_ids: list[str] = []
            while True:
                if token and token in page_guard:
                    raise RuntimeError(f"分页游标重复，已停止以防死循环: {token}")
                if token:
                    page_guard.add(token)
                page_items, next_token = adapter.get_approval_page(token)
                for row in page_items:
                    external_id = row["approval_id"]
                    if external_id not in self.catalog:
                        continue
                    pk = _uuid_id("app", f"{self.source_app}:{external_id}")
                    with self.Session() as s:
                        ap = s.get(Approval, pk)
                        if not ap:
                            ap = Approval(id=pk, source_app=self.source_app, external_approval_id=external_id, approval_type=row["approval_type"], applicant=row["applicant"])
                            s.add(ap)
                        ap.run_id = run_id
                        ap.last_seen_at = utc_now()
                        if ap.pipeline_status in TERMINAL_ITEM_STATES:
                            # 保留已完成状态，后续阶段决定是否跳过下载/解析。
                            pass
                        elif ap.pipeline_status not in {"PENDING"}:
                            # 中断在半途的状态保持原检查点，供续跑判断。
                            pass
                        s.add(
                            TaskStep(
                                run_id=run_id,
                                approval_id=pk,
                                step_name="DISCOVER_ITEM",
                                status="OK",
                                attempt=1,
                                started_at=utc_now(),
                                ended_at=utc_now(),
                            )
                        ) if not s.scalar(select(TaskStep).where(TaskStep.run_id == run_id, TaskStep.approval_id == pk, TaskStep.step_name == "DISCOVER_ITEM")) else None
                        s.commit()
                    if pk not in discovered_ids:
                        discovered_ids.append(pk)
                if not next_token:
                    break
                token = next_token
            self._step_end(run_id, "", "DISCOVER_LIST", "OK")

            with self.Session() as s:
                incomplete_total = len(discovered_ids)
                summary_prev = json.loads(s.get(TaskRun, run_id).summary_json or "{}")
            summary_prev.update({"discovered": len(discovered_ids)})
            self._set_run_status(run_id, "PROCESSING", summary_prev)
            self._event(run_id, "DISCOVERY_DONE", f"共发现 {len(discovered_ids)} 条审批（分页去重完成）")

            processed_count = 0
            for idx, approval_pk in enumerate(discovered_ids):
                with self.Session() as s:
                    ap = s.get(Approval, approval_pk)
                    external_id = ap.external_approval_id
                    current_state = ap.pipeline_status
                runner_state.update(phase="PROCESSING", current_approval_id=external_id, processed=idx, total=len(discovered_ids), action=f"正在处理 {external_id}")

                # 已完成条目：若附件已全部下载校验且已解析完成则跳过；否则即使状态标记已完成仍继续解析（用于预解析提前写库的单据）
                if current_state in TERMINAL_ITEM_STATES and current_state != "PENDING":
                    has_unparsed = False
                    with self.Session() as s:
                        from persistence.db import Attachment as _Att, FileNode as _FN
                        verified_cnt = s.scalar(select(func.count(_Att.id)).where(_Att.approval_id == approval_pk, _Att.download_status == "VERIFIED")) or 0
                        ok_root_cnt = s.scalar(select(func.count(_FN.id)).where(_FN.approval_id == approval_pk, _FN.depth == 0, _FN.extract_status.in_(("OK", "UNSUPPORTED", "PARTIAL")))) or 0
                        if verified_cnt == 0 or ok_root_cnt < verified_cnt:
                            has_unparsed = True
                    if not has_unparsed:
                        self._step_start(run_id, approval_pk, "DETAIL_CAPTURE")
                        self._step_end(run_id, approval_pk, "DETAIL_CAPTURE", "SKIPPED")
                        self._step_start(run_id, approval_pk, "DOWNLOAD_VERIFY")
                        self._step_end(run_id, approval_pk, "DOWNLOAD_VERIFY", "SKIPPED")
                        continue

                # 3. 详情采集（检查点：DETAIL_CAPTURED）
                if current_state == "PENDING":
                    self._step_start(run_id, approval_pk, "DETAIL_CAPTURE")
                    try:
                        adapter.open_approval(external_id)
                        snap = adapter.read_approval_detail()
                        refs = adapter.get_attachments()
                        with self.Session() as s:
                            ap = s.get(Approval, approval_pk)
                            ap.approval_type = snap.approval_type
                            ap.applicant = snap.applicant
                            ap.department = snap.department
                            ap.amount = str(snap.amount) if snap.amount is not None else ""
                            ap.currency = snap.currency
                            ap.status = snap.status
                            ap.created_at = snap.created_at
                            ap.updated_at = snap.updated_at
                            ap.form_extra_json = json.dumps(snap.fields, ensure_ascii=False)
                            ap.raw_form_text = snap.raw_form_text
                            s.execute(__import__("sqlalchemy").delete(ApprovalField).where(ApprovalField.approval_id == approval_pk))
                            s.execute(__import__("sqlalchemy").delete(ApprovalFlow).where(ApprovalFlow.approval_id == approval_pk))
                            for k, v in snap.fields.items():
                                s.add(ApprovalField(approval_id=approval_pk, field_key=str(k), raw_value=str(v), normalized_value=str(v), source_locator=f"审批详情表单「{k}」", captured_at=utc_now()))
                            for i, f in enumerate(snap.flow):
                                s.add(ApprovalFlow(approval_id=approval_pk, node_index=i, node_name=f.node_name, approver=f.approver, action=f.action, comment=f.comment, acted_at=f.acted_at, status=f.status))
                            for ref in refs:
                                att_pk = _uuid_id("att", f"{approval_pk}:{ref.attachment_id}:{ref.name}")
                                att = s.get(Attachment, att_pk)
                                if not att:
                                    att = Attachment(id=att_pk, approval_id=approval_pk, source_name=ref.name, source_ref=ref.source_ref)
                                    s.add(att)
                                att.source_name = ref.name
                                att.source_ref = ref.source_ref
                                att.expected_size = ref.size or 0
                                att.source_order = ref.source_order
                                if att.download_status != "VERIFIED":
                                    att.download_status = "PENDING"
                            s.commit()
                        self._update_pipeline_status(approval_pk, "ATTACHMENTS_ENUMERATED")
                        # 将中间状态 DETAIL_CAPTURED 也记录在检查点历史中。
                        self._step_end(run_id, approval_pk, "DETAIL_CAPTURE", "OK")
                    except AuditorError as exc:
                        ev = driver.screenshot(str(self.dirs["screenshots"] / run_id / f"{external_id}_detail")) if self.cfg.get("automation", {}).get("screenshot_on_failure", True) else ""
                        self._step_end(run_id, approval_pk, "DETAIL_CAPTURE", "FAILED", exc.error_code, exc.message, ev)
                        self._mark_item_failed(approval_pk, "BLOCKED" if exc.error_code in {"APPROVAL_NOT_ACCESSIBLE", "RPA_LOGIN_REQUIRED"} else "FAILED")
                        self._event(run_id, exc.error_code, f"{external_id} 详情采集失败：{exc.message}", "ERROR")
                        continue

                # 4. 附件下载与校验（已验证且哈希一致的附件不重复下载）
                runner_state.update(action=f"正在下载/校验 {external_id} 的附件")
                self._step_start(run_id, approval_pk, "DOWNLOAD_VERIFY")
                self._update_pipeline_status(approval_pk, "DOWNLOADING")
                with self.Session() as s:
                    atts = s.scalars(select(Attachment).where(Attachment.approval_id == approval_pk).order_by(Attachment.source_order)).all()
                    att_snapshots = [(a.id, a.source_name, a.source_ref, a.download_status, a.storage_path, a.sha256) for a in atts]

                all_download_ok = True
                for att_pk, name, src_ref, dl_status, stored_path, old_sha in att_snapshots:
                    # 文件层幂等检查
                    if dl_status == "VERIFIED" and stored_path and Path(stored_path).exists():
                        if sha256_file(stored_path) == old_sha:
                            continue
                    adapter.current_approval_id = external_id
                    ref_obj = next((r for r in adapter.get_attachments() if f"{approval_pk}:{r.attachment_id}:{r.name}" and _uuid_id("att", f"{approval_pk}:{r.attachment_id}:{r.name}") == att_pk), None)
                    if ref_obj is None:
                        all_download_ok = False
                        break
                    success = False
                    last_err = ("DOWNLOAD_TIMEOUT", "")
                    for attempt in range(1, max_retries + 1):
                        tmp_path = None
                        try:
                            tmp_path = adapter.download_attachment(ref_obj, str(self.dirs["downloads_tmp"] / run_id))
                            size = Path(tmp_path).stat().st_size
                            if size <= 0:
                                raise AuditorError("下载文件为 0 字节", error_code="DOWNLOAD_TIMEOUT", retryable=True)
                            sha = sha256_file(tmp_path)
                            dt = detect_type(tmp_path)
                            now = time.localtime()
                            target_dir = self.dirs["raw"] / time.strftime("%Y", now) / time.strftime("%m", now) / safe_name(external_id)
                            target_dir.mkdir(parents=True, exist_ok=True)
                            target_path = target_dir / f"{att_pk[:10]}__{safe_name(name)}"
                            os.replace(tmp_path, target_path)
                            with self.Session() as s:
                                a = s.get(Attachment, att_pk)
                                a.size = size
                                a.sha256 = sha
                                a.detected_type = dt
                                a.storage_path = str(target_path)
                                a.download_status = "VERIFIED"
                                a.download_count = (a.download_count or 0) + 1
                                a.error_code = ""
                                a.updated_at = utc_now()
                                s.commit()
                            self._event(run_id, "DOWNLOAD_OK", f"{external_id} 附件 {name} 下载校验完成（{size} 字节, {dt}, 第 {attempt} 次尝试）")
                            success = True
                            break
                        except AuditorError as exc:
                            last_err = (exc.error_code, exc.message)
                            self._event(run_id, exc.error_code, f"{external_id} 附件 {name} 第 {attempt}/{max_retries} 次下载失败：{exc.message}", "WARN")
                            if not exc.retryable or attempt >= max_retries:
                                break
                            time.sleep(backoff * attempt)
                        finally:
                            if tmp_path and Path(tmp_path).exists():
                                Path(tmp_path).unlink(missing_ok=True)

                    if not success:
                        all_download_ok = False
                        with self.Session() as s:
                            a = s.get(Attachment, att_pk)
                            a.download_status = "FAILED"
                            a.error_code = last_err[0]
                            a.updated_at = utc_now()
                            s.commit()
                        ev = driver.screenshot(str(self.dirs["screenshots"] / run_id / f"{external_id}_{att_pk[:8]}_download")) if self.cfg.get("automation", {}).get("screenshot_on_failure", True) else ""
                        self._event(run_id, "DOWNLOAD_FAILED", f"{external_id} 附件 {name} 达到重试上限，进入失败清单：{last_err[1]}", "ERROR")
                        # 保存诊断证据路径到步骤备注（继续处理其他条目）。
                        self._step_end(run_id, approval_pk, "DOWNLOAD_VERIFY", "RUNNING", last_err[0], last_err[1], ev)

                if not all_download_ok:
                    # 部分下载失败不阻塞其他审批；本条目标记 FAILED 可续跑。
                    self._step_end(run_id, approval_pk, "DOWNLOAD_VERIFY", "FAILED")
                    self._mark_item_failed(approval_pk, "RETRYABLE")
                    adapter.return_to_list()
                    processed_count += 1
                    if interrupt_after is not None and processed_count >= interrupt_after:
                        raise SimulatedInterrupt(f"模拟在第 {processed_count} 条审批处理后中断")
                    continue

                self._step_end(run_id, approval_pk, "DOWNLOAD_VERIFY", "OK")
                self._update_pipeline_status(approval_pk, "DOWNLOAD_VERIFIED")
                adapter.return_to_list()

                # 5. 解析（独立阶段语义：已完成附件树自动跳过）
                runner_state.update(action=f"正在解析 {external_id} 的附件与识别票据字段")
                self._step_start(run_id, approval_pk, "EXTRACT")
                self._update_pipeline_status(approval_pk, "EXTRACTION_RUNNING")
                try:
                    stats = self.pipeline.extract_approval(approval_pk, progress_cb=lambda msg, _aid: runner_state.update(action=msg))
                    self._step_end(run_id, approval_pk, "EXTRACT", "OK")
                    self._event(run_id, "EXTRACT_DONE", f"{external_id} 附件解析完成：新处理 {stats['roots_processed']} 个根附件，跳过已完成 {stats['roots_skipped']} 个，文件树节点共 {stats['nodes']} 个")
                    # 每单解析完立即执行本单规则核验，金额结论秒级可见，不必等整批最慢的 OCR 单子
                    runner_state.update(action=f"已完成解析 {external_id}，正在核算金额与规则")
                    try:
                        run_audit_for_approval(self.Session, approval_pk, self.cfg)
                    except Exception as _audit_ex:
                        self._event(run_id, "AUDIT_ERROR", f"{external_id} 即时规则核验异常：{_audit_ex}", "ERROR")
                except Exception as exc:
                    self._step_end(run_id, approval_pk, "EXTRACT", "FAILED", "PARSER_ERROR", str(exc)[:300])
                    self._mark_item_failed(approval_pk, "MANUAL_REVIEW")

                adapter.return_to_list()
                processed_count += 1
                if interrupt_after is not None and processed_count >= interrupt_after:
                    raise SimulatedInterrupt(f"模拟在第 {processed_count} 条审批处理后中断")

            # 6. 规则核验（对批次内全部审批执行，确保跨审批重复发票规则覆盖完整集合）
            runner_state.update(phase="AUDIT", current_approval_id="", action="正在执行核验规则并生成证据索引")
            for approval_pk in discovered_ids:
                with self.Session() as s:
                    st = s.get(Approval, approval_pk).pipeline_status
                if st in {"FAILED", "BLOCKED", "RETRYABLE", "PENDING"}:
                    # 下载失败的条目也执行文件安全/完整性规则，让用户在报告里看到原因。
                    if st == "PENDING":
                        continue
                run_audit_for_approval(self.Session, approval_pk, self.cfg)

            # 7. 报表与收尾（先写最终批次状态，再生成报告与摘要，保证 run_summary.json 状态一致）
            with self.Session() as s:
                failed_cnt = s.scalar(select(func.count(Approval.id)).where(Approval.run_id == run_id, Approval.pipeline_status.in_(["FAILED", "BLOCKED", "RETRYABLE"]))) or 0
                run = s.get(TaskRun, run_id)
                run.status = "PARTIAL" if failed_cnt else "COMPLETED"
                run.ended_at = utc_now()
                s.commit()
            report_info = generate_report(self.Session, run_id, self.cfg)
            with self.Session() as s:
                run = s.get(TaskRun, run_id)
                summary = json.loads(run.summary_json or "{}")
                summary.update(report_info)
                run.summary_json = json.dumps(summary, ensure_ascii=False)
                s.commit()

            with self.Session() as s:
                cursor = s.get(SyncCursor, ("mock_wecom" if self.source_app == "mock_wecom" else self.source_app, "default"))
                if not cursor:
                    s.add(SyncCursor(source_app=self.source_app, scope_key="default", cursor_value=str(len(discovered_ids)), last_success_at=utc_now()))
                else:
                    cursor.last_success_at = utc_now()
                s.commit()

            runner_state.finish(True, report_info.get("report_path", ""))
            return {"run_id": run_id, "status": "PARTIAL" if failed_cnt else "COMPLETED", **report_info}
        except SimulatedInterrupt as exc:
            # 模拟进程崩溃：保留未完成任务状态，标记为可续跑的 PARTIAL 并写明原因。
            with self.Session() as s:
                run = s.get(TaskRun, run_id)
                if run:
                    run.status = "PARTIAL"
                    run.ended_at = utc_now()
                    run.error_message = f"{exc}（未完成任务已保留检查点，可点击「中断续跑」）"
                    s.commit()
            self._event(run_id, "SIMULATED_INTERRUPT", str(exc), "WARN")
            runner_state.finish(False, error=str(exc))
            return {"run_id": run_id, "status": "INTERRUPTED", "message": str(exc)}
        except Exception as exc:
            traceback.print_exc()
            with self.Session() as s:
                run = s.get(TaskRun, run_id)
                if run:
                    run.status = "FAILED"
                    run.ended_at = utc_now()
                    run.error_message = str(exc)
                    s.commit()
            runner_state.finish(False, error=str(exc))
            return {"run_id": run_id, "status": "FAILED", "message": str(exc)}

    def _mark_item_failed(self, approval_pk: str, status: str):
        with self.Session() as s:
            ap = s.get(Approval, approval_pk)
            if ap:
                ap.pipeline_status = status
                s.commit()


class RunnerManager:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}
        self.last_results: dict[str, dict] = {}

    def is_running(self) -> bool:
        return runner_state.snapshot().get("running", False)

    def start_background(self, catalog: dict[str, dict], *, source_app: str = "mock_wecom", run_id: str | None = None, resume: bool = False, interrupt_after: int | None = None) -> str:
        with self._lock:
            if self.is_running():
                raise RuntimeError("已有批次正在运行，请等待完成后再启动新批次（桌面操作必须串行）")
            runner = BatchRunner(self.cfg, catalog, source_app=source_app)
            pre_run_id = run_id or ("run_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6])
            # 预先创建 run 行，避免前端拿到 run_id 时查询为空。
            with runner.Session() as s:
                if not s.get(TaskRun, pre_run_id):
                    s.add(TaskRun(run_id=pre_run_id, started_at=utc_now(), trigger="manual", status="CREATED", source_adapter=source_app))
                    s.commit()

            def _target():
                res = runner.run(pre_run_id, resume=resume, interrupt_after=interrupt_after)
                self.last_results[pre_run_id] = res

            t = threading.Thread(target=_target, name=f"batch-{pre_run_id}", daemon=True)
            self._threads[pre_run_id] = t
            t.start()
            return pre_run_id
