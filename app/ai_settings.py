"""AI 接口（OpenAI 兼容平台）设置：读取脱敏配置、保存到 config/local.yaml 热生效、连接测试。"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

import core.config as core_cfg
import core.config as _core_cfg
from audit.ai_assist import get_ai_config

PROVIDER_PRESETS = [
    {
        "id": "custom",
        "name": "自定义 / OpenAI 兼容中转站",
        "base_url": "",
        "model": "",
        "hint": "填写平台提供的 OpenAI 兼容地址（通常以 /v1 结尾）与支持视觉的模型名",
    },
    {
        "id": "moonshot",
        "name": "Kimi / Moonshot（月之暗面）",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "kimi-latest",
        "hint": "视觉兜底建议选支持图片输入的模型（如 kimi-latest 或视觉模型）",
    },
    {
        "id": "zhipu",
        "name": "智谱 AI（BigModel）",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-flash",
        "hint": "glm-4v-flash 支持图片识别；文本复核也可换 glm-4-flash",
    },
    {
        "id": "dashscope",
        "name": "阿里云百炼（通义千问）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-plus",
        "hint": "qwen-vl-plus / qwen-vl-max 支持票据图片识别",
    },
    {
        "id": "deepseek",
        "name": "DeepSeek（文本复核）",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "hint": "DeepSeek 文本模型擅长文字复核；不支持图片输入，票据视觉兜底需配合多模态模型",
    },
    {
        "id": "siliconflow",
        "name": "硅基流动 SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-VL-72B-Instruct",
        "hint": "可选 Qwen/Qwen2.5-VL-32B-Instruct 等多模态模型",
    },
    {
        "id": "openai",
        "name": "OpenAI 官方",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "hint": "gpt-4o-mini / gpt-4o 支持文本与图片识别",
    },
    {
        "id": "ollama",
        "name": "本地 Ollama（免费离线）",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "hint": "本地模型通常免 API Key；票据视觉需拉取 qwen2.5vl 等多模态模型",
    },
]


def get_ai_settings_view(cfg: dict) -> dict[str, Any]:
    ai = get_ai_config(cfg)
    ocr_cfg = cfg.get("ocr", {})
    api_key = str(ai.get("api_key") or "")
    return {
        "enabled": bool(ai.get("enabled")),
        "auto": bool(ai.get("auto", True)),
        "base_url": str(ai.get("base_url") or ""),
        "model": str(ai.get("model") or ""),
        "has_api_key": bool(api_key),
        "api_key_masked": ("***" + api_key[-4:]) if len(api_key) >= 8 else ("已配置" if api_key else ""),
        "timeout_sec": int(ai.get("timeout_sec", 90) or 90),
        "vision_fallback": bool(ocr_cfg.get("vision_fallback", True)),
        "use_gpu": ocr_cfg.get("use_gpu", "auto"),
        "gpu_status": __import__("ingestion.ocr", fromlist=["RapidOCRLocal"]).RapidOCRLocal.gpu_status(),
        "presets": PROVIDER_PRESETS,
        "token_usage": __import__("app.token_usage", fromlist=["get_token_usage_summary"]).get_token_usage_summary(),
    }


def save_ai_settings(cfg: dict, body: dict[str, Any]) -> dict[str, Any]:
    base_url = str(body.get("base_url", cfg.get("ai_assist", {}).get("base_url", ""))).strip().rstrip("/")
    model = str(body.get("model", cfg.get("ai_assist", {}).get("model", ""))).strip()
    timeout_sec = int(body.get("timeout_sec", 90) or 90)
    timeout_sec = max(10, min(timeout_sec, 600))
    enabled = bool(body.get("enabled", True))
    vision_fallback = bool(body.get("vision_fallback", True))
    raw_gpu = body.get("use_gpu", cfg.get("ocr", {}).get("use_gpu", "auto"))
    use_gpu = "auto" if (raw_gpu in ("auto", None, "")) else (True if raw_gpu is True or str(raw_gpu) in ("true", "1") else False)

    if enabled and not base_url:
        raise ValueError("启用 AI 复核时必须填写接口地址 base_url（例如 https://api.moonshot.cn/v1）")
    if enabled and not model:
        raise ValueError("启用 AI 复核时必须填写模型名称 model")

    # 密钥处理：传空字符串表示「不修改原密钥」（除非显式 clear_api_key=True）
    ai_prev = cfg.get("ai_assist", {})
    current_key = str(get_ai_config(cfg).get("api_key") or "")
    raw_key = str(body.get("api_key") or "").strip()
    if body.get("clear_api_key"):
        api_key = ""
    elif raw_key and not raw_key.startswith("***"):
        api_key = raw_key
    else:
        api_key = current_key

    ai_patch: dict[str, Any] = {
        "enabled": enabled,
        "auto": True,
        "base_url": base_url,
        "model": model,
        "timeout_sec": timeout_sec,
        # 界面配置了密钥后，清空 api_key_env 避免旧环境变量把界面密钥覆盖掉
        "api_key_env": "",
    }
    if api_key or body.get("clear_api_key"):
        ai_patch["api_key"] = api_key
    elif current_key:
        ai_patch["api_key"] = current_key

    # 若启用 AI 但密钥为空，提示本地 Ollama 场景可免密钥，不强行拦截
    _core_cfg.save_local_override({"ai_assist": ai_patch, "ocr": {"vision_fallback": vision_fallback, "use_gpu": use_gpu}})

    # 就地更新内存字典，让所有共享 cfg 引用的 OCR/Runner 实例立即读到新配置
    ai_prev.update(ai_patch)
    ocr_now = cfg.setdefault("ocr", {})
    ocr_now["vision_fallback"] = vision_fallback
    ocr_now["use_gpu"] = use_gpu

    return {"ok": True, "settings": get_ai_settings_view(cfg), "message": "AI 接口设置已保存并立即生效"}


def run_ai_connection_test(body: dict[str, Any]) -> dict[str, Any]:
    """用用户当前填写（或已保存）的配置发一条轻量请求，验证平台连通性、密钥和模型名。"""
    from audit.ai_assist import get_ai_config

    cfg = core_cfg.load_config()
    cur = get_ai_config(cfg)
    base_url = str(body.get("base_url") or cur.get("base_url") or "").strip().rstrip("/")
    model = str(body.get("model") or cur.get("model") or "").strip()
    raw_key = str(body.get("api_key") or "").strip()
    if not raw_key or raw_key.startswith("***"):
        api_key = str(cur.get("api_key") or "")
    else:
        api_key = raw_key
    timeout = max(10, min(int(body.get("timeout_sec") or 45), 90))

    if not base_url or not model:
        raise ValueError("请先填写接口地址（base_url）和模型名称（model）")

    # 本地 Ollama 通常免 Key，非本地或 Key 非空则带 Bearer 头
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "请只回复两个字：正常"}],
        "max_tokens": 128,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key

    t0 = time.time()
    req = urllib.request.Request(
        base_url + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        try:
            from app.token_usage import record_usage_from_resp
            record_usage_from_resp(data, "test")
        except Exception:
            pass
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"平台返回 HTTP {exc.code}：{detail}") from exc
    except Exception as exc:
        raise RuntimeError(f"无法连接到接口地址 {base_url}：{exc}") from exc

    elapsed = round(time.time() - t0, 2)
    msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
    content = (msg.get("content") or "").strip()
    return {
        "ok": True,
        "elapsed_sec": elapsed,
        "reply": content[:120] or "（模型返回为空，连接与密钥验证通过）",
        "message": f"连接成功！耗时 {elapsed}s，模型回复：{content[:80] or 'OK'}",
    }
