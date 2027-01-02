"""抓取完成消息推送（参考开源社区 Uptime Kuma / Apprise 主流实现）：

- 主推「企业微信群机器人」：粘贴完整 Webhook 或只粘贴 key 即可，内置关键词兜底重发。
- 补充「推送给个人微信（PushPlus / WxPusher SPT）」：不想建群时扫码关注公众号即可私聊收到通知。
- 同时兼容飞书群机器人、钉钉群机器人、自定义 Webhook。

配置保存在当前数据目录的 notify_config.json 中（跟随数据目录迁移），不依赖外部推送平台/公网回调。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

DEFAULT_NOTIFY_CONFIG: dict[str, Any] = {
    "enabled": False,
    "webhook_url": "",
    "channel": "auto",           # auto | wecom | wecom_aibot | pushplus | wxpusher | feishu | dingtalk | custom
    "on_scheduled": True,        # 定时自动抓取完成后推送
    "on_manual": False,          # 手动点击「开始抓取」完成后也推送
    "only_when_issues": False,   # 仅在有新单、金额异常或抓取失败时推送（静默空轮次）
    "notify_skipped": True,      # 定时任务被跳过（如企微未登录）时推送提醒
    "mention_mobiles": "",       # 有金额异常/抓取失败时 @ 的手机号（逗号分隔，仅企微机器人支持）
    "keyword": "审批",           # 企微机器人开启关键词安全校验时的兜底关键词
}

CHANNEL_NAMES = {
    "auto": "自动识别",
    "wecom": "企业微信群机器人（群 Webhook）",
    "wecom_aibot": "企业微信智能机器人私聊推送（免建群 · 官方 wecom-cli）",
    "pushplus": "个人微信私聊推送（PushPlus 扫码关注即可）",
    "wxpusher": "个人微信私聊推送（WxPusher SPT）",
    "feishu": "飞书群机器人",
    "dingtalk": "钉钉群机器人",
    "custom": "自定义 Webhook",
}


_WECOM_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_UUIDISH_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def normalize_webhook_input(raw: str, channel: str = "auto") -> tuple[str, str]:
    """把用户粘贴的内容标准化为 (webhook_url, 判定后的 channel)。

    支持极简输入：
    - 只粘贴企微机器人的 key（或 UUID） → 自动拼成完整企微 Webhook；
    - 粘贴了 markdown 格式的超链接 [文案](https://qyapi...) → 自动提取括号里的 URL；
    - 选择 PushPlus 时只填 token → 自动拼成 PushPlus 发送接口。
    """
    s = str(raw or "").strip()
    ch = channel if channel in CHANNEL_NAMES else "auto"
    if not s:
        return "", ch
    # 提取 markdown 链接 [xxx](url) 或尖括号 <url>
    m_link = re.search(r"\((https?://[^)\s]+)\)", s) or re.search(r"<(https?://[^>\s]+)>", s)
    if m_link:
        s = m_link.group(1)
    s = s.strip().strip('"').strip("'")

    # 企微 key 前缀（如 key=xxxx 或 ?key=xxxx）
    if s.startswith("key="):
        s = s[4:]
    # 如果只粘贴了 key（或 UUID）且没填具体平台，默认识别为企微机器人（最简便）
    is_plain_key = bool(_UUIDISH_RE.fullmatch(s) or (_WECOM_KEY_RE.fullmatch(s) and not s.startswith(("http://", "https://"))))
    if is_plain_key and ch in ("auto", "wecom"):
        return f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={s}", "wecom"
    if is_plain_key and ch == "pushplus":
        return s, "pushplus"
    if is_plain_key and ch == "wxpusher":
        return s, "wxpusher"
    if ch == "auto" and s.startswith(("http://", "https://")):
        detected = detect_channel(s, "auto")
        if detected != "custom":
            return s, detected
    if ch == "pushplus" and s.startswith("http"):
        return s, ch
    return s, ch


def detect_channel(url: str, configured: str = "auto") -> str:
    if url and (url.startswith("SPT_") or url.strip().startswith("spt:")):
        return "wxpusher"
    if configured and configured != "auto":
        return configured
    u = (url or "").lower()
    if "qyapi.weixin.qq.com" in u:
        return "wecom"
    if "pushplus" in u:
        return "pushplus"
    if "wxpusher" in u:
        return "wxpusher"
    if "open.feishu.cn" in u or "open.larksuite.com" in u:
        return "feishu"
    if "oapi.dingtalk.com" in u:
        return "dingtalk"
    return "custom"


def normalize_notify_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_NOTIFY_CONFIG)
    if raw:
        cfg.update({k: v for k, v in raw.items() if k in DEFAULT_NOTIFY_CONFIG})
    cfg["enabled"] = bool(cfg.get("enabled", False))
    ch = str(cfg.get("channel") or "auto")
    if ch not in CHANNEL_NAMES:
        ch = "auto"
    if ch == "wecom_aibot":
        # 智能机器人私聊推送：webhook_url 字段复用为可选的目标 chat_id（留空=发给授权人本人），不做 URL 格式校验
        cfg["webhook_url"] = str(cfg.get("webhook_url") or "").strip()
        cfg["channel"] = "wecom_aibot"
        cfg["on_scheduled"] = bool(cfg.get("on_scheduled", True))
        cfg["on_manual"] = bool(cfg.get("on_manual", False))
        cfg["only_when_issues"] = bool(cfg.get("only_when_issues", False))
        cfg["notify_skipped"] = bool(cfg.get("notify_skipped", True))
        cfg["mention_mobiles"] = str(cfg.get("mention_mobiles") or "").strip()
        cfg["keyword"] = str(cfg.get("keyword") or "审批").strip() or "审批"
        return cfg

    norm_url, norm_ch = normalize_webhook_input(str(cfg.get("webhook_url") or ""), ch)
    cfg["webhook_url"] = norm_url
    cfg["channel"] = norm_ch if ch in ("auto", "wecom", "pushplus", "wxpusher") and norm_ch else ch
    cfg["on_scheduled"] = bool(cfg.get("on_scheduled", True))
    cfg["on_manual"] = bool(cfg.get("on_manual", False))
    cfg["only_when_issues"] = bool(cfg.get("only_when_issues", False))
    cfg["notify_skipped"] = bool(cfg.get("notify_skipped", True))
    cfg["mention_mobiles"] = str(cfg.get("mention_mobiles") or "").strip()
    cfg["keyword"] = str(cfg.get("keyword") or "审批").strip() or "审批"
    if cfg["enabled"] and not cfg["webhook_url"]:
        raise ValueError("开启消息推送时请填写群机器人 Webhook / key 或推送 token")
    if cfg["webhook_url"] and not cfg["webhook_url"].startswith(("http://", "https://")) and cfg["channel"] != "wxpusher" and not cfg["webhook_url"].startswith("SPT_"):
        raise ValueError("无法识别的地址格式，请粘贴完整 Webhook 链接或机器人 key")
    return cfg


def mask_url(url: str) -> str:
    if not url:
        return ""
    if url.startswith("SPT_") or len(url) < 60 and "://" not in url:
        return (url[:4] + "****" + url[-3:]) if len(url) > 8 else "****"
    u = urlparse(url)
    key = "key" if "key=" in u.query else ("access_token" if "access_token=" in u.query else "")
    if not key:
        return (url[:20] + "****" + url[-6:]) if len(url) > 30 else "****"
    q = parse_qs(u.query)
    vals = q.get(key) or []
    masked = []
    for v in vals:
        if len(v) >= 8:
            masked.append(v[:4] + "****" + v[-4:])
        else:
            masked.append("****")
    q[key] = masked
    new_query = urlencode(q, doseq=True, safe="*")
    return urlunparse((u.scheme, u.netloc, u.path, u.params, new_query, u.fragment))


class NotifyStore:
    def __init__(self, root_dir: Path | Any):
        self._root_dir = root_dir

    def path(self) -> Path:
        base = self._root_dir() if callable(self._root_dir) else self._root_dir
        return Path(base) / "notify_config.json"

    def load(self) -> dict[str, Any]:
        p = self.path()
        if p.is_file():
            try:
                return normalize_notify_config(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                pass
        return normalize_notify_config({})

    def save(self, raw: dict[str, Any]) -> dict[str, Any]:
        clean = normalize_notify_config(raw)
        p = self.path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
        return clean


def build_payload(
    channel: str,
    title: str,
    markdown_text: str,
    plain_text: str,
    secret: str = "",
) -> dict[str, Any]:
    if channel == "wecom":
        # 企微 markdown 上限 4096 字节（社区库如 Apprise 取保守 2048 字节预算），此处取 3800 字节安全截断
        content = f"**{title}**\n{markdown_text}"
        b = content.encode("utf-8")
        if len(b) > 3800:
            content = b[:3800].decode("utf-8", errors="ignore") + "\n…（内容过长已截断，请查看工作台）"
        return {"msgtype": "markdown", "markdown": {"content": content}}
    if channel == "feishu":
        payload: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": markdown_text}}],
            },
        }
        if secret:
            ts = str(int(time.time()))
            sign = base64.b64encode(hmac.new(f"{ts}\n{secret}".encode("utf-8"), b"", hashlib.sha256).digest()).decode("utf-8")
            payload["timestamp"] = ts
            payload["sign"] = sign
        return payload
    if channel == "dingtalk":
        return {"msgtype": "markdown", "markdown": {"title": title, "text": f"### {title}\n\n{markdown_text}"}}
    return {"title": title, "text": plain_text, "markdown": markdown_text, "timestamp": int(time.time())}


def _post_json(target_url: str, body: dict[str, Any], timeout: int) -> tuple[bool, dict | str]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(target_url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return True, json.loads(raw)
            except Exception:
                return (200 <= resp.status < 300), f"HTTP {resp.status}: {raw[:120]}"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:180]
        return False, f"HTTP {exc.code}：{detail}"
    except Exception as exc:
        return False, f"网络请求失败：{exc}"


def _parse_channel_reply(ch: str, ok_http: bool, parsed: dict | str) -> tuple[bool, str]:
    if not ok_http:
        return False, str(parsed)
    if isinstance(parsed, dict):
        if ch == "pushplus":
            code = parsed.get("code")
            if code in (200, 1000, 0):
                return True, "推送成功（PushPlus 已受理，稍后将在你微信收到公众号推送）"
            return False, f"PushPlus 推送失败：{parsed.get('msg') or parsed}"
        if ch == "wxpusher":
            code = parsed.get("code")
            if code == 1000:
                return True, "推送成功（WxPusher 已受理）"
            return False, f"WxPusher 推送失败：{parsed.get('msg') or parsed}"
        if "errcode" in parsed and parsed.get("errcode") != 0:
            err = parsed.get("errmsg") or parsed
            return False, f"__ERRCODE__{parsed.get('errcode')}__{err}"
        if "code" in parsed and parsed.get("code") not in (0, None) and ch == "feishu":
            return False, f"飞书推送失败：{parsed.get('msg') or parsed}"
        return True, f"推送成功（{CHANNEL_NAMES.get(ch, ch)}）"
    return True, str(parsed)


def send_webhook(
    webhook_url: str,
    channel: str,
    title: str,
    markdown_text: str,
    plain_text: str,
    secret: str = "",
    timeout: int = 10,
    mention_mobiles: str = "",
    keyword: str = "审批",
) -> tuple[bool, str]:
    """发送消息通知，返回 (是否成功, 详情说明)。支持只填 key/token，企微关键词自动兜底与 @手机号。"""
    raw_input = str(webhook_url or "").strip()
    # 支持只填 key 或 token
    norm_url, norm_ch = normalize_webhook_input(raw_input, channel)
    ch = detect_channel(norm_url or raw_input, norm_ch if channel != "auto" else "auto")
    if ch == "auto":
        ch = norm_ch

    # 0) 企业微信官方智能机器人私聊推送（wecom-cli，无需建群）
    if ch == "wecom_aibot":
        from app.wecom_aibot_push import resolve_owner_chat_id, send_aibot_markdown

        target = raw_input.strip()
        if target.startswith("chat_id="):
            target = target[8:].strip()
        if not target:
            target, _ = resolve_owner_chat_id()
        if not target:
            return False, "请先扫码授权企业微信智能机器人（或在下拉框选择一个目标会话）"
        return send_aibot_markdown(target, title, markdown_text, timeout=max(20, timeout))

    # 1) PushPlus（扫码关注公众号即可推个人微信，token 或完整链接都支持）
    if ch == "pushplus":
        token = raw_input.strip()
        if token.startswith("http"):
            m = re.search(r"/send/([^/?\s]+)", token)
            token = m.group(1) if m else parse_qs(urlparse(token).query).get("token", [token])[-1]
        token = token.removeprefix("token=").strip()
        body = {"token": token, "title": title, "content": markdown_text, "template": "markdown", "channel": "wechat"}
        ok_http, parsed = _post_json("https://www.pushplus.plus/send", body, timeout)
        return _parse_channel_reply("pushplus", ok_http, parsed)

    # 2) WxPusher SPT（极简推送：填 SPT_xxx 即可）
    if ch == "wxpusher":
        spt = raw_input.removeprefix("spt:").strip()
        if spt.startswith("http"):
            parts = [p for p in urlparse(spt).path.split("/") if p]
            spt = next((p for p in parts if p.startswith("SPT_")), spt)
        body = {"spt": spt, "content": plain_text, "summary": title[:80], "contentType": 1}
        ok_http, parsed = _post_json("https://wxpusher.zjiecode.com/api/send/message/simple-push", body, timeout)
        return _parse_channel_reply("wxpusher", ok_http, parsed)

    url = norm_url or raw_input
    target_url = url
    # 钉钉支持加签（如 secret 不为空）
    if ch == "dingtalk" and secret:
        ts = str(round(time.time() * 1000))
        s_to_sign = f"{ts}\n{secret}"
        hmac_b64 = base64.b64encode(hmac.new(secret.encode("utf-8"), s_to_sign.encode("utf-8"), hashlib.sha256).digest()).decode("utf-8")
        sep = "&" if "?" in url else "?"
        from urllib.parse import quote_plus
        target_url = f"{url}{sep}timestamp={ts}&sign={quote_plus(hmac_b64)}"

    body = build_payload(ch, title, markdown_text, plain_text, secret if ch == "feishu" else "")
    if ch == "wecom" and mention_mobiles:
        mobs = [m.strip() for m in re.split(r"[,，\s]+", mention_mobiles) if re.fullmatch(r"[\d+]{6,20}", m.strip())]
        if mobs:
            body = {
                "msgtype": "text",
                "text": {
                    "content": f"【{keyword or '审批'}】{title}\n{plain_text[:1500]}" + ("\n需关注同事：" + " ".join(f"@{m}" for m in mobs) if mobs else ""),
                    "mentioned_mobile_list": mobs,
                },
            }
    ok_http, parsed = _post_json(target_url, body, timeout)
    ok, msg = _parse_channel_reply(ch, ok_http, parsed)

    # 企微关键词拦截自动兜底：用纯文本格式并显式带上关键词重发（顺带支持 @手机号）
    if not ok and ch == "wecom" and msg.startswith("__ERRCODE__"):
        code_part = msg.split("__")[2] if "__" in msg[10:] else ""
        if code_part == "93000" or "keyword" in msg.lower() or "关键词" in msg:
            kw = keyword or "审批"
            txt_content = f"【{kw}】{title}\n{plain_text[:1500]}"
            txt_payload: dict[str, Any] = {"msgtype": "text", "text": {"content": txt_content}}
            if mention_mobiles:
                mobs = [m.strip() for m in re.split(r"[,，\s]+", mention_mobiles) if re.fullmatch(r"[\d+]{6,20}", m.strip())]
                if mobs:
                    txt_payload["text"]["mentioned_mobile_list"] = mobs
            ok2, parsed2 = _post_json(target_url, txt_payload, timeout)
            ok2, msg2 = _parse_channel_reply("wecom", ok2, parsed2)
            if ok2:
                return True, "推送成功（已自动切换纯文本并携带关键词兜底发送）"
            return False, msg2.replace("__ERRCODE__", "推送被拒绝 errcode=").replace("__", "：") + "（请确认机器人安全设置的关键词包含「审批」）"

    if not ok and ch == "wecom" and msg.startswith("__ERRCODE__"):
        parts = msg.split("__")
        code_part = parts[2] if len(parts) > 2 else ""
        err_msg = parts[3] if len(parts) > 3 else msg
        extra = "（开启「金额异常 @手机号」时可把手机号加入群里，企微限制只能 @ 群内成员）" if code_part == "93006" else ""
        return False, f"推送被拒绝（errcode={code_part}）：{err_msg}{extra}"
    return ok, msg


def build_run_summary_message(summary_info: dict[str, Any]) -> tuple[str, str, str]:
    """生成 (标题, markdown 正文, 纯文本正文)。"""
    status_kind = summary_info.get("status_kind", "done")  # done | failed | skipped
    count = int(summary_info.get("new_count") or 0)
    mismatches: list[dict] = summary_info.get("amount_mismatches") or []
    reviews: list[dict] = summary_info.get("amount_reviews") or []
    other_issues: list[dict] = summary_info.get("other_issues") or []
    skipped_note = summary_info.get("skip_note") or ""
    workbench_url = summary_info.get("workbench_url") or "http://127.0.0.1:8765/"

    if status_kind == "skipped":
        title = "审批定时抓取已跳过"
        md = f"> 原因：<font color=\"comment\">{skipped_note}</font>\n> 时间：{summary_info.get('time', '')}\n\n下次到点将自动重试，请确认企业微信电脑版保持登录。"
        return title, md, f"{title}\n原因：{skipped_note}"
    if status_kind == "failed":
        title = "审批抓取任务未完成"
        md = f"> 状态：<font color=\"warning\">未完成</font>\n> 原因：{summary_info.get('error_message') or '未知错误'}\n> 时间：{summary_info.get('time', '')}\n\n建议打开本地工作台查看运行记录。"
        return title, md, f"{title}\n原因：{summary_info.get('error_message')}"

    if mismatches:
        title = f"审批抓取完成：发现 {len(mismatches)} 单金额不一致！"
    elif count:
        title = f"审批抓取完成：新采集 {count} 单"
    else:
        title = "审批抓取完成：本轮无新单"

    lines = [
        f"> 触发方式：{summary_info.get('trigger_label', '定时自动抓取')}",
        f"> 本轮新采集：**{count}** 张",
        f"> 金额不一致：<font color=\"warning\">{len(mismatches)}</font> 单 ｜ 金额待核对：{len(reviews)} 单",
        f"> 完成时间：{summary_info.get('time', '')}",
    ]
    if mismatches:
        lines.append("\n**需优先关注（金额不一致）：**")
        for m in mismatches[:10]:
            diff = m.get("diff") or ""
            diff_txt = f"差 ¥{diff}" if diff else (m.get("msg") or "")
            lines.append(f"• {m.get('applicant', '')}（¥{m.get('amount', '')}）：<font color=\"warning\">{diff_txt}</font>")
        if len(mismatches) > 10:
            lines.append(f"…另有 {len(mismatches) - 10} 单金额不一致，请查看工作台")
    elif count and not reviews:
        lines.append("\n<font color=\"info\">本轮新采集单据金额均已核对一致 ✔</font>")

    if reviews:
        lines.append("\n**金额待人工确认：**")
        for r in reviews[:6]:
            lines.append(f"• {r.get('applicant', '')}（¥{r.get('amount', '')}）：{(r.get('msg') or '')[:36]}")
        if len(reviews) > 6:
            lines.append(f"…另有 {len(reviews) - 6} 单待确认")

    lines.append(f"\n[打开本地审批工作台查看详情]({workbench_url})")
    md = "\n".join(lines)
    plain_lines = [
        title,
        f"新采集 {count} 张，金额不一致 {len(mismatches)} 单，金额待核对 {len(reviews)} 单。",
    ]
    for m in mismatches[:5]:
        plain_lines.append(f"- {m.get('applicant', '')} ¥{m.get('amount', '')} 差¥{m.get('diff', '')}")
    return title, md, "\n".join(plain_lines)
