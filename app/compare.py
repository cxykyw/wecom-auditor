"""代码识别 vs AI 视觉识别 对比试验台后端逻辑。

只读采集库内的附件解析结果，调用视觉模型直接读原图，结果持久化缓存到 data/compare_cache/。
不影响现有核验流水线的数据与结论。
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select

from audit.ai_assist import get_ai_config
from audit.normalize import fmt_money, parse_money
from persistence.db import ExtractedDocument, ExtractedField, FileNode

FIELD_LABELS = {
    "invoice_no": "发票号码",
    "invoice_total": "价税合计",
    "invoice_date": "开票日期",
    "buyer_title": "购买方",
}
KIND_LABELS = {
    "invoice": "发票",
    "paper_ticket": "火车票/车票",
    "itinerary": "行程单",
    "receipt": "收据/付款凭证",
    "payment_code": "收款码",
    "payment_flow": "交易流水",
    "expense_list": "费用清单",
    "other": "其他",
}

VISION_PROMPT = (
    "你是专业票据与资金流水识别助手。请仔细观察这张图片，独立判断类型并完整提取全部金额与交易明细（不要猜测、不要编造）。\n"
    "类型说明：\n"
    "- invoice：正式发票（含电子发票、全电发票、带发票号码的铁路/航空电子客票）；\n"
    "- paper_ticket：无发票号码的纸质车票/火车票/定额票据；\n"
    "- payment_flow：资金流水凭证（两种都算！A. 【微信支付交易电子凭证/银行回单】这类一张图里含多笔交易表格的凭证；B. 微信/支付宝/银行的【单笔转账或付款截图】）；\n"
    "- expense_list：费用报销明细清单、费用清单表格（含订单/摘要/备注/金额列，通常底部有合计行）；\n"
    "- itinerary：打车行程单（非发票）；receipt：其他收据；payment_code：无流水的纯收款码；other：其他。\n\n"
    "提取规则（非常重要）：\n"
    "1. 多行流水表格（如微信支付交易电子凭证）：doc_kind=payment_flow，必须把表格内【每一行】交易全部提取到 transactions 数组（不要遗漏！）：\n"
    "   trade_no=交易单号、date=交易日期(YYYY-MM-DD)、direction=支出或收入、amount=金额(正数2位小数)、counterparty=交易对方、note=收/付款说明、status=当前状态。\n"
    "   并提取申请方姓名到 payer_name（凭证顶部「申请方姓名」，例如李丹）。invoice_total 填全部交易金额合计（代码也会复核求和）。\n"
    "2. 单笔转账/付款截图（如微信转账截图）：doc_kind=payment_flow，transactions 放这 1 笔（amount=截图金额，注意截图顶部「-160.00」表示支出160，amount填正数160.00；counterparty=收款人昵称如长毛，date=转账时间YYYY-MM-DD，trade_no=转账单号，note=付款方留言）。payer_name 若能从页面看出填付款人，否则null。invoice_total 填这笔金额。\n"
    "3. 费用明细清单表格（doc_kind=expense_list 或 expense_list 如写错统一用 expense_list）：把每一行费用明细提取到 list_items（item=序号或备注摘要、amount=该行金额），invoice_total 填清单底部合计行的金额（不要按下方附图金额算）。\n"
    "4. 发票：doc_kind=invoice，invoice_no=发票号码，invoice_total=价税合计，buyer_title=购买方。纸质票据 doc_kind=paper_ticket。\n"
    "只输出一个合法 JSON 对象（doc_kind 只能从 invoice/paper_ticket/payment_flow/expense_list/itinerary/receipt/payment_code/other 中选）：\n"
    '{"doc_kind":"payment_flow","invoice_no":null,"invoice_total":"0.00","invoice_date":null,"payer_name":"李丹","payee_name":"交易对方","buyer_title":null,'
    '"transactions":[{"trade_no":"...","date":"2026-11-05","direction":"支出","amount":"160.00","counterparty":"...","note":"...","status":"支付成功"}],'
    '"list_items":[{"item":"...","amount":"0.00"}],"tickets":[{"amount":"0.00"}]}'
)

MULTI_PAGE_VISION_PROMPT = (
    "以下给你的是【同一个 PDF 文件】的连续多页图片（共 {n} 页，按顺序给出）。请把这 N 页当作【同一份完整文档】整体识读。\n"
    "判断口径（非常重要）：\n"
    "- 若多页共同组成一张多页行程单/费用清单（例如共3页第1~3页，合计金额在最后第 N 页）：doc_kind 填 itinerary 或 expense_list，invoice_total 只取全文档的【最终合计金额】，绝不能把每一页小计相加重复计数！明细行可汇总到 list_items（最多50条，只保留 item 与 amount 即可，不用逐行列超长字符串）。\n"
    "- 若每一页（或其中若干页）各自是一张独立的发票/车票：doc_kind 填 invoice（或主要类型），invoice_no 填第一张发票号，invoice_total 填【各张不同发票价税合计之和（同一发票号只计一次）】，并把每张票的金额放进 tickets 数组 [{{\"amount\":\"...\"}}]。\n"
    "- 其余字段规则与单页票据一致：只输出一个合法 JSON 对象，不要输出任何解释文字。\n"
    '输出格式：{{"doc_kind":"invoice|itinerary|expense_list|paper_ticket|payment_flow|other","invoice_no":null,"invoice_total":"0.00","invoice_date":null,"buyer_title":null,'
    '"transactions":[],"list_items":[{{"item":"摘要","amount":"0.00"}}],"tickets":[{{"amount":"0.00"}}]}}'
)


def extract_json_from_message(msg: dict) -> dict:
    """只从模型的正式回答 content 中提取 JSON（避免误从思考过程 reasoning_content 抓片段）。"""
    content = (msg.get("content") or "").strip()
    if not content:
        raise ValueError("AI 返回 content 为空（可能推理 token 超限截断）")
    # 剥离可能的 ```json 代码围栏
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.I)
    try:
        return json.loads(content)
    except Exception:
        m = re.search(r"\{.*\}", content, re.S)
        if not m:
            raise ValueError(f"AI 未返回合法 JSON：{content[:120]}")
        return json.loads(m.group(0))


class CompareManager:
    def __init__(self, session_factory, cache_root: Path, cfg_getter):
        self.Session = session_factory
        self.cache_root = Path(cache_root)
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.cfg_getter = cfg_getter
        self.jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _cache_fp(self, file_key: str) -> Path:
        safe = re.sub(r"[^0-9A-Za-z_-]", "_", file_key)
        return self.cache_root / f"{safe}.json"

    def _gt_fp(self) -> Path:
        return self.cache_root / "ground_truth.json"

    def load_ground_truth(self) -> dict[str, dict]:
        p = self._gt_fp()
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def save_ground_truth(self, file_key: str, values: dict) -> dict:
        gt = self.load_ground_truth()
        clean = {}
        for k in ("doc_kind", "invoice_no", "invoice_total", "invoice_date"):
            v = values.get(k)
            if v is not None and str(v).strip() != "":
                clean[k] = str(v).strip()
        if values.get("winner"):
            clean["winner"] = str(values["winner"])
        if clean:
            gt[file_key] = clean
        else:
            gt.pop(file_key, None)
        tmp = self._gt_fp().with_suffix(".tmp")
        tmp.write_text(json.dumps(gt, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._gt_fp())
        return gt

    def list_approvals(self) -> list[dict]:
        from persistence.db import Approval

        with self.Session() as s:
            aps = s.scalars(select(Approval).order_by(Approval.external_approval_id.desc()).limit(60)).all()
            out = []
            for a in aps:
                cnt = s.query(FileNode).filter(
                    FileNode.approval_id == a.id,
                    FileNode.format.in_(("png", "jpg", "jpeg", "tiff")),
                ).count()
                out.append({
                    "id": a.id,
                    "external_approval_id": a.external_approval_id,
                    "applicant": a.applicant,
                    "approval_type": a.approval_type,
                    "amount": str(a.amount or ""),
                    "image_count": cnt,
                })
            return out

    def get_samples(self, approval_id: str) -> dict[str, Any]:
        from persistence.db import Approval

        gt = self.load_ground_truth()
        with self.Session() as s:
            ap = s.get(Approval, approval_id)
            if not ap:
                raise ValueError("审批单不存在")
            nodes = s.scalars(
                select(FileNode).where(
                    FileNode.approval_id == approval_id,
                    FileNode.format.in_(("png", "jpg", "jpeg", "tiff")),
                )
            ).all()
            node_map = {n.id: n for n in nodes}
            all_nodes = {n.id: n for n in s.scalars(select(FileNode).where(FileNode.approval_id == approval_id)).all()}
            docs = s.scalars(select(ExtractedDocument).where(ExtractedDocument.approval_id == approval_id)).all()
            fields = s.scalars(select(ExtractedField).where(ExtractedField.approval_id == approval_id)).all()
            doc_by_node = {d.file_node_id: d for d in docs}
            fields_by_doc: dict[str, list] = {}
            for f in fields:
                fields_by_doc.setdefault(f.document_id, []).append(f)

            items = []
            for n in nodes:
                # 跳过审批窗口分段截图（留档材料），可选显示
                is_shot = "审批单详情截图" in (n.relative_path or "") or "官方导出" in (n.relative_path or "")
                if is_shot or not n.storage_path or not Path(n.storage_path).is_file():
                    continue
                doc = doc_by_node.get(n.id)
                dfs = fields_by_doc.get(doc.id, []) if doc else []
                code_fields: dict[str, str] = {}
                from audit.normalize import extract_candidates_from_blocks

                full_text = (doc.full_text or "") if doc else ""
                raw_blocks = [{"text": ln, "confidence": 0.9, "locator": "原始OCR"} for ln in full_text.splitlines() if ln.strip()]
                raw_cands = extract_candidates_from_blocks(raw_blocks, locator_prefix="原始OCR")
                # 注意：这里对比的是「未经人工/交叉校验修正前，OCR 原文直接匹配出的裸字段」
                # 若某发票在库里已被人工/规则修正（例如把 0.00 改回 10.00），裸结果保留原始 OCR 原文供对比。
                raw_code_fields: dict[str, str] = {}
                for c in raw_cands:
                    fn_c = c["field_name"]
                    if fn_c in FIELD_LABELS and fn_c not in raw_code_fields:
                        raw_code_fields[fn_c] = str(c.get("normalized_value") or c.get("raw_value") or "")
                for fn in FIELD_LABELS:
                    vals = []
                    for f in dfs:
                        if f.field_name == fn and f.normalized_value:
                            v = str(f.normalized_value)
                            if v not in vals:
                                vals.append(v)
                    if vals:
                        code_fields[fn] = vals[0]
                code_kind = "invoice" if ("invoice_no" in code_fields or "invoice_total" in code_fields) else ("itinerary" if ("行程单" in full_text[:80] or "滴滴" in full_text[:40]) else "other")
                # 判断样本是否有争议（本地金额为 0 / 缺金额但有票样特征 / 无票号）
                text_compact = re.sub(r"\s+", "", full_text)
                is_disputed = (
                    code_fields.get("invoice_total") == "0.00"
                    or ("invoice_no" not in code_fields and ("发票" in text_compact or "二等座" in text_compact or "票价" in text_compact))
                    or ("invoice_no" in code_fields and "invoice_total" not in code_fields)
                )
                short_name = (n.relative_path.split("!/")[-1].split(" -> ")[-1]).replace("\\", "/").split("/")[-1]
                parent_doc_name = n.relative_path.split(" -> ")[0]
                cached = self.read_cached(n.id)
                items.append({
                    "key": n.id,
                    "name": short_name,
                    "parent": parent_doc_name,
                    "path": n.storage_path,
                    "file_key_hint": n.relative_path,
                    "text_excerpt": full_text[:360],
                    "code": {
                        "doc_kind": code_kind,
                        "invoice_no": code_fields.get("invoice_no") or "",
                        "invoice_total": code_fields.get("invoice_total") or "",
                        "invoice_date": code_fields.get("invoice_date") or "",
                        "buyer_title": code_fields.get("buyer_title") or "",
                    },
                    "code_raw": {
                        "doc_kind": code_kind,
                        "invoice_no": raw_code_fields.get("invoice_no") or "",
                        "invoice_total": raw_code_fields.get("invoice_total") or "",
                        "invoice_date": raw_code_fields.get("invoice_date") or "",
                        "buyer_title": raw_code_fields.get("buyer_title") or "",
                    },
                    "is_disputed": is_disputed,
                    "ai": cached.get("result") if cached else None,
                    "ai_meta": {k: cached.get(k) for k in ("cost_ms", "model", "error", "created_at")} if cached else None,
                    "gt": gt.get(n.id),
                })
            items.sort(key=lambda x: (not x["is_disputed"], x["parent"], x["name"]))
            # 附带单据级汇总参考
            am_r = None
            from persistence.db import AuditResult
            am = s.scalar(select(AuditResult).where(AuditResult.approval_id == approval_id, AuditResult.rule_id == "AMOUNT_MATCH"))
            code_amt = am.message if am else ""
            return {
                "approval": {
                    "id": ap.id, "external_approval_id": ap.external_approval_id,
                    "applicant": ap.applicant, "type": ap.approval_type, "amount": str(ap.amount or ""),
                    "amount_rule": code_amt,
                },
                "items": items,
            }

    def read_cached(self, file_key: str) -> dict:
        p = self._cache_fp(file_key)
        if p.is_file():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                # v2 缓存（low 推理档 + 8192 tokens + PDF多图版）才视为有效，且失败结果不缓存复用
                if d.get("v") == 2 and d.get("result") and not d.get("error"):
                    return d
            except Exception:
                pass
        return {}

    def _write_cache(self, file_key: str, data: dict):
        p = self._cache_fp(file_key)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)

    def start_job(self, approval_id: str, keys: list[str], force: bool = False) -> str:
        data = self.get_samples(approval_id)
        selected = [it for it in data["items"] if not keys or it["key"] in keys]
        if not force:
            selected = [it for it in selected if not it["ai"]]
        job_id = "cmp_" + time.strftime("%H%M%S") + "_" + str(int(time.time() * 1000))[-4:]
        with self._lock:
            self.jobs[job_id] = {
                "job_id": job_id, "approval_id": approval_id, "status": "running",
                "total": len(selected), "done": 0, "ok": 0, "failed": 0,
                "running_keys": [it["key"] for it in selected], "finished": False, "error": "",
            }
        threading.Thread(target=self._run_job, args=(job_id, selected, force), daemon=True).start()
        return job_id

    def job_status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            j = self.jobs.get(job_id)
            if not j:
                raise ValueError("比对任务不存在或已过期")
            out = dict(j)
            out["running_keys"] = list(j["running_keys"])
            return out

    def _run_job(self, job_id: str, items: list[dict], force: bool):
        workers = 4
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(self._recognize_one, it, force): it["key"] for it in items}
            for fut in as_completed(futs):
                key = futs[fut]
                try:
                    res = fut.result()
                    ok = bool(res.get("result"))
                except Exception as exc:
                    ok = False
                with self._lock:
                    j = self.jobs.get(job_id)
                    if j:
                        j["done"] += 1
                        if ok:
                            j["ok"] += 1
                        else:
                            j["failed"] += 1
                        j["running_keys"] = [k for k in j["running_keys"] if k != key]
        with self._lock:
            if job_id in self.jobs:
                self.jobs[job_id]["finished"] = True
                self.jobs[job_id]["status"] = "done"

    def _recognize_one(self, item: dict, force: bool) -> dict:
        key = item["key"]
        cfg = self.cfg_getter()
        ai = get_ai_config(cfg)
        t0 = time.time()
        rec: dict[str, Any] = {
            "v": 2,
            "key": key, "model": ai.get("model", ""), "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if not ai.get("api_key") or not ai.get("base_url"):
            return {"key": key, "error": "未配置 AI 模型 API，请先到「API 设置」配置"}

        # 多页 PDF：pages 列表按页给全；若 item 本身是 pdf 且未预渲染则现场渲染（带缓存）
        page_paths: list[str] = list(item.get("pages") or [])
        if not page_paths and item.get("format") == "pdf" and item.get("path"):
            from audit.pdf_vision import render_pdf_pages_for_vision

            page_paths = [pg["path"] for pg in render_pdf_pages_for_vision(item["path"], cfg)]
        if not page_paths and item.get("path"):
            page_paths = [item["path"]]

        import io
        from PIL import Image

        b64_list: list[str] = []
        try:
            for pp in page_paths[:8]:
                with Image.open(pp) as im:
                    im = im.convert("RGB")
                    max_side = 1600
                    if max(im.size) > max_side:
                        scale = max_side / max(im.size)
                        im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=88)
                    b64_list.append(base64.b64encode(buf.getvalue()).decode("ascii"))
        except Exception as exc:
            return {"key": key, "error": f"读取图片失败：{exc}"}

        is_multi_page_pdf = bool(item.get("is_pdf_multi")) or len(b64_list) > 1
        prompt_text = (
            MULTI_PAGE_VISION_PROMPT.format(n=len(b64_list))
            if is_multi_page_pdf
            else VISION_PROMPT + "\n注意：若图片包含几十行明细表格（如多页行程单），list_items 只需精简汇总或保留前30条即可，invoice_total 务必准确读取票面总计，不要因输出过长被截断。"
        )
        content_blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
        for b64 in b64_list:
            content_blocks.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

        # 单张/单份文档视觉识读：用 low 推理档（实测 2s 出结果，避免 4096+ 思考 token 撑爆 max_tokens）+ JSON 模式防截断
        payload = {
            "model": ai.get("model"),
            "messages": [{"role": "user", "content": content_blocks}],
            "max_tokens": 8192,
            "reasoning_effort": "low",
            "response_format": {"type": "json_object"},
        }
        last_err = ""
        # 全局视觉接口并发上限 5：兼顾速度与订阅会员网关的频次保护（上游触发 model_cooldown 时还会自动退避等待）
        if not hasattr(CompareManager, "_vision_sem"):
            CompareManager._vision_sem = threading.Semaphore(5)
        # 最多 6 次尝试：覆盖 400 参数降级（2次）+ 429 冷却退避重试（3~4次）
        for attempt in range(6):
            if "HTTP 400" in last_err and "response_format" in last_err and "response_format" in payload:
                payload.pop("response_format", None)
            elif "HTTP 400" in last_err and "reasoning_effort" in last_err and "reasoning_effort" in payload:
                payload.pop("reasoning_effort", None)
            req = urllib.request.Request(
                str(ai["base_url"]).rstrip("/") + "/chat/completions",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + str(ai["api_key"])},
                method="POST",
            )
            retry_wait = 2.0
            is_rate_limit = False
            try:
                timeout = max(45, min(int(ai.get("timeout_sec", 90) or 90), 120))
                with CompareManager._vision_sem:
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                try:
                    from app.token_usage import record_usage_from_resp
                    record_usage_from_resp(data, "vision_compare")
                except Exception:
                    pass
                msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
                raw = extract_json_from_message(msg)
                cleaned = self._clean_ai_result(raw)
                rec["result"] = cleaned
                rec["cost_ms"] = int((time.time() - t0) * 1000)
                self._write_cache(key, rec)
                return rec
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")[:300]
                last_err = f"HTTP {exc.code}：{body}"
                if exc.code == 429 or "model_cooldown" in body or "rate_limit" in body:
                    is_rate_limit = True
                    # 会员订阅网关冷却通常几十秒：优先读 Retry-After，否则按 12/20/30 秒退避，不盲目 1 秒猛撞
                    ra = exc.headers.get("Retry-After") if exc.headers else None
                    try:
                        retry_wait = max(8.0, min(float(ra), 60.0)) if ra else [12.0, 20.0, 30.0, 45.0][min(attempt, 3)]
                    except Exception:
                        retry_wait = 15.0
                    # 若网关冷却长，可短暂提升等待以跨过 model_cooldown 窗口
                    retry_wait = max(retry_wait, 12.0 + attempt * 6.0)
            except Exception as exc:
                last_err = f"调用失败：{exc}"
                retry_wait = 3.0 if not is_rate_limit else retry_wait
            if attempt < 5:
                time.sleep(retry_wait)
        # 错误不写缓存（避免下次复用坏缓存，下次自动重试）
        return {"key": key, "error": last_err, "cost_ms": int((time.time() - t0) * 1000)}

    @staticmethod
    def _clean_ai_result(raw: dict) -> dict[str, Any]:
        kind = str(raw.get("doc_kind") or "other").strip().lower()
        if kind not in KIND_LABELS:
            kind = "other"
        no = str(raw.get("invoice_no") or "").strip().replace(" ", "")
        if not no or no.lower() == "null":
            no = ""
        amt = parse_money(raw.get("invoice_total")) if raw.get("invoice_total") not in (None, "", "null") else None
        amt_str = fmt_money(amt) if amt is not None else ""
        dt = str(raw.get("invoice_date") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dt):
            dt = ""
        buyer = str(raw.get("buyer_title") or "").strip()
        if buyer.lower() == "null":
            buyer = ""
        payer = str(raw.get("payment_payer") or raw.get("buyer_title") or "").strip()
        if payer.lower() == "null":
            payer = ""
        payee = str(raw.get("payee") or raw.get("counterparty") or "").strip()
        if payee.lower() == "null":
            payee = ""
        extra_tickets = []
        for t in (raw.get("tickets") or [])[:20]:
            if isinstance(t, dict):
                tv = parse_money(t.get("amount"))
                if tv and tv > 0:
                    extra_tickets.append(fmt_money(tv))
        transactions = []
        for t in (raw.get("transactions") or [])[:80]:
            if isinstance(t, dict):
                tv = parse_money(t.get("amount"))
                transactions.append({
                    "trade_no": str(t.get("trade_no") or t.get("transaction_id") or "").strip(),
                    "date": str(t.get("date") or t.get("trade_date") or "").strip()[:10],
                    "direction": str(t.get("direction") or "支出").strip(),
                    "amount": fmt_money(tv) if tv is not None else "",
                    "counterparty": str(t.get("counterparty") or "").strip()[:60],
                    "note": str(t.get("note") or "").strip()[:60],
                    "status": str(t.get("status") or "").strip()[:20],
                })
        list_items = []
        for t in (raw.get("list_items") or [])[:80]:
            if isinstance(t, dict):
                lv = parse_money(t.get("amount"))
                list_items.append({"item": str(t.get("item") or "").strip()[:80], "amount": fmt_money(lv) if lv is not None else ""})
        # 若流水逐笔提取到了且模型没给总金额，用代码精确求和兜底
        if kind == "payment_flow" and transactions and amt is None:
            s = sum((Decimal(x["amount"]) for x in transactions if x["amount"]), Decimal("0.00"))
            amt_str = fmt_money(s)
        return {
            "doc_kind": kind,
            "invoice_no": no,
            "invoice_total": amt_str,
            "invoice_date": dt,
            "buyer_title": buyer,
            "payment_payer": payer or str(raw.get("payer_name") or "").strip(),
            "payee_name": str(__import__("builtins").str(raw.get("payee_name") or raw.get("payee") or "")).strip(),
            "payee": payee,
            "extra_tickets": extra_tickets,
            "transactions": transactions,
            "list_items": list_items,
        }
