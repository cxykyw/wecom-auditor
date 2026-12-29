from tools.live_collect_job import (
    parse_official_form_text,
    parse_ax_form_items,
    parse_official_flow,
    build_catalog_entry,
    parse_declared_attachments,
    card_fingerprint,
)

SAMPLE_OFFICIAL = """康玉伟的团队 审批编号: 202612290002
费用
申请人 rick 申请人部门 康玉伟的团队
提交时间 2026/12/29 12:01 当前审批状态 审批中
申请内容
费用类型 采购付款
申请事由 采购付款
费用金额 1704.06元（壹仟柒佰零肆圆零陆 分） 发生日期 2026/12/29
备注 无
费用凭证 202612280025_张三13800000000的付款申请单.pdf
审批流程-审批中
审批节点 处理人 操作记录
审批人
审批中 康玉伟 /
备注信息
"""


def test_parse_official_form_text_basic():
    d = parse_official_form_text(SAMPLE_OFFICIAL)
    assert d["external_approval_id"] == "202612290002"
    assert d["approval_type"] == "采购申请"
    assert d["applicant"] == "rick"
    assert d["department"] == "康玉伟的团队"
    assert d["amount"] == "1704.06"
    assert d["submit_time"] == "2026/12/29 12:01"
    assert d["status"] == "审批中"
    assert d["kv"]["费用类型"] == "采购付款"
    assert "发生日期" in d["kv"]


def test_parse_official_flow():
    fl = parse_official_flow(SAMPLE_OFFICIAL)
    assert len(fl) == 1
    assert fl[0]["node_name"] == "审批人"
    assert fl[0]["approver"] == "康玉伟"
    assert fl[0]["status"] == "审批中"


def test_parse_ax_form_items_rows():
    win = [524.0, 239.0, 680.0, 640.0]
    raw = [
        ("rick", 130, 59), ("的费用", 156, 59), ("审批中", 205, 61),
        ("审批编号", 80, 124), ("202612290002", 164, 125),
        ("提交时间", 80, 160), ("2026/12/29 12:01", 164, 161),
        ("所在部门", 80, 196), ("康玉伟的团队", 164, 197),
        ("费用金额", 80, 304), ("1,704.06元", 164, 305),
        ("备注", 80, 404), ("无", 164, 405),
    ]
    items = [{"text": t, "bbox": [524 + rx, 239 + ry, 90, 18]} for t, rx, ry in raw]
    kv, header, status = parse_ax_form_items(items, win)
    assert kv["审批编号"] == "202612290002"
    assert kv["提交时间"] == "2026/12/29 12:01"
    assert kv["费用金额"] == "1,704.06元"
    assert status == "审批中"


def test_build_catalog_entry_amount_clean(tmp_path):
    off_pdf = tmp_path / "off.pdf"
    off_pdf.write_bytes(b"%PDF-1.4 dummy")
    entry = build_catalog_entry(
        "202612290002", "rick的费用申请",
        parse_official_form_text(SAMPLE_OFFICIAL),
        {"费用金额": "1,704.06元"}, "rick的费用", "审批中",
        str(off_pdf), [{"name": "凭证.pdf", "path": str(off_pdf)}], "",
    )
    assert entry["amount"] == "1704.06"
    assert entry["fields"]["费用金额"] == "1704.06"
    assert any("官方导出审批单" in a["name"] for a in entry["attachments"])
    assert any(a["name"] == "凭证.pdf" for a in entry["attachments"])


def test_parse_declared_attachments_inline_and_multiline():
    assert parse_declared_attachments(SAMPLE_OFFICIAL) == ["202612280025_张三13800000000的付款申请单.pdf"]
    multi = """康玉伟的团队 审批编号: 202612290004
费用凭证
EB_财务_费用单表(uf_expenses) (35).xlsx
202612280025_张三13800000000的付款申请单.pdf
收款凭证(3).pdf
审批流程-审批中
"""
    assert parse_declared_attachments(multi) == [
        "EB_财务_费用单表(uf_expenses) (35).xlsx",
        "202612280025_张三13800000000的付款申请单.pdf",
        "收款凭证(3).pdf",
    ]
    assert parse_declared_attachments("费用凭证 无\n审批流程-审批中") == []


def test_card_fingerprint_stable_and_distinct():
    f1 = card_fingerprint("rick的费用申请", "16:03", ["费用类型：采购付款", "申请事由：采购付款申请"])
    f2 = card_fingerprint("rick的费用申请", "16:03", ["费用类型：采购付款", "申请事由：采购付款申请"])
    f3 = card_fingerprint("rick的费用申请", "12:01", ["费用类型：采购付款", "申请事由：采购付款"])
    assert f1 == f2 and f1 != f3


from tools.live_collect_job import parse_declared_attachments_from_parts


def test_parse_declared_from_parts_wrapped_table():
    # 模拟 0005 PDF 碎片坐标：表头 y=237，附件值列 x=583，摘要行 y=338
    parts = [
        (182.0, 237.0, "费用类型"), (288.0, 237.0, " 发生时间"), (498.0, 237.0, " 费用说明"), (615.0, 237.0, " 附件"),
        (478.0, 263.0, "大连，丹东，珲"), (583.0, 263.0, "最新报销明细12"),
        (478.0, 279.0, "春出差，招待争"), (583.0, 279.0, "月.xlsx 新建文件"),
        (373.0, 279.0, "仟壹佰伍拾柒圆"), (583.0, 295.0, "夹.rar"), (373.0, 295.0, "玖角玖分）"),
        (66.5, 338.0, "总费用金额"), (161.0, 338.0, " 6157.99元"),
    ]
    assert parse_declared_attachments_from_parts(parts) == ["最新报销明细12月.xlsx", "新建文件夹.rar"]
