from __future__ import annotations

import json
from unittest.mock import patch

import pytest
import yaml

import core.config as core_cfg
from app.ai_settings import get_ai_settings_view, save_ai_settings, run_ai_connection_test


def test_save_ai_settings_preserves_key_when_blank_and_hot_updates_cfg(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    local_fp = cfg_dir / "local.yaml"
    local_fp.write_text("ai_assist:\n  api_key: sk-original-123456\n  base_url: https://old.example.com/v1\n", encoding="utf-8")
    monkeypatch.setattr(core_cfg, "PROJECT_ROOT", tmp_path)

    cfg = {
        "ai_assist": {"enabled": True, "base_url": "https://old.example.com/v1", "model": "old-model", "api_key": "sk-original-123456"},
        "ocr": {"vision_fallback": True},
    }

    # 1) 留空密钥保存 -> 不覆盖原密钥，但接口地址和模型热更新
    res = save_ai_settings(cfg, {"base_url": "https://api.moonshot.cn/v1/", "model": "kimi-latest", "api_key": "", "timeout_sec": 45})
    assert res["ok"] is True
    assert cfg["ai_assist"]["api_key"] == "sk-original-123456"
    assert cfg["ai_assist"]["base_url"] == "https://api.moonshot.cn/v1"
    assert cfg["ai_assist"]["model"] == "kimi-latest"
    assert cfg["ai_assist"]["timeout_sec"] == 45

    saved = yaml.safe_load(local_fp.read_text(encoding="utf-8"))
    assert saved["ai_assist"]["api_key"] == "sk-original-123456"
    assert saved["ai_assist"]["api_key_env"] == ""

    # 2) 视图只返回脱敏密钥，绝不把完整密钥返回给前端
    view = get_ai_settings_view(cfg)
    assert view["has_api_key"] is True
    assert "sk-original-123456" not in json.dumps(view)
    assert view["api_key_masked"].endswith("3456")

    # 3) 换一个新密钥并关闭视觉兜底 -> 保存新密钥
    save_ai_settings(cfg, {"base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4v-flash", "api_key": "new-zhipu-key-999", "vision_fallback": False})
    assert cfg["ai_assist"]["api_key"] == "new-zhipu-key-999"
    assert cfg["ocr"]["vision_fallback"] is False
    saved2 = yaml.safe_load(local_fp.read_text(encoding="utf-8"))
    assert saved2["ai_assist"]["api_key"] == "new-zhipu-key-999"
    assert saved2["ocr"]["vision_fallback"] is False


def test_test_ai_connection_sends_bearer_and_parses_reply(monkeypatch):
    fake_resp = {"choices": [{"message": {"role": "assistant", "content": "正常"}}]}

    class FakeHTTPResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(fake_resp).encode("utf-8")

    captured = {}

    def fake_urlopen(req, timeout=0):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return FakeHTTPResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    out = run_ai_connection_test({"base_url": "https://api.deepseek.com/v1/", "model": "deepseek-chat", "api_key": "sk-ds-test123"})
    assert out["ok"] is True
    assert "正常" in out["reply"]
    assert captured["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-ds-test123"
    assert captured["body"]["model"] == "deepseek-chat"


def test_save_ai_settings_requires_base_url_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(core_cfg, "PROJECT_ROOT", tmp_path)
    cfg = {"ai_assist": {}}
    with pytest.raises(ValueError):
        save_ai_settings(cfg, {"enabled": True, "base_url": "", "model": "abc"})
