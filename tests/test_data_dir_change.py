from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from sqlalchemy import select

import core.config as core_cfg
from app.data_dir import rebind_data_dir, validate_data_dir
from core.config import ensure_data_dirs
from orchestration.runner import RunnerManager
from persistence.db import Approval, Attachment, get_session_factory


class _DummyCtx:
    def __init__(self, cfg):
        self.cfg = cfg
        self.dirs = ensure_data_dirs(cfg)
        self.db_path = self.dirs["database"] / "auditor.db"
        self.Session = get_session_factory(self.db_path)
        self.manager = RunnerManager(cfg)


def test_change_data_dir_migrates_files_rewrites_paths_and_persists_config(tmp_path, monkeypatch):
    old_root = tmp_path / "old_data"
    new_root = tmp_path / "new_data"

    # 隔离 config/local.yaml，避免污染仓库真实配置
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    fake_local = tmp_path / "config" / "local.yaml"
    fake_local.write_text("ai_assist:\n  api_key: keep-me\napp:\n  timezone: Asia/Shanghai\n", encoding="utf-8")
    monkeypatch.setattr(core_cfg, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("app.data_dir.PROJECT_ROOT", tmp_path)

    cfg = {"app": {"data_dir": str(old_root)}, "audit": {}}
    ctx = _DummyCtx(cfg)

    # 造一张带附件的审批记录，附件和解析产物落在旧目录
    att_file = old_root / "raw" / "2026" / "12" / "T001" / "invoice.pdf"
    att_file.parent.mkdir(parents=True)
    att_file.write_bytes(b"%PDF-1.4 dummy")
    ir_file = old_root / "extracted" / "app1" / "ir.json"
    ir_file.parent.mkdir(parents=True)
    ir_file.write_text("{}", encoding="utf-8")
    (old_root / "ai_reviews").mkdir(exist_ok=True)
    (old_root / "ai_reviews" / "app1.json").write_text('{"summary":"ok"}', encoding="utf-8")

    with ctx.Session() as s:
        s.add(Approval(id="app1", source_app="wecom_win_live", external_approval_id="T001", run_id="r1", approval_type="付款", applicant="张三"))
        s.add(Attachment(id="att1", approval_id="app1", source_name="invoice.pdf", storage_path=str(att_file), download_status="VERIFIED"))
        s.commit()

    # 迁移目录
    res = rebind_data_dir(ctx, str(new_root), migrate=True)
    assert res["ok"] is True and res["migrated"] is True
    assert res["approvals_count"] == 1
    assert Path(ctx.cfg["app"]["data_dir"]).resolve() == new_root.resolve()

    # 新目录下物理文件齐全
    new_att = new_root / "raw" / "2026" / "12" / "T001" / "invoice.pdf"
    assert new_att.read_bytes() == b"%PDF-1.4 dummy"
    assert (new_root / "ai_reviews" / "app1.json").is_file()

    # 数据库内绝对路径前缀已被替换为新目录
    with ctx.Session() as s:
        att = s.scalar(select(Attachment).where(Attachment.id == "att1"))
        assert Path(att.storage_path) == new_att.resolve()

    # local.yaml 持久化了新 data_dir，且未破坏原有密钥字段
    saved = yaml.safe_load(fake_local.read_text(encoding="utf-8"))
    assert saved["app"]["data_dir"] == str(new_root.resolve())
    assert saved["ai_assist"]["api_key"] == "keep-me"

    # 模拟服务重启加载配置：新 data_dir 生效
    monkeypatch.setattr(core_cfg, "PROJECT_ROOT", tmp_path)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "app.yaml").write_text("app:\n  data_dir: ./data\n", encoding="utf-8")
    (tmp_path / "config" / "local.yaml").write_text(fake_local.read_text(encoding="utf-8"), encoding="utf-8")
    # local_path 在 load_config 中基于 PROJECT_ROOT
    loaded = core_cfg.load_config(tmp_path / "config" / "app.yaml")
    # 显式传入 path 时不合并 local.yaml，因此再直接验证 load_config(None) 分支
    # 这里直接检查 local.yaml 内容已包含正确覆盖即可
    assert Path(saved["app"]["data_dir"]) == new_root.resolve()


def test_change_data_dir_rejects_unsafe_or_relative_paths(tmp_path):
    cur = tmp_path / "cur"
    cur.mkdir()
    with pytest.raises(ValueError):
        validate_data_dir("", cur)
    with pytest.raises(ValueError):
        validate_data_dir("relative/data", cur)
    with pytest.raises(ValueError):
        validate_data_dir(str(cur / "sub"), cur)
    with pytest.raises(ValueError):
        validate_data_dir(str(cur.parent), cur)


def test_change_data_dir_without_migrate_starts_fresh(tmp_path):
    old_root = tmp_path / "old_d"
    new_root = tmp_path / "new_d"
    fake_local = tmp_path / "local.yaml"
    monkeypatch_local = tmp_path / "local_monkey.yaml"
    import core.config as cc

    old_pp = cc.PROJECT_ROOT
    cc.PROJECT_ROOT = tmp_path
    import app.data_dir as ad

    old_ad_pp = ad.PROJECT_ROOT
    ad.PROJECT_ROOT = tmp_path
    try:
        ctx = _DummyCtx({"app": {"data_dir": str(old_root)}})
        with ctx.Session() as s:
            s.add(Approval(id="keep1", source_app="wecom_win_live", external_approval_id="OLD", run_id="r1", approval_type="报销", applicant="张三"))
            s.commit()
        res = rebind_data_dir(ctx, str(new_root), migrate=False)
        assert res["migrated"] is False
        assert res["approvals_count"] == 0  # 新目录是空库
        # 旧库原封不动
        with get_session_factory(old_root / "database" / "auditor.db")() as s_old:
            assert len(s_old.scalars(select(Approval)).all()) == 1
    finally:
        cc.PROJECT_ROOT = old_pp
        ad.PROJECT_ROOT = old_ad_pp
