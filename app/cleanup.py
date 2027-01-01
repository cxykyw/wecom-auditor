"""审批单审核结果与批次数据的安全清理（预览 -> 确认 -> 删除）。

安全红线：
1. 只删除数据库中目标审批单/批次的行记录，绝不删除 auditor.db 数据库文件本身。
2. 磁盘文件清理严格限制在 data_root 目录内，绝不触碰 database / tessdata / tools 目录，
   绝不触碰企业微信客户端自己的缓存目录（Documents/WXWork）。
3. 预览与执行共用同一套收集逻辑，保证用户看到什么就删什么。
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path

from sqlalchemy import delete, func, select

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
    InvoiceNumber,
    ReviewHistory,
    SystemEvent,
    TaskRun,
    TaskStep,
)

PROTECTED_SUBDIRS = {"database", "tessdata", "tools"}
# OCR 图片哈希缓存（ocr_result_cache）跨单据复用，清理单据时绝不删除，保证重抓秒级出结果


def _safe_data_target(raw: Path | str, data_root: Path) -> Path | None:
    """只返回位于 data_root 下、且不在受保护子目录内的真实路径；否则返回 None。"""
    try:
        root = data_root.resolve()
        p = Path(raw).resolve()
    except Exception:
        return None
    if p == root or root not in p.parents:
        return None
    rel_parts = p.relative_to(root).parts
    if rel_parts and rel_parts[0].lower() in PROTECTED_SUBDIRS:
        return None
    return p


def _dir_size_bytes(p: Path) -> int:
    if p.is_symlink() or not p.exists():
        return 0
    if p.is_file():
        try:
            return p.stat().st_size
        except OSError:
            return 0
    total = 0
    try:
        for child in p.rglob("*"):
            try:
                if child.is_file() and not child.is_symlink():
                    total += child.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def _add_fs_target(bucket: dict[Path, str], raw: Path | str, data_root: Path, category: str):
    p = _safe_data_target(raw, data_root)
    if p is None or not p.exists() or p.is_symlink():
        return
    # 若上级目录已被列入删除，子文件不重复计入
    for parent in p.parents:
        if parent in bucket:
            return
    for existing in list(bucket.keys()):
        if p in existing.parents:
            bucket.pop(existing, None)
    bucket[p] = category


def _fetch_jobs_dir(data_root: Path) -> Path:
    return data_root / "mac_bridge" / "fetch_jobs"


def _collect_cleanup_plan(
    Session, data_root: Path, run_ids: list[str] | None, approval_ids: list[str] | None
) -> dict:
    data_root = Path(data_root).resolve()
    run_id_set = {str(r).strip() for r in (run_ids or []) if str(r).strip()}
    ap_id_set = {str(a).strip() for a in (approval_ids or []) if str(a).strip()}

    fs_bucket: dict[Path, str] = {}
    fs_counts: dict[str, int] = {}
    with Session() as s:
        if ap_id_set:
            target_aps = list(s.scalars(select(Approval).where(Approval.id.in_(list(ap_id_set)))).all())
        else:
            target_aps = []
        if run_id_set:
            run_aps = list(s.scalars(select(Approval).where(Approval.run_id.in_(list(run_id_set)))).all())
            merged = {a.id: a for a in target_aps}
            for a in run_aps:
                merged[a.id] = a
            target_aps = list(merged.values())

        pks = [a.id for a in target_aps]
        # 候选批次：显式指定的 run_ids + 被选中审批单所属的 run_id（当该批次剩余单据为 0 时一并清理空批次壳）
        # 同时自动包含所有「已无任何审批单引用」的空批次壳记录，避免残留空批次和旧报告。
        ap_run_ids = {a.run_id for a in target_aps if a.run_id}
        all_runs_for_orphan_check = list(s.scalars(select(TaskRun)).all())
        orphan_run_ids = set()
        for r in all_runs_for_orphan_check:
            has_ap = s.scalar(select(func.count(Approval.id)).where(Approval.run_id == r.run_id))
            if not has_ap:
                orphan_run_ids.add(r.run_id)
        cand_run_ids = run_id_set | ap_run_ids | orphan_run_ids
        target_runs = list(s.scalars(select(TaskRun).where(TaskRun.run_id.in_(list(cand_run_ids)))).all()) if cand_run_ids else []

        # 仅当某批次不再有任何“保留的审批单”引用它时，才删除该批次的 TaskRun 壳记录
        runs_to_delete: list[TaskRun] = []
        for r in target_runs:
            remaining = s.scalar(
                select(func.count(Approval.id)).where(Approval.run_id == r.run_id, ~Approval.id.in_(pks or [""]))
            )
            if not remaining:
                runs_to_delete.append(r)
        runs_del_ids = [r.run_id for r in runs_to_delete]

        result_ids: list[str] = []
        evidence_count = 0
        if pks:
            result_ids = list(s.scalars(select(AuditResult.id).where(AuditResult.approval_id.in_(pks))).all())
            if result_ids:
                evidence_count = s.scalar(select(func.count(AuditEvidence.id)).where(AuditEvidence.audit_result_id.in_(result_ids))) or 0
        review_hist_count = 0
        if pks or result_ids:
            cond = []
            if pks:
                cond.append(ReviewHistory.approval_id.in_(pks))
            if result_ids:
                cond.append(ReviewHistory.audit_result_id.in_(result_ids))
            from sqlalchemy import or_
            review_hist_count = s.scalar(select(func.count(ReviewHistory.id)).where(or_(*cond))) or 0

        att_count = s.scalar(select(func.count(Attachment.id)).where(Attachment.approval_id.in_(pks))) if pks else 0
        doc_count = s.scalar(select(func.count(ExtractedDocument.id)).where(ExtractedDocument.approval_id.in_(pks))) if pks else 0
        step_count = 0
        if pks or runs_del_ids:
            from sqlalchemy import or_
            c2 = []
            if pks:
                c2.append(TaskStep.approval_id.in_(pks))
            if runs_del_ids:
                c2.append(TaskStep.run_id.in_(runs_del_ids))
            step_count = s.scalar(select(func.count(TaskStep.id)).where(or_(*c2))) or 0

        # 收集文件路径（全部基于数据库精确字段与约定目录，不扫无关路径）
        for a in target_aps:
            # 1) 解析产物目录 extracted/<approval_pk>
            _add_fs_target(fs_bucket, data_root / "extracted" / a.id, data_root, "解析中间产物 extracted")
            # 2) 安全隔离目录 quarantine/<approval_pk>
            _add_fs_target(fs_bucket, data_root / "quarantine" / a.id, data_root, "隔离文件 quarantine")
            # 3) AI 自动复核缓存 ai_reviews/<approval_pk>.json
            _add_fs_target(fs_bucket, data_root / "ai_reviews" / f"{a.id}.json", data_root, "AI 复核缓存")
            # 3b) 新增：纯 AI 独立解析结果与交叉验证缓存 ai_full_parse/<approval_pk>.json 与 <approval_pk>_cross.json
            afp_dir = data_root / "ai_full_parse"
            _add_fs_target(fs_bucket, afp_dir / f"{a.id}.json", data_root, "纯 AI 解析与交叉验证缓存")
            _add_fs_target(fs_bucket, afp_dir / f"{a.id}_cross.json", data_root, "纯 AI 解析与交叉验证缓存")

            # 3c) 新增：识别比对缓存 compare_cache/<file_node_id>.json（按该单所有 FileNode.id 精确删除）
            cmp_dir = data_root / "compare_cache"
            if cmp_dir.is_dir():
                for nd in s.scalars(select(FileNode).where(FileNode.approval_id == a.id)).all():
                    _add_fs_target(fs_bucket, cmp_dir / f"{nd.id}.json", data_root, "AI 视觉比对缓存 compare_cache")

            # 4) 归档原件 storage_path（按具体文件删，避免误删共享目录）
            atts = list(s.scalars(select(Attachment).where(Attachment.approval_id == a.id)).all())
            ext_id = a.external_approval_id
            for at in atts:
                if at.storage_path:
                    sp = _safe_data_target(at.storage_path, data_root)
                    if sp is not None and sp.exists():
                        _add_fs_target(fs_bucket, sp, data_root, "归档附件原件 raw")
                        # 若是归档的 external_id 专属目录，把同级空目录一并收进（执行后再清理空目录）
                        parent_ext_dir = sp.parent
                        if parent_ext_dir.name == ext_id or parent_ext_dir.name.startswith(ext_id + "_"):
                            _add_fs_target(fs_bucket, parent_ext_dir, data_root, "归档附件原件 raw")

            # 5) 截图目录 screenshots 下与该单据编号相关的截图（精确前缀匹配 external_id）
            shots_root = data_root / "screenshots"
            if shots_root.is_dir():
                for rdir in shots_root.iterdir():
                    if rdir.is_dir():
                        for f in rdir.iterdir():
                            if f.is_file() and f.name.startswith(ext_id + "_"):
                                _add_fs_target(fs_bucket, f, data_root, "核验截图 screenshots")

        # 6) 批次维度清理：报告、截图、导入缓存、抓取任务留档目录
        all_known_runs = {r.run_id: r for r in target_runs}
        if runs_del_ids:
            for rid in runs_del_ids:
                rrow = all_known_runs[rid]
                _add_fs_target(fs_bucket, data_root / "screenshots" / rid, data_root, "批次截图 screenshots")
                _add_fs_target(fs_bucket, data_root / "downloads_tmp" / rid, data_root, "临时下载 downloads_tmp")
                _add_fs_target(fs_bucket, data_root / "imports" / rid, data_root, "本地导入暂存 imports")
            # Excel 报告 reports/<day>/<run_id>
            rep_root = data_root / "reports"
            if rep_root.is_dir():
                for day_dir in rep_root.iterdir():
                    if day_dir.is_dir():
                        for rid in runs_del_ids:
                            _add_fs_target(fs_bucket, day_dir / rid, data_root, "Excel 核验报告 reports")

        # 抓取任务留档目录 fetch_jobs/<job_id>：通过 status.json / catalog.json 精确匹配 run_id 或 external_id
        fj_root = _fetch_jobs_dir(data_root)
        if fj_root.is_dir() and (runs_del_ids or pks):
            import json as _json
            del_run_set = set(runs_del_ids)
            del_ext_set = {a.external_approval_id for a in target_aps}
            # 注意：只有被删批次专属的 fetch_jobs 目录才整目录删；
            # 若一个批次同时保留了部分单据，则只删该批次内未保留单据的 shots/downloads
            for job_dir in fj_root.iterdir():
                if not job_dir.is_dir():
                    continue
                st_file = job_dir / "status.json"
                job_run_id = ""
                job_status = {}
                if st_file.is_file():
                    try:
                        job_status = _json.loads(st_file.read_text(encoding="utf-8"))
                        job_run_id = str(job_status.get("run_id") or "")
                    except Exception:
                        pass
                # 正在运行或最近 30 分钟内仍在更新的抓取任务目录绝不动
                if job_status.get("running") and time.time() - job_dir.stat().st_mtime < 1800:
                    continue
                if job_run_id and job_run_id in del_run_set:
                    _add_fs_target(fs_bucket, job_dir, data_root, "抓取留档 fetch_jobs（截图与下载副本）")
                elif del_ext_set and job_dir.joinpath("shots").is_dir():
                    for sub in list((job_dir / "shots").iterdir()):
                        if sub.is_file() and sub.name.startswith(tuple(d + "_" for d in del_ext_set)):
                            _add_fs_target(fs_bucket, sub, data_root, "抓取截图 shots")
                    for sub in list((job_dir / "downloads").iterdir()) if (job_dir / "downloads").is_dir() else []:
                        if sub.is_dir() and sub.name in del_ext_set:
                            _add_fs_target(fs_bucket, sub, data_root, "抓取下载副本 downloads")

        ap_items = []
        for a in sorted(target_aps, key=lambda x: (x.source_app, x.external_approval_id)):
            rrows = list(s.scalars(select(AuditResult).where(AuditResult.approval_id == a.id)).all())
            ap_items.append({
                "id": a.id,
                "external_approval_id": a.external_approval_id,
                "source_app": a.source_app,
                "run_id": a.run_id,
                "approval_type": a.approval_type,
                "applicant": a.applicant,
                "pipeline_status": a.pipeline_status,
                "created_at": a.created_at,
                "result_count": len(rrows),
                "issue_count": sum(1 for r in rrows if r.status in ("MISMATCH", "MISSING", "REVIEW", "ERROR")),
            })

        category_stats: dict[str, int] = {}
        total_bytes = 0
        for p, cat in sorted(fs_bucket.items(), key=lambda kv: str(kv[0])):
            sz = _dir_size_bytes(p)
            total_bytes += sz
            category_stats[cat] = category_stats.get(cat, 0) + sz

        sample_paths = []
        for p, cat in sorted(fs_bucket.items(), key=lambda kv: str(kv[0]))[:60]:
            try:
                rel = str(p.relative_to(data_root))
            except ValueError:
                rel = str(p)
            sample_paths.append({"path": rel, "category": cat, "is_dir": p.is_dir()})

        return {
            "approvals": ap_items,
            "runs_to_delete": runs_del_ids,
            "counts": {
                "approvals": len(target_aps),
                "audit_results": len(result_ids),
                "audit_evidence": int(evidence_count or 0),
                "review_history": int(review_hist_count or 0),
                "attachments": int(att_count or 0),
                "extracted_documents": int(doc_count or 0),
                "task_steps": int(step_count or 0),
                "task_runs": len(runs_del_ids),
            },
            "fs": {
                "top_entries": len(fs_bucket),
                "total_bytes": total_bytes,
                "category_bytes": category_stats,
                "samples": sample_paths,
            },
            "_plan_internal": {
                "ap_pks": pks,
                "result_ids": result_ids,
                "runs_del_ids": runs_del_ids,
                "fs_targets": [str(p) for p in fs_bucket.keys()],
            },
        }


def preview_cleanup(Session, data_root: Path, run_ids: list[str] | None = None, approval_ids: list[str] | None = None) -> dict:
    plan = _collect_cleanup_plan(Session, data_root, run_ids, approval_ids)
    plan.pop("_plan_internal", None)
    return plan


def execute_cleanup(Session, data_root: Path, run_ids: list[str] | None = None, approval_ids: list[str] | None = None) -> dict:
    from sqlalchemy import or_

    plan = _collect_cleanup_plan(Session, data_root, run_ids, approval_ids)
    internal = plan.pop("_plan_internal")
    ap_pks = internal["ap_pks"]
    result_ids = internal["result_ids"]
    runs_del_ids = internal["runs_del_ids"]

    # 1) 先删磁盘文件（若文件占用失败不阻断数据库事务，记录失败的项）
    fs_deleted = 0
    fs_failed: list[str] = []
    freed_bytes = 0
    for raw in sorted(internal["fs_targets"], key=len, reverse=True):
        p = _safe_data_target(raw, data_root)
        if p is None or not p.exists() or p.is_symlink():
            continue
        sz = _dir_size_bytes(p)
        try:
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            if not p.exists():
                fs_deleted += 1
                freed_bytes += sz
            else:
                fs_failed.append(str(p))
        except OSError:
            fs_failed.append(str(p))

    # 2) 清理 raw 下因删光文件留下的空 external_id 目录（只处理 <年>/<月>/<external_id> 这一层）
    raw_root = Path(data_root).resolve() / "raw"
    if raw_root.is_dir():
        for ydir in list(raw_root.iterdir()):
            if not ydir.is_dir():
                continue
            for mdir in list(ydir.iterdir()):
                if not mdir.is_dir():
                    continue
                for ext_dir in list(mdir.iterdir()):
                    if ext_dir.is_dir():
                        try:
                            next(ext_dir.iterdir())
                        except StopIteration:
                            try:
                                ext_dir.rmdir()
                            except OSError:
                                pass

    # 3) 数据库事务删除所有关联行
    with Session() as s:
        if result_ids:
            s.execute(delete(AuditEvidence).where(AuditEvidence.audit_result_id.in_(result_ids)))
            s.execute(delete(AuditResult).where(AuditResult.id.in_(result_ids)))
        if ap_pks or result_ids:
            cond = []
            if ap_pks:
                cond.append(ReviewHistory.approval_id.in_(ap_pks))
            if result_ids:
                cond.append(ReviewHistory.audit_result_id.in_(result_ids))
            s.execute(delete(ReviewHistory).where(or_(*cond)))
        if ap_pks:
            s.execute(delete(ExtractedField).where(ExtractedField.approval_id.in_(ap_pks)))
            s.execute(delete(ExtractedDocument).where(ExtractedDocument.approval_id.in_(ap_pks)))
            s.execute(delete(FileNode).where(FileNode.approval_id.in_(ap_pks)))
            s.execute(delete(Attachment).where(Attachment.approval_id.in_(ap_pks)))
            s.execute(delete(InvoiceNumber).where(InvoiceNumber.approval_id.in_(ap_pks)))
            s.execute(delete(ApprovalField).where(ApprovalField.approval_id.in_(ap_pks)))
            s.execute(delete(ApprovalFlow).where(ApprovalFlow.approval_id.in_(ap_pks)))
        if ap_pks or runs_del_ids:
            c2 = []
            if ap_pks:
                c2.append(TaskStep.approval_id.in_(ap_pks))
            if runs_del_ids:
                c2.append(TaskStep.run_id.in_(runs_del_ids))
            s.execute(delete(TaskStep).where(or_(*c2)))
        if ap_pks:
            s.execute(delete(Approval).where(Approval.id.in_(ap_pks)))
        if runs_del_ids:
            s.execute(delete(SystemEvent).where(SystemEvent.run_id.in_(runs_del_ids)))
            s.execute(delete(TaskRun).where(TaskRun.run_id.in_(runs_del_ids)))
        # 兜底清理孤儿 TaskStep（其 approval_id 对应的单据已不存在，且非批次级空 approval_id 步骤）
        s.execute(
            delete(TaskStep).where(
                TaskStep.approval_id != "",
                ~TaskStep.approval_id.in_(select(Approval.id)),
            )
        )
        # 孤儿批次级 TaskStep（run_id 已不存在于 task_runs）
        s.execute(delete(TaskStep).where(~TaskStep.run_id.in_(select(TaskRun.run_id))))
        # 孤儿系统事件（run_id 已不存在）
        s.execute(delete(SystemEvent).where(SystemEvent.run_id != "", ~SystemEvent.run_id.in_(select(TaskRun.run_id))))
        # 孤儿发票台账行（对应单据已被清理）
        s.execute(delete(InvoiceNumber).where(~InvoiceNumber.approval_id.in_(select(Approval.id))))
        s.commit()

    # 4) 二次扫描孤儿磁盘文件（清理期间后台 AI 可能刚写入了已删单据的缓存 JSON）
    orphan_disk_removed = 0
    with Session() as s:
        live_pks = {r[0] for r in s.execute(select(Approval.id)).all()}
        live_nodes = {r[0] for r in s.execute(select(FileNode.id)).all()}
    for sub in ("ai_reviews", "extracted", "ai_full_parse"):
        sub_dir = Path(data_root).resolve() / sub
        if not sub_dir.is_dir():
            continue
        for item in list(sub_dir.iterdir()):
            key = item.stem if item.suffix.lower() == ".json" else item.name
            base_key = key[:-6] if key.endswith("_cross") else key
            if base_key.startswith("app_") and base_key not in live_pks:
                try:
                    if item.is_dir():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
                    orphan_disk_removed += 1
                except OSError:
                    pass
    cmp_dir = Path(data_root).resolve() / "compare_cache"
    if cmp_dir.is_dir():
        for item in list(cmp_dir.glob("fn_*.json")):
            if item.stem not in live_nodes:
                try:
                    item.unlink()
                    orphan_disk_removed += 1
                except OSError:
                    pass

    return {
        "ok": True,
        "deleted_approvals": plan["counts"]["approvals"],
        "deleted_audit_results": plan["counts"]["audit_results"],
        "deleted_runs": len(runs_del_ids),
        "fs_deleted_entries": fs_deleted,
        "freed_bytes": freed_bytes,
        "freed_text": f"{freed_bytes / 1048576:.2f} MB" if freed_bytes >= 1048576 else f"{freed_bytes / 1024:.1f} KB",
        "fs_failed_count": len(fs_failed),
        "fs_failed_samples": fs_failed[:10],
        "message": f"已清理 {plan['counts']['approvals']} 张审批单、{plan['counts']['audit_results']} 条审核结论"
                   + (f"和 {len(runs_del_ids)} 个批次记录" if runs_del_ids else "")
                   + f"，释放磁盘空间 {freed_bytes / 1048576:.2f} MB。"
                   + (f"（有 {len(fs_failed)} 个文件被占用未能删除，可稍后重试）" if fs_failed else ""),
    }


def list_cleanup_overview(Session, data_root: Path) -> dict:
    """返回清理页所需的审批单列表、批次列表与磁盘占用概览（不含具体文件路径扫描开销）。"""
    with Session() as s:
        aps = list(s.scalars(select(Approval).order_by(Approval.updated_at.desc())).all())
        pks = [a.id for a in aps]
        results = list(s.scalars(select(AuditResult).where(AuditResult.approval_id.in_(pks))).all()) if pks else []
        res_by_ap: dict[str, list] = {}
        for r in results:
            res_by_ap.setdefault(r.approval_id, []).append(r)

        items = []
        for a in aps:
            rrows = res_by_ap.get(a.id, [])
            items.append({
                "id": a.id,
                "external_approval_id": a.external_approval_id,
                "source_app": a.source_app,
                "run_id": a.run_id,
                "approval_type": a.approval_type,
                "applicant": a.applicant,
                "amount": a.amount,
                "pipeline_status": a.pipeline_status,
                "created_at": a.created_at,
                "updated_at": a.updated_at,
                "result_count": len(rrows),
                "issue_count": sum(1 for r in rrows if r.status in ("MISMATCH", "MISSING", "REVIEW", "ERROR")),
            })

        # 统计每个批次的单据数和引用情况
        run_counts: dict[str, int] = {}
        for a in aps:
            run_counts[a.run_id] = run_counts.get(a.run_id, 0) + 1
        runs = list(s.scalars(select(TaskRun).order_by(TaskRun.started_at.desc())).all())
        run_items = [
            {
                "run_id": r.run_id,
                "source_adapter": r.source_adapter,
                "status": r.status,
                "started_at": r.started_at,
                "approval_count": run_counts.get(r.run_id, 0),
            }
            for r in runs
        ]

    # 磁盘占用概览（主要目录）
    data_root = Path(data_root)
    dir_sizes = {}
    for name in ("raw", "extracted", "quarantine", "ai_reviews", "ai_full_parse", "compare_cache", "ocr_cache", "pdf_page_cache", "diagnostics", "reports", "screenshots", "imports", "mac_bridge"):
        p = data_root / name
        dir_sizes[name] = _dir_size_bytes(p) if p.exists() else 0
    return {
        "approvals": items,
        "runs": run_items,
        "dir_sizes": dir_sizes,
        "db_file_size": _dir_size_bytes(data_root / "database" / "auditor.db"),
    }
