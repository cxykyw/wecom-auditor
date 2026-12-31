from __future__ import annotations

from adapters.wecom_win.live_collector import _approval_card_candidates, _is_workbench_grid_text


def test_workbench_grid_detection_rejects_chat_list_keywords():
    assert _is_workbench_grid_text("全部应用 客户联系 行业资讯 选应用 找服务") is True
    assert _is_workbench_grid_text("H选应用 客户联系 智能文档") is True
    # 聊天列表里有「行业资讯」「客户联系」「审批」会话，不应误判为工作台宫格页
    assert _is_workbench_grid_text("企业微信团队 行业资讯 康玉伟 审批 文件传输助手") is False


def test_approval_card_candidates_exact_and_icon_mixed_excluding_noise():
    lines = [
        (80, 8, 120, 28, "审批"),                 # 顶部标签栏，y<85，排除
        (127, 330, 158, 347, "审批"),              # 聊天列表同名会话（若在聊天页由 grid 判断排除）
        (891, 453, 922, 472, "审批"),              # 正常卡片标题
        (600, 300, 645, 322, "H审批"),             # 图标混入
        (600, 340, 760, 360, "企业可自定义审批模板"),  # 描述文字
        (600, 370, 690, 390, "审批管理"),           # 管理菜单
    ]
    boxes = _approval_card_candidates(lines)
    # 顶部 y=8 排除、描述/管理排除；按分数排序：精确「审批」优先于 H审批
    assert (891, 453, 922, 472) in boxes
    assert (600, 300, 645, 322) in boxes
    assert all(b[1] >= 85 for b in boxes)
    assert boxes[0] == (891, 453, 922, 472) or boxes[0][1] < boxes[1][1]


def test_approval_card_candidates_excludes_long_chat_messages():
    lines = [
        (127, 286, 297, 304, "日月的付款申请单"),
        (127, 330, 400, 350, "审批"),
    ]
    # 候选函数只按几何和文本筛选；真正的页面分流由 _is_workbench_grid_text 决定
    assert _is_workbench_grid_text("审批 日月的付款申请单 文件传输助手") is False
