from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any


def parse_money(value: Any) -> Decimal | None:
    if value is None:
        return None
    s = str(value).replace(",", "").replace("¥", "").replace("￥", "").strip()
    # 防止 Excel 公式（如 =SUM(F3:F6)）里的数字被误当成金额
    if s.startswith("=") or ("(" in s and ")" in s and re.search(r"[A-Z]+\d+:", s)):
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return Decimal(m.group(0)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def fmt_money(d: Decimal | None) -> str:
    return f"{d:.2f}" if d is not None else ""


def normalize_invoice_no(raw: str) -> str:
    return re.sub(r"\s+", "", raw or "").upper()


def normalize_date(raw: str) -> str:
    s = re.sub(r"\s+", "", raw or "")
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", s)
    if m:
        y, mo, d = map(int, m.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        y, mo, d = map(int, m.groups())
        try:
            datetime(y, mo, d)
            return f"{y:04d}-{mo:02d}-{d:02d}"
        except ValueError:
            return ""
    return ""


MONEY_TAIL = r"[:：]?\s*(?:[（(]\s*小写\s*[）)])?\s*[¥￥]?\s*([0-9][0-9,]*\.\d{1,2})"


def extract_candidates_from_blocks(
    blocks: list[dict],
    *,
    locator_prefix: str,
    page_index: int = 0,
    evidence_file: str = "",
    confidence_default: float = 1.0,
) -> list[dict]:
    """从文本行提取字段候选；保留原始行、规范化值、置信度和坐标证据。"""
    found: list[dict] = []

    def add(name: str, raw: str, norm: str, conf: float, block: dict, locator: str):
        found.append(
            {
                "field_name": name,
                "raw_value": raw,
                "normalized_value": norm,
                "confidence": round(conf, 4),
                "source_locator": locator,
                "excerpt": block.get("text", "")[:200],
                "evidence_file": evidence_file or block.get("evidence_file", ""),
                "bbox": block.get("bbox") or [],
            }
        )

    for idx, block in enumerate(blocks):
        raw_text = block.get("text", "")
        compact = re.sub(r"\s+", "", raw_text)
        if not compact:
            continue
        conf = float(block.get("confidence", confidence_default))
        loc = block.get("locator") or f"{locator_prefix} 文本块#{idx + 1}"

        m = re.search(r"(?:发票号码|票据号码)[:：]?(\d{8,20})", compact)
        if m:
            add("invoice_no", m.group(1), normalize_invoice_no(m.group(1)), conf, block, loc)

        m = re.search(r"开票日期[:：]?(\d{4}年\d{1,2}月\d{1,2}日|\d{4}[-/.]\d{1,2}[-/.]\d{1,2})", compact)
        if m:
            norm = normalize_date(m.group(1))
            add("invoice_date", m.group(1), norm or m.group(1), conf, block, loc)

        m = re.search(r"价税合计[^¥￥\d]{0,30}" + MONEY_TAIL, compact)
        if m:
            norm = fmt_money(parse_money(m.group(1)))
            add("invoice_total", m.group(1), norm, conf, block, loc)

        m = re.search(r"(?:报价总额|报价合计|含税总价|采购总额|清单合计|报价金额)" + MONEY_TAIL, compact)
        if m:
            norm = fmt_money(parse_money(m.group(1)))
            add("quote_total", m.group(1), norm, conf, block, loc)

        m = re.search(r"(?:报销金额|申请金额|费用合计)" + MONEY_TAIL, compact)
        if m:
            norm = fmt_money(parse_money(m.group(1)))
            add("form_amount_ref", m.group(1), norm, conf, block, loc)

        m = re.search(r"(?:购买方名称|购方名称|购买方)[:：]?([^\s:：]{4,60})", compact)
        if m and not any(k in m.group(1) for k in ("统一社会信用", "纳税人识别", "价税合计", "销售方", "购买方", "地址", "电话", "信息")):
            title = m.group(1)
            add("buyer_title", title, title, conf, block, loc)

    # 纸质火车票（旧版蓝色报销凭证，无 20 位发票号）：识别「￥xxx.x元 二等座/一等座/硬座」，
    # 若同一文本里出现多张票（拼贴图），按日期/车次逐张计数，避免整图只算一张。
    full_joined = " ".join(re.sub(r"\s+", "", b.get("text", "")) for b in blocks if b.get("text"))
    if "发票号码" not in full_joined and re.search(r"[¥￥]\d+(?:\.\d{1,2})?元?(?:二等座|一等座|硬座|软座|无座)", full_joined):
        tickets = re.findall(r"([0-9A-Z]{5,10})(?=[^\s]{0,25}?(?:站|广州|上海|北京|香港|深圳))", full_joined)
        prices = re.findall(r"[¥￥]\s*(\d{1,5}(?:[.,]\d{1,2})?)\s*元?(?:二等座|一等座|硬座|软座|无座)", full_joined)
        dates = re.findall(r"(\d{4}年\d{1,2}月\d{1,2}日)", full_joined)
        if prices:
            b0 = blocks[0] if blocks else {"text": full_joined[:200]}
            for i, p_str in enumerate(prices):
                val = parse_money(p_str)
                if val and val > 0:
                    # 用序号+日期+车次+金额作为唯一标识，避免同图多票被 doc 去重合并
                    tag = f"{dates[i] if i < len(dates) else i+1}#{i+1}:{fmt_money(val)}"
                    add("paper_ticket_total", fmt_money(val), tag, conf, b0, (b0.get("locator") or locator_prefix) + f"·纸质火车票#{i+1}")

    return found


def dedupe_fields(fields: list[dict]) -> list[dict]:
    seen = set()
    out = []
    for f in fields:
        key = (f["field_name"], f["normalized_value"], f.get("source_locator", ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


CJK_COMPANY = r"[\u4e00-\u9fa5()（）]{4,36}有限公司"


def supplement_invoice_candidates(
    blocks: list[dict],
    existing: list[dict],
    filename: str = "",
) -> list[dict]:
    """补齐数电票/客票「标签与数值分行」或 OCR 稀疏文本下的发票要素候选。

    仅对具备发票特征（含“发票”字样或 20 位全电发票号码）的文档生效；
    invoice_total 只在同时识别到 20 位发票号码时补充，避免把行程报销明细表误计为发票。
    """
    clean: list[tuple[dict, str]] = []
    seen_lines: set[str] = set()
    for b in blocks:
        c = re.sub(r"\s+", "", b.get("text", ""))
        if c and c not in seen_lines:
            seen_lines.add(c)
            clean.append((b, c))
    if not clean:
        return []
    joined = " ".join(c for _, c in clean)
    inv_no_m = re.search(r"(?<!\d)(2\d{19})(?!\d)", joined)
    # 兼容 OCR 误读「发 票」中间空格（compact 已去空格）或「车￥19.00元」类带「票」字的出租车票
    is_fuel = bool(re.search(r"(发票|用发票|车费|TAXI|车票)", joined))
    if not is_fuel and not inv_no_m:
        return []

    out: list[dict] = []

    def present(name: str) -> bool:
        return any(c.get("field_name") == name and str(c.get("normalized_value") or "").strip() for c in existing + out)

    def block_for(fragment: str, fallback_block: dict | None = None) -> dict:
        if fragment:
            for b, c in clean:
                if fragment in c:
                    return b
        if fallback_block is not None:
            return fallback_block
        return clean[0][0]

    def add(name: str, raw: str, norm: str, block: dict, conf: float | None = None):
        if not norm or present(name):
            return
        c_val = float(block.get("confidence", 1.0)) if conf is None else conf
        if name == "invoice_no" and re.fullmatch(r"2\d{19}", norm):
            c_val = max(c_val, 0.92)
        out.append(
            {
                "field_name": name,
                "raw_value": raw,
                "normalized_value": norm,
                "confidence": round(min(max(c_val, 0.5), 1.0), 4),
                "source_locator": block.get("locator") or "全文补充匹配",
                "excerpt": (block.get("text") or "")[:200],
                "evidence_file": block.get("evidence_file", ""),
                "bbox": block.get("bbox") or [],
            }
        )

    if not present("invoice_no") and inv_no_m:
        no = inv_no_m.group(1)
        add("invoice_no", no, normalize_invoice_no(no), block_for(no))

    if not present("invoice_date"):
        m = re.search(r"(?:开票日期|填开日期)[:：]?(\d{4}年\d{1,2}月\d{1,2}日)", joined)
        if not m:
            m = re.search(r"(\d{4}年\d{1,2}月\d{1,2}日)", joined)
        if m:
            norm_d = normalize_date(m.group(1))
            if norm_d:
                add("invoice_date", m.group(1), norm_d, block_for(m.group(1)))

    if not present("buyer_title"):
        buyer = ""
        buyer_block = None
        # 定额出租车票/车费发票（通常 8 位发票号、无购买方栏）：票面顶部公司名是销售方（出租车公司），
        # 不能当作购买方名称；此时购买方确实为空，交给规则层按“出租车票不要求抬头”处理。
        is_taxi_ticket = (inv_no_m is None) and bool(re.search(r"(出租汽车|TAXI|车费发票)", joined))
        for b, c in clean:
            m = re.search(r"名称[:：](" + CJK_COMPANY + r")", c)
            if m:
                cand_name = m.group(1)
                pn = cand_name.replace("（", "(").replace("）", ")")
                if pn.count("(") == pn.count(")"):
                    buyer, buyer_block = cand_name, b
                    break
        if not buyer and not is_taxi_ticket:
            for b, c in clean:
                m = re.search(CJK_COMPANY, c)
                if m:
                    cand_name = m.group(0)
                    pn = cand_name.replace("（", "(").replace("）", ")")
                    if (
                        pn.count("(") == pn.count(")")
                        and len(re.sub(r"[()（）]", "", cand_name)) >= 6
                    ):
                        buyer, buyer_block = cand_name, b
                        break
        if buyer and buyer_block is not None:
            add("buyer_title", buyer, buyer, buyer_block)

    # 跨行场景兜底（保守精确版）：
    # 1) 优先「大写金额（圆）+ 小写数字」——价税合计大写永远不会指向不含税金额；
    # 2) 其次「价税合计」后紧邻的小写，严禁跨过 备注/开票人/税务/纳税人识别号 等标签（防止抓到不含税合计或税额）。
    if not present("invoice_total"):
        m_cap = re.search(r"[壹贰叁肆伍陆柒捌玖拾佰仟万亿零]{1,12}圆[壹贰叁肆伍陆柒捌玖拾佰仟万亿零角分整]{0,10}[\s\S]{0,25}?[¥￥]?\s*([0-9]{1,7}[.,][0-9]{2})", joined)
        if m_cap:
            val = parse_money(m_cap.group(1).replace(",", "."))
            if val is not None and val > 0:
                add("invoice_total", m_cap.group(1), fmt_money(val), block_for(m_cap.group(1)))
    if not present("invoice_total"):
        gap = r"(?:(?!备注|开票人|税务|纳税人识别号|信用代码|下载次数).){0,45}?"
        m_x = re.search(r"价税合计" + gap + MONEY_TAIL, joined)
        if m_x:
            val = parse_money(m_x.group(1))
            if val is not None and val > 0:
                add("invoice_total", m_x.group(1), fmt_money(val), block_for(m_x.group(1)))
        if not present("invoice_total"):
            m_x2 = re.search(r"价税合计" + gap + r"([0-9]{1,7}\.[0-9]{2})\s*[¥￥]", joined)
            if m_x2:
                val = parse_money(m_x2.group(1))
                if val is not None and val > 0:
                    add("invoice_total", m_x2.group(1), fmt_money(val), block_for(m_x2.group(1)))

    # 价税合计交叉校验：OCR 偶发把「￥10.00」小数点识别丢变成「￥0.00」（如通行费壹拾元），
    # 若识别出的 invoice_total 为 0.00 且上方「合计 ￥xx.xx」有非零金额，则以合计金额修正。
    cur_tot_f = next((f for f in (existing + out) if f.get("field_name") == "invoice_total"), None)
    if cur_tot_f is not None and (parse_money(cur_tot_f.get("normalized_value")) or Decimal("0")) == 0:
        m_sum = re.search(r"(?<![价税])(?:合\s*)?计\s*[¥￥]([0-9]{1,7}\.[0-9]{1,2})", joined)
        if m_sum:
            sum_val = parse_money(m_sum.group(1))
            if sum_val and sum_val > 0:
                cur_tot_f["normalized_value"] = fmt_money(sum_val)
                cur_tot_f["excerpt"] += "（小写OCR误读为0，按上方合计修正）"

    has_invoice_no = present("invoice_no") or bool(inv_no_m)
    if not present("invoice_total") and has_invoice_no:
        amt_raw = ""
        amt_block = None
        m = re.search(r"圆[\u4e00-\u9fa5]{0,10}[¥￥]([0-9]{1,7}[.,][0-9]{1,2})", joined)
        if m:
            amt_raw = m.group(1)
            amt_block = block_for("¥" + amt_raw) if block_for("¥" + amt_raw) != clean[0][0] else block_for(amt_raw.replace(",", ""))
        if not amt_raw:
            m = re.search(r"([0-9]{1,7}\.[0-9]{2})[¥￥][\u4e00-\u9fa5]{2,20}圆", joined)
            if m:
                amt_raw, amt_block = m.group(1), block_for(amt_raw)
        if not amt_raw and "CNY" in joined and ("电子客票" in joined or "行程单" in filename or "行程单" in joined):
            vals = list(re.finditer(r"CNY([0-9]+(?:\.[0-9]{1,2})?)", joined))
            if vals:
                # 航空行程单分行/稀疏 OCR 会把票价与机建、燃油、税费拆开，票价总额取最大 CNY 值。
                best = max(vals, key=lambda m: parse_money(m.group(1)) or Decimal("0"))
                amt_raw = best.group(1)
                amt_block = block_for("CNY" + amt_raw)
        if not amt_raw:
            m = re.search(r"(?:票价|标价)[:：]?[¥￥羊]?([0-9]{1,5}[.,][0-9]{2})", joined)
            if m:
                amt_raw, amt_block = m.group(1), block_for(m.group(1))
        if not amt_raw and ("电子客票" in joined or "铁路" in joined):
            # 12306 客票直读文本中「票价:二等座」与末尾「（电子发票（铁路电子客票））￥240.00」分离
            m = re.search(r"电子客票[）)]\s*[¥￥]\s*([0-9]{1,5}\.[0-9]{2})", joined)
            if not m:
                # 兜底：正文含票价标签且只出现唯一的小数金额时采用
                amts = re.findall(r"[¥￥]\s*([0-9]{1,5}\.[0-9]{2})", joined)
                if "票价" in joined and len(set(amts)) == 1:
                    m_val = amts[0]
                    amt_raw, amt_block = m_val, block_for(m_val)
            elif m:
                amt_raw, amt_block = m.group(1), block_for(m.group(1))
        if amt_raw:
            norm_amt = fmt_money(parse_money(str(amt_raw).replace(",", ".")))
            fb = amt_block or block_for(amt_raw) or clean[0][0]
            add("invoice_total", str(amt_raw), norm_amt, fb)

    # 出租车/车费发票专项兜底（独立执行，不要求先识别出完整发票号，兼容 OCR 把「金额」读成「车元」或漏读票号）：
    # 票面常见「车￥19.00元」「117.00元」独立成行、或大写栏缺失
    if not present("invoice_total") and ("车费" in joined or "出租汽车" in joined or "TAXI" in joined or "里程" in joined):
        m_price_unit = re.search(r"单价[:：]?\s*([0-9]+\.[0-9]+)", joined)
        unit_val = parse_money(m_price_unit.group(1)) if m_price_unit else None
        amt_raw = ""
        amt_block = None
        # 1) 车￥19.00元 / 金额￥80.00元
        m_taxi = re.search(r"(?:车|金额)\s*[¥￥]\s*([0-9]{1,5}\.[0-9]{2})\s*元", joined)
        if m_taxi:
            amt_raw, amt_block = m_taxi.group(1), block_for(m_taxi.group(1) + "元")
        # 2) 独立金额行：优先「里程」附近/全文出现的非单价小数金额（如 80.00元 / 117.00元，部分 OCR 把里程排在金额后面）
        if not amt_raw:
            tail_txt = joined[joined.rfind("里程"):] if "里程" in joined else joined
            cands = re.findall(r"(?<![0-9.])([0-9]{1,4}\.[0-9]{2})\s*元", tail_txt)
            cands = [c for c in cands if parse_money(c) and parse_money(c) > 1 and (unit_val is None or parse_money(c) != unit_val)]
            if len(set(cands)) != 1:
                all_c = re.findall(r"(?<![0-9.])([0-9]{1,4}\.[0-9]{2})\s*元", joined)
                cands = [c for c in all_c if parse_money(c) and parse_money(c) > 5 and (unit_val is None or parse_money(c) != unit_val)]
            if cands and len(set(cands)) == 1:
                amt_raw, amt_block = cands[0], block_for(cands[0] + "元")
        if amt_raw:
            add("invoice_total", amt_raw, fmt_money(parse_money(amt_raw)), amt_block or block_for(amt_raw))

    # 补充入口放宽：出租车票带 8 位号码但缺金额时，上面 `if not present("invoice_total") and has_invoice_no` 外，
    # 对文件名明确标注「XX.XX元-...发票.pdf」且正文能找到同一数字的 PDF 发票做「文件名+正文互证」兜底
    if not present("invoice_total") and filename:
        m_fn = re.search(r"([0-9]{1,5}\.[0-9]{2})\s*元", filename)
        if m_fn and "发票" in filename and ("发票" in joined or inv_no_m):
            fn_amt = m_fn.group(1)
            if fn_amt in joined:
                add("invoice_total", fn_amt, fmt_money(parse_money(fn_amt)), block_for(fn_amt))

    return out
