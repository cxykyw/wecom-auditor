"""纯 AI 整单独立解析（用于与本地代码规则结果做对照实验，不修改正式核验结论）。

原则：
1. 不读取本地规则核验结论（AMOUNT_MATCH 等），也不喂本地结构化字段候选，避免把代码判断灌输/带偏给 AI。
2. 票据图片交给多模态大模型逐张看原图（复用比对台缓存，未识别的并发补读）。
3. 汇总推理同样交给 AI：由 AI 自己判断哪些是发票、哪些是行程单、去重口径、重复附票、合计与差额、风险点。
"""
from __future__ import annotations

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
from audit.sheet_analysis import collect_approval_sheet_reports, find_clean_sheet_match
from persistence.db import Approval, ApprovalField, ApprovalFlow, AuditResult, ExtractedDocument, ExtractedField, FileNode


def _post_chat_with_retry(cfg: dict, payload: dict, timeout: int = 180, usage_source: str = "") -> dict:
    """调用 chat/completions：对 429/model_cooldown 自动按冷却窗口退避重试，对 400 参数不支持自动降级。"""
    url = str(cfg["base_url"]).rstrip("/") + "/chat/completions"
    last_err = ""
    for attempt in range(6):
        if attempt > 0 and "HTTP 400" in last_err:
            if "response_format" in payload:
                payload.pop("response_format", None)
            elif "reasoning_effort" in payload:
                payload.pop("reasoning_effort", None)
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + str(cfg["api_key"])},
            method="POST",
        )
        wait_sec = 3.0
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if usage_source:
                try:
                    from app.token_usage import record_usage_from_resp
                    record_usage_from_resp(data, usage_source)
                except Exception:
                    pass
            return data
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            last_err = f"HTTP {exc.code}：{body}"
            if exc.code == 400 and attempt == 0 and "response_format" in payload:
                wait_sec = 0.5
            elif exc.code == 429 or "model_cooldown" in body or "rate_limit" in body:
                ra = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait_sec = max(12.0, float(ra)) if ra else (15.0 + attempt * 8.0)
                except Exception:
                    wait_sec = 15.0 + attempt * 8.0
            else:
                wait_sec = 4.0
        except Exception as exc:
            last_err = str(exc)
            wait_sec = 4.0
        if attempt < 5:
            time.sleep(wait_sec)
    raise RuntimeError(last_err)


def apply_sheet_warning_to_pure_result(result: dict[str, Any], sheet_warn: dict[str, Any] | None) -> dict[str, Any]:
    """多工作表脏数据校正：当某工作表与申请金额一致、其他工作表明显不符时，
    把纯 AI 的「全表汇总判不通过」校正为「金额一致 + 工作表脏数据警告」，并保留 AI 原始值供追溯。"""
    if not sheet_warn:
        return result
    matched = (sheet_warn.get("matched_sheets") or [{}])[0]
    m_val = parse_money(matched.get("total"))
    fa = parse_money(result.get("form_amount")) if result.get("form_amount") else None
    if m_val is None:
        return result
    raw_total = parse_money(result.get("receipt_total")) if result.get("receipt_total") else None
    tol = Decimal("0.01")
    result["warning"] = True
    result["multi_sheet_warning"] = sheet_warn.get("message", "")
    result["sheet_warning"] = sheet_warn
    if result.get("verdict") == "match" and raw_total is not None and abs(raw_total - m_val) <= tol:
        return result
    result["ai_original"] = {
        "verdict": result.get("verdict", ""),
        "receipt_total": result.get("receipt_total", ""),
        "receipt_total_raw": result.get("receipt_total_raw", ""),
        "diff": result.get("diff", ""),
        "summary": result.get("summary", ""),
    }
    m_diff = (fa - m_val).quantize(tol) if fa is not None else Decimal("0.00")
    result["receipt_total"] = fmt_money(m_val)
    result["diff"] = fmt_money(m_diff)
    result["verdict"] = "match"
    orig_note = ""
    if raw_total is not None and abs(raw_total - m_val) > tol:
        orig_note = f"（纯 AI 原始全表汇总 ¥{fmt_money(raw_total)}，其中包含其他工作表金额，已按工作表拆分排除）"
    result["summary"] = f"按工作表核对：{matched.get('name', '')} 合计 ¥{fmt_money(m_val)} 与申请一致，另一工作表疑似历史/脏数据{orig_note}"
    issues = [it for it in (result.get("issues") or []) if isinstance(it, dict)]
    if not any("工作表" in str(it.get("title", "")) for it in issues):
        issues.insert(0, {
            "title": "工作表警告",
            "detail": "工作簿另一工作表疑似历史/脏数据，已排除出本次金额核对，请人工确认是否删除",
            "severity": "medium",
        })
    result["issues"] = issues[:8]
    return result


def apply_sheet_warning_to_cross_result(cross: dict[str, Any], pure_result: dict[str, Any], sheet_warn: dict[str, Any] | None) -> dict[str, Any]:
    """交叉验证结果同样遵循分表事实：把因全表加总导致的不通过校正为一致（带脏数据警告）。"""
    if not sheet_warn:
        return cross
    matched = (sheet_warn.get("matched_sheets") or [{}])[0]
    m_val = parse_money(matched.get("total"))
    if m_val is None:
        return cross
    fa = parse_money(pure_result.get("form_amount") or "") if isinstance(pure_result, dict) else None
    tol = Decimal("0.01")
    cross["warning"] = True
    cross["multi_sheet_warning"] = sheet_warn.get("message", "")
    if cross.get("recommended_verdict") == "match" and parse_money(cross.get("trusted_amount") or "") == m_val:
        return cross
    cross["ai_original"] = {
        "agreement": cross.get("agreement", ""),
        "recommended_verdict": cross.get("recommended_verdict", ""),
        "trusted_amount": cross.get("trusted_amount", ""),
        "trusted_diff": cross.get("trusted_diff", ""),
        "trust_side": cross.get("trust_side", ""),
        "summary": cross.get("summary", ""),
        "analysis": cross.get("analysis", ""),
    }
    m_diff = (fa - m_val).quantize(tol) if fa is not None else Decimal("0.00")
    orig_amt = cross.get("trusted_amount") or ""
    cross["agreement"] = "same"
    cross["recommended_verdict"] = "match"
    cross["trusted_amount"] = fmt_money(m_val)
    cross["trusted_diff"] = fmt_money(m_diff)
    cross["trust_side"] = "both"
    cross["summary"] = f"按工作表核对：{matched.get('name', '')} 合计 ¥{fmt_money(m_val)} 与申请一致；另一工作表疑似历史/脏数据（带警告）"
    cross["analysis"] = (
        f"纯 AI 全表口径采信 ¥{orig_amt}，原因把工作簿其他工作表的历史流水/金额也计入；"
        f"按工作表分别核对后，{matched.get('name', '')} 合计与申请一致；{sheet_warn.get('inference', '')}。请人工确认是否删除/忽略其他工作表。"
    )[:200]
    cross["next_actions"] = [
        "确认并删除/忽略工作簿中疑似历史脏数据的其他工作表",
        "按匹配工作表保留本次金额凭证并人工确认归属",
    ]
    return cross

SUMMARY_PROMPT = (
    "你是资深企业费用报销与私账付款审核专家。请根据原始表单信息与全部凭证（文档原文 + 图片逐张 AI 识读台账）独立审核本单金额与凭证，给出专业复核结论。\n"
    "【核心审核逻辑：三角核对与凭证互补，禁止死板的一刀切】\n"
    "场景A：有正式发票/合规票据（发票 invoice、带发票号客票、纸质车票 paper_ticket）——以【去重后的票据票面金额合计】作为报销依据与申请金额比对。\n"
    "场景B：无发票报销 / 私账转账报销（申请人明确无发票，附件提供【费用明细清单/报销单】+【支付流水/转账凭证】）——此时审核的核心是【资金流与应付清单是否勾稽一致】：\n"
    "  1) 转账流水凭证包括：微信支付交易电子凭证（多行流水表）、单笔微信/支付宝/银行转账截图（在识读台账里 doc_kind=payment_flow，其 transactions 数组已逐笔列出交易金额/日期/收款人/交易单号）。\n"
    "     必须逐笔汇总这些流水的实际支出金额作为【已支付金额】（相同 trade_no 交易单号只计一次；注意去重：如果某笔 160 元在电子凭证表里出现过、又单独截了一张图，视为同一笔付款不要重复加）。\n"
    "  2) 费用明细清单（Excel 原文的列合计、或 doc_kind=expense_list 的清单合计）是申请人自报的【应付金额】。\n"
    "  3) 如果【实际转账流水合计】与【申请金额】或【清单合计】一致（差额<=0.01），且付款人身份合理（例如凭证申请方姓名李丹与收款人/申请人存在报销关系）、交易说明与业务事由（如运费/货运/接货）吻合，"
    "     应判 verdict=match（资金流水与清单/申请金额相符），并在 basis_type 里注明「流水清单互证」，同时在 issues 中提一条 medium 提醒「无正式发票/私账转账，建议确认税务合规与代扣个税口径」，但不要因缺发票把金额写成 0 元！\n"
    "  4) 若流水明细合计 < 申请金额/清单合计（例如清单 920 元、流水合计只有 760 元差 160 元），说明尚有部分款项缺支付流水佐证，此时按已核实的支付流水金额填 receipt_total，并如实给出差额。\n"
    "  5) 若既无有效发票也无任何转账流水可核对，才判 review。\n"
    "其他规则：多页发票（如台账里连续出现 7 条相同发票号、文件名或票面含「共7页 第1页~第7页」，金额均为同一总数 1825.70）属于【同一张多页发票的各页】，只计一次价税合计，绝对不属于重复附票/重复报销，禁止在 issues 里把它报为重复附票问题！只有「不同来源文件、发票号相同且不属于同一份多页发票分页」才是重复附票。\n"
    "【票号识读容错】视觉读 20 位全电发票号偶尔漏读 1 位变成 19 位（例如 2692700000289821582 vs 26927000000289821582）。若两张票据金额完全相同、且票号前 6 位或后 7 位一致、或文件名中明确含有 20 位数字（如 26927000000289821582.pdf），应视为同一张票合并，优先采用完整的 20 位号码，不要为了同一张票号 19/20 位差异在 issues 里报发票号不一致。\n"
    "【重要防重复】如果「费用清单与附件原始文本」里出现的 PDF 文字层（如某张 .pdf 的文字）与「全部票据图片AI逐张识读台账」里的同一份 PDF（同名或同发票号）是同一票据，它们只是同一票据的两种表现形式，绝对禁止相加！发票金额一律以视觉识读台账中的票面价税合计为准，发票号相同的票据全局只计一次。\n"
    "【多页物流收款凭证】若同一 PDF 有超过 8 页的货拉拉/物流收款凭证（视觉只看前 8 页属正常截断），请结合输入中的「多页物流收款凭证/行程单全页订单号逐笔去重清单」与行程单总计核对：该清单已从 PDF 全文逐页提取并按订单编号去重，金额请按该清单金额逐项相加（不要只把前 8 页视觉读图金额相加当作全部收款凭证）。注意收款凭证与对应行程单/明细表是同一批订单的不同凭证形式，确认归属后只选一种主口径与申请比对，不要重复相加。\n"
    "【流水字段兜底】当识读台账中某条 payment_flow 流水 transactions 数组为空但 invoice_total 有金额时，必须把 invoice_total 当作这笔流水的金额计入（防止流水漏统）。\n"
    "【多工作表 Excel 特别规则】报销附件 xlsx 可能包含多个工作表（sheet）。必须按工作表分别核对，不能把不同工作表里的金额或内嵌流水直接加在一起！\n"
    "  若某一工作表的合计与申请金额一致，而另一个工作表包含大量历史费用/其他单据记录、金额与申请明显不符，应推断后者可能是历史记录/模板残留/脏数据，不使用它的金额或流水参与本次合计；"
    "此时金额结论判 verdict=match（按匹配工作表一致），同时在 issues 加一条 medium「工作表警告」说明另一工作表疑似历史/脏数据、未计入本次核对，请申请人/审核人确认是否删除或是否属于本次报销，不要因此直接判不通过。\n"
    "  若所有工作表均与申请金额不一致，才按实际合计给出差额并判 mismatch/review。\n"
    "数字精度要求：计算多个数字之和时，请先用 Python 式的逐项加法在内心分步列式核对（例如 300+160+90+140+70=760，760+160=920），确保加减结果精确无误。\n"
    "只输出合法 JSON 对象，不要 Markdown：\n"
    '{"form_amount":"申请金额纯数字",'
    '"receipt_total":"经核实的报销支持金额（发票合计或有效流水合计）纯数字",'
    '"receipt_total_raw":"未剔除重复票面的全部金额合计纯数字",'
    '"diff":"申请金额减 receipt_total 的差额纯数字",'
    '"basis_type":"invoice（凭发票）|payment_flow（凭转账流水与清单互证）|mixed（发票+流水混合）|none（无有效凭证）",'
    '"payment_flow_total":"所有去重后转账流水的总金额纯数字（无流水则为0.00）",'
    '"list_declared_total":"附件清单/报销单自报的总金额纯数字（无则为null）",'
    '"verdict":"match|mismatch|review",'
    '"summary":"不超过34个汉字的结论短句（私账场景直接说清流水合计多少与申请是否一致）",'
    '"issues":[{"title":"问题标题（12字内）","detail":"核心事实依据（60字内，带具体金额/收款人/单号）","severity":"high|medium"}]}'
)


class PureAIParser:
    def __init__(self, session_factory, root_dir: Path, compare_mgr, cfg_getter):
        self.Session = session_factory
        self.out_dir = Path(root_dir) / "ai_full_parse"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.compare_mgr = compare_mgr
        self.cfg_getter = cfg_getter
        self.jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._auto_q: list[str] = []
        self._auto_running = False
        self._auto_workers = 0
        self._cross_running: set[str] = set()
        self._cross_errors: dict[str, str] = {}
        self._inflight_pure: set[str] = set()

        # 多线并行消费队列：同时最多 3 张单并行做纯 AI 识读（单内票据图再 4 路并发，用 low 档视觉模型 2s/张）
        MAX_CONCURRENT_ORDERS = 3

        def _worker_loop():
            while True:
                with self._lock:
                    if not self._auto_q:
                        self._auto_workers -= 1
                        if self._auto_workers <= 0:
                            self._auto_running = False
                            self._auto_workers = 0
                        return
                    aid = self._auto_q.pop(0)
                    self._inflight_pure.add(aid)
                try:
                    fp = self._input_fingerprint(aid)
                    saved = self.read_saved(aid)
                    if not saved or saved.get("fingerprint") != fp:
                        self._execute_sync(aid)
                    else:
                        self.maybe_cross_review(aid)
                except Exception as exc:
                    print(f"[纯AI自动线异常] {aid}: {exc}")
                finally:
                    with self._lock:
                        self._inflight_pure.discard(aid)

        self._worker_loop = _worker_loop

    def _fp(self, approval_id: str) -> Path:
        safe = re.sub(r"[^0-9A-Za-z_-]", "_", approval_id)[:80] or "unknown"
        return self.out_dir / f"{safe}.json"

    def read_saved(self, approval_id: str) -> dict | None:
        p = self._fp(approval_id)
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    def _write_saved(self, approval_id: str, rec: dict):
        p = self._fp(approval_id)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)

    def _cross_fp(self, approval_id: str) -> Path:
        safe = re.sub(r"[^0-9A-Za-z_-]", "_", approval_id)[:80] or "unknown"
        return self.out_dir / f"{safe}_cross.json"

    def read_cross(self, approval_id: str) -> dict | None:
        p = self._cross_fp(approval_id)
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    def _write_cross(self, approval_id: str, rec: dict):
        p = self._cross_fp(approval_id)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)

    def _input_fingerprint(self, approval_id: str) -> str:
        import hashlib
        with self.Session() as s:
            ap = s.get(Approval, approval_id)
            if not ap:
                return ""
            amt = str(ap.amount or "")
            nodes = s.scalars(select(FileNode).where(FileNode.approval_id == approval_id)).all()
            sha_list = sorted([str(n.sha256 or n.relative_path) for n in nodes])
        return hashlib.sha256((amt + "|" + "|".join(sha_list)).encode("utf-8")).hexdigest()[:16]

    def get_status(self, approval_id: str) -> dict[str, Any]:
        with self._lock:
            all_jobs = [j for j in self.jobs.values() if j["approval_id"] == approval_id]
            running_jobs = [j for j in all_jobs if not j["finished"]]
            latest_job = dict(max(all_jobs, key=lambda j: j["started_ts"])) if all_jobs else None
            running_snapshot = [dict(j) for j in running_jobs]
            cross_pending = approval_id in self._cross_running
            cross_err = self._cross_errors.get(approval_id, "")
        saved = self.read_saved(approval_id)
        code_brief = self._code_brief(approval_id)
        cross = self.read_cross(approval_id)
        if cross and saved and cross.get("pure_fingerprint") != (saved.get("fingerprint") or ""):
            cross = None
        return {
            "saved": saved,
            "pending": bool(running_jobs),
            "job": running_snapshot[-1] if running_snapshot else latest_job,
            "code": code_brief,
            "cross": cross,
            "cross_pending": cross_pending,
            "cross_error": cross_err,
        }

    def ensure_auto(self, approval_id: str) -> None:
        """自动触发入口：代码线独立跑的同时，纯AI线独立排队跑；跑完自动做交叉验证。"""
        try:
            now_ts = time.time()
            last_check = self.__dict__.setdefault("_ensure_ts_map", {})
            if now_ts - last_check.get(approval_id, 0) < 8.0:
                return
            last_check[approval_id] = now_ts
            cfg = get_ai_config(self.cfg_getter())
            if not cfg.get("enabled") or not cfg.get("api_key"):
                return
            # 必须等本地提取/规则核验完成后再自动启动纯 AI：否则可能只读到部分内嵌图片，
            # 生成残缺结果（例如漏掉仍在解压/OCR 的发票），让 AI 金额明显偏低。
            with self.Session() as s:
                ap = s.get(Approval, approval_id)
                if ap and str(ap.pipeline_status or "") in {"PENDING", "DOWNLOAD_VERIFIED", "EXTRACTION_RUNNING"}:
                    return
            fp = self._input_fingerprint(approval_id)
            if not fp:
                return
            # 门禁：必须等本地代码解析与规则核验完整跑完（附件全部解析入库），再启动纯 AI 解析，确保给 AI 的附件全量齐全
            with self.Session() as s:
                ap_row = s.get(Approval, approval_id)
                if ap_row and ap_row.pipeline_status not in ("AUDIT_DONE", "MANUAL_REVIEW"):
                    return
            saved = self.read_saved(approval_id)
            need_pure = (not saved or saved.get("fingerprint") != fp)
            with self._lock:
                running_pure = (approval_id in self._inflight_pure) or any(j["approval_id"] == approval_id and not j["finished"] for j in self.jobs.values())
                if need_pure and approval_id not in self._auto_q and not running_pure:
                    # 按附件文件数估算优先级：大单/多图单先排前面先起跑，避免最慢的单最后才开始拖整批尾巴
                    with self.Session() as s:
                        node_cnt = s.query(FileNode).filter(FileNode.approval_id == approval_id).count() or 0
                    # 队列项存 (aid, weight)，小权重数字大，这里直接把大单插到未跑队列最前面（按权重大小降序保持相对顺序）
                    self._auto_q_weights = getattr(self, "_auto_q_weights", {})
                    self._auto_q_weights[approval_id] = node_cnt
                    self._auto_q.append(approval_id)
                    self._auto_q.sort(key=lambda x: -self._auto_q_weights.get(x, 0))
                    # 补充 worker 到目标并发数（最多 3 个并发 worker，视觉并发另受全局信号量 5 限制）
                    target_workers = min(3, len(self._auto_q))
                    while self._auto_workers < max(1, target_workers):
                        self._auto_workers += 1
                        self._auto_running = True
                        threading.Thread(target=self._worker_loop, daemon=True, name="pure-ai-auto").start()
            if not need_pure and saved:
                self.maybe_cross_review(approval_id)
        except Exception as exc:
            print(f"[纯AI自动调度跳过] {exc}")

    @staticmethod
    def _code_hash(code_rules: list) -> str:
        import hashlib
        s = json.dumps([{k: r.get(k) for k in ("rule", "status", "message")} for r in code_rules], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]

    def _code_full_summary(self, approval_id: str) -> list:
        with self.Session() as s:
            rs = list(s.scalars(select(AuditResult).where(AuditResult.approval_id == approval_id)).all())
            out = []
            for r in rs:
                comp = json.loads(r.comparison_json or "{}")
                out.append({
                    "rule": r.rule_id, "status": r.status, "message": r.message,
                    "comparison": {k: v for k, v in comp.items() if k in ("form_amount", "receipt_sum", "diff", "list_total", "quote_amount", "payment_amount", "detail_sheet_total", "warning")},
                    "sheet_warning": (comp.get("sheet_warning") or {}).get("message", "") if isinstance(comp.get("sheet_warning"), dict) else "",
                    "receipt_items_preview": [f"{x.get('name','')}:¥{x.get('amount','')}" for x in (comp.get("receipt_items") or [])[:80]],
                    "receipt_items": [
                        {"name": str(x.get("name", ""))[:40], "invoice_no": str(x.get("invoice_no") or ""), "amount": str(x.get("amount") or "")}
                        for x in (comp.get("receipt_items") or [])[:100]
                    ],
                })
            return out

    @staticmethod
    def _build_local_diff(code_rules: list, ledger: list) -> dict:
        """用代码先精确比对两线票据集合，只把差集与冲突项交给交叉 AI 仲裁，避免模型自行比对 50+ 行大表拖慢推理。"""
        code_items: list[dict] = []
        for r in code_rules:
            if r.get("rule") == "AMOUNT_MATCH":
                code_items.extend(r.get("receipt_items") or [])
        # 汇总 AI 侧的票据（invoice/paper_ticket；流水类按总额另列）
        ai_invs = [x for x in ledger if x.get("doc_kind") in ("invoice", "paper_ticket") and not x.get("error")]
        code_nos = {}
        for it in code_items:
            no = (it.get("invoice_no") or "").strip()
            if no:
                code_nos.setdefault(no, []).append(it)
        ai_nos = {}
        for it in ai_invs:
            no = (it.get("invoice_no") or "").strip()
            if no:
                ai_nos.setdefault(no, []).append(it)

        only_code = []
        conflicts = []
        matched_cnt = 0
        # 票号归一：对 19~20 位票号允许「少 1 位」容错配对（OCR/视觉偶发漏读中间一个 0）
        def _no_eq(n1: str, n2: str) -> bool:
            if not n1 or not n2:
                return False
            if n1 == n2:
                return True
            if abs(len(n1) - len(n2)) == 1 and max(len(n1), len(n2)) >= 18:
                short, long_s = (n1, n2) if len(n1) < len(n2) else (n2, n1)
                # 前 6 位一致且去掉长串任意一位后等于短串
                if short[:6] == long_s[:6] and any(long_s[:i] + long_s[i + 1:] == short for i in range(len(long_s))):
                    return True
            return False

        used_ai_nos: set[str] = set()
        for no, c_list in code_nos.items():
            a_list = ai_nos.get(no)
            matched_key = no
            if not a_list:
                for cand_k, cand_list in ai_nos.items():
                    if cand_k not in used_ai_nos and _no_eq(no, cand_k):
                        a_list = cand_list
                        matched_key = cand_k
                        break
            if not a_list:
                only_code.append({"发票号后8位": no[-8:], "代码金额": c_list[0]["amount"], "来源": c_list[0]["name"]})
                continue
            used_ai_nos.add(matched_key)
            cv = parse_money(c_list[0]["amount"])
            av = parse_money(a_list[0].get("invoice_total"))
            if cv is not None and av is not None and abs(cv - av) <= Decimal("0.01"):
                matched_cnt += 1
            else:
                conflicts.append({"发票号后8位": no[-8:], "代码金额": str(c_list[0]["amount"]), "纯AI金额": str(a_list[0].get("invoice_total") or ""), "来源": c_list[0]["name"]})

        # 纯 AI 有票号但代码没有（排除出租车定额票等）
        ai_only_nos = []
        for no, a_list in ai_nos.items():
            if no not in code_nos and no not in used_ai_nos:
                ai_only_nos.append({"发票号后8位": no[-8:], "纯AI金额": str(a_list[0].get("invoice_total") or ""), "名称": a_list[0].get("name")})

        # 无票号票据对比（按金额配对）
        code_no_no = [it for it in code_items if not (it.get("invoice_no") or "").strip()]
        ai_no_no = [
            {"name": it.get("name"), "invoice_total": it.get("invoice_total"), "kind": it.get("doc_kind")}
            for it in ledger
            if not (it.get("invoice_no") or "").strip() and it.get("doc_kind") in ("paper_ticket", "invoice") and it.get("invoice_total") and not it.get("error")
        ]
        ai_remaining = list(ai_no_no)
        unmatched_code_no_no = []
        for c in code_no_no:
            cv = parse_money(c["amount"])
            hit = next((a for a in ai_remaining if cv is not None and parse_money(a["invoice_total"]) == cv), None)
            if hit:
                ai_remaining.remove(hit)
            else:
                unmatched_code_no_no.append({"名称": c["name"], "代码金额": c["amount"]})

        err_items = [{"名称": x.get("name"), "原因": str(x.get("error"))[:80]} for x in ledger if x.get("error")]
        return {
            "两线已对上发票张数": matched_cnt,
            "同票号但金额不一致": conflicts[:20],
            "仅代码线识别到的有号发票（纯AI漏读或票号读错）": only_code[:20],
            "仅纯AI识别到的有号发票（代码可能漏识别/多页票拆分）": ai_only_nos[:20],
            "无票号票据差异": {"仅代码有": unmatched_code_no_no[:15], "仅纯AI有": ai_remaining[:15]},
            "视觉识读失败需人工核对的凭证": err_items,
        }

    def maybe_cross_review(self, approval_id: str) -> bool:
        """代码核验与纯AI结果均就绪且尚未交叉验证时，自动触发第三方交叉验证 AI。"""
        pure = self.read_saved(approval_id)
        if not pure:
            return False
        code_rules = self._code_full_summary(approval_id)
        if not code_rules or not any(r["rule"] == "AMOUNT_MATCH" for r in code_rules):
            return False
        pure_fp = self._input_fingerprint(approval_id)
        with self._lock:
            if approval_id in self._cross_running:
                return False
            exist = self.read_cross(approval_id)
            if exist and exist.get("pure_fingerprint") == pure_fp and exist.get("code_hash") == self._code_hash(code_rules):
                return False
            self._cross_running.add(approval_id)
            self._cross_errors.pop(approval_id, None)
        def _cross_wrapped():
            # 交叉验证属长输出推理任务，限制最多同时 2 单并发，避免上游会员网关触发 model_cooldown
            if not hasattr(self, "_cross_sem"):
                self._cross_sem = threading.Semaphore(2)
            with self._cross_sem:
                self._run_cross(approval_id, code_rules, pure, pure_fp)

        threading.Thread(target=_cross_wrapped, daemon=True, name="cross-review-ai").start()
        return True

    def _run_cross(self, approval_id: str, code_rules: list, pure: dict, pure_fp: str):
        try:
            import urllib.request
            cfg = get_ai_config(self.cfg_getter())
            sys_prompt = (
                "你是独立的财务交叉复核仲裁专家。同一审批单已分别由【A. 本地代码规则核验线】与【B. 纯 AI 独立视觉解析线】独立审完（两边生成各自结论时互不知晓）。\n"
                "请你做交叉验证解读，回答：两边结论是否一致？若不一致，差在哪一笔钱/哪张票、谁更可能出错？最终建议采信哪个金额与结论？\n"
                "特点参考：代码线擅长精确 Decimal 求和与发票号严格去重，但 OCR 可能漏字/漏识别无号纸质票；纯 AI 线擅长直接看原图读金额与流水，但大模型有时加减不准或把行程单口径混入。\n"
                "若两线冲突源于纯 AI 线把 Excel 工作簿其他工作表的历史/脏数据金额或流水也加总，而「工作簿多工作表核对」显示某工作表合计与申请金额一致，应按工作表核对采信匹配表，最终裁决为一致（match）并附工作表脏数据警告，让客户确认其他表是否删除/归属，不要判不通过。\n"
                "本地代码已为你完成两线票据的按票号预比对（见输入中的「两线票据本地精确预比对差集」），请直接依据该差集与双方结论做仲裁，不要自行把几十张票重新逐张心算一遍，推理思考请保持简洁高效。\n"
                "【analysis 写法硬要求】必须让不懂技术的老板一眼看懂：按「差异1/差异2…」分点，每一点写清【哪张票：金额 + 发票号后8位（没有发票号则写文件名）】+【哪个字段有差异：购买方名称/开票日期/发票号/金额】+【A代码线识别到什么值、B纯AI线识别到什么值】+【倾向哪边或需人工核原图】。"
                "禁止只写文件名后4位（如“6874”“5666”）、禁止用 A/B 代号代替“代码线/纯AI线”、禁止一行挤多个差异点。若两线完全一致，直接写“两线结论一致，无差异点”。\n"
                "注意：出租车定额发票/车费发票（8位发票号，或票面含“出租汽车/TAXI/车费发票”）本身没有购买方栏，购买方为空属于票面正常，不算两线差异，也不要建议去核购买方抬头。\n"
                "只输出合法 JSON：\n"
                '{"agreement":"same 或 minor 或 conflict","recommended_verdict":"match|mismatch|review","trusted_amount":"采信金额纯数字","trusted_diff":"申请减采信差额纯数字","trust_side":"code|ai|partial|both","summary":"不超过40字的仲裁结论","analysis":"300字以内的分点差异说明（差异1/差异2…）","next_actions":["最多3条老板该做的动作"]}'
            )
            local_diff = self._build_local_diff(code_rules, pure.get("ledger") or [])
            # 精简台账：若本地差集非空，优先给差集明细；完全对齐时只给汇总不逐条展开
            has_diff = any([
                local_diff.get("同票号但金额不一致"),
                local_diff.get("仅代码线识别到的有号发票（纯AI漏读或票号读错）"),
                local_diff.get("仅纯AI识别到的有号发票（代码可能漏识别/多页票拆分）"),
                local_diff.get("视觉识读失败需人工核对的凭证"),
            ])
            compact_cross_ledger = []
            if has_diff:
                for it in (pure.get("ledger") or []):
                    # 只附带涉及差集或非发票类的条目，控制体量
                    no = (it.get("invoice_no") or "")
                    is_involved = (
                        any(d.get("发票号后8位") and str(no).endswith(d["发票号后8位"]) for d in local_diff.get("同票号但金额不一致", []) + local_diff.get("仅代码线识别到的有号发票（纯AI漏读或票号读错）", []) + local_diff.get("仅纯AI识别到的有号发票（代码可能漏识别/多页票拆分）", []))
                        or it.get("doc_kind") in ("payment_flow", "expense_list")
                        or it.get("error")
                    )
                    if is_involved or len(pure.get("ledger") or []) <= 12:
                        compact_cross_ledger.append(
                            {k: v for k, v in it.items() if k in ("name", "doc_kind", "invoice_no", "invoice_total", "invoice_date", "page_note", "error") and v not in (None, "", [])} | (
                                {"transactions": [{"amount": t.get("amount"), "trade_no": t.get("trade_no"), "counterparty": t.get("counterparty")} for t in (it.get("transactions") or [])[:30]]}
                                if it.get("transactions") else {}
                            )
                        )
            user_info = {
                "A_代码规则线结论": [{k: v for k, v in r.items() if k != "receipt_items"} for r in code_rules],
                "B_纯AI独立解析结论": pure["result"],
                "两线票据本地精确预比对差集（代码已按发票号比对，优先据此解释差异原因）": local_diff,
                "差异相关及非发票类识读明细": compact_cross_ledger,
                "工作簿多工作表核对（含疑似历史/脏数据推断）": pure.get("sheet_warning") or {},
            }
            payload = {
                "model": cfg.get("model"),
                "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": json.dumps(user_info, ensure_ascii=False)}],
                "temperature": 0.1,
                "max_tokens": 8192,
                # 交叉验证的算术与按票号比对已由本地代码精确完成，AI 只做差因定性解释：开 low 推理档实测 2.8s 出结果（原 94s）
                "reasoning_effort": "low",
                "response_format": {"type": "json_object"},
            }
            t_cross0 = time.time()
            data = _post_chat_with_retry(cfg, payload, timeout=180, usage_source="cross_review")
            msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
            from app.compare import extract_json_from_message

            try:
                raw = extract_json_from_message(msg)
            except ValueError:
                # 兼容部分推理模型偶发把结果写到 reasoning_content 末尾的情况
                content = (msg.get("reasoning_content") or "")
                m2 = re.findall(r"\{[^{}]*\"agreement\"[^{}]*\}", content, re.S)
                if not m2:
                    raise
                raw = json.loads(m2[-1])
            ta = parse_money(raw.get("trusted_amount"))
            td = parse_money(raw.get("trusted_diff"))
            if ta is None:
                # 交叉验证 AI 偶发漏填采信金额时，用纯 AI 核对后的票据合计/申请金额兜底，避免前端显示空白。
                ta = parse_money(pure["result"].get("receipt_total")) or parse_money(pure["result"].get("form_amount"))
            if td is None and ta is not None:
                fa = parse_money(pure["result"].get("form_amount"))
                if fa is not None:
                    td = (fa - ta).quantize(Decimal("0.01"))
            cross_result = {
                "agreement": str(raw.get("agreement") or "same"),
                "recommended_verdict": str(raw.get("recommended_verdict") or "review"),
                "trusted_amount": fmt_money(ta) if ta is not None else "",
                "trusted_diff": fmt_money(td) if td is not None else "",
                "trust_side": str(raw.get("trust_side") or ""),
                "summary": str(raw.get("summary") or "")[:30],
                "analysis": str(raw.get("analysis") or "")[:300],
                "next_actions": [str(x)[:60] for x in (raw.get("next_actions") or [])[:3] if x],
            }
            sheet_warn = pure.get("sheet_warning")
            if not sheet_warn:
                try:
                    with self.Session() as s:
                        nodes = list(s.scalars(select(FileNode).where(FileNode.approval_id == approval_id)).all())
                        ap = s.get(Approval, approval_id)
                    if ap and str(ap.amount or "").strip():
                        sheet_warn = find_clean_sheet_match(collect_approval_sheet_reports(nodes), parse_money(str(ap.amount)))
                except Exception:
                    sheet_warn = None
            cross_result = apply_sheet_warning_to_cross_result(cross_result, pure.get("result") or {}, sheet_warn)
            rec = {
                "approval_id": approval_id, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "model": cfg.get("model"), "pure_fingerprint": pure_fp, "code_hash": self._code_hash(code_rules),
                "cost_ms": int((time.time() - t_cross0) * 1000),
                "result": cross_result,
            }
            self._write_cross(approval_id, rec)
        except Exception as exc:
            with self._lock:
                self._cross_errors[approval_id] = str(exc)[:200]
            print(f"[交叉验证异常] {approval_id}: {exc}")
        finally:
            with self._lock:
                self._cross_running.discard(approval_id)

    def _code_brief(self, approval_id: str) -> dict[str, Any]:
        with self.Session() as s:
            r = s.scalar(select(AuditResult).where(AuditResult.approval_id == approval_id, AuditResult.rule_id == "AMOUNT_MATCH"))
            if not r:
                return {}
            comp = json.loads(r.comparison_json or "{}")
            return {
                "status": r.status, "message": r.message,
                "form_amount": comp.get("form_amount") or comp.get("budget_amount") or "",
                "receipt_sum": comp.get("receipt_sum") or comp.get("list_total") or comp.get("payment_amount") or comp.get("quote_amount") or "",
                "diff": comp.get("diff") or "",
            }

    def start(self, approval_id: str, force: bool = False, skip_vision_cache: bool = False) -> str:
        cfg = get_ai_config(self.cfg_getter())
        if not cfg.get("enabled") or not cfg.get("api_key"):
            raise ValueError("AI 功能未开启或未配置 API Key，请先到「API 设置」开启并配置")

        # 收集需要处理的图片与文本材料
        pack = self._collect_material(approval_id)
        job_id = "pureai_" + time.strftime("%H%M%S") + "_" + str(int(time.time() * 1000))[-4:]
        with self._lock:
            self.jobs[job_id] = {
                "job_id": job_id, "approval_id": approval_id, "status": "running",
                "stage": "vision", "stage_label": "AI 正在阅读票据原图…",
                "total": len(pack["images"]), "done": 0, "finished": False, "error": "",
                "started_ts": time.time(),
                "fingerprint": self._input_fingerprint(approval_id),
            }
        threading.Thread(target=self._run, args=(job_id, pack, force, skip_vision_cache), daemon=True).start()
        return job_id

    def _collect_material(self, approval_id: str) -> dict:
        with self.Session() as s:
            ap = s.get(Approval, approval_id)
            if not ap:
                raise ValueError("审批不存在")
            fields = list(s.scalars(select(ApprovalField).where(ApprovalField.approval_id == approval_id)).all())
            flows = list(s.scalars(select(ApprovalFlow).where(ApprovalFlow.approval_id == approval_id).order_by(ApprovalFlow.node_index)).all())
            nodes = list(s.scalars(select(FileNode).where(FileNode.approval_id == approval_id)).all())
            docs = list(s.scalars(select(ExtractedDocument).where(ExtractedDocument.approval_id == approval_id)).all())
            doc_by_node = {d.file_node_id: d for d in docs}

            is_arch = lambda rel: any(k in (rel or "") for k in ("审批单详情截图", "官方导出", "控件树"))
            images = []
            pdf_items = []
            text_docs = []
            logistics_order_summary: list[dict[str, Any]] = []
            from audit.payment_voucher import extract_logistics_vouchers_from_text
            for n in nodes:
                rel = n.relative_path or ""
                doc = doc_by_node.get(n.id)
                # 图片票据：排除审批窗口截图，其余图片（含 Word/PDF 内嵌图、业务附件图）都交给 AI 看原图
                if n.format in ("png", "jpg", "jpeg", "tiff") and not is_arch(rel) and n.storage_path and Path(n.storage_path).is_file():
                    short_name = (rel.split(" -> ")[-1] or rel).split("/")[-1].split("\\")[-1]
                    images.append({"key": n.id, "name": short_name, "path": n.storage_path, "format": n.format})
                elif n.format == "pdf" and not is_arch(rel) and n.storage_path and Path(n.storage_path).is_file():
                    # PDF 电子发票也交给 AI 看原图（渲染成页图，2~5页一次请求多图，按文件SHA缓存）
                    import hashlib

                    try:
                        pdf_sha = hashlib.sha256(Path(n.storage_path).read_bytes()).hexdigest()[:24]
                    except OSError:
                        pdf_sha = n.id
                    short_name = rel.split("!/")[-1].split("/")[-1].split("\\")[-1]
                    if not short_name.lower().endswith(".pdf"):
                        short_name = short_name + ".pdf"
                    pdf_items.append({
                        "key": "pdf_" + pdf_sha,
                        "name": short_name,
                        "path": n.storage_path,
                        "format": "pdf",
                        "full_text": (doc.full_text or "") if doc else "",
                    })
                    if doc and doc.full_text and len(doc.full_text.strip()) >= 30:
                        # 文字层放入 text_docs（货拉拉等多页收款凭证/行程单给全文前 8000 字，防止截断漏掉后半部分订单）
                        cap = 8000 if ("收款凭证" in short_name or "行程单" in short_name or "用车记录" in doc.full_text) else 3500
                        text_docs.append({"name": short_name, "text": doc.full_text[:cap]})
                        # 跨页订单逐笔结构化索引：从完整 PDF 文本提取所有订单号与金额，防止纯视觉只读前 8 页漏掉后面页
                        ex_r = extract_logistics_vouchers_from_text(doc.full_text, short_name, n.id)
                        if ex_r["receipts_by_order"] or ex_r["trip_totals"]:
                            logistics_order_summary.append({
                                "文档名": short_name,
                                "按订单编号去重笔数": len(ex_r["receipts_by_order"]),
                                "订单号尾8位_金额明细": [f"...{k[-8:]}:{v['amount']}" for k, v in ex_r["receipts_by_order"].items()],
                                "行程单标注总计": [t["amount"] for t in ex_r["trip_totals"]],
                                "说明": "以上为该 PDF 全文逐页提取的全部订单去重明细（不受只渲染前8页看图限制，同一订单号全局只计一次）",
                            })
                elif n.format in ("xlsx", "docx", "txt", "csv") and not is_arch(rel) and doc and doc.full_text:
                    short_name = rel.split("/")[-1].split("\\")[-1]
                    text_payload = doc.full_text
                    if n.format == "xlsx" and n.storage_path and Path(n.storage_path).is_file():
                        # Excel 若有 AutoFilter 筛选隐藏行，给纯 AI 也只提供可见行数据 + 筛选提示，避免把筛掉的行算进去
                        try:
                            from openpyxl import load_workbook

                            wb_vis = load_workbook(n.storage_path, data_only=False)
                            vis_lines = []
                            has_hidden_any = False
                            for ws in wb_vis.worksheets:
                                h_rows = [r for r in range(1, int(ws.max_row or 0) + 1) if ws.row_dimensions[r].hidden]
                                if h_rows:
                                    has_hidden_any = True
                                vis_lines.append(f"【工作表：{ws.title}】（共隐藏{len(h_rows)}行未筛中数据，以下仅列筛选后可见行）")
                                for r in range(1, int(ws.max_row or 0) + 1):
                                    if ws.row_dimensions[r].hidden:
                                        continue
                                    row_str = " ".join(str(ws.cell(r, c).value) for c in range(1, int(ws.max_column or 0) + 1) if ws.cell(r, c).value is not None)
                                    if row_str.strip():
                                        vis_lines.append(row_str)
                            wb_vis.close()
                            if has_hidden_any:
                                text_payload = "【重要提示：该表格已做筛选，申请人仅报销筛选后可见行，隐藏行已剔除，禁止把隐藏行计入合计】\n" + "\n".join(vis_lines)
                        except Exception:
                            pass
                    if len((text_payload or "").strip()) >= 30:
                        text_docs.append({"name": short_name, "text": text_payload[:4500]})

            # 并发起始渲染 PDF 页图（pdftoppm 本地渲染秒级完成）
            if pdf_items:
                from audit.pdf_vision import render_many_pdfs_for_vision

                cfg_now = self.cfg_getter()
                rendered = render_many_pdfs_for_vision([it["path"] for it in pdf_items], cfg_now, workers=3)
                for it in pdf_items:
                    pages = rendered.get(it["path"]) or []
                    if pages:
                        it["pages"] = [pg["path"] for pg in pages]
                        it["is_pdf_multi"] = len(pages) > 1
                        it["page_note"] = f"共{pages[0]['total_pages']}页，已看{len(pages)}页"
                    if len(pages) < (pages[0]["total_pages"] if pages else 0) and pages and it.get("full_text"):
                        # 页数超出看图上限的部分，把文本提示补充进 text_docs 供核对（按页去重文本片段不展开也行，full_text 已在）
                        pass
                    images.append({k: v for k, v in it.items() if k != "full_text"})

            form_info = {
                "审批编号": ap.external_approval_id, "申请人": ap.applicant, "部门": ap.department,
                "审批类型": ap.approval_type, "申请/付款金额": str(ap.amount or ""), "业务状态": ap.status,
            }
            for f in fields:
                if f.field_key not in form_info and f.field_key not in ("导入来源",):
                    form_info[f.field_key] = f.raw_value
            flow_info = [
                {"node": f.node_name, "approver": f.approver, "status": f.status, "time": f.acted_at}
                for f in flows[:20]
            ]
            sheet_reports = collect_approval_sheet_reports(nodes)
            form_amt_dec = parse_money(str(ap.amount or "")) if str(ap.amount or "").strip() else None
            sheet_warning = find_clean_sheet_match(sheet_reports, form_amt_dec) if form_amt_dec is not None else None
            return {
                "form": form_info, "flow": flow_info, "images": images, "text_docs": text_docs,
                "logistics_orders": logistics_order_summary,
                "form_amount": str(ap.amount or ""),
                "workbook_sheets": sheet_reports,
                "sheet_warning": sheet_warning,
            }

    def _execute_sync(self, approval_id: str):
        pack = self._collect_material(approval_id)
        job_id = "sync_" + str(int(time.time() * 1000)) + "_" + approval_id[-4:]
        with self._lock:
            self.jobs[job_id] = {
                "job_id": job_id, "approval_id": approval_id, "status": "running",
                "stage": "vision", "stage_label": "AI 正在后台独立识读票据…",
                "total": len(pack["images"]), "done": 0, "finished": False, "error": "",
                "started_ts": time.time(),
                "fingerprint": self._input_fingerprint(approval_id),
            }
        self._run(job_id, pack, True, False)

    def _run(self, job_id: str, pack: dict, force: bool, skip_vision_cache: bool):
        try:
            cfg = get_ai_config(self.cfg_getter())
            t_start = time.time()
            # 第一阶段：票据图片由 AI 逐张看原图（复用比对台已识别缓存）
            ledger: list[dict[str, Any]] = []
            images = pack["images"]
            need_read = []
            done_keys = []
            seen_img_keys: set[str] = set()
            for it in images:
                if it["key"] in seen_img_keys:
                    continue
                seen_img_keys.add(it["key"])
                cached = {} if skip_vision_cache else self.compare_mgr.read_cached(it["key"])
                if cached.get("result"):
                    ledger.append({"name": it["name"], "key": it["key"], "page_note": it.get("page_note"), **cached["result"]})
                    done_keys.append(it["key"])
                else:
                    need_read.append(it)

            with self._lock:
                j = self.jobs[job_id]
                j["done"] = len(done_keys)
                j["stage_label"] = f"AI 正在阅读票据原图（缓存复用 {len(done_keys)} 张）…"

            if need_read:
                # 交给比对台的并发识别队列逻辑（单独线程池直接调用 _recognize_one）
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futs = {pool.submit(self.compare_mgr._recognize_one, it, False): it["key"] for it in need_read}
                    for fut in as_completed(futs):
                        k = futs[fut]
                        try:
                            rec = fut.result()
                            src_it = next(x for x in images if x["key"] == k)
                            if rec.get("result"):
                                ledger.append({"name": src_it["name"], "key": k, "page_note": src_it.get("page_note"), **rec["result"]})
                            else:
                                # 读图失败的条目明确打上 error 与 note，避免汇总 AI 把失败的流水/票据直接当 0 忽略
                                ledger.append({"name": src_it["name"], "key": k, "doc_kind": "unknown", "invoice_total": "", "error": f"视觉识读失败（该凭证未计入合计，请人工核对原图）：{rec.get('error', '识别失败')[:80]}"})
                        except Exception as exc:
                            ledger.append({"name": "unknown", "error": str(exc)})
                        with self._lock:
                            if job_id in self.jobs:
                                self.jobs[job_id]["done"] += 1

            # 排序稳定：按名称排
            ledger.sort(key=lambda x: x.get("name", ""))

            # 第二阶段：把逐图 AI 台账 + 附件原始文本交给 AI 做整单独立汇总
            with self._lock:
                if job_id in self.jobs:
                    self.jobs[job_id]["stage"] = "summarize"
                    self.jobs[job_id]["stage_label"] = "AI 已完成票据阅读，正在独立汇总整单台账与差额…"

            t_before_sum = time.time()
            summary = self._summarize_with_ai(pack, ledger, cfg)
            target_aid = self.jobs[job_id]["approval_id"]
            t_summary_end = time.time()
            t_vision_end = t_before_sum
            code = self._code_brief(target_aid)
            start_fp = self.jobs.get(job_id, {}).get("fingerprint") or ""
            current_fp = self._input_fingerprint(target_aid)
            if start_fp and current_fp != start_fp:
                # 解析期间附件仍有新增/变化，丢弃这份不完整结果，等待下一轮自动重跑。
                with self._lock:
                    if job_id in self.jobs:
                        self.jobs[job_id]["finished"] = True
                        self.jobs[job_id]["status"] = "stale"
                        self.jobs[job_id]["stage_label"] = "附件仍在解析，稍后自动重跑"
                print(f"[纯AI自动线] {target_aid} 输入在解析期间发生变化，已丢弃本次不完整结果")
                return
            rec = {
                "approval_id": target_aid,
                "fingerprint": current_fp,
                "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "model": cfg.get("model"),
                "cost_ms": int((t_summary_end - t_start) * 1000),
                "vision_cost_ms": int((t_vision_end - t_start) * 1000),
                "summary_cost_ms": int((t_summary_end - t_vision_end) * 1000),
                "image_count": len(images),
                "result": summary,
                "ledger": ledger,
                "code_at_time": code,
                "sheet_warning": pack.get("sheet_warning"),
            }
            self._write_saved(target_aid, rec)
            with self._lock:
                if job_id in self.jobs:
                    self.jobs[job_id]["finished"] = True
                    self.jobs[job_id]["status"] = "done"
                    self.jobs[job_id]["stage_label"] = "已完成"
            self.maybe_cross_review(target_aid)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            with self._lock:
                if job_id in self.jobs:
                    self.jobs[job_id]["finished"] = True
                    self.jobs[job_id]["status"] = "error"
                    self.jobs[job_id]["error"] = str(exc)[:300]
                    self.jobs[job_id]["stage_label"] = "失败：" + str(exc)[:100]

    def _summarize_with_ai(self, pack: dict, ledger: list[dict], cfg: dict) -> dict[str, Any]:
        # 为流水逐笔交易生成平铺索引，帮助模型直接汇总，避免在嵌套数组里跳读漏行
        flow_items_flat = []
        for idx, it in enumerate(ledger):
            for t in (it.get("transactions") or []):
                flow_items_flat.append({
                    "来源图序号": idx + 1,
                    "金额": t.get("amount"),
                    "方向": t.get("direction") or "支出",
                    "交易日期": t.get("date"),
                    "收款方/交易对方": t.get("counterparty"),
                    "付款说明": t.get("note"),
                    "交易单号": t.get("trade_no"),
                    "状态": t.get("status"),
                })
        # 精简传给汇总模型的台账：剔除空数组与冗余 null 字段，压缩上下文减少推理时间
        compact_ledger = []
        for it in ledger:
            row = {k: v for k, v in it.items() if k in ("name", "doc_kind", "invoice_no", "invoice_total", "invoice_date", "buyer_title", "page_note", "error") and v not in (None, "", [])}
            if it.get("extra_tickets"):
                row["extra_tickets"] = it["extra_tickets"]
            if it.get("list_items") and it.get("doc_kind") in ("itinerary", "expense_list"):
                row["list_items_count"] = len(it["list_items"])
            if it.get("transactions"):
                row["transactions"] = [
                    {k: v for k, v in t.items() if k in ("trade_no", "amount", "direction", "date", "counterparty") and v}
                    for t in (it.get("transactions") or [])[:80]
                ]
            compact_ledger.append(row)
        user_payload = {
            "原始表单信息": pack["form"],
            "审批流程": pack["flow"],
            "费用清单与附件原始文本（申请人自报明细；PDF电子发票的文字层同时也在视觉台账中，严禁重复相加）": pack["text_docs"],
            "多页物流收款凭证/行程单全页订单号逐笔去重清单（从PDF全文提取，页数超档时以此为准，切勿因只看了前8页图判金额不足）": pack.get("logistics_orders") or [],
            "Excel工作簿按工作表分别统计（多工作表必须逐表判断，注意可能有历史残留脏数据）": pack.get("workbook_sheets") or [],
            "所有转账流水逐笔明细汇总表（共%d笔，请据此按交易单号去重后求和）" % len(flow_items_flat): flow_items_flat,
            "全部票据与PDF逐张/逐份AI视觉识读台账（以此为准去重）": compact_ledger,
        }
        payload = {
            "model": cfg.get("model"),
            "messages": [
                {"role": "system", "content": SUMMARY_PROMPT},
                {"role": "user", "content": "以下是整单原始材料与票据台账 JSON，请独立核验：\n" + json.dumps(user_payload, ensure_ascii=False)},
            ],
            "temperature": 0.1,
            "max_tokens": 32768,
            "response_format": {"type": "json_object"},
        }
        from app.compare import extract_json_from_message

        data = _post_chat_with_retry(cfg, payload, timeout=180, usage_source="pure_ai_summary")
        msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
        raw = extract_json_from_message(msg)
        fa = parse_money(raw.get("form_amount"))
        rt = parse_money(raw.get("receipt_total"))
        rr = parse_money(raw.get("receipt_total_raw"))
        df = parse_money(raw.get("diff"))
        # 若 AI 未给出 diff 但给了 form/receipt，补齐数值（用 Decimal 保证展示精确）
        if df is None and fa is not None and rt is not None:
            df = (fa - rt).quantize(Decimal("0.01"))
        v = str(raw.get("verdict") or "review").strip().lower()
        if v not in ("match", "mismatch", "review"):
            v = "review"
        issues = []
        for it in (raw.get("issues") or [])[:8]:
            if isinstance(it, dict):
                issues.append({
                    "title": str(it.get("title") or "")[:16],
                    "detail": str(it.get("detail") or "")[:90],
                    "severity": str(it.get("severity") or "medium"),
                })
        pf_total = parse_money(raw.get("payment_flow_total"))
        li_total = parse_money(raw.get("list_declared_total"))
        bt = str(raw.get("basis_type") or "").strip()
        if bt not in ("invoice", "payment_flow", "mixed", "none"):
            bt = "invoice" if (rt is not None and rt > 0) else "none"
        # 兜底保护：当 AI 判为 payment_flow/mixed 且正确读到了流水金额（receipt_total 与流水合计相等或接近时），确保 result 使用精确流水合计而非 0
        if bt in ("payment_flow", "mixed") and (rt is None or rt == 0) and pf_total and pf_total > 0 and fa is not None and abs(fa - pf_total) <= Decimal("0.01"):
            rt = pf_total
            df = Decimal("0.00")
            if v == "review":
                v = "match"
        result = {
            "form_amount": fmt_money(fa) if fa is not None else "",
            "receipt_total": fmt_money(rt) if rt is not None else "",
            "receipt_total_raw": fmt_money(rr) if rr is not None else "",
            "diff": fmt_money(df) if df is not None else "",
            "basis_type": bt,
            "payment_flow_total": fmt_money(pf_total) if pf_total is not None else "",
            "list_declared_total": fmt_money(li_total) if li_total is not None else "",
            "verdict": v,
            "summary": str(raw.get("summary") or "")[:60],
            "issues": issues,
        }
        result = apply_sheet_warning_to_pure_result(result, pack.get("sheet_warning"))
        return result


def pack_approval_id(jobs, job_id: str) -> str:
    return jobs.get(job_id, {}).get("approval_id", "")
