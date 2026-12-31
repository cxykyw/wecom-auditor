from __future__ import annotations

import os
from pathlib import Path

from adapters.wecom_win.live_collector import (
    _download_declared_attachments,
    _looks_like_approval_detail,
    decide_scan_action,
    extract_detail_status,
    build_catalog_entry,
    extract_approval_no,
    load_existing_approval_ids,
    match_cached_attachment_strict,
    merge_parsed_snapshots,
    parse_windows_detail,
)


SAMPLE_A_NODES = [
    {"ct": 50020, "name": "日月", "rect": [124, 48, 152, 67]},
    {"ct": 50020, "name": "的报销", "rect": [152, 48, 194, 67]},
    {"ct": 50020, "name": "审批中", "rect": [201, 50, 236, 66]},
    {"ct": 50020, "name": "审批编号", "rect": [74, 114, 130, 133]},
    {"ct": 50020, "name": "202612290005", "rect": [158, 114, 257, 133]},
    {"ct": 50020, "name": "提交时间", "rect": [74, 150, 130, 169]},
    {"ct": 50020, "name": "2026/12/29 16:37", "rect": [158, 150, 276, 169]},
    {"ct": 50020, "name": "所在部门", "rect": [74, 186, 130, 205]},
    {"ct": 50020, "name": "康玉伟的团队", "rect": [158, 186, 242, 205]},
    {"ct": 50020, "name": "报销类型", "rect": [74, 222, 130, 241]},
    {"ct": 50020, "name": "差旅费", "rect": [158, 222, 200, 241]},
    {"ct": 50020, "name": "报销事由", "rect": [74, 258, 130, 277]},
    {"ct": 50020, "name": "大连，丹东，珲春出差，招待争鲜", "rect": [158, 258, 368, 277]},
    {"ct": 50020, "name": "报销明细", "rect": [87, 301, 143, 320]},
    {"ct": 50020, "name": "费用类型", "rect": [87, 343, 143, 362]},
    {"ct": 50020, "name": "飞机票", "rect": [171, 343, 213, 362]},
    {"ct": 50020, "name": "费用金额", "rect": [87, 415, 143, 434]},
    {"ct": 50020, "name": "6,157.99元", "rect": [171, 415, 241, 434]},
    {"ct": 50020, "name": "大写：陆仟壹佰伍拾柒圆玖角玖分", "rect": [171, 441, 351, 457]},
    {"ct": 50020, "name": "附件", "rect": [87, 515, 115, 534]},
    {"ct": 50020, "name": "最新报销明细12月.xlsx", "rect": [203, 523, 346, 542]},
    {"ct": 50020, "name": "11.02KB", "rect": [351, 525, 398, 541]},
    {"ct": 50020, "name": "新建文件夹.rar", "rect": [203, 567, 295, 586]},
    {"ct": 50020, "name": "1.67MB", "rect": [300, 569, 345, 585]},
    {"ct": 50020, "name": "报销明细汇总", "rect": [87, 635, 171, 654]},
    {"ct": 50020, "name": "总费用金额", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "6157.99元（陆仟壹佰伍拾柒圆玖角玖分）", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "审批流程", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "审批人", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "·", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": " 审批中", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "康玉伟", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "办理人", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "康玉伟", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "抄送人", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "康玉伟", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "添加备注...", "rect": [-620, -196, -620, -196]},
]

SAMPLE_B_NODES = [
    {"ct": 50020, "name": "rick", "rect": [124, 48, 150, 67]},
    {"ct": 50020, "name": "的费用", "rect": [149, 48, 192, 67]},
    {"ct": 50020, "name": "审批中", "rect": [199, 50, 233, 66]},
    {"ct": 50020, "name": "审批编号", "rect": [74, 114, 130, 133]},
    {"ct": 50020, "name": "202612290004", "rect": [158, 114, 257, 133]},
    {"ct": 50020, "name": "提交时间", "rect": [74, 150, 130, 169]},
    {"ct": 50020, "name": "2026/12/29 16:03", "rect": [158, 150, 276, 169]},
    {"ct": 50020, "name": "所在部门", "rect": [74, 186, 130, 205]},
    {"ct": 50020, "name": "康玉伟的团队", "rect": [158, 186, 242, 205]},
    {"ct": 50020, "name": "费用类型", "rect": [74, 222, 130, 241]},
    {"ct": 50020, "name": "采购付款", "rect": [158, 222, 214, 241]},
    {"ct": 50020, "name": "申请事由", "rect": [74, 258, 130, 277]},
    {"ct": 50020, "name": "采购付款申请", "rect": [158, 258, 242, 277]},
    {"ct": 50020, "name": "费用金额", "rect": [74, 294, 130, 313]},
    {"ct": 50020, "name": "1,704.06元", "rect": [158, 294, 228, 313]},
    {"ct": 50020, "name": "大写：壹仟柒佰零肆圆零陆分", "rect": [158, 320, 314, 336]},
    {"ct": 50020, "name": "费用凭证", "rect": [74, 430, 130, 449]},
    {"ct": 50020, "name": "EB_财务_费用单表(uf_expenses) (35).xlsx", "rect": [190, 438, 452, 457]},
    {"ct": 50020, "name": "20.18KB", "rect": [457, 440, 504, 456]},
    {"ct": 50020, "name": "202612280025_李梦圆19128803356的付款申请单.pdf", "rect": [190, 482, 523, 501]},
    {"ct": 50020, "name": "99.14KB", "rect": [529, 484, 576, 500]},
    {"ct": 50020, "name": "收款凭证(3).pdf", "rect": [190, 526, 290, 545]},
    {"ct": 50020, "name": "10.82MB", "rect": [295, 528, 346, 544]},
    {"ct": 50020, "name": "审批流程", "rect": [74, 602, 130, 621]},
    {"ct": 50020, "name": "审批人", "rect": [106, 637, 148, 656]},
    {"ct": 50020, "name": "·", "rect": [150, 637, 157, 656]},
    {"ct": 50020, "name": "审批中", "rect": [158, 637, 205, 656]},
    {"ct": 50020, "name": "康玉伟", "rect": [-620, -196, -620, -196]},
    {"ct": 50020, "name": "添加备注...", "rect": [-620, -196, -620, -196]},
]


def test_parse_windows_detail_reimbursement():
    noisy_nodes = [
        {"ct": 50006, "name": "要获取缺失的图片说明，请打开上下文菜单。", "rect": [74, 42, 106, 74]},
        {"ct": 50020, "name": "要获取缺失的图片说明", "rect": [50, 40, 118, 64]},
        {"ct": 50020, "name": "之前滚出屏幕的费用明细文字", "rect": [190, -120, 323, -101]},
        {"ct": 50020, "name": "额外插入的文本节点", "rect": [130, 48, 150, 66]},
    ] + SAMPLE_A_NODES
    p = parse_windows_detail(noisy_nodes, "")
    assert p["external_approval_id"] == "202612290005"
    assert p["applicant"] == "日月"
    assert p["department"] == "康玉伟的团队"
    assert p["amount"] == "6157.99"
    assert p["approval_type"] == "费用报销"
    assert p["status"] == "审批中"
    assert [d["name"] for d in p["declared_attachments"]] == ["最新报销明细12月.xlsx", "新建文件夹.rar"]
    assert len(p["flow"]) == 3
    assert p["flow"][0]["approver"] == "康玉伟"
    assert p["flow"][0]["status"] == "审批中"


def test_parse_windows_detail_purchase():
    p = parse_windows_detail(SAMPLE_B_NODES, "")
    assert p["external_approval_id"] == "202612290004"
    assert p["applicant"] == "rick"
    assert p["amount"] == "1704.06"
    assert p["approval_type"] == "采购申请"
    assert [d["name"] for d in p["declared_attachments"]] == [
        "EB_财务_费用单表(uf_expenses) (35).xlsx",
        "202612280025_李梦圆19128803356的付款申请单.pdf",
        "收款凭证(3).pdf",
    ]
    assert p["flow"] and p["flow"][0]["node_name"] == "审批人"


def test_parse_windows_detail_webview_ocr_merged_lines():
    """WebView2 OCR 模式下：附件与大小同一行、审批流程「角色·状态 + 人名·时间」混排、部门名含采购不误判类型。"""
    from adapters.wecom_win.live_collector import parse_flow_from_text

    nodes = [
        {"ct": 50020, "name": "李梦圆19128803356", "rect": [74, 45, 210, 66]},
        {"ct": 50020, "name": "的付款", "rect": [210, 45, 260, 66]},
        {"ct": 50020, "name": "申请单", "rect": [260, 45, 320, 66]},
        {"ct": 50020, "name": "审批中", "rect": [330, 45, 370, 66]},
        {"ct": 50020, "name": "审批编号", "rect": [74, 100, 130, 120]},
        {"ct": 50020, "name": "202612300021", "rect": [150, 100, 260, 120]},
        {"ct": 50020, "name": "所在部门", "rect": [74, 140, 130, 160]},
        {"ct": 50020, "name": "采购订单组", "rect": [150, 140, 250, 160]},
        {"ct": 50020, "name": "付款金额", "rect": [74, 220, 130, 240]},
        {"ct": 50020, "name": "187.5元", "rect": [150, 220, 220, 240]},
        {"ct": 50020, "name": "附件（收款 1787619509939.jpg 72.11KB", "rect": [74, 300, 360, 320]},
        {"ct": 50020, "name": "发票明细 EB_财务_费用单表(uf_expenses)(36).xlsx 1.51MB", "rect": [74, 340, 470, 360]},
        {"ct": 50020, "name": "审批流程", "rect": [74, 400, 130, 420]},
        {"ct": 50020, "name": "直接部门负责人·已同意", "rect": [100, 430, 260, 450]},
        {"ct": 50020, "name": "程欣 已同意·12/30 17:12", "rect": [130, 460, 320, 480]},
        {"ct": 50020, "name": "审批人·审批中或签", "rect": [100, 490, 260, 510]},
        {"ct": 50020, "name": "左婷", "rect": [130, 520, 180, 540]},
        {"ct": 50020, "name": "请填写审批意见", "rect": [74, 580, 200, 600]},
    ]
    p = parse_windows_detail(nodes, "")
    # 部门「采购订单组」不应把付款申请单误判为「采购申请」
    assert p["approval_type"] == "付款申请"
    names = [d["name"] for d in p["declared_attachments"]]
    assert "1787619509939.jpg" in names
    assert any("uf_expenses" in n and n.endswith(".xlsx") for n in names)
    assert [(f["approver"], f["status"], f["acted_at"]) for f in p["flow"]] == [
        ("程欣", "已同意", "12/30 17:12"),
        ("左婷", "审批中", ""),
    ]

    # 备注区（评论区）不应混进抄送人
    tail = parse_flow_from_text("审批流程\n抄送人\n任汉青\n备注 (1)\n李梦圆 12/30 17:34\n请填写审批意见")
    assert [(f["node_name"], f["approver"]) for f in tail] == [("抄送人", "任汉青")]


def test_build_catalog_entry_contract(tmp_path):
    p = parse_windows_detail(SAMPLE_B_NODES, "")
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"fake-png")
    orig = tmp_path / "原附件.pdf"
    orig.write_bytes(b"%PDF-1.4 fake")
    entry = build_catalog_entry(
        p,
        [{"name": orig.name, "path": str(orig)}],
        str(shot),
        "原文记录",
    )
    assert entry["approval_id"] == "202612290004"
    assert entry["amount"] == "1704.06"
    assert len(entry["attachments"]) == 2  # 原件 + 详情截图
    assert entry["fields"]["未下载到原件的附件名"].startswith("EB_财务_费用单表")


def test_merge_parsed_snapshots_keeps_middle_and_lower_attachments():
    top_nodes = [
        {"ct": 50020, "name": "日月", "rect": [124, 48, 152, 67]},
        {"ct": 50020, "name": "的报销", "rect": [152, 48, 194, 67]},
        {"ct": 50020, "name": "审批中", "rect": [201, 50, 236, 66]},
        {"ct": 50020, "name": "审批编号", "rect": [74, 114, 130, 133]},
        {"ct": 50020, "name": "202612290099", "rect": [158, 114, 257, 133]},
        {"ct": 50020, "name": "附件", "rect": [87, 300, 115, 319]},
        {"ct": 50020, "name": "第一张发票.pdf", "rect": [203, 310, 346, 329]},
        {"ct": 50020, "name": "55KB", "rect": [351, 312, 395, 328]},
    ]
    bot_nodes = [
        {"ct": 50020, "name": "附件", "rect": [87, 100, 115, 119]},
        {"ct": 50020, "name": "第一张发票.pdf", "rect": [203, 110, 346, 129]},
        {"ct": 50020, "name": "第二张发票.pdf", "rect": [203, 154, 346, 173]},
        {"ct": 50020, "name": "88KB", "rect": [351, 156, 395, 172]},
        {"ct": 50020, "name": "第三张发票.pdf", "rect": [203, 198, 346, 217]},
        {"ct": 50020, "name": "99KB", "rect": [351, 200, 395, 216]},
        {"ct": 50020, "name": "报销明细汇总", "rect": [87, 250, 171, 269]},
        {"ct": 50020, "name": "总费用金额", "rect": [87, 290, 143, 309]},
        {"ct": 50020, "name": "281.00元", "rect": [171, 290, 240, 309]},
    ]
    p_top = parse_windows_detail(top_nodes, "")
    p_bot = parse_windows_detail(bot_nodes, "")
    m = merge_parsed_snapshots([p_top, p_bot])
    assert m["external_approval_id"] == "202612290099"
    assert m["amount"] == "281.00"
    assert [d["name"] for d in m["declared_attachments"]] == ["第一张发票.pdf", "第二张发票.pdf", "第三张发票.pdf"]


def test_extract_approval_no_fast_check():
    assert extract_approval_no(SAMPLE_A_NODES) == "202612290005"
    # 坐标异常（如尚未完成布局）时仍可按 DOM 顺序或全文兜底提取编号
    shifted = [
        {"ct": 50020, "name": "审批编号", "rect": [0, 0, 0, 0]},
        {"ct": 50020, "name": "202612300001", "rect": [0, 0, 0, 0]},
    ]
    assert extract_approval_no(shifted, "") == "202612300001"
    assert extract_approval_no([], "审批详情\n审批编号：202612300002\n申请人：张三") == "202612300002"
    assert extract_approval_no([], "") == ""


def test_load_existing_approval_ids(tmp_path):
    from persistence.db import Approval, get_session_factory

    db_path = tmp_path / "database" / "auditor.db"
    Session = get_session_factory(db_path)
    with Session() as s:
        s.add(Approval(
            id="ap_win_1", source_app="wecom_win_live", external_approval_id="202612290005",
            approval_type="费用报销", applicant="日月", pipeline_status="AUDIT_DONE",
        ))
        s.add(Approval(
            id="ap_win_2", source_app="wecom_win_live", external_approval_id="202612290004",
            approval_type="费用报销", applicant="rick", pipeline_status="MANUAL_REVIEW",
        ))
        s.add(Approval(
            id="ap_mac_1", source_app="wecom_mac_live", external_approval_id="202612290003",
            approval_type="费用报销", applicant="张三", pipeline_status="AUDIT_DONE",
        ))
        s.commit()

    assert load_existing_approval_ids(db_path) == {"202612290005", "202612290004"}


def test_strict_cache_matching_rules(tmp_path):
    # 11.02KB -> 11281 字节附近
    decl = {"name": "最新报销明细12月.xlsx", "size_text": "11.02KB"}
    sub_ts = __import__("datetime").datetime(2026, 12, 29, 16, 37).astimezone().timestamp()
    st = tmp_path / "最新报销明细12月.xlsx"
    st.write_bytes(b"A" * 11281)
    os.utime(st, (sub_ts + 100, sub_ts + 100))

    # 重复下载的 (1) 副本，字节完全相同 -> 允许匹配
    dup = tmp_path / "最新报销明细12月(1).xlsx"
    dup.write_bytes(b"A" * 11281)
    os.utime(dup, (sub_ts + 120, sub_ts + 120))

    got, reason = match_cached_attachment_strict(decl, [st, dup], submit_time="2026/12/29 16:37", now_ts=sub_ts + 3600)
    assert got is not None and "MD5 相同" in reason

    # 字节区间外的同名文件不匹配
    bad_sz = tmp_path / "other.xlsx"
    bad_sz.write_bytes(b"A" * 12000)
    got2, _ = match_cached_attachment_strict(
        {"name": "other.xlsx", "size_text": "11.02KB"},
        [(bad_sz, bad_sz.stat().st_size, sub_ts + 100)],
        submit_time="2026/12/29 16:37",
        now_ts=sub_ts + 3600,
    )
    assert got2 is None

    # 早于单据提交前 30 分钟以上的历史同名文件不匹配（防串单）
    old_ts = sub_ts - 3600 * 5
    got3, _ = match_cached_attachment_strict(
        decl, [(st, st.stat().st_size, old_ts)], submit_time="2026/12/29 16:37", now_ts=sub_ts + 3600
    )
    assert got3 is None

    # 另一个同名、大小相近但内容不同的候选同时存在 -> 判为歧义，宁可不拿
    amb = tmp_path / "最新报销明细12月(2).xlsx"
    amb.write_bytes(b"B" * 11281)
    os.utime(amb, (sub_ts + 110, sub_ts + 110))
    got4, reason4 = match_cached_attachment_strict(
        decl, [st, amb], submit_time="2026/12/29 16:37", now_ts=sub_ts + 3600
    )
    assert got4 is None and "无法确认归属" in reason4

    # 已被前一张单据占用的缓存文件不重复分配
    got5, _ = match_cached_attachment_strict(
        decl, [(st, st.stat().st_size, sub_ts + 100)],
        submit_time="2026/12/29 16:37", now_ts=sub_ts + 3600, exclude_paths={str(st).lower()},
    )
    assert got5 is None


def test_cache_hit_is_included_in_dl_files(tmp_path, monkeypatch):
    """回归测试：缓存命中分支必须把文件加入 dl_files，不能只复制到磁盘就 continue。"""
    cache_src = tmp_path / "cache_src" / "202612280025_李梦圆付款申请单.pdf"
    cache_src.parent.mkdir(parents=True)
    cache_src.write_bytes(b"%PDF-1.4 cached original")
    import datetime
    ts = datetime.datetime(2026, 12, 29, 12, 1).astimezone().timestamp()
    os.utime(cache_src, (ts + 60, ts + 60))

    cache_index = {cache_src.name.lower(): [(cache_src, cache_src.stat().st_size, ts + 60)]}
    # guard / heartbeat 无需 Windows 窗口；若走到下载分支会抛错从而暴露问题
    monkeypatch.setattr("adapters.wecom_win.live_collector._bring_detail_front", lambda *a: (_ for _ in ()).throw(RuntimeError("should not bring front")))

    size_text = f"{cache_src.stat().st_size / 1024:.2f}KB"
    dl, notes = _download_declared_attachments(
        12345,
        [{"name": cache_src.name, "size_text": size_text}],
        "202612290002",
        tmp_path / "job",
        cache_index,
        guard=lambda: None,
        heartbeat=lambda m: None,
        submit_time="2026/12/29 12:01",
    )
    assert len(dl) == 1
    assert Path(dl[0]["path"]).exists() and Path(dl[0]["path"]).stat().st_size == cache_src.stat().st_size
    parsed = parse_windows_detail(SAMPLE_B_NODES, "")
    parsed["declared_attachments"] = [{"name": cache_src.name, "size_text": size_text}]
    entry = build_catalog_entry(parsed, dl, [], "transcript")
    names = [a["name"] for a in entry["attachments"]]
    assert cache_src.name in names


def test_truncated_ellipsis_filename_still_matched(tmp_path):
    """UIA 若返回带 … / ... 的截断附件名，解析器不丢附件，且能按前后缀+大小唯一匹配缓存。"""
    nodes = [
        {"ct": 50020, "name": "费用凭证", "rect": [74, 430, 130, 449]},
        {"ct": 50020, "name": "202612280025_李梦圆191288…", "rect": [190, 438, 452, 457]},
        {"ct": 50020, "name": "99.14KB", "rect": [457, 440, 504, 456]},
    ]
    p = parse_windows_detail(nodes, "")
    assert len(p["declared_attachments"]) == 1
    assert p["declared_attachments"][0]["size_text"] == "99.14KB"


def test_find_download_icon_selects_middle_download_button_not_eye_or_cube(monkeypatch):
    """悬停按钮 3 个图标（预览眼睛 / 下载箭头 / 立方体收藏）时必须选中间下载箭头，绝不点最右立方体。"""
    from PIL import Image
    import adapters.wecom_win.live_collector as lc

    # 构造一张 680x640 白图，在右侧画 3 组深灰色图标（位置对应用户截图：预览 ~517，下载 ~546，立方体 ~575）
    im = Image.new("L", (680, 640), 245)
    for cx in (517, 546, 575):
        for dx in range(-5, 6):
            for dy in range(-6, 7):
                im.putpixel((cx + dx, 280 + dy), 80)

    # UIA 无 ImageControl（模拟 WebView2 模式），走像素簇识别分支
    class FakeUia:
        def FindAll(self, *a):
            class R:
                Length = 0
            return R()

    class FakeEl:
        def FindAll(self, *a):
            class R:
                Length = 0
            return R()

    class FakeClient:
        IUIAutomation = type("U", (), {"ElementFromHandle": lambda self, h: FakeEl()})()

    monkeypatch.setattr("uiautomation.uiautomation._AutomationClient.instance", staticmethod(lambda: FakeClient()))
    monkeypatch.setattr(lc, "_print_window", lambda hwnd: im.convert("RGB"))
    monkeypatch.setattr("win32gui.GetWindowRect", lambda h: (0, 0, 680, 640))

    rect = lc._find_download_icon_rect(1234, 5678, 280, [160, 270, 340, 290])
    assert rect is not None
    cx = (rect[0] + rect[2]) / 2
    assert abs(cx - 546) <= 5, f"应选中中间下载图标 x≈546，实际 {cx}"


def test_truncated_ellipsis_cache_matching_extra(tmp_path):
    # 另一个节点的 … 且带完整扩展名（如 ...付款申请单.pdf）也能前后缀匹配
    cache_dir = tmp_path / "2026-12"
    cache_dir.mkdir()
    import datetime
    sub_ts = datetime.datetime(2026, 12, 29, 12, 1).astimezone().timestamp()
    real_name = "202612280025_李梦圆19128803356的付款申请单.pdf"
    f1 = cache_dir / real_name
    f1.write_bytes(b"%PDF-1.4 real")
    os.utime(f1, (sub_ts + 60, sub_ts + 60))
    size_txt = f"{f1.stat().st_size / 1024:.2f}KB"

    # 前缀… 无扩展名
    got, reason = match_cached_attachment_strict(
        {"name": "202612280025_李梦圆191288…", "size_text": size_txt}, [f1],
        submit_time="2026/12/29 12:01", now_ts=sub_ts + 3600,
    )
    assert got == f1 and "截断名" in reason

    # …中间+后缀.pdf 带后缀
    got2, _ = match_cached_attachment_strict(
        {"name": "202612280025_李…申请单.pdf", "size_text": size_txt}, [f1],
        submit_time="2026/12/29 12:01", now_ts=sub_ts + 3600,
    )
    assert got2 == f1


def test_looks_like_approval_detail_filters_reminder_and_list():
    # 真实审批单：含审批编号标签与数字编号
    real_nodes = [{"name": "审批编号"}, {"name": "202612290001"}, {"name": "提交时间"}]
    assert _looks_like_approval_detail("审批编号 202612290001", real_nodes, "202612290001")
    # 审批提醒卡片/页面：待处理审批数，没有提交时间，也不该有审批编号
    rem_nodes = [{"name": "审批提醒"}, {"name": "6"}, {"name": "待处理审批数"}]
    assert not _looks_like_approval_detail("待处理审批数 6 前往审批", rem_nodes, "")
    # 即使提醒文本里出现了别的数字串，只要没有「审批编号」标签也排除
    fake_id_nodes = [{"name": "20261229"}, {"name": "待处理审批数"}]
    assert not _looks_like_approval_detail("提醒列表 20261229 待处理审批数", fake_id_nodes, "20261229")


def test_extract_detail_status():
    nodes = [
        {"name": "日月的报销", "rect": [124, 48, 200, 67]},
        {"name": "已驳回", "rect": [206, 50, 250, 66]},
        {"name": "审批编号", "rect": [74, 114, 130, 133]},
        {"name": "202612290099", "rect": [158, 114, 257, 133]},
    ]
    assert extract_detail_status(nodes) == "已驳回"
    # 回退到 DOM 顺序在审批编号之前的状态
    nodes2 = [{"name": "已通过", "rect": [0, 0, 0, 0]}, {"name": "审批编号"}]
    assert extract_detail_status(nodes2) == "已通过"


def test_decide_scan_action_pending_only_and_dedup():
    existing_pending = {"100"}
    existing_all = {"100", "200", "300"}
    # 已通过/已同意/已驳回的新单：跳过继续翻，不触发停止
    for st in ("已通过", "已同意", "已驳回", "已撤回"):
        act, _ = decide_scan_action("999", st, existing_pending, existing_all, set())
        assert act == "skip"
    # 新审批中单据：抓取
    act, _ = decide_scan_action("101", "审批中", existing_pending, existing_all, set())
    assert act == "capture"
    # 已抓过的审批中单据：停止翻页
    act, _ = decide_scan_action("100", "审批中", existing_pending, existing_all, set())
    assert act == "stop"
    # 本次已抓过的循环回绕：停止
    act, _ = decide_scan_action("101", "审批中", existing_pending, existing_all, {"101"})
    assert act == "stop"
    # 库里有、但当前变成已通过/驳回的：顺路更新库中状态而不重抓附件，也不提前终止
    act, _ = decide_scan_action("300", "已通过", existing_pending, existing_all, set())
    assert act == "sync_status"
