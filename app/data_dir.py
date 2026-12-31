"""运行时修改本地数据保存目录（data_dir）：支持迁移现有数据或切换到指定目录，并同步数据库中的绝对路径引用。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from sqlalchemy import text

from core.config import PROJECT_ROOT, ensure_data_dirs
import core.config as _core_cfg

# (表名, 存文件路径的列名) —— 迁移目录时需把旧目录前缀替换为新目录前缀
_PATH_COLUMNS = [
    ("attachments", "storage_path"),
    ("file_nodes", "storage_path"),
    ("extracted_documents", "ir_path"),
    ("extracted_fields", "evidence_file"),
    ("audit_evidence", "file_path"),
    ("task_steps", "evidence_path"),
    ("approvals", "form_extra_json"),
    ("task_runs", "summary_json"),
    ("audit_results", "comparison_json"),
]

_COPY_SUBDIRS = [
    "raw", "extracted", "reports", "ai_reviews", "ai_full_parse", "compare_cache", "ocr_cache",
    "quarantine", "imports", "mac_bridge", "diagnostics",
]
_COPY_FILES = [
    "notify_config.json", "notify_status.json", "schedule_config.json", "token_usage.json",
]


def _replace_path_prefix(value: str, old_root: str, new_root: str) -> str:
    if not value or old_root not in value and old_root.replace("\\", "/") not in value:
        return value
    v = value
    for old_p, new_p in [
        (old_root, str(new_root)),
        (old_root.replace("\\", "/"), str(new_root).replace("\\", "/")),
    ]:
        if old_p in v:
            v = v.replace(old_p, new_p)
    return v


def validate_data_dir(new_dir_raw: str, current_dir: Path) -> Path:
    s = (new_dir_raw or "").strip().strip('"')
    if not s:
        raise ValueError("数据目录路径不能为空")
    p = Path(s)
    if not p.is_absolute():
        raise ValueError("请填写绝对路径（例如 D:\\审批核验数据），不要填相对路径")
    target = p.resolve()
    cur = Path(current_dir).resolve()

    if target == cur:
        raise ValueError("新目录与当前数据目录相同，无需修改")
    # 禁止把目录嵌套在彼此内部，否则迁移会自我复制死循环
    if str(target).startswith(str(cur) + "\\") or str(target).startswith(str(cur) + "/"):
        raise ValueError("新目录不能放在当前数据目录内部（会递归复制自身）")
    if str(cur).startswith(str(target) + "\\") or str(cur).startswith(str(target) + "/"):
        raise ValueError("新目录不能是当前数据目录的上级目录")

    # 禁止覆盖系统关键目录或项目根目录（避免误覆盖代码和系统文件）
    forbidden = {
        PROJECT_ROOT.resolve(),
        Path(PROJECT_ROOT.anchor).resolve(),
        (PROJECT_ROOT / "config").resolve(),
        (PROJECT_ROOT / "app").resolve(),
        Path.home().resolve(),
        Path(r"C:\Windows").resolve(),
        Path(r"C:\Program Files").resolve(),
    }
    if target in forbidden:
        raise ValueError(f"出于安全考虑，不能把数据目录直接设为系统/项目目录：{target}")
    return target


def rebind_data_dir(ctx, new_dir_raw: str, migrate: bool = True) -> dict:
    """将服务的当前数据目录切换为 new_dir_raw。

    migrate=True：先把当前数据库 checkpoint 落盘并释放句柄，复制所有业务子目录到新目录，
                  并重写新数据库中的绝对路径引用；旧目录文件保留不删（用户确认无误后可自行清理）。
    migrate=False：只切换读取/写入目录（若新目录已有 auditor.db 则直接使用，没有则创建空库）。
    """
    target = validate_data_dir(new_dir_raw, Path(ctx.dirs["root"]))
    if ctx.manager.is_running():
        raise RuntimeError("当前正在抓取或核验批次运行中，请等待完成后再修改数据目录")

    cur_root = Path(ctx.dirs["root"]).resolve()
    target.mkdir(parents=True, exist_ok=True)

    # 写权限测试
    probe = target / ".write_probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise RuntimeError(f"新目录不可写：{exc}") from exc

    old_engine = None
    try:
        with ctx.Session() as _s0:
            old_engine = _s0.get_bind()
    except Exception:
        old_engine = getattr(ctx.Session, "bind", None)

    # 先 checkpoint 并关闭旧库连接，确保复制出的 sqlite 主库文件是最新完整的
    if old_engine is not None:
        try:
            with old_engine.connect() as conn:
                conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.commit()
        except Exception:
            pass
        try:
            old_engine.dispose()
        except Exception:
            pass

    copied_files = 0
    if migrate:
        # 复制数据库目录（仅复制 .db 主文件，不带旧锁/wal）
        target_db_dir = target / "database"
        target_db_dir.mkdir(parents=True, exist_ok=True)
        src_db = cur_root / "database" / "auditor.db"
        if src_db.is_file():
            shutil.copy2(src_db, target_db_dir / "auditor.db")
            copied_files += 1
        # 复制其余业务数据目录
        for sub in _COPY_SUBDIRS:
            s_dir = cur_root / sub
            if not s_dir.is_dir():
                continue
            t_dir = target / sub
            for item in s_dir.rglob("*"):
                rel_p = item.relative_to(s_dir)
                dest_p = t_dir / rel_p
                if item.is_dir():
                    dest_p.mkdir(parents=True, exist_ok=True)
                else:
                    dest_p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dest_p)
                    copied_files += 1
        # 复制配置与统计小文件（推送/定时任务配置、Token 统计）
        for fn in _COPY_FILES:
            sf = cur_root / fn
            if sf.is_file():
                shutil.copy2(sf, target / fn)
                copied_files += 1

    # 初始化新目录并建立新的数据库连接
    new_cfg = dict(ctx.cfg)
    new_cfg["app"] = dict(ctx.cfg.get("app", {}), data_dir=str(target))
    new_dirs = ensure_data_dirs(new_cfg)
    from persistence.db import get_session_factory

    new_session = get_session_factory(new_dirs["database"] / "auditor.db")

    rewritten_rows = 0
    if migrate:
        # 重写新数据库中保存的旧绝对路径前缀
        with new_session() as s:
            for table, col in _PATH_COLUMNS:
                rows = s.execute(text(f'SELECT rowid, "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL AND "{col}" != \'\'')).fetchall()
                for rowid, val in rows:
                    new_val = _replace_path_prefix(str(val), str(cur_root), str(target))
                    if new_val != str(val):
                        s.execute(text(f'UPDATE "{table}" SET "{col}" = :nv WHERE rowid = :rid'), {"nv": new_val, "rid": rowid})
                        rewritten_rows += 1
            s.commit()

    # 持久化到 config/local.yaml，重启后依然生效，采集子进程也会读取到
    _core_cfg.save_local_override({"app": {"data_dir": str(target)}})

    # 原子替换运行时上下文
    ctx.cfg = new_cfg
    ctx.dirs = new_dirs
    ctx.db_path = new_dirs["database"] / "auditor.db"
    ctx.Session = new_session
    ctx.manager.cfg = new_cfg

    # 同步 AI 自动复核缓存目录与配置
    try:
        from audit import ai_auto

        if ai_auto.GLOBAL is not None:
            ai_auto.GLOBAL.cfg = new_cfg
            ai_auto.GLOBAL.ai_dir = new_dirs["root"] / "ai_reviews"
            ai_auto.GLOBAL.ai_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    # 统计当前审批单数量返回给前端刷新
    from persistence.db import Approval
    from sqlalchemy import select, func

    with new_session() as s:
        ap_count = s.scalar(select(func.count(Approval.id))) or 0

    return {
        "ok": True,
        "data_dir": str(target),
        "old_data_dir": str(cur_root),
        "migrated": bool(migrate),
        "copied_files": copied_files,
        "rewritten_paths": rewritten_rows,
        "approvals_count": ap_count,
        "message": (
            f"已将数据目录切换到 {target}（已复制 {copied_files} 个数据文件，更新 {rewritten_rows} 处路径记录，当前库共 {ap_count} 张审批单）。原目录文件已保留，确认无误后可手动删除。"
            if migrate
            else f"已切换到新数据目录 {target}（未迁移旧数据，当前库共 {ap_count} 张审批单）。"
        ),
    }
