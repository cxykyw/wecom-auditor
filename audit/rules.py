from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select

from audit.invoice_registry import find_duplicate_invoice_numbers, sync_invoice_registry_for_approval
from audit.normalize import fmt_money, parse_money
from audit.sheet_analysis import collect_approval_sheet_reports, find_clean_sheet_match
from audit.payment_voucher import aggregate_logistics_vouchers, extract_excel_sheet_totals
from persistence.db import Approval, Attachment, AuditResult, ExtractedDocument, ExtractedField, FileNode


@dataclass
class Finding:
    rule_id: str
    rule_version: str
    finding_key: str
    status: str
    severity: str
    message: str
    comparison: dict[str, Any] = field(default_factory=dict)
    evidence: list[dict] = field(default_factory=list)


class AuditContext:
    def __init__(self, session, approval: Approval, cfg: dict, rules_cfg: dict):
        self.s = session
        self.approval = approval
        self.cfg = cfg
        self.rules_cfg = rules_cfg.get("rules", {})
        self.low_conf = float(
            rules_cfg.get("rules", {}).get("INVOICE_FIELDS", {}).get(
                "low_confidence_threshold", cfg.get("ocr", {}).get("low_confidence_threshold", 0.72)
            )
        )
        self.tol = Decimal(str(rules_cfg.get("rules", {}).get("AMOUNT_MATCH", {}).get("tolerance", "0.01")))
        self.attachments = list(
            session.scalars(select(Attachment).where(Attachment.approval_id == approval.id).order_by(Attachment.source_order)).all()
        )
        self.nodes = list(session.scalars(select(FileNode).where(FileNode.approval_id == approval.id)).all())
        self.node_map = {n.id: n for n in self.nodes}
        self.fields = list(session.scalars(select(ExtractedField).where(ExtractedField.approval_id == approval.id)).all())
        self.docs = list(session.scalars(select(ExtractedDocument).where(ExtractedDocument.approval_id == approval.id)).all())
        self.by_doc: dict[str, list[ExtractedField]] = defaultdict(list)
        self.by_name: dict[str, list[ExtractedField]] = defaultdict(list)
        self.archive_doc_ids = {d.id for d in self.docs if self.is_archive_label(self.node_map[d.file_node_id].relative_path if d.file_node_id in self.node_map else "")}
        self.biz_fields = [f for f in self.fields if f.document_id not in self.archive_doc_ids]
        for f in self.biz_fields:
            self.by_doc[f.document_id].append(f)
            self.by_name[f.field_name].append(f)

    @staticmethod
    def is_archive_label(label: str) -> bool:
        return any(k in (label or "") for k in ("官方导出审批单", "审批单详情", "审批单详情截图", "控件树原文"))

    def biz_fields_of_name(self, ctx, name: str) -> list[ExtractedField]:
        return [f for f in self.biz_fields if f.field_name == name]

    def evidence_from_fields(self, fields: list[ExtractedField], limit: int = 12) -> list[dict]:
        out = []
        for f in fields[:limit]:
            n = self.node_map.get(f.file_node_id)
            prefix = n.relative_path if n else ""
            out.append(
                {
                    "document_id": f.document_id,
                    "file_node_id": f.file_node_id,
                    "source_locator": f"{prefix} · {f.source_locator}" if prefix else f.source_locator,
                    "excerpt": f.excerpt or f.raw_value,
                    "file_path": f.evidence_file or (n.storage_path if n else ""),
                    "bbox_json": f.bbox_json or "[]",
                }
            )
        return out

    def form_amount(self) -> Decimal | None:
        return parse_money(self.approval.amount)


_PAYMENT_AMOUNT_RE = re.compile(r"付款金额(?:\s*[（(]\s*元\s*[）)])?\s*[:：]?\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+(?:\.\d{1,2})?)\s*元?")


def find_payment_amount_candidates(ctx: AuditContext) -> list[tuple[Decimal, list[dict]]]:
    """从附件解析全文中提取明确的「付款金额」候选，返回 (去重金额, 证据列表)。

    排除官方导出表单与审批窗口分段截图等留档材料，避免表单与自身截图自我比对。
    """
    grouped: dict[Decimal, list[dict]] = {}
    for doc in ctx.docs:
        if doc.id in ctx.archive_doc_ids:
            continue
        n = ctx.node_map.get(doc.file_node_id)
        if not n or not doc.full_text or ctx.is_archive_label(n.relative_path):
            continue
        for m in _PAYMENT_AMOUNT_RE.finditer(doc.full_text):
            val = parse_money(m.group(1).replace(",", ""))
            if val is None:
                continue
            snippet = doc.full_text[max(0, m.start() - 16) : min(len(doc.full_text), m.end() + 32)].replace("\n", " ")
            grouped.setdefault(val, []).append(
                {
                    "document_id": doc.id,
                    "file_node_id": n.id,
                    "source_locator": f"{n.relative_path} · 付款金额（{'OCR' if doc.ocr_used else '文本层'}）",
                    "excerpt": f"…{snippet}…",
                    "file_path": n.storage_path,
                    "bbox_json": "[]",
                }
            )
    return sorted(grouped.items(), key=lambda kv: kv[0])


def _doc_basis_item(ctx: AuditContext, doc_id: str, amount: Decimal, label: str) -> dict:
    doc = next((d for d in ctx.docs if d.id == doc_id), None)
    node = ctx.node_map.get(doc.file_node_id) if doc else None
    rel = node.relative_path if node else ""
    fname = (rel.split("!/")[-1].replace("\\", "/").split("/")[-1] if rel else "") or doc_id
    return {"name": fname, "amount": fmt_money(amount), "invoice_no": "", "basis_label": label}


def _sheet_total_items(ctx: AuditContext, exclude_file_node_id: str = "") -> list[dict]:
    """Excel 清单/明细表非 SUM 公式合计（如表头为「金额」列的手写合计 187.5）兜底取 table_sum。"""
    items = []
    for f in ctx.by_name.get("table_sum", []):
        if f.file_node_id == exclude_file_node_id:
            continue
        val = parse_money(f.normalized_value)
        if val is None or val <= 0:
            continue
        doc = next((d for d in ctx.docs if d.id == f.document_id), None)
        node = ctx.node_map.get(doc.file_node_id) if doc else None
        rel = node.relative_path if node else ""
        fname = (rel.split("!/")[-1].replace("\\", "/").split("/")[-1] if rel else "") or f.document_id
        items.append({"name": fname, "amount": fmt_money(val), "invoice_no": "", "basis_label": "费用清单合计"})
    return items


def _excel_candidates_for_approval(ctx: AuditContext) -> list[tuple[str, Decimal, str, str]]:
    """收集本单所有非归档 xlsx 工作簿的合计候选：(文件名, 金额, 来源工作表, 口径说明)。按口径优先级排序。"""
    out: list[tuple[str, Decimal, str, str]] = []
    seen_nodes: set[str] = set()
    for n in ctx.nodes:
        rel = n.relative_path or ""
        if n.format != "xlsx" or AuditContext.is_archive_label(rel) or " -> " in rel:
            continue
        if n.id in seen_nodes or not n.storage_path or not Path(n.storage_path).is_file():
            continue
        seen_nodes.add(n.id)
        fname = (rel.split("!/")[-1].replace("\\", "/").split("/")[-1] if rel else "") or Path(n.storage_path).name
        info = extract_excel_sheet_totals(n.storage_path)
        prio_map = {"主表小计+附加项合计": 0, "工作表主口径合计": 1, "工作表合计行": 2, "金额列求和": 3}
        for sname, val_s, kind in info.get("all_candidates") or []:
            d = parse_money(val_s)
            if d is not None and d > 0:
                out.append((fname, d, f"{fname}·工作表「{sname}」", f"{kind}|{prio_map.get(kind, 9)}"))
    return out


def _best_excel_match_for_form(ctx: AuditContext, form_amt: Decimal, tol: Decimal) -> tuple[Decimal | None, str, list[tuple[str, Decimal, str]], bool]:
    """挑选与申请金额最吻合的 Excel 合计口径。
    返回 (选中金额, 说明文本, 全部候选列表, 是否精确匹配申请额)。
    优先匹配等于申请金额的主口径/主表合计（而非底部独立副表的小合计）。"""
    cands = _excel_candidates_for_approval(ctx)
    if not cands:
        return None, "", [], False
    # 候选去重展示
    uniq_desc: dict[str, str] = {}
    for fname, val, desc, meta in cands:
        uniq_desc.setdefault(fmt_money(val), f"{desc}（{meta.split('|')[0]}）")

    def _prio(meta: str) -> int:
        return int(meta.split("|")[-1])

    # 1) 与申请金额一致的候选：按口径优先级（主表合计优先于副表小合计）
    matches = [(f, v, desc, m) for (f, v, desc, m) in cands if abs(v - form_amt) <= tol]
    if matches:
        matches.sort(key=lambda x: _prio(x[3]))
        best = matches[0]
        other_vals = [k for k in uniq_desc.keys() if abs(Decimal(k) - form_amt) > tol]
        note = f"与申请一致的工作表/主口径合计 {best[2]}"
        if other_vals:
            note += f"；另检测到其它独立表/小计口径 ¥{'、¥'.join(other_vals[:4])} 未计入本次"
        return best[1], note, [(desc, v, "") for (f, v, desc, m) in cands], True

    # 2) 不匹配申请额：取主口径（非副表小计）里的最大值作为主合计展示
    main_cands = [c for c in cands if _prio(c[3]) <= 1] or cands
    main_cands.sort(key=lambda x: (-x[1], _prio(x[3])))
    best = main_cands[0]
    other_vals = [k for k in uniq_desc.keys() if abs(Decimal(k) - best[1]) > Decimal("0.01")]
    note = best[2]
    if other_vals:
        note += f"（另有其它小表/副表口径 ¥{'、¥'.join(other_vals[:3])}）"
    return best[1], note, [(desc, v, "") for (f, v, desc, m) in cands], False


def _collect_logistics_for_ctx(ctx: AuditContext) -> dict[str, Any]:
    """汇总本单非归档 PDF/文档中的物流收款凭证（按订单号去重）。带缓存避免同单多条规则重复解析。"""
    cached = getattr(ctx, "_logistics_agg_cache", None)
    if cached is not None:
        return cached
    docs_texts: list[tuple[str, str, str]] = []
    for d in ctx.docs:
        if d.id in ctx.archive_doc_ids:
            continue
        n = ctx.node_map.get(d.file_node_id)
        rel = n.relative_path if n else ""
        fname = (rel.split("!/")[-1].replace("\\", "/").split("/")[-1] if rel else "") or ""
        if n and n.format not in ("pdf", "txt", "csv", "docx"):
            continue
        # 过滤审批导出表单类附件（非物流收款凭证）
        if "出差" in fname and "审批编号" in (d.full_text or "")[:60] and "收款凭证" not in (d.full_text or ""):
            continue
        docs_texts.append((d.id, fname, d.full_text or ""))
    agg = aggregate_logistics_vouchers(docs_texts, exclude_doc_ids=ctx.archive_doc_ids)
    ctx._logistics_agg_cache = agg
    return agg


class AttachmentRequiredRule:
    rule_id = "ATTACHMENT_REQUIRED"

    def supports(self, ctx: AuditContext) -> bool:
        return self.rule_id in ctx.rules_cfg and ctx.rules_cfg[self.rule_id].get("enabled", True)

    def evaluate(self, ctx: AuditContext) -> list[Finding]:
        rc = ctx.rules_cfg[self.rule_id]
        ver = str(rc.get("version", "1.0.0"))
        kw_map = rc.get("required_keywords", {})
        kws = kw_map.get(ctx.approval.approval_type, [])
        if not kws:
            return [Finding(self.rule_id, ver, "required", "NOT_APPLICABLE", "INFO", "该审批类型未配置强制附件关键词，不强制拦截")]
        names_hit = any(any(k.lower() in a.source_name.lower() for k in kws) for a in ctx.attachments)
        content_hit = False
        if "发票" in kws:
            content_hit = bool(ctx.by_name.get("invoice_total") or ctx.by_name.get("invoice_no"))
        if "报价" in kws or "清单" in kws:
            from sqlalchemy import or_

            docs_text_hit = bool(ctx.by_name.get("quote_total"))
            content_hit = content_hit or docs_text_hit
        if names_hit or content_hit:
            return [
                Finding(
                    self.rule_id,
                    ver,
                    "required",
                    "PASS",
                    "INFO",
                    f"已找到符合「{ctx.approval.approval_type}」要求的必要附件（附件名或正文内容匹配）",
                    {"required_keywords": kws, "attachment_count": len(ctx.attachments)},
                )
            ]
        return [
            Finding(
                self.rule_id,
                ver,
                "required",
                "MISSING",
                "HIGH",
                f"缺失「{ctx.approval.approval_type}」必要凭证：附件名及已解析内容均未匹配 {(' / '.join(kws))}",
                {"required_keywords": kws, "existing_files": [a.source_name for a in ctx.attachments]},
            )
        ]


class AmountMatchRule:
    rule_id = "AMOUNT_MATCH"

    def supports(self, ctx: AuditContext) -> bool:
        return self.rule_id in ctx.rules_cfg and ctx.rules_cfg[self.rule_id].get("enabled", True)

    def evaluate(self, ctx: AuditContext) -> list[Finding]:
        rc = ctx.rules_cfg[self.rule_id]
        ver = str(rc.get("version", "1.0.0"))
        tol = Decimal(str(rc.get("tolerance", str(ctx.tol))))
        form_amt = ctx.form_amount()
        kind = ctx.approval.approval_type
        if form_amt is None:
            return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", "表单金额为空或不可解析，无法比较")]

        # ctx.by_name 已排除官方导出表单与审批详情截图（留档材料只展示、不参与票据计算）
        inv_fields = ctx.by_name.get("invoice_total", [])
        if kind == "费用报销" or (kind == "付款申请" and inv_fields):
            # 1) 同一发票号码只计一次；无发票号的票据按文件 SHA-256 / 文档去重，避免同一张票重复加总
            by_doc_no = {}
            for f in inv_fields:
                doc_fields = ctx.by_doc.get(f.document_id, [])
                no_f = next((x for x in doc_fields if x.field_name == "invoice_no"), None)
                node = ctx.node_map.get(f.file_node_id)
                node_sha = node.sha256 if node and node.sha256 else ""
                key = no_f.normalized_value if no_f and no_f.normalized_value else (f"sha:{node_sha}" if node_sha else f"doc:{f.document_id}")
                val = parse_money(f.normalized_value)
                if val is not None and (key not in by_doc_no or f.confidence > by_doc_no[key][0].confidence):
                    by_doc_no[key] = (f, val)

            # 2) 统计「识别出发票号、但未识别到价税合计」的非归档票据数量：漏金额不能被误判成员工差额异常
            no_with_total = set()
            for f in inv_fields:
                doc_fields = ctx.by_doc.get(f.document_id, [])
                no_f = next((x for x in doc_fields if x.field_name == "invoice_no"), None)
                if no_f and no_f.normalized_value:
                    no_with_total.add(no_f.normalized_value)
            # 注意：一张「共7页」的发票拆成多张分页图片时，只有某几页才印着价税合计，
            # 其它分页无金额是正常的——只要【同一发票号】在任意一页已识别到 invoice_total，就不属于缺金额票据。
            missing_amt_nos: set[str] = set()
            missing_amt_docs: set[str] = set()
            for f in ctx.biz_fields_of_name(ctx, "invoice_no"):
                if not f.normalized_value:
                    continue
                if f.normalized_value in no_with_total:
                    continue  # 同发票号其它分页已有价税合计
                doc_fields = ctx.by_doc.get(f.document_id, [])
                if not any(x.field_name == "invoice_total" for x in doc_fields):
                    missing_amt_nos.add(f.normalized_value)
                    missing_amt_docs.add(f.document_id)
            missing_amt_count = len(missing_amt_docs)

            # 物流收款凭证（按订单编号去重）也是有效的运费支付凭证，在无发票或发票不全时作为核对依据
            logistics_agg = _collect_logistics_for_ctx(ctx)
            # 费用清单/明细 Excel 主口径合计（支持住宿+交通分段合计、主表小计+附加项合计）
            excel_val, excel_note, _, excel_exact = _best_excel_match_for_form(ctx, form_amt, tol)
            detail_totals = ctx.by_name.get("detail_sheet_total", [])
            sheet_total_val = excel_val if excel_val is not None else (parse_money(detail_totals[0].normalized_value) if detail_totals else None)
            if sheet_total_val is not None and sheet_total_val > form_amt * Decimal("20"):
                # 排除整本历史汇总大表（金额远大于申请额几十倍）误当本单清单合计
                sheet_total_val = None

            if not by_doc_no and logistics_agg["order_count"] + logistics_agg["no_order_count"] > 0:
                l_total = parse_money(logistics_agg["dedup_total"]) or Decimal("0")
                l_diff = (form_amt - l_total).quantize(Decimal("0.01"))
                l_comp = {
                    "form_amount": fmt_money(form_amt),
                    "receipt_sum": fmt_money(l_total),
                    "diff": fmt_money(l_diff),
                    "tolerance": str(tol),
                    "basis_type": "logistics_receipt",
                    "warning": True,
                    "receipt_items": logistics_agg["items_preview"][:40],
                }
                if abs(l_diff) <= tol:
                    msg = f"货拉拉/物流收款凭证按订单号去重 {logistics_agg['order_count']} 笔合计 ¥{fmt_money(l_total)} 与申请一致（非正式发票，请确认税务合规口径）"
                    return [Finding(self.rule_id, ver, "amount", "PASS", "MEDIUM", msg, l_comp)]
                if l_diff > tol:
                    # 部分订单重复凭证已去重，但总额不足
                    if sheet_total_val is not None and abs(sheet_total_val - form_amt) <= tol:
                        return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"清单合计 ¥{fmt_money(sheet_total_val)} 与申请一致，但去重收款凭证合计 ¥{fmt_money(l_total)} 尚差 ¥{fmt_money(l_diff)}", l_comp)]
                    return [Finding(self.rule_id, ver, "amount", "MISMATCH", "HIGH", f"申请金额 ¥{fmt_money(form_amt)} 高于去重物流凭证合计 ¥{fmt_money(l_total)}，差额 ¥{fmt_money(l_diff)}（已按订单号去重）", l_comp)]
                return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"去重物流收款凭证合计 ¥{fmt_money(l_total)} 高于申请金额 ¥{fmt_money(form_amt)}，请确认是否部分申请", l_comp)]

            if not by_doc_no:
                msg = f"未从附件中识别到价税合计金额，申请金额 ¥{fmt_money(form_amt)} 暂无法与票据比对"
                comp = {"form_amount": fmt_money(form_amt)}
                if sheet_total_val is not None:
                    sdiff = (form_amt - sheet_total_val).quantize(Decimal("0.01"))
                    comp.update({"detail_sheet_total": fmt_money(sheet_total_val), "sheet_diff": fmt_money(sdiff)})
                    if abs(sdiff) <= tol:
                        return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"申请金额 ¥{fmt_money(form_amt)} 与报销明细表合计 ¥{fmt_money(sheet_total_val)} 一致，但未识别到发票价税合计，需人工核对发票", comp)]
                    msg += f"；报销明细表合计 ¥{fmt_money(sheet_total_val)} 与申请金额差额 ¥{fmt_money(sdiff)}"
                    comp["missing_amount_invoice_count"] = missing_amt_count
                return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", msg, comp)]

            supported = sum((v for _, v in by_doc_no.values()), Decimal("0.00"))
            diff = (form_amt - supported).quantize(Decimal("0.01"))
            ev = ctx.evidence_from_fields([x[0] for x in by_doc_no.values()])
            receipt_items = []
            for f, val in sorted(by_doc_no.values(), key=lambda kv: kv[1], reverse=True):
                node = ctx.node_map.get(f.file_node_id)
                rel = node.relative_path if node else ""
                doc_fields = ctx.by_doc.get(f.document_id, [])
                no_f = next((x for x in doc_fields if x.field_name == "invoice_no"), None)
                short_name = (rel.split("!/")[-1] if rel else "").replace("\\", "/").split("/")[-1] or f.document_id
                receipt_items.append(
                    {
                        "name": short_name,
                        "amount": fmt_money(val),
                        "invoice_no": (no_f.normalized_value or "") if no_f else "",
                    }
                )
            # 计入纸质火车票（旧版报销凭证，无发票号；按日期/车次序号去重，支持同图多张）
            for tf in ctx.biz_fields_of_name(ctx, "paper_ticket_total"):
                node = ctx.node_map.get(tf.file_node_id)
                rel = node.relative_path if node else ""
                if "截图" in rel or "官方导出" in rel:
                    continue
                val = parse_money(tf.raw_value)
                if val and val > 0:
                    supported += val
                    short_name = (rel.split("!/")[-1] if rel else "").replace("\\", "/").split("/")[-1]
                    tag = tf.normalized_value.replace(":", "-")
                    receipt_items.append({"name": f"{short_name}（纸质火车票 {tag}）", "amount": fmt_money(val), "invoice_no": "纸质火车票"})
            diff = (form_amt - supported).quantize(Decimal("0.01"))
            comp = {
                "form_amount": fmt_money(form_amt),
                "receipt_sum": fmt_money(supported),
                "diff": fmt_money(diff),
                "currency": ctx.approval.currency,
                "tolerance": str(tol),
                "missing_amount_invoice_count": missing_amt_count,
                "receipt_items": receipt_items,
            }
            if sheet_total_val is not None:
                comp["detail_sheet_total"] = fmt_money(sheet_total_val)
            if abs(diff) <= tol:
                return [Finding(self.rule_id, ver, "amount", "PASS", "INFO", f"申请金额 ¥{fmt_money(form_amt)} 与去重后票据合计 ¥{fmt_money(supported)} 一致", comp, ev)]
            if diff > 0:
                # 区分「清单总额与申请相符、但部分发票/火车票原件未上传」与「申请金额虚高」：
                # 若 Excel 清单主口径与申请金额一致，说明不是填错申请金额，而是票据原件覆盖不全 -> 判 REVIEW 待确认并写明缺口性质
                if sheet_total_val is not None and abs(sheet_total_val - form_amt) <= tol and supported < form_amt:
                    comp["basis_type"] = "partial_invoice_with_list"
                    comp["list_total"] = fmt_money(sheet_total_val)
                    return [Finding(
                        self.rule_id, ver, "amount", "REVIEW", "MEDIUM",
                        f"报销清单合计 ¥{fmt_money(sheet_total_val)} 与申请金额一致，但已识别发票价税合计 ¥{fmt_money(supported)}，尚缺 ¥{fmt_money(diff)} 票据原件（部分高铁票/发票未附或需补传）",
                        comp, ev,
                    )]
                # 若物流凭证合计与申请一致但发票口径不足，同样按收款凭证去重核对提示
                l_total = parse_money(logistics_agg["dedup_total"])
                if l_total is not None and logistics_agg["order_count"] > 0 and abs(l_total - form_amt) <= tol:
                    l_comp = dict(comp)
                    l_comp["basis_type"] = "logistics_receipt"
                    l_comp["receipt_sum"] = fmt_money(l_total)
                    l_comp["diff"] = fmt_money(form_amt - l_total)
                    l_comp["warning"] = True
                    l_comp["receipt_items"] = logistics_agg["items_preview"][:40] + receipt_items[:20]
                    return [Finding(
                        self.rule_id, ver, "amount", "PASS", "MEDIUM",
                        f"发票外物流收款凭证按订单号去重 {logistics_agg['order_count']} 笔合计 ¥{fmt_money(l_total)} 与申请一致（非正式发票，建议确认税务凭证合规性）",
                        l_comp, ev,
                    )]
                if missing_amt_count > 0:
                    ev_m = ctx.evidence_from_fields(ctx.biz_fields_of_name(ctx, "invoice_no"))
                    return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"已识别票据合计 ¥{fmt_money(supported)}，另有 {missing_amt_count} 份票据未识别到价税合计，暂不判定金额差额（差额 ¥{fmt_money(diff)} 待补识后核对）", comp, ev + ev_m[:3])]
                return [Finding(self.rule_id, ver, "amount", "MISMATCH", "HIGH", f"申请金额 ¥{fmt_money(form_amt)} 超出可识别票据合计 ¥{fmt_money(supported)}，差额 ¥{fmt_money(diff)}", comp, ev)]
            return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"申请金额 ¥{fmt_money(form_amt)} 小于票据合计 ¥{fmt_money(supported)}，可能属于部分报销，请确认口径", comp, ev)]

        if kind in ("采购申请", "付款申请"):
            # 多工作表工作簿：若恰好一个工作表与申请金额一致、其他工作表金额明显不符，
            # 推断其他工作表可能是历史记录/模板残留脏数据，金额按匹配工作表判定为一致，但附警告请人工确认。
            sheet_reports = collect_approval_sheet_reports(ctx.nodes)
            sheet_warn = find_clean_sheet_match(sheet_reports, form_amt, tol)
            if sheet_warn:
                matched = sheet_warn["matched_sheets"][0]
                m_val = parse_money(matched["total"]) or form_amt
                m_diff = (form_amt - m_val).quantize(Decimal("0.01"))
                other_names = "、".join(s["name"] for s in sheet_warn["other_sheets"])
                msg = (
                    f"申请金额 ¥{fmt_money(form_amt)} 与工作表「{matched['name']}」合计 ¥{matched['total']} 一致；"
                    f"⚠ 警告：工作簿另有工作表「{other_names}」金额与申请不符，可能是历史/脏数据（未计入本次核对），请人工确认"
                )
                comp = {
                    "form_amount": fmt_money(form_amt),
                    "list_total": matched["total"],
                    "diff": fmt_money(m_diff),
                    "tolerance": str(tol),
                    "warning": True,
                    "sheet_warning": sheet_warn,
                    "receipt_items": [{
                        "name": f"{sheet_warn['file']} · 工作表「{matched['name']}」",
                        "amount": matched["total"],
                        "invoice_no": "",
                        "basis_label": "匹配工作表合计",
                    }],
                }
                return [Finding(self.rule_id, ver, "amount", "PASS", "MEDIUM", msg, comp)]
            quotes = ctx.by_name.get("quote_total", [])
            if not quotes:
                # 1) 优先按申请人报销明细 Excel 的「业务费用金额/合计」核对：
                #    明细表里往往已注明「供应商承担XX 实付XX / 供应商代叫」，其分摊后的列合计才是本次公司实报金额；
                #    收款凭证 PDF 是未分摊的平台票面全额，不能反过来盖过申请人已分摊的清单合计。
                ex_val0, ex_note0, _, ex_ok0 = _best_excel_match_for_form(ctx, form_amt, tol)
                if ex_ok0 and ex_val0 is not None:
                    diff0 = (form_amt - ex_val0).quantize(Decimal("0.01"))
                    logistics_agg0 = _collect_logistics_for_ctx(ctx)
                    comp0 = {
                        "form_amount": fmt_money(form_amt),
                        "list_total": fmt_money(ex_val0),
                        "diff": fmt_money(diff0),
                        "tolerance": str(tol),
                        "receipt_items": [{"name": ex_note0[:100], "amount": fmt_money(ex_val0), "invoice_no": "", "basis_label": "费用清单业务金额合计"}],
                    }
                    if abs(diff0) <= tol:
                        # 若收款凭证票面总额大于清单实报合计（存在供应商分摊），附一条说明放进 message（仍判 PASS 一致）
                        l_tot0 = parse_money(logistics_agg0.get("dedup_total") or "")
                        extra_note = ""
                        if l_tot0 and l_tot0 > ex_val0 + tol and logistics_agg0.get("order_count"):
                            extra_note = f"（收款凭证票面全额 ¥{fmt_money(l_tot0)} 与清单实付差额 ¥{fmt_money(l_tot0 - ex_val0)} 为供应商分摊/承担部分，已按清单实付口径核对）"
                            comp0["list_total_note"] = extra_note
                        return [Finding(
                            self.rule_id, ver, "amount", "PASS", "INFO",
                            f"申请金额 ¥{fmt_money(form_amt)} 与费用清单合计 ¥{fmt_money(ex_val0)} 一致{extra_note}",
                            comp0,
                        )]

                # 2) Excel 清单未与申请吻合时，再核对货拉拉/物流收款凭证（按订单编号去重，多页 PDF 全量计入）
                logistics_agg = _collect_logistics_for_ctx(ctx)
                if logistics_agg["order_count"] + logistics_agg["no_order_count"] > 0:
                    l_total = parse_money(logistics_agg["dedup_total"]) or Decimal("0")
                    l_diff = (form_amt - l_total).quantize(Decimal("0.01"))
                    l_comp = {
                        "form_amount": fmt_money(form_amt),
                        "receipt_sum": fmt_money(l_total),
                        "diff": fmt_money(l_diff),
                        "tolerance": str(tol),
                        "basis_type": "logistics_receipt",
                        "receipt_items": logistics_agg["items_preview"][:40],
                    }
                    if abs(l_diff) <= tol:
                        l_comp["warning"] = True
                        return [Finding(
                            self.rule_id, ver, "amount", "PASS", "MEDIUM",
                            f"物流收款凭证按订单号去重 {logistics_agg['order_count']} 笔合计 ¥{fmt_money(l_total)} 与申请一致（非正式发票，建议留存付款记录并确认税务合规口径）",
                            l_comp,
                        )]
                    trip_vals = sorted({parse_money(t["amount"]) for t in logistics_agg["trip_totals"] if parse_money(t["amount"]) is not None}, reverse=True)
                    # 单张行程单匹配，或多张不同编号行程单汇总与申请一致（排除高德行程单非发票混入：只汇总含「用车记录」的货拉拉行程单）
                    hll_trip_sum = sum((parse_money(t["amount"]) or Decimal("0") for t in logistics_agg["trip_totals"] if t.get("count") is not None), Decimal("0.00"))
                    trip_match = next((v for v in trip_vals if abs(v - form_amt) <= tol), None)
                    if trip_match is None and hll_trip_sum > 0 and abs(hll_trip_sum - form_amt) <= tol:
                        trip_match = hll_trip_sum
                    if trip_match is not None:
                        l_comp["receipt_sum"] = fmt_money(trip_match)
                        l_comp["diff"] = fmt_money(form_amt - trip_match)
                        l_comp["warning"] = True
                        return [Finding(
                            self.rule_id, ver, "amount", "PASS", "MEDIUM",
                            f"货拉拉行程单批次合计 ¥{fmt_money(trip_match)} 与申请金额一致（对应收款凭证部分合计 ¥{fmt_money(l_total)}；非正式发票请确认税务合规口径）",
                            l_comp,
                        )]
                    ex_val_l, ex_note_l, _, ex_ok_l = _best_excel_match_for_form(ctx, form_amt, tol)
                    if ex_ok_l and ex_val_l is not None:
                        return [Finding(
                            self.rule_id, ver, "amount", "REVIEW", "MEDIUM",
                            f"费用清单合计 ¥{fmt_money(ex_val_l)} 与申请一致，但收款凭证按订单号去重合计 ¥{fmt_money(l_total)} 不一致（差额 ¥{fmt_money(abs(l_diff))}）",
                            {**l_comp, "list_total": fmt_money(ex_val_l), "receipt_sum": fmt_money(l_total)},
                        )]
                    return [Finding(
                        self.rule_id, ver, "amount", "MISMATCH", "HIGH",
                        f"申请金额 ¥{fmt_money(form_amt)} 与去重物流收款凭证合计 ¥{fmt_money(l_total)} 不一致，差额 ¥{fmt_money(abs(l_diff))}",
                        l_comp,
                    )]

                # 2) 查费用清单 Excel 主口径合计（支持分段 SUM/SUBTOTAL 与主表小计+附加项，自动剔除底部独立小表干扰）
                ex_val, ex_note, _, ex_ok = _best_excel_match_for_form(ctx, form_amt, tol)
                if ex_val is not None and ex_val > 0 and ex_val <= form_amt * Decimal("20"):
                    diff = (form_amt - ex_val).quantize(Decimal("0.01"))
                    comp_items = [{"name": ex_note[:90], "amount": fmt_money(ex_val), "invoice_no": "", "basis_label": "费用清单主口径合计"}]
                    comp = {
                        "form_amount": fmt_money(form_amt),
                        "list_total": fmt_money(ex_val),
                        "diff": fmt_money(diff),
                        "tolerance": str(tol),
                        "receipt_items": comp_items,
                        "basis_note": ex_note,
                    }
                    if abs(diff) <= tol:
                        return [Finding(self.rule_id, ver, "amount", "PASS", "INFO", f"申请金额 ¥{fmt_money(form_amt)} 与费用清单合计 ¥{fmt_money(ex_val)} 一致（{ex_note}）", comp)]
                    if diff > tol:
                        return [Finding(self.rule_id, ver, "amount", "MISMATCH", "HIGH", f"申请金额 ¥{fmt_money(form_amt)} 高于费用清单合计 ¥{fmt_money(ex_val)}，差额 ¥{fmt_money(diff)}（{ex_note}）", comp)]
                    return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"申请金额 ¥{fmt_money(form_amt)} 低于费用清单合计 ¥{fmt_money(ex_val)}，差额 ¥{fmt_money(abs(diff))}，请确认是否为部分申请", comp)]

                # 兼容回退：原有 table_sum 候选
                sheet_items = _sheet_total_items(ctx)
                if sheet_items:
                    if len(sheet_items) == 1:
                        comp_items = [sheet_items[0]]
                        only_val = Decimal(comp_items[0]["amount"])
                        diff = (form_amt - only_val).quantize(Decimal("0.01"))
                        comp = {
                            "form_amount": fmt_money(form_amt),
                            "list_total": comp_items[0]["amount"],
                            "diff": fmt_money(diff),
                            "tolerance": str(tol),
                            "receipt_items": comp_items,
                        }
                        if abs(diff) <= tol:
                            return [Finding(self.rule_id, ver, "amount", "PASS", "INFO", f"申请金额 ¥{fmt_money(form_amt)} 与费用清单合计 ¥{comp_items[0]['amount']} 一致", comp)]
                        if diff > tol:
                            return [Finding(self.rule_id, ver, "amount", "MISMATCH", "HIGH", f"申请金额 ¥{fmt_money(form_amt)} 高于费用清单合计 ¥{comp_items[0]['amount']}，差额 ¥{fmt_money(diff)}", comp)]
                        return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"申请金额 ¥{fmt_money(form_amt)} 低于费用清单合计 ¥{comp_items[0]['amount']}，差额 ¥{fmt_money(abs(diff))}，请确认是否为部分申请", comp)]
                pay_cands = find_payment_amount_candidates(ctx)
                if len(pay_cands) == 1:
                    pay_amt, ev = pay_cands[0]
                    diff = (form_amt - pay_amt).quantize(Decimal("0.01"))
                    pay_items = []
                    for e in ev:
                        rel = str(e.get("source_locator") or "").split(" · ")[0]
                        fname = rel.split("/")[-1].split("\\")[-1] or e.get("document_id", "")
                        if not any(x["name"] == fname for x in pay_items):
                            pay_items.append({"name": fname, "amount": fmt_money(pay_amt), "invoice_no": "", "basis_label": "附件付款金额"})
                    comp = {"form_amount": fmt_money(form_amt), "payment_amount": fmt_money(pay_amt), "diff": fmt_money(diff), "tolerance": str(tol), "receipt_items": pay_items}
                    if abs(diff) <= tol:
                        return [Finding(self.rule_id, ver, "amount", "PASS", "INFO", f"申请金额 ¥{fmt_money(form_amt)} 与附件付款单「付款金额」¥{fmt_money(pay_amt)} 一致（附件非报价单，按付款金额交叉核对）", comp, ev)]
                    if diff > tol:
                        return [Finding(self.rule_id, ver, "amount", "MISMATCH", "HIGH", f"申请金额 ¥{fmt_money(form_amt)} 高于附件付款单「付款金额」¥{fmt_money(pay_amt)}，差额 ¥{fmt_money(diff)}", comp, ev)]
                    return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"申请金额 ¥{fmt_money(form_amt)} 低于附件付款单「付款金额」¥{fmt_money(pay_amt)}，请确认是否为分批/部分申请", comp, ev)]
                if len(pay_cands) > 1:
                    amounts = "、".join(f"¥{fmt_money(v)}" for v, _ in pay_cands)
                    ev = [e for _, evs in pay_cands for e in evs[:1]]
                    return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"未识别到报价单总价，且附件中出现多个不同付款金额（{amounts}），请人工确认对应关系", {"form_amount": fmt_money(form_amt), "candidates": amounts}, ev)]
                return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"未识别到报价单总价，预算 ¥{fmt_money(form_amt)} 需人工核对", {"form_amount": fmt_money(form_amt)})]
            best_f = max(quotes, key=lambda f: parse_money(f.normalized_value) or Decimal(0))
            max_quote = parse_money(best_f.normalized_value) or Decimal(0)
            diff = (max_quote - form_amt).quantize(Decimal("0.01"))
            comp = {
                "budget_amount": fmt_money(form_amt),
                "quote_amount": fmt_money(max_quote),
                "diff": fmt_money(diff),
                "tolerance": str(tol),
                "receipt_items": [_doc_basis_item(ctx, best_f.document_id, max_quote, "报价金额")],
            }
            ev = ctx.evidence_from_fields([best_f])
            if diff <= tol:
                return [Finding(self.rule_id, ver, "amount", "PASS", "INFO", f"采购预算 ¥{fmt_money(form_amt)} 可覆盖报价金额 ¥{fmt_money(max_quote)}", comp, ev)]
            return [Finding(self.rule_id, ver, "amount", "MISMATCH", "HIGH", f"报价金额 ¥{fmt_money(max_quote)} 超出采购预算 ¥{fmt_money(form_amt)}，差额 ¥{fmt_money(diff)}", comp, ev)]

        if kind == "出差申请":
            if not inv_fields:
                return [Finding(self.rule_id, ver, "amount", "NOT_APPLICABLE", "INFO", "未识别到行程票据金额，预算检查不适用")]
            total = sum((parse_money(f.normalized_value) or Decimal(0) for f in inv_fields), Decimal("0.00"))
            comp = {"trip_budget": fmt_money(form_amt), "identified_expense": fmt_money(total), "note": "出差预算与实际费用分开判断，不强制相等"}
            ev = ctx.evidence_from_fields(inv_fields)
            if total <= form_amt + tol:
                return [Finding(self.rule_id, ver, "amount", "PASS", "INFO", f"已识别行程费用 ¥{fmt_money(total)} 未超出差预算 ¥{fmt_money(form_amt)}（不要求金额相等）", comp, ev)]
            return [Finding(self.rule_id, ver, "amount", "REVIEW", "MEDIUM", f"已识别行程费用 ¥{fmt_money(total)} 超出出差预算 ¥{fmt_money(form_amt)}，请人工确认是否调整预算", comp, ev)]

        return [Finding(self.rule_id, ver, "amount", "NOT_APPLICABLE", "INFO", f"审批类型「{kind}」未配置金额比对规则")]


class InvoiceFieldsRule:
    rule_id = "INVOICE_FIELDS"

    def supports(self, ctx: AuditContext) -> bool:
        return self.rule_id in ctx.rules_cfg and ctx.rules_cfg[self.rule_id].get("enabled", True)

    def evaluate(self, ctx: AuditContext) -> list[Finding]:
        rc = ctx.rules_cfg[self.rule_id]
        ver = str(rc.get("version", "1.0.0"))
        thr = float(rc.get("low_confidence_threshold", ctx.low_conf))
        invoice_doc_ids = sorted({f.document_id for f in ctx.biz_fields if f.field_name in {"invoice_total", "invoice_no"}})
        if not invoice_doc_ids:
            return [Finding(self.rule_id, ver, "summary", "NOT_APPLICABLE", "INFO", "未识别出发票类文档，跳过发票要素核验")]

        findings: list[Finding] = []
        ok_docs = []
        for did in invoice_doc_ids:
            dfs = ctx.by_doc.get(did, [])
            doc = next((d for d in ctx.docs if d.id == did), None)
            doc_text = (doc.full_text or "") if doc else ""
            inv_no_vals = [re.sub(r"\D", "", str(f.normalized_value or "")) for f in dfs if f.field_name == "invoice_no"]
            # 定额出租车票/车费发票票面无购买方栏，购买方公司名常是销售方（出租车公司），不要求抬头；
            # 仍正常核验发票号码、开票日期、价税合计与金额。
            is_taxi_receipt = (
                any(len(v) == 8 for v in inv_no_vals)
                or "出租汽车" in doc_text
                or "TAXI" in doc_text.upper()
                or "车费发票" in doc_text
            )
            problems = []
            low_fields = []
            required_fields = [("invoice_no", "发票号码"), ("invoice_date", "开票日期")]
            if not is_taxi_receipt:
                required_fields.append(("buyer_title", "购买方名称"))
            for fname, label in required_fields:
                cand = next((f for f in dfs if f.field_name == fname), None)
                if cand is None or not cand.normalized_value:
                    problems.append(f"缺少{label}")
                elif cand.confidence < thr:
                    low_fields.append((label, cand.confidence))
            total_f = next((f for f in dfs if f.field_name == "invoice_total"), None)
            if total_f is None or not total_f.normalized_value:
                problems.append("未识别到价税合计金额")
            ev_fields = [f for f in dfs if f.field_name in {"invoice_no", "invoice_date", "buyer_title", "invoice_total"}]
            n = next((n for n in ctx.nodes if n.id == (dfs[0].file_node_id if dfs else "")), None)
            label_path = n.relative_path if n else did
            if problems or low_fields:
                msg_parts = []
                if problems:
                    msg_parts.append("、".join(problems))
                if low_fields:
                    msg_parts.append("低置信度字段：" + "、".join(f"{k}({c:.0%})" for k, c in low_fields))
                findings.append(
                    Finding(
                        self.rule_id,
                        ver,
                        f"doc:{did}",
                        "REVIEW",
                        "MEDIUM",
                        f"票据要素需人工复核（{label_path}）：{'；'.join(msg_parts)}",
                        {"problems": problems, "low_confidence": [{"field": k, "confidence": c} for k, c in low_fields]},
                        ctx.evidence_from_fields(ev_fields),
                    )
                )
            else:
                ok_docs.append(label_path)
        if ok_docs and not findings:
            findings.append(Finding(self.rule_id, ver, "summary", "PASS", "INFO", f"{len(ok_docs)} 份票据的发票号码、开票日期、购买方名称均已提取且置信度达标", {"documents": ok_docs}))
        elif ok_docs:
            findings.append(Finding(self.rule_id, ver, "ok_summary", "PASS", "INFO", f"其余 {len(ok_docs)} 份票据要素完整且置信度达标", {"documents": ok_docs}))
        return findings


class DuplicateVoucherRule:
    rule_id = "DUPLICATE_VOUCHER"

    def supports(self, ctx: AuditContext) -> bool:
        return self.rule_id in ctx.rules_cfg and ctx.rules_cfg[self.rule_id].get("enabled", True)

    def evaluate(self, ctx: AuditContext) -> list[Finding]:
        rc = ctx.rules_cfg[self.rule_id]
        ver = str(rc.get("version", "1.0.0"))
        findings: list[Finding] = []

        verified_atts = [a for a in ctx.attachments if a.download_status == "VERIFIED" and a.sha256]
        for att in verified_atts:
            peers = list(
                ctx.s.scalars(
                    select(Attachment).where(Attachment.sha256 == att.sha256, Attachment.id != att.id, Attachment.download_status == "VERIFIED")
                ).all()
            )
            if not peers:
                continue
            peer_ids = sorted({p.approval_id for p in peers})
            peer_labels = []
            for pid in peer_ids:
                pa = ctx.s.get(Approval, pid)
                peer_labels.append(pa.external_approval_id if pa and pid != ctx.approval.id else (f"{pa.external_approval_id}（同一审批内重复附件）" if pa else pid))
            ev = [
                {
                    "document_id": "",
                    "file_node_id": "",
                    "source_locator": f"原始归档文件：{att.source_name} (SHA-256: {att.sha256[:16]}…)",
                    "excerpt": f"文件字节级完全相同，关联记录：{', '.join(peer_labels)}",
                    "file_path": att.storage_path,
                    "bbox_json": "[]",
                }
            ]
            # 区分「同一审批单内重复上传同一个文件（用户多传了一次副本）」与「跨不同审批单复用同一凭证」：
            # 同单内重传副本只是附件冗余提醒，标 REVIEW 提示即可，不判金额违规；
            # 跨不同审批单重复使用同一文件才标 MISMATCH（可能涉及重复报销）。
            is_same_approval_only = all("同一审批内" in lbl for lbl in peer_labels) and len(peer_ids) == 1
            dup_status = "REVIEW" if is_same_approval_only else "MISMATCH"
            dup_msg = (
                f"同一单据内重复上传了相同文件「{att.source_name}」（与 {', '.join(peer_labels)} 内容完全相同），核对金额时仅按一份计入，建议清理多余副本"
                if is_same_approval_only else
                f"附件「{att.source_name}」与 {', '.join(peer_labels)} 中的文件 SHA-256 完全相同，疑似跨单重复报销"
            )
            findings.append(
                Finding(
                    self.rule_id,
                    ver,
                    f"sha:{att.sha256[:16]}:{att.id}",
                    dup_status,
                    "MEDIUM" if is_same_approval_only else "HIGH",
                    dup_msg,
                    {"sha256": att.sha256, "related_approvals": peer_labels},
                    ev,
                )
            )

        inv_fields = ctx.by_name.get("invoice_no", [])
        cur_nos = sorted({f.normalized_value for f in inv_fields if f.normalized_value})
        # 每次核验前先把本单最新识别出的发票号码同步进发票库，确保台账与提取结果一致。
        if inv_fields:
            sync_invoice_registry_for_approval(ctx.s, ctx.approval.id)
        # 同一审批单内部重复贴票：不同物理文件（不同 SHA/路径）出现相同发票号码
        internal_by_no: dict[str, list] = defaultdict(list)
        doc_text_by_id = {d.id: (d.full_text or "") for d in ctx.docs}
        for f in inv_fields:
            if not f.normalized_value:
                continue
            n = ctx.node_map.get(f.file_node_id)
            sha = (n.sha256 if n and n.sha256 else "") or f.file_node_id
            if sha not in [((ctx.node_map.get(x.file_node_id).sha256 if ctx.node_map.get(x.file_node_id) else "") or x.file_node_id) for x in internal_by_no[f.normalized_value]]:
                internal_by_no[f.normalized_value].append(f)
        for no, flist in sorted(internal_by_no.items()):
            if len(flist) >= 2:
                # 排除「多页发票」（如共7页 第1页、第2页…）：同一张多页发票每页发票号相同，不是一票多报
                page_nos: list[str] = []
                all_have_page = True
                for f in flist:
                    txt = doc_text_by_id.get(f.document_id, "")
                    m_pg = re.search(r"第\s*(\d+)\s*页", txt)
                    m_all = re.search(r"共\s*(\d+)\s*页", txt)
                    if m_pg and m_all and int(m_all.group(1)) > 1:
                        page_nos.append(m_pg.group(1))
                    else:
                        all_have_page = False
                        break
                is_multipage = all_have_page and len(set(page_nos)) == len(page_nos)
                if not is_multipage:
                    paths = []
                    for f in flist:
                        n = ctx.node_map.get(f.file_node_id)
                        short_p = (n.relative_path if n else f.document_id).split(" -> ")[-1].split("/")[-1]
                        if short_p not in paths:
                            paths.append(short_p)
                    findings.append(
                        Finding(
                            self.rule_id, ver, f"internal_dup:{no}", "REVIEW", "MEDIUM",
                            f"【警告】发票号码 {no} 在同一审批单内重复附票（{len(flist)} 张不同文件），疑似重复报销；仅作警告提示，不阻断流程，请人工核实",
                            {"invoice_no": no, "files": paths, "warning": True},
                            ctx.evidence_from_fields(flist),
                        )
                    )
        if cur_nos:
            # 跨审批查重以数据库「发票号码台账」invoice_numbers 为准：只比对其他审批单已登记的发票号。
            dup_records = find_duplicate_invoice_numbers(ctx.s, cur_nos, ctx.approval.id)
            by_no: dict[str, list] = defaultdict(list)
            for rec in dup_records:
                by_no[rec.invoice_no].append(rec)
            for no, recs in sorted(by_no.items()):
                labels = sorted({r.external_approval_id or r.approval_id for r in recs})
                hist_files = sorted({r.file_name for r in recs if r.file_name})
                hist_hints = "、".join(hist_files[:2]) if hist_files else ""
                cur_f = next(f for f in inv_fields if f.normalized_value == no)
                ev = ctx.evidence_from_fields([cur_f])
                for rec in recs[:3]:
                    ev.append({
                        "document_id": rec.document_id,
                        "file_node_id": rec.file_node_id,
                        "source_locator": f"历史单据 {rec.external_approval_id} 发票台账记录：{rec.file_name or rec.invoice_no}",
                        "excerpt": f"发票号码 {rec.invoice_no} 已于 {rec.first_seen_at} 登记（申请人 {rec.applicant or '-'}，金额 {rec.amount or '-'}）",
                        "file_path": "",
                        "bbox_json": "[]",
                    })
                registry_matches = [
                    {
                        "invoice_no": r.invoice_no,
                        "external_approval_id": r.external_approval_id,
                        "applicant": r.applicant,
                        "file_name": r.file_name,
                        "amount": r.amount,
                        "invoice_date": r.invoice_date,
                        "first_seen_at": r.first_seen_at,
                    }
                    for r in recs[:5]
                ]
                findings.append(
                    Finding(
                        self.rule_id,
                        ver,
                        f"inv:{no}",
                        "REVIEW",
                        "MEDIUM",
                        f"【警告】发票号码 {no} 已在其他单据（{', '.join(labels)}）登记过"
                        + (f"，历史票据：{hist_hints}" if hist_hints else "")
                        + "，存在重复报销风险；仅作警告提示，不阻断流程，请人工核实",
                        {"invoice_no": no, "related_approvals": labels, "warning": True, "registry_matches": registry_matches},
                        ev,
                    )
                )

        if not findings:
            return [Finding(self.rule_id, ver, "summary", "PASS", "INFO", "未发现 SHA-256 重复文件；已与发票号码台账比对，发票号码唯一无重复")]
        return findings


class CrossFileAmountRule:
    rule_id = "CROSS_FILE_AMOUNT"

    def supports(self, ctx: AuditContext) -> bool:
        return self.rule_id in ctx.rules_cfg and ctx.rules_cfg[self.rule_id].get("enabled", True)

    def evaluate(self, ctx: AuditContext) -> list[Finding]:
        rc = ctx.rules_cfg[self.rule_id]
        ver = str(rc.get("version", "1.0.0"))
        tol = Decimal(str(rc.get("tolerance", "0.01")))
        kind = ctx.approval.approval_type

        if kind == "采购申请":
            quote_fields = [f for f in ctx.by_name.get("quote_total", []) if (ctx.node_map.get(f.file_node_id) and ctx.node_map[f.file_node_id].format != "xlsx")]
            xlsx_explicit = [f for f in ctx.by_name.get("quote_total", []) if (ctx.node_map.get(f.file_node_id) and ctx.node_map[f.file_node_id].format == "xlsx")]
            xlsx_fields = xlsx_explicit or [
                f for f in ctx.by_name.get("table_sum", []) if (ctx.node_map.get(f.file_node_id) and ctx.node_map[f.file_node_id].format == "xlsx")
            ]
            if not quote_fields or not xlsx_fields:
                return [Finding(self.rule_id, ver, "cross", "NOT_APPLICABLE", "INFO", "未同时识别到报价单总价与 Excel 清单金额，跨文件金额比对不适用")]
            qf, xf = quote_fields[0], xlsx_fields[0]
            qv, xv = parse_money(qf.normalized_value), parse_money(xf.normalized_value)
            diff = abs((qv or Decimal(0)) - (xv or Decimal(0)))
            comp = {"quote_total": fmt_money(qv), "list_total": fmt_money(xv), "diff": fmt_money(diff), "tolerance": str(tol)}
            ev = ctx.evidence_from_fields([qf, xf])
            if diff <= tol:
                return [Finding(self.rule_id, ver, "cross", "PASS", "INFO", f"报价单金额 ¥{fmt_money(qv)} 与采购清单金额 ¥{fmt_money(xv)} 一致", comp, ev)]
            return [Finding(self.rule_id, ver, "cross", "MISMATCH", "HIGH", f"报价单金额 ¥{fmt_money(qv)} 与 Excel 采购清单金额 ¥{fmt_money(xv)} 不一致，差额 ¥{fmt_money(diff)}", comp, ev)]

        if kind == "费用报销":
            refs = ctx.by_name.get("form_amount_ref", [])
            detail_totals = ctx.by_name.get("detail_sheet_total", [])
            form_amt = ctx.form_amount()
            if refs:
                rf = refs[0]
                rv = parse_money(rf.normalized_value)
                diff = abs((form_amt or Decimal(0)) - (rv or Decimal(0)))
                comp = {"approval_amount": fmt_money(form_amt), "doc_stated_amount": fmt_money(rv), "diff": fmt_money(diff)}
                ev = ctx.evidence_from_fields([rf])
                if diff <= tol:
                    return [Finding(self.rule_id, ver, "cross", "PASS", "INFO", f"报销说明金额 ¥{fmt_money(rv)} 与审批表单金额一致", comp, ev)]
                return [Finding(self.rule_id, ver, "cross", "MISMATCH", "MEDIUM", f"报销说明中的金额 ¥{fmt_money(rv)} 与审批表单 ¥{fmt_money(form_amt)} 不一致", comp, ev)]
            if detail_totals:
                tf = detail_totals[0]
                tv = parse_money(tf.normalized_value)
                if tv is not None:
                    diff = abs((form_amt or Decimal(0)) - tv)
                    comp = {"approval_amount": fmt_money(form_amt), "detail_sheet_total": fmt_money(tv), "diff": fmt_money(diff)}
                    ev = ctx.evidence_from_fields([tf])
                    if diff <= tol:
                        return [Finding(self.rule_id, ver, "cross", "PASS", "INFO", f"报销明细表合计 ¥{fmt_money(tv)} 与审批表单金额 ¥{fmt_money(form_amt)} 一致", comp, ev)]
                    return [Finding(self.rule_id, ver, "cross", "REVIEW", "MEDIUM", f"报销明细表合计 ¥{fmt_money(tv)} 与审批表单金额 ¥{fmt_money(form_amt)} 差额 ¥{fmt_money(diff)}（明细表可能仅为部分费用清单或多段小计），请人工确认口径", comp, ev)]
            return [Finding(self.rule_id, ver, "cross", "NOT_APPLICABLE", "INFO", "无报销明细表合计或 Word 报销说明金额可供跨文件比对")]

        return [Finding(self.rule_id, ver, "cross", "NOT_APPLICABLE", "INFO", "当前审批类型无跨文件金额比对规则")]


class FileSecurityRule:
    rule_id = "FILE_SECURITY"

    def supports(self, ctx: AuditContext) -> bool:
        return self.rule_id in ctx.rules_cfg and ctx.rules_cfg[self.rule_id].get("enabled", True)

    def evaluate(self, ctx: AuditContext) -> list[Finding]:
        rc = ctx.rules_cfg[self.rule_id]
        ver = str(rc.get("version", "1.0.0"))
        findings: list[Finding] = []
        for a in ctx.attachments:
            if a.download_status != "VERIFIED":
                findings.append(
                    Finding(
                        self.rule_id,
                        ver,
                        f"att:{a.id}",
                        "REVIEW",
                        "HIGH",
                        f"附件「{a.source_name}」下载校验未通过（{a.error_code or a.download_status}），未进入自动比对",
                        {"download_status": a.download_status, "error_code": a.error_code},
                    )
                )
        for n in ctx.nodes:
            if n.extract_status in {"QUARANTINED", "REJECTED_SECURITY"}:
                findings.append(
                    Finding(
                        self.rule_id,
                        ver,
                        f"node:{n.id}",
                        "REVIEW",
                        "HIGH",
                        f"附件安全策略拦截：{n.relative_path} —— {n.message}",
                        {"error_code": n.error_code, "format": n.format},
                        [
                            {
                                "document_id": "",
                                "file_node_id": n.id,
                                "source_locator": n.relative_path,
                                "excerpt": n.message,
                                "file_path": "",
                                "bbox_json": "[]",
                            }
                        ],
                    )
                )
            elif n.extract_status == "UNSUPPORTED" or (n.extract_status == "PARTIAL" and n.error_code):
                findings.append(
                    Finding(
                        self.rule_id,
                        ver,
                        f"node:{n.id}",
                        "REVIEW",
                        "MEDIUM",
                        f"文件需人工处理：{n.relative_path} —— {n.message}",
                        {"error_code": n.error_code, "format": n.format},
                    )
                )
        if not findings:
            return [Finding(self.rule_id, ver, "summary", "PASS", "INFO", "附件签名校验、压缩包安全边界及文件可读性检查均通过")]
        return findings


DEFAULT_RULES = [
    AttachmentRequiredRule(),
    AmountMatchRule(),
    InvoiceFieldsRule(),
    DuplicateVoucherRule(),
    CrossFileAmountRule(),
    FileSecurityRule(),
]
