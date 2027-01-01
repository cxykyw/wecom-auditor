"""多工作表 Excel 的逐表分析。

背景：报销附件里的 xlsx 偶尔带有多个工作表，其中一个工作表是本次报销明细，
另一个工作表可能是历史费用汇总/模板残留（脏数据）。如果直接把所有工作表的
金额或内嵌流水加在一起，会把历史数据也算进来。

本模块只做只读分析：打开原工作簿逐个 sheet 统计「显式合计行」「金额列合计」
「有效行数」「内嵌图片数」，不做任何写操作。当多表工作簿中恰好有一个 sheet
的合计与申请金额一致、而其他 sheet 金额不符时，给出「其他 sheet 可能是历史/
脏数据，未计入本次核对，金额按匹配 sheet 判定为一致但请人工确认」的推断。
"""
from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from audit.normalize import fmt_money, parse_money

_TOTAL_WORDS = ("合计", "总计", "小计")
_AMOUNT_HEADER_WORDS = ("金额", "总额")
_HEADER_EXCLUDE = ("大写", "日期", "编号", "单号", "电话", "账号")
_ARCHIVE_LABELS = ("官方导出审批单", "审批单详情", "审批单详情截图", "控件树原文")


def _to_float(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        m = parse_money(v)
        if m is not None:
            return float(m)
    return None


def _is_total_label(v) -> bool:
    if not isinstance(v, str):
        return False
    s = v.replace(" ", "").replace("　", "").strip()
    if not s or len(s) > 12:
        return False
    return any(w in s for w in _TOTAL_WORDS)


def _analyze_sheet(ws) -> dict[str, Any]:
    """统计单个工作表：显式合计（小计/合计/总计行）、金额列合计、有效行数、内嵌图片数。"""
    headers: dict[int, str] = {}
    max_row = int(ws.max_row or 0)
    max_col = int(ws.max_column or 0)
    for r in range(1, min(max_row, 4) + 1):
        for c in range(1, max_col + 1):
            v = ws.cell(r, c).value
            if isinstance(v, str) and c not in headers:
                headers[c] = v.strip()

    explicit_totals: list[dict[str, Any]] = []
    total_rows: set[int] = set()
    for r in range(1, max_row + 1):
        if bool(ws.row_dimensions[r].hidden):
            total_rows.add(r)  # 隐藏行不计入显式合计、也不计入金额列明细求和
            continue
        row_vals = [ws.cell(r, c).value for c in range(1, max_col + 1)]
        labels = [v for v in row_vals if _is_total_label(v)]
        if not labels:
            continue
        nums: list[tuple[int, float]] = []
        for ci, v in enumerate(row_vals, start=1):
            f = _to_float(v)
            if f is not None and abs(f) > 0:
                nums.append((ci, f))
        # 优先取金额相关列（表头含 金额/总额/合计/小计 的列），否则取标签右侧第一个数值
        amt_cols = {ci for ci, h in headers.items() if any(k in h for k in _AMOUNT_HEADER_WORDS + _TOTAL_WORDS)}
        picked = [n for ci, n in nums if ci in amt_cols]
        if not picked and nums:
            label_col = next((ci for ci, v in enumerate(row_vals, start=1) if _is_total_label(v)), 0)
            right = [n for ci, n in nums if ci > label_col]
            picked = [right[0]] if right else [nums[0][1]]
        for val in picked:
            explicit_totals.append({"label": str(labels[0]).strip(), "value": round(val, 2), "row": r})
        total_rows.add(r)
    # 同一张表可能有重复合计行，按数值去重
    dedup_totals: list[dict[str, Any]] = []
    seen_vals: set[float] = set()
    for t in explicit_totals:
        if t["value"] in seen_vals:
            continue
        seen_vals.add(t["value"])
        dedup_totals.append(t)

    amount_col_sums: list[dict[str, Any]] = []
    for c in range(1, max_col + 1):
        h = headers.get(c, "")
        if not h or not any(k in h for k in _AMOUNT_HEADER_WORDS):
            continue
        if any(k in h for k in _HEADER_EXCLUDE):
            continue
        nums = []
        for r in range(2, max_row + 1):
            if r in total_rows:
                continue
            f = _to_float(ws.cell(r, c).value)
            if f is not None and 0 < abs(f) < 100000:
                nums.append(f)
        if nums:
            amount_col_sums.append({"header": h, "sum": round(sum(nums), 2), "count": len(nums)})

    non_empty_rows = 0
    for r in range(1, max_row + 1):
        if ws.row_dimensions[r].hidden:
            continue
        if any(ws.cell(r, c).value not in (None, "") for c in range(1, max_col + 1)):
            non_empty_rows += 1
    try:
        image_count = len(getattr(ws, "_images", []) or [])
    except Exception:
        image_count = 0
    return {
        "name": ws.title,
        "non_empty_rows": non_empty_rows,
        "explicit_totals": dedup_totals,
        "amount_col_sums": amount_col_sums,
        "image_count": image_count,
        "has_amounts": bool(dedup_totals or amount_col_sums),
    }


@lru_cache(maxsize=64)
def _analyze_workbook_cached(path_str: str, mtime_ns: int, size: int) -> tuple[dict[str, Any], ...]:
    wb = load_workbook(path_str, data_only=True, read_only=False)
    try:
        return tuple(_analyze_sheet(ws) for ws in wb.worksheets)
    finally:
        try:
            wb.close()
        except Exception:
            pass


def analyze_workbook_sheets(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.is_file() or p.suffix.lower() != ".xlsx":
        return []
    try:
        st = p.stat()
        return [dict(s) for s in _analyze_workbook_cached(str(p.resolve()), st.st_mtime_ns, st.st_size)]
    except Exception:
        return []


def collect_approval_sheet_reports(nodes) -> list[dict[str, Any]]:
    """收集一张审批单下所有非归档 xlsx 工作簿的逐表分析结果。"""
    reports: list[dict[str, Any]] = []
    seen: set[str] = set()
    for n in nodes or []:
        rel = getattr(n, "relative_path", "") or ""
        if getattr(n, "format", "") != "xlsx" or " -> " in rel or any(k in rel for k in _ARCHIVE_LABELS):
            continue
        sp = str(getattr(n, "storage_path", "") or "")
        if not sp or sp in seen:
            continue
        seen.add(sp)
        sheets = analyze_workbook_sheets(sp)
        if sheets:
            display_name = rel.split("/")[-1].split("\\")[-1] or Path(sp).name
            reports.append({"file": display_name, "sheet_count": len(sheets), "sheets": sheets})
    return reports


def _sheet_candidate_totals(sheet: dict[str, Any]) -> list[float]:
    vals = [float(t["value"]) for t in sheet.get("explicit_totals") or [] if t.get("value") is not None]
    if vals:
        return vals
    return [float(x["sum"]) for x in sheet.get("amount_col_sums") or [] if x.get("sum") is not None]


def _describe_sheet(sheet: dict[str, Any]) -> str:
    parts = [f"含 {sheet.get('non_empty_rows', 0)} 行数据"]
    totals = [t["value"] for t in sheet.get("explicit_totals") or []]
    if totals:
        parts.append("小计/合计 ¥" + "、¥".join(fmt_money(Decimal(str(v))) for v in totals))
    col_sums = [x for x in sheet.get("amount_col_sums") or [] if abs(float(x.get("sum", 0))) >= 0.01]
    if col_sums:
        parts.append("、".join(f"{x['header']}列合计 ¥{fmt_money(Decimal(str(x['sum'])))}（{x['count']} 行）" for x in col_sums[:2]))
    if sheet.get("image_count"):
        parts.append(f"内嵌图片 {sheet['image_count']} 张")
    return "，".join(parts)


def find_clean_sheet_match(reports: list[dict[str, Any]], form_amount, tol: Decimal = Decimal("0.01")) -> dict[str, Any] | None:
    """多工作表工作簿的「单表匹配 + 其他表疑似脏数据」推断。

    只有同时满足以下条件才返回警告信息：
    - 工作簿有 >=2 个有金额数据的工作表；
    - 恰好 1 个工作表的合计/金额列与申请金额在容差内一致；
    - 至少 1 个其他工作表含金额数据但不匹配。
    多个表都匹配、或没有表匹配时返回 None（维持原有判定逻辑）。
    """
    fa = parse_money(form_amount) if not isinstance(form_amount, Decimal) else form_amount
    if fa is None:
        return None
    fa = Decimal(fa)
    for rep in reports or []:
        sheets = [s for s in rep.get("sheets") or [] if s.get("has_amounts")]
        if len(sheets) < 2:
            continue
        matched: list[tuple[dict[str, Any], float]] = []
        others: list[dict[str, Any]] = []
        for sh in sheets:
            totals = _sheet_candidate_totals(sh)
            hit = next((v for v in totals if abs(Decimal(str(v)) - fa) <= tol), None)
            if hit is not None:
                matched.append((sh, hit))
            else:
                others.append(sh)
        if len(matched) != 1 or not others:
            continue
        m_sheet, m_val = matched[0]
        other_desc = "；".join(f"工作表「{s['name']}」{_describe_sheet(s)}" for s in others)
        names = "、".join(s["name"] for s in others)
        message = (
            f"检测到工作簿「{rep.get('file', '')}」包含 {len(sheets)} 个有金额的工作表："
            f"工作表「{m_sheet['name']}」合计 ¥{fmt_money(Decimal(str(m_val)))} 与申请金额 ¥{fmt_money(fa)} 一致；"
            f"{other_desc}，与本次申请金额不符，推断工作表「{names}」可能是历史记录、模板残留或其他报销单的脏数据，未计入本次金额核对。"
            f"金额按匹配工作表判定为一致，但请人工确认该工作表是否应删除、或是否属于本次报销范围。"
        )
        return {
            "type": "multi_sheet_inference",
            "file": rep.get("file", ""),
            "sheet_count": len(sheets),
            "matched_sheets": [{"name": m_sheet["name"], "total": fmt_money(Decimal(str(m_val)))}],
            "other_sheets": [
                {
                    "name": s["name"],
                    "non_empty_rows": s.get("non_empty_rows", 0),
                    "explicit_totals": [t["value"] for t in s.get("explicit_totals") or []],
                    "amount_col_sums": s.get("amount_col_sums") or [],
                    "image_count": s.get("image_count", 0),
                }
                for s in others
            ],
            "inference": f"工作表「{names}」可能是历史记录/模板残留/其他报销单的脏数据，未计入本次金额核对",
            "message": message,
        }
    return None
