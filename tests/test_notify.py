from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.notify import (
    NotifyStore,
    build_payload,
    build_run_summary_message,
    detect_channel,
    mask_url,
    normalize_notify_config,
    normalize_webhook_input,
    send_webhook,
)


def test_channel_detection_and_masking():
    wx = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=12345678-abcd-efgh"
    assert detect_channel(wx, "auto") == "wecom"
    assert detect_channel("https://open.feishu.cn/open-apis/bot/v2/hook/abc", "auto") == "feishu"
    assert detect_channel("https://oapi.dingtalk.com/robot/send?access_token=xyz", "auto") == "dingtalk"
    assert detect_channel("https://example.com/hook", "auto") == "custom"
    masked = mask_url(wx)
    assert "1234****efgh" in masked and "12345678-abcd-efgh" not in masked


def test_build_payload_formats():
    p_wx = build_payload("wecom", "标题", "正文MD", "正文纯文本")
    assert p_wx["msgtype"] == "markdown" and "标题" in p_wx["markdown"]["content"]

    p_fs = build_payload("feishu", "标题", "正文MD", "正文纯文本", secret="s3cr3t")
    assert p_fs["msg_type"] == "interactive" and "sign" in p_fs and "timestamp" in p_fs

    p_dd = build_payload("dingtalk", "标题", "正文MD", "正文纯文本")
    assert p_dd["msgtype"] == "markdown" and p_dd["markdown"]["title"] == "标题"


def test_summary_message_includes_amount_diff():
    title, md, plain = build_run_summary_message({
        "status_kind": "done",
        "new_count": 3,
        "amount_mismatches": [{"applicant": "日月", "amount": "6157.99", "diff": "16.59"}],
        "amount_reviews": [{"applicant": "李四", "amount": "920", "msg": "未识别票据金额"}],
        "trigger_label": "定时自动抓取",
        "time": "2026-12-31 14:00:00",
    })
    assert "1 单金额不一致" in title
    assert "日月" in md and "16.59" in md and "李四" in md
    assert "16.59" in plain


def test_notify_config_validation(tmp_path):
    with pytest.raises(ValueError):
        normalize_notify_config({"enabled": True, "webhook_url": ""})
    with pytest.raises(ValueError):
        normalize_notify_config({"enabled": True, "webhook_url": "not a valid url !"})
    store = NotifyStore(tmp_path)
    saved = store.save({"enabled": True, "webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc", "only_when_issues": True})
    assert saved["only_when_issues"] is True
    assert NotifyStore(tmp_path).load()["enabled"] is True


def test_send_webhook_against_local_receiver():
    received = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8")
            received.append(json.loads(body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"errcode":0,"errmsg":"ok"}')

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/webhook?key=test"
        ok, msg = send_webhook(url, "wecom", "测试", "**正文**", "纯文本")
        assert ok is True, msg
        assert received[0]["msgtype"] == "markdown"
        assert "**正文**" in received[0]["markdown"]["content"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_wecom_aibot_channel_config_and_send(monkeypatch, tmp_path):
    """智能机器人私聊推送：允许 webhook_url 留空（发给授权人自己），发送时调用 wecom-cli markdown 发送。"""
    cfg = normalize_notify_config({"enabled": True, "channel": "wecom_aibot", "webhook_url": ""})
    assert cfg["enabled"] is True and cfg["channel"] == "wecom_aibot" and cfg["webhook_url"] == ""

    store = NotifyStore(tmp_path)
    saved = store.save({"enabled": True, "channel": "wecom_aibot", "webhook_url": "ZhangSan01"})
    assert saved["webhook_url"] == "ZhangSan01"

    import app.wecom_aibot_push as wp

    sent_calls = []
    def fake_run(args, timeout=20):
        sent_calls.append(args)
        return 0, '{"errcode": 0}', ""

    monkeypatch.setattr(wp, "run_wecom_cli", fake_run)
    ok, msg = send_webhook("ZhangSan01", "wecom_aibot", "测试标题", "正文 **加粗**", "正文")
    assert ok is True, msg
    assert sent_calls and sent_calls[0][:3] == ["message", "aibot", "send"]
    payload = json.loads(sent_calls[0][4])
    assert payload["chat_id"] == "ZhangSan01" and payload["msg_type"] == "markdown"
    assert "测试标题" in payload["markdown"]["content"]


def test_resolve_owner_chat_id_parses_context(monkeypatch):
    import app.wecom_aibot_push as wp

    def fake_run(args, timeout=25):
        ctx = (
            "<extra_identity_context>\n机器人身份：\n名字：rick的机器人\nID：aibf2luxx4zVxkwZQ1D1JB3mxlQMx7UX5HN\n"
            "授权真人用户身份：\n名字：rick  \nID：wosvgxEwAAx2i4gEhyCx6b1YxlR8Wsjg\n"
            "CLI 调用一定由你的机器人身份代用户执行。\n</extra_identity_context>"
        )
        return 0, json.dumps({"extra_identity_context": ctx}), ""

    monkeypatch.setattr(wp, "run_wecom_cli", fake_run)
    cid, label = wp.resolve_owner_chat_id()
    assert cid == "wosvgxEwAAx2i4gEhyCx6b1YxlR8Wsjg" and "rick" in label and "私聊" in label


def test_normalize_webhook_input_simplified_keys():
    u, ch = normalize_webhook_input("9a8b7c6d-1234-5678-9012-abcdef123456", "auto")
    assert u == "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=9a8b7c6d-1234-5678-9012-abcdef123456"
    assert ch == "wecom"

    u2, ch2 = normalize_webhook_input("[机器人](https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdefgh1234)", "auto")
    assert u2 == "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdefgh1234"
    assert ch2 == "wecom"

    u3, ch3 = normalize_webhook_input("my_pushplus_token_32chars_xxxxxx", "pushplus")
    assert ch3 == "pushplus"
    assert u3 == "my_pushplus_token_32chars_xxxxxx"


def test_wecom_keyword_fallback_and_mention(monkeypatch):
    import app.notify as notify_mod

    calls = []

    def fake_post(url, body, timeout):
        calls.append((url, body))
        # 第一次 markdown 因关键词被拒（errcode=93000 或 errmsg 含 keyword）
        if len(calls) == 1:
            return True, {"errcode": 93000, "errmsg": "not allowed keyword"}
        return True, {"errcode": 0, "errmsg": "ok"}

    monkeypatch.setattr(notify_mod, "_post_json", fake_post)
    ok, msg = send_webhook("abcdef12345678", "wecom", "审批抓取完成", "**MD**", "纯文本内容", keyword="审批")
    assert ok is True
    assert "兜底" in msg
    assert len(calls) == 2
    assert calls[1][1]["msgtype"] == "text"
    assert "审批" in calls[1][1]["text"]["content"]

    # @手机号测试：应直接走 text + mentioned_mobile_list
    calls.clear()
    monkeypatch.setattr(notify_mod, "_post_json", lambda u, b, t: (calls.append(b) or (True, {"errcode": 0, "errmsg": "ok"})))
    ok3, _ = send_webhook("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdef123456", "wecom", "标题", "MD", "正文", mention_mobiles="13800000000")
    assert ok3 is True
    assert calls[0]["msgtype"] == "text"
    assert calls[0]["text"]["mentioned_mobile_list"] == ["13800000000"]


def test_pushplus_token_payload(monkeypatch):
    import app.notify as notify_mod

    captured = {}

    def fake_post(url, body, timeout):
        captured["url"] = url
        captured["body"] = body
        return True, {"code": 200, "msg": "请求成功"}

    monkeypatch.setattr(notify_mod, "_post_json", fake_post)
    ok, msg = send_webhook("tok1234567890abcd", "pushplus", "审批抓取完成", "**正文**", "纯文本")
    assert ok is True
    assert captured["url"] == "https://www.pushplus.plus/send"
    assert captured["body"]["token"] == "tok1234567890abcd"
    assert captured["body"]["channel"] == "wechat"
