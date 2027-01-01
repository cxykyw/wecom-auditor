import time
from pathlib import Path

from adapters.wecom_win.live_collector import (
    extract_declared_attachment_count,
    match_cached_attachments_by_time_window,
    parse_windows_detail,
    merge_parsed_snapshots,
)


def test_extract_declared_attachment_count_formats():
    assert extract_declared_attachment_count("费用金额 920元\n附件（3）\n审批流程") == 3
    assert extract_declared_attachment_count("付款申请\n附件(19)\n共 19 个文件") == 19
    assert extract_declared_attachment_count("附件\n(4)\n请填写审批意见", [{"name": "附件"}, {"name": "(4)"}]) == 4
    assert extract_declared_attachment_count("附件\n共 7 个文件") == 7
    # 不把「共7页」「3笔行程」误判成附件数
    assert extract_declared_attachment_count("共7页 第1页\n共3笔行程合计1825元") == 0
    # 非数字括号不误判
    assert extract_declared_attachment_count("附件（收款\n无附件") == 0


def test_parse_and_merge_declared_count():
    nodes = [
        {"ct": 50020, "name": "审批编号", "rect": [87, 200, 143, 219]},
        {"ct": 50020, "name": "202612300001", "rect": [171, 200, 260, 219]},
        {"ct": 50020, "name": "付款金额", "rect": [87, 260, 143, 279]},
        {"ct": 50020, "name": "1787.63元", "rect": [171, 260, 241, 279]},
        {"ct": 50020, "name": "附件（3）", "rect": [87, 300, 135, 319]},
        {"ct": 50020, "name": "第一张.pdf", "rect": [150, 300, 240, 319]},
        {"ct": 50020, "name": "100KB", "rect": [250, 300, 300, 319]},
    ]
    p1 = parse_windows_detail(nodes, "附件（3）\n第一张.pdf 100KB")
    assert p1["declared_attachment_count"] == 3
    assert len(p1["declared_attachments"]) == 1

    p2 = dict(p1)
    p2["declared_attachments"] = [{"name": "第二张.pdf", "size_text": "200KB"}, {"name": "第三张.pdf", "size_text": "300KB"}]
    m = merge_parsed_snapshots([p1, p2])
    assert m["declared_attachment_count"] == 3
    assert len(m["declared_attachments"]) == 3


def test_match_cached_by_time_window_only_tight_cluster(tmp_path):
    submit_dt = "2026-12-20T10:00:00"
    # 构造提交前 5 分钟落的 2 个目标文件 + 30 分钟前的 2 个无关文件
    from datetime import datetime, timezone, timedelta
    tz = timezone(timedelta(hours=8))
    sub_ts = datetime.fromisoformat(submit_dt).replace(tzinfo=tz).timestamp()
    cache_index = {}
    for i, (offset_min, name) in enumerate([
        (-5, "a.pdf"), (-4, "b.pdf"), (-35, "old1.pdf"), (-36, "old2.pdf"),
    ]):
        p = tmp_path / name
        p.write_bytes(b"dummy")
        mt = sub_ts + offset_min * 60
        import os
        os.utime(p, (mt, mt))
        cache_index.setdefault(name, []).append((p, p.stat().st_size, mt))

    # 真实场景：已有 1 个（例如清单已拿到 a.pdf 并复制成功），声明 3 个 -> 缺 2 个，应该从剩下未使用的缓存里补齐
    used_a = str(tmp_path / "a.pdf")
    got = match_cached_attachments_by_time_window(3, [used_a], cache_index, submit_time=submit_dt)
    assert sorted(p.name for p in got) == ["b.pdf", "old1.pdf"]  # 缺口为2时严格按时间最近簇补齐2个（不超额拿第4个）

    # 若声明总数就是 2 个（只缺 1 个 b.pdf），则严格只补最近的 b.pdf，绝不带进 old1.pdf
    got1 = match_cached_attachments_by_time_window(2, [used_a], cache_index, submit_time=submit_dt)
    assert [p.name for p in got1] == ["b.pdf"]

    # 若目标数已够，返回空
    assert match_cached_attachments_by_time_window(1, [str(tmp_path / "a.pdf")], cache_index, submit_time=submit_dt) == []
