"""AI 辅助复核：生成凭证理解、口径解释与追问建议，不改写规则结论或自动审批。

通过 OpenAI 兼容 /chat/completions 接口调用；开启 ai_assist.auto 后由后台队列自动触发，
也可在详情页手动刷新。API 密钥仅在服务端使用，不下发给浏览器。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

AI_SYSTEM_PROMPT = """你是企业微信审批单的资深财务/法务复核助手，为忙碌的老板提炼「一眼能拍板」的结论，只说关键有效信息。
职责：结合表单、流程与附件解析文本，指出真正影响审批决定的风险（金额不符、重复付款、人/事/票口径冲突、上游未批、关键凭证缺失且非口径差异等），并区分规则误报（如关键词叫法不同、OCR 噪声）。

硬性字数与内容限制（违反即视为失败）：
1. summary：不超过 24 个汉字的结论短句，直接定性（例如「疑似同一笔费用重复申请，且上游未批完」或「缺正式发票，报销类型与事由不一致」），禁止「本单最需关注」「综合来看」等开头。
2. suggestions：0~3 条，宁缺毋滥，没有实质风险就给空数组或最多 1 条。每条：
   - title：不超过 12 个字的风险标签（如「疑似重复付款」「缺正式发票」「事由与票种不符」），不写长句。
   - reason：不超过 20 个字的核心事实，只写关键人名/金额/日期等决定性信息，禁止复述表单字段、禁止解释 OCR 或规则匹配机制、禁止写「需人工确认」「材料未体现」等套话。
   - question_for_applicant：不超过 40 个字、可直接发给申请人的一句话追问（必填）。
3. doc_understanding 最多列 3 条，每条 key_facts 最多 2 个短语（各不超过 15 字）；rule_interpretations 最多 2 条，interpretation 不超过 25 字。
严格禁止：自行重算金额差额（以规则结果为准）、断言税务真伪、给「同意/驳回」最终审批决定、编造人名金额。只输出合法 JSON 对象，不要 Markdown 代码块以外的任何解释文字。
JSON 结构：
{
  "summary": "不超过24字短结论",
  "doc_understanding": [{"file": "文件名", "doc_kind": "单据类型", "key_facts": ["短语"]}],
  "rule_interpretations": [{"rule_id": "规则ID", "interpretation": "不超过25字"}],
  "suggestions": [{"title": "不超过12字风险标签", "reason": "不超过20字核心事实", "question_for_applicant": "不超过40字追问"}]
}"""


class AIAssistError(ValueError):
    """可直接展示给前端用户的中文业务错误。"""


def get_ai_config(cfg: dict) -> dict[str, Any]:
    defaults = {
        "enabled": False,
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "api_key": "",
        "api_key_env": "AUDITOR_LLM_API_KEY",
        "timeout_sec": 90,
        "auto": True,
        "max_chars_per_doc": 2200,
        "max_total_chars": 9000,
    }
    merged = {**defaults, **(cfg.get("ai_assist") or {})}
    env_key = os.environ.get(str(merged["api_key_env"]), "") if merged.get("api_key_env") else ""
    if env_key:
        merged["api_key"] = env_key
    return merged


def public_ai_status(cfg: dict) -> dict[str, Any]:
    ai = get_ai_config(cfg)
    base_url = str(ai.get("base_url") or "")
    is_local = "127.0.0.1" in base_url or "localhost" in base_url
    return {
        "enabled": bool(ai.get("enabled")),
        "auto": bool(ai.get("auto", True)),
        "base_url": base_url,
        "model": ai.get("model", ""),
        "has_api_key": bool(ai.get("api_key")),
        "is_local_endpoint": is_local,
        "guide": {
            "title": "AI 辅助复核已在后台自动运行",
            "steps": [
                "单据列表加载或打开详情时自动触发生成 AI 复核意见，无需手动点击",
                "可在 config/app.yaml 的 ai_assist 段更换 base_url、model 或通过 AUDITOR_LLM_API_KEY 传密钥",
            ],
        },
    }


def compute_context_hash(detail: dict, cfg: dict) -> str:
    """对送审材料与模型配置计算指纹，用于判断已保存的 AI 建议是否仍然有效。"""
    ctx = build_review_context(detail, cfg)
    ai = get_ai_config(cfg)
    ctx["_model"] = ai.get("model")
    blob = json.dumps(ctx, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _file_label(detail: dict, node_id: str) -> str:
    for n in detail.get("file_tree", []):
        if n.get("id") == node_id:
            return n.get("relative_path") or node_id
    return node_id


def build_review_context(detail: dict, cfg: dict) -> dict[str, Any]:
    ai = get_ai_config(cfg)
    per_doc = int(ai.get("max_chars_per_doc", 1600))
    budget = int(ai.get("max_total_chars", 7000))
    a = detail.get("approval", {})
    node_map = {n.get("id"): n for n in detail.get("file_tree", [])}
    def is_arch(label: str) -> bool:
        return any(k in label for k in ("官方导出审批单", "审批单详情", "控件树原文"))

    fields_by_doc: dict[str, list[dict]] = {}
    for f in detail.get("extracted_fields", []) or []:
        fields_by_doc.setdefault(f.get("document_id") or "", []).append(f)

    raw_docs = detail.get("documents", [])
    # 业务票据（含压缩包内子文件）排前面，官方导出单/截图留档排最后，防止票据被预算截断
    ordered_docs = sorted(raw_docs, key=lambda d: is_arch(_file_label(detail, d.get("file_node_id", ""))))
    biz_n = sum(1 for d in ordered_docs if not is_arch(_file_label(detail, d.get("file_node_id", ""))))
    reserve_for_arch = min(900, 220 * max(0, len(ordered_docs) - biz_n))
    per_biz_text = max(120, min(per_doc, int((budget - reserve_for_arch - 300) / max(1, biz_n)) - 140)) if biz_n else per_doc

    field_labels = {
        "invoice_no": "发票号", "invoice_total": "价税合计", "invoice_date": "开票日期",
        "buyer_title": "购买方", "seller_title": "销售方", "payment_amount": "付款金额",
        "receipt_amount": "金额", "quote_total": "报价合计",
    }
    doc_texts = []
    used = 0
    for d in ordered_docs:
        label = _file_label(detail, d.get("file_node_id", ""))
        text = (d.get("full_text") or "").strip()
        # 提取本地已精确识别的结构化关键字段（紧凑一行，避免长原文挤占预算漏掉后面的发票）
        facts = []
        for fname, flabel in field_labels.items():
            vals = [str(x.get("normalized_value") or x.get("raw_value") or "").strip() for x in fields_by_doc.get(d.get("id"), []) if x.get("field_name") == fname]
            vals = [v for i, v in enumerate(vals) if v and v not in vals[:i]][:2]
            if vals:
                facts.append(f"{flabel}={'/'.join(v[:28] for v in vals)}")
        cap = 260 if is_arch(label) else per_biz_text
        snippet = text[:cap]
        doc_item = {
            "file": label,
            "page_count": d.get("page_count", 0),
            "used_ocr": bool(d.get("ocr_used")),
            "key_fields": facts,
            "text_excerpt": snippet,
        }
        item_len = len(label) + sum(len(x) for x in facts) + len(snippet)
        if used + item_len > budget:
            # 预算极紧时仍保留文件名与结构化关键字段，绝不整份漏掉某张发票
            doc_item["text_excerpt"] = ""
            doc_item["key_fields"] = facts[:5]
        used += len(str(doc_item))
        doc_texts.append(doc_item)
    attachments_meta = [
        {"name": x.get("source_name"), "size": x.get("size"), "download_status": x.get("download_status")}
        for x in detail.get("attachments", [])
    ]
    form_fields = []
    for f in detail.get("fields", []):
        key = f.get("field_key", "")
        if key == "导入来源":
            continue
        form_fields.append({"name": key, "value": f.get("raw_value", "")})
    flow = [
        {"node": f.get("node_name"), "approver": f.get("approver"), "action": f.get("action"), "status": f.get("status"), "time": f.get("acted_at"), "comment": f.get("comment")}
        for f in detail.get("flow", [])
    ]
    rules = [
        {
            "rule_id": r.get("rule_id"),
            "status": r.get("status"),
            "message": r.get("message"),
            "review_decision": r.get("review_decision") or "",
        }
        for r in detail.get("results", [])
    ]
    _ = node_map
    return {
        "approval": {
            "external_approval_id": a.get("external_approval_id"),
            "approval_type": a.get("approval_type"),
            "applicant": a.get("applicant"),
            "department": a.get("department"),
            "amount": a.get("amount"),
            "currency": a.get("currency", "CNY"),
            "status": a.get("status"),
            "submit_time_hint": a.get("created_at"),
        },
        "form_fields": form_fields,
        "approval_flow": flow,
        "attachments": attachments_meta,
        "rule_results": rules,
        "attachment_documents": doc_texts,
        "hard_rule_notice": "规则中的金额差额与 SHA-256/发票号查重结论由代码精确计算，你的任务不是重算它们，而是解释凭证口径与业务合理性。",
    }


def build_review_messages(detail: dict, cfg: dict) -> list[dict[str, str]]:
    ctx = build_review_context(detail, cfg)
    return [
        {"role": "system", "content": AI_SYSTEM_PROMPT},
        {"role": "user", "content": "以下是审批单采集与规则核验材料（JSON）：\n" + json.dumps(ctx, ensure_ascii=False)},
    ]


def _normalize_result(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise AIAssistError("AI 返回内容不是 JSON 对象，未采用。")

    def clean(v: Any) -> str:
        return " ".join(str(v if v is not None else "").split())

    def as_str_list(v: Any) -> list[str]:
        if not isinstance(v, list):
            return []
        return [clean(x) for x in v if x is not None][:3]

    docs = []
    for item in (obj.get("doc_understanding") or [])[:3] if isinstance(obj.get("doc_understanding"), list) else []:
        if isinstance(item, dict):
            docs.append(
                {
                    "file": clean(item.get("file", "")),
                    "doc_kind": clean(item.get("doc_kind", "未判断")),
                    "key_facts": as_str_list(item.get("key_facts")),
                }
            )
    interps = []
    for item in (obj.get("rule_interpretations") or [])[:2] if isinstance(obj.get("rule_interpretations"), list) else []:
        if isinstance(item, dict):
            interps.append({"rule_id": clean(item.get("rule_id", "")), "interpretation": clean(item.get("interpretation", ""))})
    sugs = []
    for item in (obj.get("suggestions") or [])[:3] if isinstance(obj.get("suggestions"), list) else []:
        if isinstance(item, dict):
            title = clean(item.get("title", ""))
            reason = clean(item.get("reason", ""))
            q = clean(item.get("question_for_applicant", ""))
            if title or reason or q:
                sugs.append({"title": title or "待确认", "reason": reason, "question_for_applicant": q})
    summary = clean(obj.get("summary", ""))
    if not (summary or docs or sugs):
        raise AIAssistError("AI 返回的 JSON 中没有可用的摘要或建议内容，未采用。")
    return {
        "summary": summary or "见下列要点",
        "doc_understanding": docs,
        "rule_interpretations": interps,
        "suggestions": sugs,
    }


def parse_model_json(content: str) -> dict[str, Any]:
    text = (content or "").strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()
    elif not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start : end + 1]
    try:
        obj = json.loads(text)
    except Exception as exc:
        raise AIAssistError(f"AI 返回内容无法解析为 JSON（{exc}），未写入建议。") from exc
    return _normalize_result(obj)


def _default_transport(url: str, body_bytes: bytes, headers: dict[str, str], timeout_sec: float) -> str:
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw_txt = resp.read().decode("utf-8", errors="replace")
            try:
                from app.token_usage import record_usage_from_resp
                record_usage_from_resp(json.loads(raw_txt), "review", len(body_bytes) // 3, 200)
            except Exception:
                pass
            return raw_txt
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise AIAssistError(f"AI 接口返回 HTTP {exc.code}，请稍后重试（请检查模型名与密钥配置）。") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AIAssistError(f"暂时无法连接 AI 模型服务（{getattr(exc, 'reason', exc)}），稍后自动重试。") from exc


def request_ai_review(detail: dict, cfg: dict, transport: Callable | None = None) -> dict[str, Any]:
    ai = get_ai_config(cfg)
    if not ai.get("enabled"):
        raise AIAssistError("AI 辅助复核当前未开启（默认纯本地规则）。如需启用，请在 config/app.yaml 将 ai_assist.enabled 设为 true，并确保模型服务可访问。")
    messages = build_review_messages(detail, cfg)
    payload = {"model": ai.get("model"), "messages": messages, "temperature": 0.1, "stream": False}
    url = str(ai.get("base_url", "")).rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if ai.get("api_key"):
        headers["Authorization"] = f"Bearer {ai['api_key']}"
    raw = (transport or _default_transport)(url, json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers, float(ai.get("timeout_sec", 60)))
    try:
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
    except Exception as exc:
        raise AIAssistError("AI 服务响应格式不是标准 OpenAI chat/completions 结构，未采用。") from exc
    normalized = parse_model_json(content)
    return {
        "approval_id": detail.get("approval", {}).get("id", ""),
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "model": ai.get("model"),
        "base_url": ai.get("base_url"),
        "context_hash": compute_context_hash(detail, cfg),
        "is_demo": False,
        "result": normalized,
    }


def build_demo_review(detail: dict) -> dict[str, Any]:
    """纯本地模板生成的界面预览样例（明确标注非大模型输出），用于未装模型时预览卡片交互。"""
    a = detail.get("approval", {})
    results = detail.get("results", [])
    docs = []
    for att in detail.get("attachments", []):
        name = att.get("source_name", "")
        low = name.lower()
        kind = "业务凭证文件"
        facts: list[str] = []
        if "付款申请单" in name:
            kind = "上游付款申请单（非发票、非报价单）"
            facts = ["文本层含「付款金额 1704.06元」", "发票栏为「先票后款」", "备注为货拉拉运费报销，并引用费用单 Excel / 收款凭证 / 行程单 3 个子附件"]
        elif "官方导出" in name:
            kind = "企业微信官方导出表单（采集留档）"
            facts = ["带干净文本层，审批编号、金额、费用类型与流程记录可用于交叉核对"]
        elif low.endswith(".png") or low.endswith(".jpg"):
            kind = "详情窗口截图（采集留档）"
            facts = ["用于留存界面原貌与证据定位，OCR 仅作兜底，不作为精确金额来源"]
        docs.append({"file": name, "doc_kind": kind, "key_facts": facts})
    pending = [r for r in results if r.get("status") in {"MISMATCH", "MISSING", "REVIEW"}]
    summary = f"示例结论：表单金额 ¥{a.get('amount', '-')} 与附件付款单付款金额可精确对应，当前 {len(pending)} 项待复核提示主要属于「凭证类型与规则关键词口径」问题，建议向申请人确认替代凭证合规性。"
    return {
        "approval_id": a.get("id", ""),
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "model": "本地模板生成的界面预览（未调用大模型）",
        "base_url": "",
        "is_demo": True,
        "result": {
            "summary": summary,
            "doc_understanding": docs,
            "rule_interpretations": [
                {
                    "rule_id": r.get("rule_id"),
                    "interpretation": {
                        "AMOUNT_MATCH": "金额差额比较由 Decimal 规则完成，AI 不重算；非报价单模板时可按「付款金额」交叉核对。",
                        "ATTACHMENT_REQUIRED": "规则按文件名/正文找「报价、清单、quote」关键词，而实际业务上传的是「付款申请单」，属于模板口径差异还是真缺报价，需要业务制度确认。",
                    }.get(r.get("rule_id"), "此条为确定性规则结论，AI 不覆盖其状态。"),
                }
                for r in pending
            ],
            "suggestions": [
                {
                    "title": "确认「付款申请单」能否替代采购报价/清单凭证",
                    "reason": "审批类型为采购申请，费用类型为「采购付款」，申请人上传的是上游编号 202612280025 的付款申请单，未含报价单关键词。",
                    "question_for_applicant": "本次采购付款是否允许凭上游已审批付款申请单替代报价单/采购清单？若制度要求比价材料，请补充报价单或采购明细清单。",
                },
                {
                    "title": "确认「先票后款」下的发票补交时点与约定付款日期",
                    "reason": "附件付款申请单中发票栏为「先票后款」，约定付款日期为 2027/1/8，当前本单附件中尚未包含发票文件本身。",
                    "question_for_applicant": "按先票后款约定，请问本次发票预计何时开具并补充上传？付款是否严格按 2027/1/8 账期执行？",
                },
            ],
        },
    }
