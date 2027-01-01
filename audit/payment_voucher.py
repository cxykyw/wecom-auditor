"""付款申请非发票类凭证（货拉拉/物流行程单、电子收款凭证）与 Excel 多分区合计精确解析。

只做客观数据汇总（Decimal 精确求和、按订单编号去重），不调用 AI，不受 PDF 页数截断影响：
1. 收款凭证 PDF：按「货物运输电子收款凭证 / 物流辅助服务电子货票收款凭证」分块，提取每笔 18~19 位订单编号与小写金额，
   按订单编号全局去重求和（避免多页 PDF 只读前几页漏算）；
2. 行程单 PDF：提取「共 N 条用车记录，总计 X 元」或「合计 X 元」作为行程单总额参考；
3. Excel 工作簿：解析各工作表的分区合计（SUM/SUBTOTAL 公式及行紧邻标签）、主表小计+附加项总计、各分区候选合计，
   供规则层挑选与申请金额最吻合的主口径。
"""
from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from audit.normalize import fmt_money, parse_money

_TOTAL_LABEL_RE = re.compile(r"^(?:合计|总计|小计|金额合计|费用合计|明细合计)[:：]?$")


def extract_logistics_vouchers_from_text(full_text: str, doc_name: str = "", doc_id: str = "") -> dict[str, Any]:
    """从单个 PDF/文档文本中提取收款凭证逐笔记录（按订单号去重）和行程单总计。"""
    txt = full_text or ""
    compact = re.sub(r"[ \t\u00a0\u3000]+", " ", txt)
    receipts: dict[str, dict[str, str]] = {}
    no_order_items: list[dict[str, str]] = []

    chunks = re.split(r"(?:货物运输电子收款凭证|物流辅助服务电子货票收款凭证)", txt)
    for ch in chunks:
        if "费用合计" not in ch and "小写" not in ch:
            continue
        # 排除普通发票块（如果同一 PDF 混合了发票与收款凭证，发票有发票号码）
        if "发票号码" in ch and "收款凭证" not in ch and "电子收款凭证号" not in ch and "电子收款凭证序号" not in ch:
            continue
        no = ""
        # 订单号常被换行折成两段（如 3660303762373\n312608）
        m_join = re.search(r"(?<!\d)(\d{12,14})\s*\n\s*(\d{5,7})(?!\d)", ch)
        if m_join:
            cand = m_join.group(1) + m_join.group(2)
            if 18 <= len(cand) <= 19:
                no = cand
        if not no:
            m_direct = re.search(r"(?<!\d)(\d{18,19})(?!\d)", ch)
            if m_direct:
                no = m_direct.group(1)
        m_amt = (
            re.search(r"[（(]\s*小写\s*[）)]\s*[:：]?\s*[¥￥]?\s*([0-9]+(?:\.[0-9]{1,2})?)", ch)
            or re.search(r"费用合计[:：]?\s*CNY\s*([0-9]+(?:\.[0-9]{1,2})?)", ch)
        )
        amt_dec = parse_money(m_amt.group(1)) if m_amt else None
        if amt_dec is None or amt_dec <= 0:
            continue
        amt_s = fmt_money(amt_dec)
        if no:
            # 同一订单编号若在 PDF 中出现多次（多页重复导出），只计一次
            receipts.setdefault(no, {"order_no": no, "amount": amt_s, "source": doc_name})
        else:
            no_order_items.append({"amount": amt_s, "source": doc_name})

    # 行程单总计：如「编号: 34096179 ... 共 9 条用车记录，总计598.85元」或「高德行程单...合计 X 元」
    # 同一编号行程单只取一次，不同编号行程单允许在规则层汇总（两份独立用车批次）
    trip_totals: list[dict[str, Any]] = []
    is_trip_doc = ("行程单" in doc_name) or ("ITINERARY" in txt) or ("用车记录" in txt) or ("总计" in txt and "货拉拉" in txt)
    if is_trip_doc:
        m_no = re.search(r"编号\s*[:：]\s*(\d{6,12})", compact)
        trip_no = m_no.group(1) if m_no else doc_name
        m_cnt_tot = re.search(r"共\s*(\d+)\s*条(?:用车记录|行程)?[^0-9]{0,10}(?:总计|合计)\s*[:：]?\s*([0-9]{1,7}(?:\.[0-9]{1,2})?)\s*元", compact)
        if m_cnt_tot:
            trip_totals.append({"trip_no": trip_no, "count": int(m_cnt_tot.group(1)), "amount": fmt_money(Decimal(m_cnt_tot.group(2))), "source": doc_name})
        else:
            for m in re.finditer(r"(?:总计|合计)\s*[:：]?\s*([0-9]{1,7}(?:\.[0-9]{1,2})?)\s*元", compact):
                v = parse_money(m.group(1))
                if v and v > 0:
                    trip_totals.append({"trip_no": trip_no, "count": None, "amount": fmt_money(v), "source": doc_name})

    return {
        "receipts_by_order": receipts,
        "receipts_without_order": no_order_items,
        "trip_totals": trip_totals,
        "doc_id": doc_id,
        "doc_name": doc_name,
    }


def aggregate_logistics_vouchers(docs_texts: list[tuple[str, str, str]], exclude_doc_ids: set[str] | None = None) -> dict[str, Any]:
    """汇总一张审批单下所有非归档文档的货拉拉/物流收款凭证（按订单号跨文档全局去重）。

    docs_texts: [(doc_id, doc_name, full_text), ...]
    注意：多份 PDF 可能重复导出同一批订单，必须按订单编号全局去重，不能直接相加！
    """
    exclude_doc_ids = exclude_doc_ids or set()
    order_map: dict[str, dict[str, str]] = {}
    no_order: list[dict[str, str]] = []
    trip_map: dict[str, dict[str, Any]] = {}
    receipt_doc_names: list[str] = []

    for doc_id, name, txt in docs_texts:
        if doc_id in exclude_doc_ids or not txt:
            continue
        is_rec_doc = "收款凭证" in (name or "") or "电子收款凭证" in txt
        r = extract_logistics_vouchers_from_text(txt, name, doc_id)
        if r["receipts_by_order"] or r["receipts_without_order"]:
            receipt_doc_names.append(name)
            for no, it in r["receipts_by_order"].items():
                order_map.setdefault(no, it)
            no_order.extend(r["receipts_without_order"])
        if is_trip_hit(txt, name):
            for t in r["trip_totals"]:
                trip_map.setdefault(t.get("trip_no") or t["source"], t)
    trip_totals = list(trip_map.values())

    total_orders = sum((parse_money(it["amount"]) or Decimal("0") for it in order_map.values()), Decimal("0.00"))
    total_no_order = sum((parse_money(it["amount"]) or Decimal("0") for it in no_order), Decimal("0.00"))
    grand_total = total_orders + total_no_order
    return {
        "order_count": len(order_map),
        "orders_total": fmt_money(total_orders),
        "no_order_count": len(no_order),
        "no_order_total": fmt_money(total_no_order),
        "dedup_total": fmt_money(grand_total),
        "receipt_docs": list(dict.fromkeys(receipt_doc_names)),
        "trip_totals": trip_totals,
        "items_preview": [
            {"name": f"订单号...{no[-8:]}", "amount": it["amount"], "invoice_no": "", "basis_label": "收款凭证(按订单号去重)"}
            for no, it in list(order_map.items())[:80]
        ] + [
            {"name": f"{Path(x['source']).stem[:20]} 收款记录#{i+1}", "amount": x["amount"], "invoice_no": "", "basis_label": "收款凭证金额"}
            for i, x in enumerate(no_order[:20])
        ],
    }


def is_trip_hit(txt: str, name: str) -> bool:
    return ("行程单" in (name or "")) or ("ITINERARY" in txt) or ("用车记录" in txt)


def _is_row_hidden(ws, r: int) -> bool:
    """判断该行是否因筛选/手动隐藏而被 Excel 隐藏（AutoFilter 筛掉的行 hidden=True）。"""
    try:
        return bool(ws.row_dimensions[r].hidden)
    except Exception:
        return False


def _eval_sum_formula(formula: str, ws, _num_fn, _is_form_fn, depth: int = 0) -> Decimal | None:
    """直接解析 =SUM(F3:F6) / =SUBTOTAL(9,I2:I95) 等公式求真实值。

    Excel 语义严格遵循：
    - SUBTOTAL(9/109, ...) 只统计【未隐藏（可见）行】（SUBTOTAL 的设计初衷就是筛选后求可见行合计）；
    - SUM 对普通公式按 Excel 原语义统计全部行，但规则层在挑选明细合计时优先参考 SUBTOTAL 与可见明细。
    """
    if depth > 4 or not isinstance(formula, str) or not formula.startswith("="):
        return None
    f = formula[1:].strip()
    fu = f.upper()
    is_sub = "SUBTOTAL(" in fu
    m_rng = re.search(r"(?:SUM|SUBTOTAL)\s*\(\s*(?:9\s*,\s*|109\s*,\s*)?(\$?[A-Z]{1,2}\$?\d+)(?:\s*:\s*(\$?[A-Z]{1,2}\$?\d+))?", fu)
    if m_rng:
        from openpyxl.utils.cell import coordinate_to_tuple

        c1 = m_rng.group(1).replace("$", "")
        c2 = (m_rng.group(2) or c1).replace("$", "")
        r1, col1 = coordinate_to_tuple(c1)
        r2, col2 = coordinate_to_tuple(c2)
        total = Decimal("0.00")
        for rr in range(min(r1, r2), max(r1, r2) + 1):
            # SUBTOTAL 严格跳过筛选隐藏行
            if is_sub and _is_row_hidden(ws, rr):
                continue
            for cc in range(min(col1, col2), max(col1, col2) + 1):
                cv = ws.cell(rr, cc).value
                if _is_form_fn(cv):
                    continue
                nv = _num_fn(cv)
                if nv is not None:
                    total += nv
        return total
    # 纯算术公式如 =305+195：安全求值
    if re.fullmatch(r"[0-9\.\+\-\*/\(\)\s]+", f):
        try:
            val = float(eval(f, {"__builtins__": {}}))
            return Decimal(str(round(val, 2)))
        except Exception:
            return None
    return None


def extract_excel_sheet_totals(xlsx_path: str | Path) -> dict[str, Any]:
    """直接读取 Excel 原工作簿提取每个工作表的合计候选（直接对公式区间实算，不依赖公式缓存）。"""
    from openpyxl import load_workbook

    p = Path(xlsx_path)
    if not p.is_file() or p.suffix.lower() != ".xlsx":
        return {"sheets": [], "all_candidates": []}
    try:
        wb_f = load_workbook(str(p), data_only=False)
    except Exception:
        return {"sheets": [], "all_candidates": []}

    def _num(v) -> Decimal | None:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return Decimal(str(v))
        if isinstance(v, str) and not v.startswith("="):
            # 排除带大量文字说明的单元格（避免把备注里的 PO 数字当成金额）
            s = v.replace(",", "").replace("¥", "").replace("￥", "").strip()
            if not re.fullmatch(r"-?\d+(?:\.\d+)?\s*元?", s):
                return None
            return parse_money(s)
        return None

    def _is_formula(v) -> bool:
        return isinstance(v, str) and v.startswith("=") and ("SUM(" in v.upper() or "SUBTOTAL(" in v.upper()) and "SUBSTITUTE" not in v.upper() and "TEXT(" not in v.upper()

    sheets_out = []
    all_cands: list[tuple[str, Decimal, str]] = []

    for ws_f in wb_f.worksheets:
        max_r = int(ws_f.max_row or 0)
        max_c = int(ws_f.max_column or 0)

        def _cell_val(r: int, c: int) -> Decimal | None:
            v = ws_f.cell(r, c).value
            if _is_formula(v):
                return _eval_sum_formula(v, ws_f, _num, _is_formula)
            return _num(v)

        # 1) 主表「小计行（含 SUBTOTAL 或标签「小计」）+ 下方紧邻附加项 + 最后一行总计」识别
        subtotal_plus_add_total: Decimal | None = None
        for r in range(1, max_r + 1):
            row_label_col = 0
            for c in range(1, max_c + 1):
                v = ws_f.cell(r, c).value
                if isinstance(v, str) and not v.startswith("=") and "小计" in v and len(v.strip()) <= 6:
                    row_label_col = c
                    break
            if not row_label_col:
                continue
            sub_col = 0
            for c in range(row_label_col + 1, max_c + 1):
                v = ws_f.cell(r, c).value
                if _is_formula(v) or _num(v) is not None:
                    sub_col = c
                    break
            if not sub_col:
                continue
            # 判断该列主合计是否来自 SUBTOTAL（如果 SUBTOTAL 可见行求和已经有清晰结果，优先采用）
            sub_val_calc = _cell_val(r, sub_col)
            # 往下最多 6 行找「连续附加项 + 最后一行总计」
            add_items: list[Decimal] = []
            last_val: Decimal | None = None
            for rr in range(r + 1, min(max_r, r + 7) + 1):
                if _is_row_hidden(ws_f, rr):
                    continue  # 跳过筛选隐藏行
                nv = _cell_val(rr, sub_col)
                if nv is None:
                    has_any = any(ws_f.cell(rr, cc).value not in (None, "") for cc in range(1, max_c + 1) if not _is_row_hidden(ws_f, rr))
                    if not has_any:
                        break
                    continue
                has_next_num = any((_cell_val(rrr, sub_col) is not None and not _is_row_hidden(ws_f, rrr)) for rrr in range(rr + 1, min(max_r, r + 7) + 1))
                if has_next_num:
                    add_items.append(nv)
                else:
                    last_val = nv
                    break
            # 如果最后一行总计 > 上方「小计 + 附加项」正常数值（如小计缓存为未筛选前的脏值，而最后一行写的是可见行总和），优先信任手填总计；
            # 若无明确总计行但 SUBTOTAL 已算出可见行合计，则用 SUBTOTAL 可见行合计作为主表小计+附加项口径
            chosen_sub = None
            if last_val is not None and add_items and last_val >= max(add_items):
                chosen_sub = last_val
            elif sub_val_calc is not None and sub_val_calc > 0 and not add_items:
                chosen_sub = sub_val_calc
            if chosen_sub is not None:
                all_cands.append((ws_f.title, chosen_sub, "主表小计+附加项合计"))
                if subtotal_plus_add_total is None or chosen_sub > subtotal_plus_add_total:
                    subtotal_plus_add_total = chosen_sub

        # 2) 分段合计公式（SUM/SUBTOTAL）：计算真实值，排除属于「主表小计+附加项」结构的中间小计
        sum_formulas: list[tuple[int, int, Decimal]] = []
        for r in range(1, max_r + 1):
            for c in range(1, max_c + 1):
                v = ws_f.cell(r, c).value
                if _is_formula(v):
                    val = _cell_val(r, c)
                    if val is None or val <= 0:
                        continue
                    # 排除「紧随其后的多行附加项末尾存在更大的总计行」的中间小计（如 SUBTOTAL 小计，下面汇总成 564.4）
                    is_mid_subtotal_of_block = False
                    if subtotal_plus_add_total is not None:
                        for rr in range(r + 1, min(max_r, r + 6) + 1):
                            for cc in range(max(1, c - 2), max_c + 1):
                                if ws_f.cell(rr, cc).value == float(subtotal_plus_add_total) or ws_f.cell(rr, cc).value == subtotal_plus_add_total:
                                    is_mid_subtotal_of_block = True
                    if is_mid_subtotal_of_block:
                        continue
                    has_total_label_same_row = any(
                        isinstance(ws_f.cell(r, cc).value, str) and not str(ws_f.cell(r, cc).value).startswith("=")
                        and ("合计" in str(ws_f.cell(r, cc).value) or "小计" in str(ws_f.cell(r, cc).value))
                        and "SUBSTITUTE" not in str(ws_f.cell(r, cc).value).upper()
                        for cc in range(1, max_c + 1)
                    )
                    # 上方紧邻【未隐藏】明细行数
                    above_nums = sum(1 for rr in range(max(1, r - 15), r) if not _is_row_hidden(ws_f, rr) and _num(ws_f.cell(rr, c).value) is not None and Decimal("0") < _num(ws_f.cell(rr, c).value) < Decimal("100000"))
                    if has_total_label_same_row or above_nums >= 2:
                        sum_formulas.append((r, c, val))

        # 分段公式之和：同列只取最下面（最靠近总段落的）一个，不同列各自求和
        section_sum = Decimal("0.00")
        by_col: dict[int, tuple[int, Decimal]] = {}
        for (r, c, val) in sorted(sum_formulas, key=lambda x: x[0]):
            by_col[c] = (r, val)  # 后出现的覆盖前列，取该列最后一个汇总行
        for (r, val) in by_col.values():
            section_sum += val

        # 3) 显式「合计」标签行数值
        explicit_totals: list[Decimal] = []
        for r in range(1, max_r + 1):
            lbl_col = 0
            for c in range(1, max_c + 1):
                v = ws_f.cell(r, c).value
                if isinstance(v, str) and not v.startswith("="):
                    s = v.replace(" ", "").replace("　", "").strip()
                    if s in ("合计", "合计：", "总计", "总计：", "金额合计") or (s.startswith("合计") and len(s) <= 8):
                        lbl_col = c
                        break
            if not lbl_col:
                continue
            for c in range(lbl_col + 1, max_c + 1):
                val = _cell_val(r, c)
                if val is not None and val > 0:
                    explicit_totals.append(val)
                    all_cands.append((ws_f.title, val, "工作表合计行"))
                    break

        if subtotal_plus_add_total is not None:
            primary = subtotal_plus_add_total
        elif section_sum > 0:
            primary = section_sum
        elif explicit_totals:
            primary = explicit_totals[0]
        else:
            # 没有公式也没有合计标签时，按金额列表头列【可见行】数值求和（排除隐藏行与总计行）
            primary = None
            for c in range(1, max_c + 1):
                h = str(ws_f.cell(1, c).value or "") + str(ws_f.cell(2, c).value or "")
                if not any(k in h for k in ("金额", "总额", "费用")) or "编号" in h or "数量" in h:
                    continue
                vals = []
                for r in range(3 if str(ws_f.cell(2, c).value or "").strip() else 2, max_r + 1):
                    if _is_row_hidden(ws_f, r):
                        continue  # 跳过筛选隐藏行
                    v_raw = ws_f.cell(r, c).value
                    if isinstance(v_raw, str) and ("SUBTOTAL" in v_raw.upper() or "SUM(" in v_raw.upper()):
                        continue
                    nv = _num(v_raw)
                    if nv is not None and Decimal("0") < nv < Decimal("100000"):
                        vals.append(nv)
                if len(vals) >= 2:
                    cand_s = sum(vals, Decimal("0.00"))
                    all_cands.append((ws_f.title, cand_s, "金额列求和"))
                    if primary is None:
                        primary = cand_s

        if primary is not None:
            all_cands.append((ws_f.title, primary, "工作表主口径合计"))

        sheets_out.append({
            "name": ws_f.title,
            "section_sum": fmt_money(section_sum),
            "subtotal_plus_add": fmt_money(subtotal_plus_add_total) if subtotal_plus_add_total is not None else "",
            "explicit_totals": [fmt_money(x) for x in explicit_totals],
            "primary": fmt_money(primary) if primary is not None else "",
        })

    wb_f.close()
    uniq_cands: list[tuple[str, str, str]] = []
    seen_c: set[str] = set()
    for sname, val, kind in all_cands:
        key = f"{val:.2f}"
        if key in seen_c:
            continue
        seen_c.add(key)
        uniq_cands.append((sname, key, kind))
    return {"sheets": sheets_out, "all_candidates": uniq_cands}
