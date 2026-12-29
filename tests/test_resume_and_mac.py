from __future__ import annotations

from pathlib import Path

from sqlalchemy import select

from adapters.wecom_mac.mac_bridge import extract_form_hints_from_text
from core.config import load_config
from orchestration.runner import BatchRunner
from persistence.db import Approval, Attachment, TaskRun
from samples.generator import build_sample_catalog


def test_interrupt_and_resume_is_idempotent(tmp_path):
    cfg = load_config()
    cfg["app"]["data_dir"] = str(tmp_path)
    cfg["automation"]["simulate_action_delay_ms"] = 0
    catalog = build_sample_catalog()
    runner = BatchRunner(cfg, catalog)

    first = runner.run(interrupt_after=3)
    assert first["status"] == "INTERRUPTED"

    resumed = runner.run(run_id=first["run_id"], resume=True)
    assert resumed["status"] == "COMPLETED", resumed

    with runner.Session() as s:
        aps = s.scalars(select(Approval).where(Approval.run_id == first["run_id"])).all()
        assert len(aps) == 12
        pks = [a.id for a in aps]
        atts = s.scalars(select(Attachment).where(Attachment.approval_id.in_(pks))).all()
        # 每条已验证附件的落盘下载计数必须为 1，续跑不得重复下载。
        assert all(a.download_count == 1 for a in atts if a.download_status == "VERIFIED")
        run = s.get(TaskRun, first["run_id"])
        assert run.status == "COMPLETED"


def test_extract_form_hints_from_ocr_text():
    text = """审批详情 费用报销单
审批编号：BX-2026-8888
申请人：张三
所属部门：法务合规部
申请金额：¥2,580.00
当前状态：审批中"""
    h = extract_form_hints_from_text(text)
    assert h["amount"] == "2580.00"
    assert h["external_approval_id"] == "BX-2026-8888"
    assert h["applicant"] == "张三"
    assert h["department"] == "法务合规部"
    assert h["approval_type"] == "费用报销"

    noisy = "审批详情 费用报销单\n审批编号 ; BX-2026-9999\n申请人 : 李 四\n所属部门 ; 法 务 合规部\n申请金额 ; ¥1,200.50"
    h2 = extract_form_hints_from_text(noisy)
    assert h2["department"] == "法务合规部"
    assert h2["applicant"] == "李四"
    assert h2["amount"] == "1200.50"
    assert h2["external_approval_id"] == "BX-2026-9999"

    real_ocr = "rick的报销\n审批编号 202612290001\n所在部门””康玉伟的团队\n报销类型”差旅费\n报销明细\n费用金额 200元\n200元（贰佰圆）"
    h3 = extract_form_hints_from_text(real_ocr)
    assert h3["amount"] == "200.00"
    assert h3["department"] == "康玉伟的团队"
    assert h3["external_approval_id"] == "202612290001"
    assert h3["approval_type"] == "费用报销"
