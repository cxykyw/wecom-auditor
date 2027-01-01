"""Windows 企业微信真实只读采集（后台消息 + CEF UIA 文本接口 + 分段滚屏留档 + 悬停下载原件）。

防风控与只读红线：
1. 绝不使用 keybd_event 或 Ctrl+A/Ctrl+C 全选复制键盘输入，绝不触碰剪贴板。
2. 打开卡片、点击下载图标、翻下一页均用 PostMessage 窗口消息；
   光标移动用 SetCursorPos（悬停附件行以显示下载图标），滚轮用标准系统滚轮 MOUSEEVENTF_WHEEL。
   （Chromium CEF 忽略 PostMessage 的滚轮消息，只认系统滚轮；滚轮实测不触发客户端风控。）
3. 详情读取通过 CEF 渲染子句柄 UIA ITextPattern / DOM 节点只读获取；
   详情在前台无遮挡时用 ImageGrab 清晰截图，按小步分段滚动（每步约 250px，相邻屏重叠），绝不一次跳到底。
4. 附件按用户指导交互下载：滚进安全可视区（避开底部意见输入框）→ 光标移到附件行悬停 → 像素模板匹配「下载」箭头 →
   点下载图标 → 系统「另存为」窗口用 WM_SETTEXT / BM_CLICK 直存项目目录（不打开任何外部应用，不占用户 Downloads）。
5. 绝不点击「同意 / 驳回 / 提交 / 催办 / 全部同意」等业务审批按钮；分页只用详情底部的下一页「>」。
6. 安全熔断：每次关键动作前检测 WeChatLogin 登录/安全验证窗口，一旦出现立即停止，不做任何确认点击。
7. 增量抓取规则：从「审批」会话最底部（最新）点开单据，先读审批编号并查库——
   已存在则直接结束；不存在才解析详情并下载附件，再按时间倒序（详情「>」）逐单向更早的单据查找，
   一旦遇到已存在的审批编号立即停止（本次已抓的新单仍正常入库核验）。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import io
import json
import os
import random
import re
import shutil
import sys
import time
import uuid
from ctypes import wintypes
from pathlib import Path

if sys.platform == "win32":
    import win32gui
else:
    win32gui = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

LABELS = {
    "审批编号", "审批单号", "单据编号", "提交时间", "申请时间", "创建时间",
    "所在部门", "所属部门", "部门", "报销类型", "报销事由", "费用类型",
    "申请类型", "申请事由", "事由说明", "申请金额", "报销金额", "费用金额", "付款金额", "金额",
    "总费用金额", "发生时间", "发生日期", "费用说明", "备注", "备注说明",
    "附件", "费用凭证", "付款方式", "收款方式", "收款账户", "收款人", "申请人",
}

STATUS_WORDS = ("审批中", "已通过", "已同意", "已驳回", "已撤回", "已完成", "已撤销")
DONE_STATUSES = ("已通过", "已同意", "已驳回", "已撤回", "已完成", "已撤销")
FLOW_ROLES = (
    "审批人", "办理人", "抄送人", "发起人", "申请人", "提交人", "审批节点",
    "直接部门负责人", "部门负责人", "上级审批人", "直属上级", "负责人", "财务审批人", "指定成员",
)
FLOW_STATUS = {
    "审批中", "已同意", "已通过", "已驳回", "已撤回", "已办理",
    "待办理", "未开始", "已抄送", "同意", "驳回", "已完成", "审批中或签",
}
FLOW_END_MARKERS = ("添加备注", "请填写审批意见", "请填写备注")
ATT_EXT_RE = re.compile(r"\.(pdf|xlsx?|docx?|csv|txt|zip|rar|7z|png|jpe?g|pptx?)$", re.IGNORECASE)
# OCR 模式下文件名与大小常被识别到同一行：「附件（收款 1787619509939.jpg 72.11KB」
OCR_ATT_TOKEN_RE = re.compile(r"([^\s·]+?\.(?:pdf|xlsx?|docx?|csv|txt|zip|rar|7z|png|jpe?g|pptx?))(?:\s+([0-9.]+\s*(?:B|KB|MB|GB)))?", re.IGNORECASE)
SIZE_TOKEN_RE = re.compile(r"^[0-9.]+\s*(?:B|KB|MB|GB)$", re.IGNORECASE)
SAFE_CACHE_EXTS = {".pdf", ".xlsx", ".xls", ".docx", ".csv", ".txt", ".zip", ".png", ".jpg", ".jpeg", ".pptx"}

# 从企业微信 5.0.13 96DPI 真实附件行截取的「下载」箭头图标模板（16x16 PNG）
_DOWNLOAD_ICON_TEMPLATE_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAc0lEQVR4nGN89vwFAymACZdEVm4BaRpev3pNmgZcgImBRMDy//9/XHJYpVj+"
    "/v2LSzVWKZbfv39DWG9ev2FgYBARFYFp+IdViun3718w9Luprf3S5SsQ7r9//yGMS5ev5BWWPHvxAsJlxOOHAQpWpmGgAQDHCFKHIBOxhg"
    "AAAABJRU5ErkJggg=="
)
_TEMPLATE_CACHE = None


def _template_image():
    global _TEMPLATE_CACHE
    if _TEMPLATE_CACHE is None:
        from PIL import Image

        _TEMPLATE_CACHE = Image.open(io.BytesIO(base64.b64decode(_DOWNLOAD_ICON_TEMPLATE_B64))).convert("RGB")
    return _TEMPLATE_CACHE


def _size_to_bytes(size_text: str) -> float | None:
    m = re.match(r"^([0-9.]+)\s*(B|KB|MB|GB)?$", (size_text or "").strip(), re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = (m.group(2) or "B").upper()
    mult = {"B": 1, "KB": 1024, "MB": 1024 * 1024, "GB": 1024 * 1024 * 1024}[unit]
    return val * mult


def _size_byte_range(size_text: str) -> tuple[int, int] | None:
    """按页面显示精度反推真实字节数范围。
    例如 11.02KB：显示四舍五入到 0.01KB（约 10.24B），真实字节只可能落在约 ±7B 的窄区间内。
    """
    s = (size_text or "").strip()
    m = re.match(r"^([0-9]+(?:\.([0-9]+))?)\s*(B|KB|MB|GB)?$", s, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    decimals = len(m.group(2) or "")
    unit = (m.group(3) or "B").upper()
    mult = {"B": 1, "KB": 1024, "MB": 1024 * 1024, "GB": 1024 * 1024 * 1024}[unit]
    tol = 0.5 * (10 ** (-decimals)) * mult + 2.0
    center = val * mult
    lo = max(1, int(center - tol) - 1)
    hi = int(center + tol) + 1
    return lo, hi


def _norm_attachment_stem(filename: str) -> str:
    """规范化附件主名：剥离企业微信重复下载产生的末尾 (1)/(2) 序号，并转小写。
    对声明名与缓存文件名两侧同时规范化，保证口径一致。
    """
    stem = os.path.splitext(Path(filename or "").name)[0].strip()
    while True:
        m = re.match(r"^(.*?)\(\d+\)$", stem)
        if not m or not m.group(1).strip():
            break
        stem = m.group(1).strip()
    return stem.lower()


def _parse_ts(submit_time: str) -> float | None:
    s = (submit_time or "").strip()
    if not s:
        return None
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            import datetime as _dt

            dt = _dt.datetime.strptime(s[:19] if "%S" in fmt else s[:16], fmt)
            return dt.astimezone().timestamp()
        except ValueError:
            continue
    return None


def _file_md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_declared_attachment_count(full_text: str, nodes: list[dict] | None = None) -> int:
    """从 UIA 文本中提取页面声明的附件总数（如「附件（19）」「附件(11)」「共 19 个附件」「附件 19」）。

    严格只匹配「附件」标签附近的数字，避免把「共7页」「3笔行程」误判为附件数；找不到返回 0（未知）。
    """
    raw = full_text or ""
    patterns = [
        r"附件\s*[（(]\s*(\d{1,3})\s*[)）]",
        r"(?:共|合计)\s*(\d{1,3})\s*个\s*(?:附件|文件)",
        r"附件\s+(\d{1,3})\b",
        r"[）)]\s*(\d{1,3})\s*个\s*(?:附件|文件)",
    ]
    # 优先匹配带「附件」括号计数的标准形式，且排除「附件（发票」「附件（收款」等非数字场景（\d 已限定）
    for p in patterns:
        for m in re.finditer(p, raw):
            n = int(m.group(1))
            if 1 <= n <= 200:
                return n
    # 有些控件把「附件」和「(19)」拆成相邻两个节点
    if nodes:
        names = [str(nd.get("name") or "").strip() for nd in nodes]
        for i, nm in enumerate(names):
            if nm in ("附件", "凭证附件", "费用附件") and i + 1 < len(names):
                m2 = re.fullmatch(r"[（(]\s*(\d{1,3})\s*[)）]", names[i + 1])
                if m2:
                    return int(m2.group(1))
    return 0


def match_cached_attachments_by_time_window(
    decl_count_target: int,
    already_paths: list[str],
    cache_index: dict,
    submit_time: str = "",
    limit_window_minutes: int = 120,
) -> list[Path]:
    """完整性保险：当 UIA 只读到部分文件名、但页面声明有 N 个附件时，按提交时间窗从企微缓存找同批原件。

    策略极其保守：
    - 只取单据提交前 120 分钟到提交后 30 分钟之间落盘的文件（同一批上传的附件落盘时间高度集中）；
    - 排除已被本单使用的路径与 Temp 临时文件；
    - 只有当「候选文件恰好收敛成一组高度密集簇，且数量刚好补齐缺口」时才采用，否则返回空避免误塞。
    """
    sub_ts = _parse_ts(submit_time)
    if sub_ts is None:
        return []
    used = {str(p).lower() for p in already_paths}
    lo_ts = sub_ts - limit_window_minutes * 60
    hi_ts = sub_ts + 30 * 60
    now_ts = time.time()
    need = max(0, decl_count_target - len(already_paths))
    if need <= 0:
        return []

    pool: list[tuple[float, Path]] = []
    for entries in cache_index.values():
        for item in entries:
            try:
                p, sz, mt = (Path(item[0]), int(item[1]), float(item[2])) if len(item) >= 3 else (Path(item[0]), int(item[1]), item[0].stat().st_mtime)
            except Exception:
                continue
            if str(p).lower() in used or p.parent.name.lower() == "temp" or sz <= 0:
                continue
            if p.suffix.lower() not in SAFE_CACHE_EXTS:
                continue
            if lo_ts <= mt <= min(hi_ts, now_ts + 120):
                pool.append((mt, p))
    if not pool:
        return []
    pool.sort(key=lambda x: abs(x[0] - sub_ts))
    # 看距离提交时间最近的簇：若最近的 N 个文件的时间跨度在 20 分钟以内且数量恰好等于缺口，可信度最高
    cluster = pool[: max(need, min(len(pool), need * 3))]
    if len(pool) == need:
        return [p for _, p in pool[:need]]
    top_need = pool[:need]
    if top_need and (top_need[-1][0] - top_need[0][0]) <= 15 * 60:
        # 再检查第 N+1 个是否与它们也挤在同一分钟（太挤说明多份单据同时上传，歧义大则不补）
        if len(pool) > need and abs(pool[need][0] - top_need[-1][0]) < 20:
            return []
        return [p for _, p in top_need]
    _ = cluster
    return []


def match_cached_attachment_strict(
    decl: dict,
    cache_files: list[tuple[Path, int, float]] | list[tuple[Path, int]] | list[Path],
    submit_time: str = "",
    exclude_paths: set[str] | None = None,
    now_ts: float | None = None,
) -> tuple[Path | None, str]:
    """严格缓存匹配：只有能唯一确认是同一个文件时才返回路径，否则绝不猜测。

    过滤条件：
    1. 规范化后的文件名一致（兼容重复下载的 xxx(1) 后缀）；
    2. 文件字节数落在页面显示大小反推出的精确区间内；
    3. 文件落盘时间在单据提交前 30 分钟 ~ 当前时间（允许 5 分钟时钟误差）之间；
    4. 若剩多个候选：只有它们真实字节 MD5 完全一致（同一份文件下了多次）才采用，否则判为歧义。

    返回 (文件路径 或 None, 原因说明)。
    """
    exclude_paths = exclude_paths or set()
    now_ts = now_ts if now_ts is not None else time.time()
    fname = Path(decl.get("name") or "").name
    if not fname:
        return None, "附件名为空"
    want_stem = _norm_attachment_stem(fname)
    ext = Path(fname).suffix.lower()
    # 截断判定：除了带省略号外，若去掉扩展名后极短（如被截断只剩尾巴「36).xlsx」「0819.pdf」）也按截断处理，
    # 避免把别的单据同尾缀文件（如 EB_财务...36).xlsx）当成同名原件错配给本单！
    is_short_tail = bool(re.fullmatch(r"\d{1,4}\)?", want_stem)) or (len(want_stem) <= 4 and want_stem.isdigit())
    is_trunc = ("…" in fname or "..." in fname or is_short_tail)
    if is_short_tail:
        # 仅保留后缀匹配：trunc_prefix 置空表示只按尾缀名后缀/扩展名+大小+时间匹配，不做前缀约束
        trunc_suffix = fname.lower()
        parts = ["", fname.lower()]
    # 若名称被省略号截断（形如 前缀…后缀 或 前缀… 或 …后缀），拆出前后缀用于包含匹配
    trunc_prefix, trunc_suffix = "", ""
    if is_trunc and not is_short_tail:
        parts = re.split(r"…|\.\.\.", fname)
        trunc_prefix = parts[0].strip().lower()
        trunc_suffix = (parts[-1].strip().lower() if len(parts) > 1 and parts[-1].strip() else "")
        # 若后缀部分恰好是扩展名（如 pdf/xlsx），则截断发生前扩展名也可能完整保留
        known_exts = {"pdf", "xls", "xlsx", "doc", "docx", "csv", "txt", "zip", "rar", "7z", "png", "jpg", "jpeg", "ppt", "pptx"}
        if trunc_suffix.lstrip(".") in known_exts:
            trunc_suffix = "." + trunc_suffix.lstrip(".")
        ext = ""  # 截断名不强制要求扩展名严格一致（扩展名可能在省略号后或被截掉）
    size_range = _size_byte_range(decl.get("size_text") or "")
    sub_ts = _parse_ts(submit_time)

    # 统一把缓存条目整理成 (path, size, mtime)
    entries: list[tuple[Path, int, float]] = []
    for item in cache_files:
        if isinstance(item, Path):
            try:
                st = item.stat()
            except OSError:
                continue
            entries.append((item, st.st_size, st.st_mtime))
        elif len(item) >= 3:
            p, sz, mt = item[0], item[1], item[2]
            entries.append((Path(p), int(sz), float(mt)))
        else:
            p, sz = item
            try:
                mt = Path(p).stat().st_mtime
            except OSError:
                continue
            entries.append((Path(p), int(sz), float(mt)))

    cands: list[tuple[Path, int]] = []
    for p, sz, mt in entries:
        key = str(p).lower()
        if key in exclude_paths or p.parent.name == "Temp":
            continue
        if is_trunc:
            cand_full = p.name.lower()
            if is_short_tail:
                # 短尾巴截断（如 36).xlsx）：候选文件名必须以完整片段（如 36).xlsx）结尾
                if not cand_full.endswith(fname.lower()):
                    continue
            else:
                if trunc_prefix and not cand_full.startswith(trunc_prefix):
                    continue
                if trunc_suffix and not cand_full.endswith(trunc_suffix):
                    continue
        else:
            if (ext and p.suffix.lower() != ext) or _norm_attachment_stem(p.name) != want_stem:
                continue
        if size_range and not (size_range[0] <= sz <= size_range[1]):
            continue
        if not size_range and sz <= 0:
            continue
        if sub_ts is not None and not (sub_ts - 1800 <= mt <= now_ts + 300):
            continue
        if mt > now_ts + 300:
            continue
        cands.append((p, sz))

    if not cands:
        return None, "本地缓存无严格匹配的原件"
    note_prefix = "截断名前后缀匹配+精确大小+时间窗口：" if is_trunc else ""
    # 去重（同一物理路径可能在扫描中出现多次）
    uniq = {str(p).lower(): p for p, _ in cands}
    if len(uniq) == 1:
        return next(iter(uniq.values())), note_prefix + "缓存唯一匹配（同名+精确大小+时间窗口）"

    # 多个候选：只有字节内容完全一致（MD5 相同）才视为同一个文件
    hashes = set()
    for p in list(uniq.values())[:10]:
        try:
            hashes.add(_file_md5(p))
        except OSError:
            pass
    if len(hashes) == 1 and len(hashes) > 0:
        newest = max(uniq.values(), key=lambda p: p.stat().st_mtime)
        return newest, "缓存多份副本字节完全一致（MD5 相同）"
    return None, f"本地缓存存在 {len(uniq)} 个同名大小相近但内容不同的候选，无法确认归属"


def _has_rect(r: list[int] | tuple[int, ...]) -> bool:
    return len(r) == 4 and (r[2] - r[0]) > 3 and (r[3] - r[1]) > 3


_ROLE_NAMES = (
    "直接部门负责人", "部门负责人", "上级审批人", "直属上级", "财务审批人",
    "审批人", "办理人", "抄送人", "发起人", "申请人", "提交人", "负责人", "审批节点",
)


def parse_flow_lines(lines: list[str]) -> list[dict]:
    """把企微「审批流程」下方的文本行解析为逐人时间线节点。

    兼容两种形态：
    - CEF UIA 分行：`审批人` / `·` / `审批中` / `康玉伟`
    - WebView2 OCR 行：`直接部门负责人·已同意` / `程欣 已同意·12/30 17:12` / `左婷`
    """
    groups: list[dict] = []
    cur: dict | None = None

    def ensure_group() -> dict:
        nonlocal cur
        if cur is None:
            cur = {"role": "审批节点", "header_status": "", "people": []}
            groups.append(cur)
        return cur

    started = False
    for raw in lines:
        s = re.sub(r"\s+", " ", str(raw or "").replace("•", "·")).strip()
        if not s:
            continue
        if not started:
            if s == "审批流程":
                started = True
            # 允许直接传流程区行列表（首行就是角色）
            elif not (s.startswith(tuple(_ROLE_NAMES))):
                continue
            else:
                started = True
        if s == "审批流程":
            continue
        if any(m in s for m in FLOW_END_MARKERS) or re.match(r"^备注\s*[（(]\d+[）)]$", s) or s in ("备注", "更多", "驳回", "添加备注...", "添加备注…", "请填写审批意见"):
            break
        if s in ("·", "或签", "会签", "查看详情"):
            if s in ("或签", "会签") and cur is not None and cur["header_status"] == "审批中":
                cur["mode"] = s
            continue

        # 1) 角色标题行：如「直接部门负责人·已同意」「审批人·审批中或签」或单独的「抄送人」
        role_m = re.match(r"^(" + "|".join(_ROLE_NAMES) + r")(?:\s*·\s*(.*))?$", s)
        if role_m and (role_m.group(2) is None or len(role_m.group(2)) <= 12):
            cur = {"role": role_m.group(1), "header_status": (role_m.group(2) or "").strip(), "mode": "", "people": []}
            cur["header_status"] = cur["header_status"].replace("或益", "或签")
            if cur["header_status"].endswith("或签"):
                cur["header_status"] = cur["header_status"][:-2]
                cur["mode"] = "或签"
            elif cur["header_status"].endswith("会签"):
                cur["header_status"] = cur["header_status"][:-2]
                cur["mode"] = "会签"
            groups.append(cur)
            continue

        g = ensure_group()
        # 2) 状态词行（可能带时间，如「已同意·12/30 17:12」或「已同意」）
        st_m = re.match(r"^(已同意|已通过|已驳回|已撤回|审批中|待审批|待办理|未开始|已办理|已抄送|已完成|同意)\s*(?:[·•]\s*(\d{1,4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?|\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}))?$", s)
        if st_m:
            st_val = st_m.group(1)
            tm_val = st_m.group(2) or ""
            if g["people"] and not g["people"][-1].get("acted_at") and tm_val:
                # 人名与状态分两行时，补到上一个人名下
                g["people"][-1]["status"] = st_val
                g["people"][-1]["acted_at"] = tm_val
            else:
                g["header_status"] = st_val
                if tm_val:
                    g["header_time"] = tm_val
            continue

        # 3) 「姓名 + 状态·时间」同一行（如「程欣 已同意·12/30 17:12」）
        mixed_m = re.match(r"^(.+?)\s+(已同意|已通过|已驳回|审批中|待审批|已办理|同意)(?:\s*[·•]\s*(\S.*))?$", s)
        if mixed_m:
            name_part = mixed_m.group(1).strip(" ·")
            if name_part and len(name_part) <= 24:
                g["people"].append({"name": name_part, "status": mixed_m.group(2), "acted_at": (mixed_m.group(3) or "").strip()})
                continue

        # 4) 纯人名（如「左婷」「七条渔贸易财务」「于龙」），过滤状态+时间残片
        if re.match(r"^\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}", s):
            if g["people"]:
                g["people"][-1]["acted_at"] = s
            continue
        name_clean = s.strip(" ·")
        if name_clean and name_clean not in ("或签", "会签") and len(name_clean) <= 30:
            g["people"].append({"name": name_clean, "status": "", "acted_at": ""})

    out: list[dict] = []
    for g in groups:
        role = g["role"]
        hst = g.get("header_status") or ""
        mode = g.get("mode") or ""
        if not hst and role == "抄送人":
            hst = "已抄送"
        elif not hst:
            hst = "待审批" if role not in ("发起人", "申请人", "提交人") else "已提交"
        people = g["people"]
        if not people:
            continue
        for p in people:
            st = p.get("status") or hst
            act = st + (f"（{mode}）" if mode and st == "审批中" else "")
            out.append({
                "node_name": role,
                "approver": p["name"],
                "action": act,
                "comment": "",
                "acted_at": p.get("acted_at") or "",
                "status": st,
            })
    return out


def parse_flow_from_text(text: str) -> list[dict]:
    """从整段 OCR 文本或 raw_form_text 中截取「审批流程」段落并解析。"""
    if not text or "审批流程" not in text:
        return []
    lines = str(text).splitlines()
    # 找最后一个「审批流程」（详情窗口底部的流程区，而不是上文描述）
    idxs = [i for i, l in enumerate(lines) if l.strip() == "审批流程"]
    if not idxs:
        # 尝试内联「审批流程：xxx」
        m = re.search(r"审批流程[：:](.+)", text)
        return []
    start = idxs[-1]
    return parse_flow_lines(lines[start:])


def merge_flow_line_chunks(chunks: list[list[str]]) -> list[str]:
    """按相邻屏重叠行合并「审批流程」文本行（先剥掉各屏底部页脚，防止页脚截断跨屏流程）。"""
    merged: list[str] = []
    for chunk in chunks:
        clean_chunk = []
        for l in chunk:
            t = str(l).strip()
            if any(m in t for m in FLOW_END_MARKERS) or t.startswith("三更多") or t in ("添加备注..", "添加备注...", "更多 ×回 √同意"):
                break
            clean_chunk.append(t)
        if not clean_chunk:
            continue
        if not merged:
            merged.extend(clean_chunk)
            continue
        # 跳过 merged 末尾与 clean_chunk 开头重叠的部分（允许最多 15 行重叠）
        max_k = min(len(merged), len(clean_chunk), 15)
        start_k = 0
        for k in range(max_k, 0, -1):
            if merged[-k:] == clean_chunk[:k]:
                start_k = k
                break
        if start_k == 0:
            # 退一步：OCR 错字导致整行不完全相等时，按「前 4 行内出现的锚点行」找衔接位置
            overlap_tail = merged[max(0, len(merged) - 8):]
            last_anchor = None
            for ci in range(min(8, len(clean_chunk))):
                cand = clean_chunk[ci]
                if len(cand) >= 2 and (cand in overlap_tail or any(cand[:4] == m[:4] for m in overlap_tail if len(m) >= 4)):
                    last_anchor = ci
            start_k = last_anchor + 1 if last_anchor is not None else 0
        merged.extend(clean_chunk[start_k:])
    return merged


def parse_windows_detail(nodes: list[dict], full_text: str = "") -> dict:
    """解析 CEF 渲染句柄的 UIA 文本节点列表（nodes 为 DOM 顺序，含 name/rect/ct）。"""
    texts: list[tuple[int, str, list[int]]] = []
    for idx, n in enumerate(nodes):
        nm = str(n.get("name") or "").strip()
        if nm and int(n.get("ct", 50020)) != 50006:
            texts.append((idx, nm, list(n.get("rect") or [])))

    header_row_nodes = [
        (nm, r) for _, nm, r in texts
        if _has_rect(r) and 34 <= r[1] <= 76 and 60 <= r[0] <= 340
        and not nm.startswith("大写") and not ATT_EXT_RE.search(nm) and len(nm) <= 24
    ]
    header_row_nodes.sort(key=lambda x: x[0])
    applicant = ""
    title = ""
    status = ""
    title_part_re = re.compile(r"^的(?:报销|费用|采购|付款|出差|申请)")
    best_pair = None
    for nm, r in header_row_nodes:
        if not re.fullmatch(r"[A-Za-z0-9\u4e00-\u9fa5·]{1,24}", nm):
            continue
        for sn, sr in header_row_nodes:
            if not title_part_re.match(sn) or len(sn) > 6:
                continue
            gap = sr[0] - r[2]
            if abs(sr[1] - r[1]) <= 6 and -6 <= gap <= 28:
                if best_pair is None or abs(gap) < abs(best_pair[0]):
                    best_pair = (gap, nm, sn, sr, r)
    if best_pair:
        _, nm, sn, sr, r = best_pair
        applicant = nm
        title = nm + sn
        for st_nm, st_r in header_row_nodes:
            if st_nm in STATUS_WORDS and abs(st_r[1] - r[1]) <= 6 and 0 <= st_r[0] - sr[2] <= 40:
                status = st_nm
                break
    if not title:
        title = "审批单"
    if not status:
        status = next((s for s in STATUS_WORDS if s in title), "") or "审批中"

    def value_for_label(label: str) -> str:
        lbls = [(nm, r) for _, nm, r in texts if nm == label and _has_rect(r)]
        for _, lr in lbls:
            cands = []
            for _, nm, r in texts:
                if not _has_rect(r) or nm in LABELS or nm.startswith("大写"):
                    continue
                cy = (r[1] + r[3]) / 2
                ly = (lr[1] + lr[3]) / 2
                if abs(cy - ly) <= 9 and r[0] >= lr[0] + 40 and r[0] <= lr[0] + 500:
                    cands.append((r[0], nm))
            if cands:
                cands.sort(key=lambda x: x[0])
                return cands[0][1].strip()
        for pos, (_, nm, _) in enumerate(texts):
            if nm == label:
                for _, nn, _ in texts[pos + 1 : pos + 8]:
                    if nn not in LABELS and nn not in STATUS_WORDS and nn not in FLOW_ROLES and nn != "·":
                        return nn
        return ""

    ext_id = value_for_label("审批编号") or value_for_label("审批单号") or value_for_label("单据编号")
    if not re.fullmatch(r"[A-Za-z0-9-]{4,40}", ext_id or ""):
        ext_id = ""
        for pos, (_, nm, _) in enumerate(texts):
            if nm in ("审批编号", "审批单号", "单据编号"):
                for _, nn, _ in texts[pos + 1 : pos + 6]:
                    if re.fullmatch(r"[0-9A-Za-z-]{6,40}", nn) and any(ch.isdigit() for ch in nn):
                        ext_id = nn
                        break
            if ext_id:
                break

    kv: dict[str, str] = {}
    for lbl in sorted(LABELS):
        v = ext_id if lbl == "审批编号" else value_for_label(lbl)
        if v and lbl not in kv:
            kv[lbl] = v
    if ext_id:
        kv["审批编号"] = ext_id

    amount = ""
    amount_from_summary = False
    for pos, (_, nm, _) in enumerate(texts):
        if nm == "总费用金额":
            for _, nn, _ in texts[pos + 1 : pos + 6]:
                m = re.search(r"([0-9][0-9,]*(?:\.\d+)?)", nn.replace("，", ","))
                if m and ("元" in nn or re.match(r"^[0-9,.]+$", nn)):
                    amount = m.group(1).replace(",", "")
                    amount_from_summary = True
                    break
            if amount:
                break
    if not amount:
        for key in ("总费用金额", "费用金额", "申请金额", "报销金额", "付款金额", "金额"):
            m = re.search(r"([0-9][0-9,]*(?:\.\d+)?)", kv.get(key, ""))
            if m:
                amount = m.group(1).replace(",", "")
                amount_from_summary = key == "总费用金额"
                break

    declared: list[dict] = []
    seen_names: set[str] = set()
    non_file_prefixes = ("发票明细", "电子票可", "直接上传", "附件（", "附件(", "审批流程")
    for i, (_, nm, _) in enumerate(texts):
        clean_nm = nm.strip()
        # 常规情况带扩展名；若出现省略号截断文本（… 或 ...），仅当紧跟大小标签（如 99.14KB）时才认定为附件名
        has_ellipsis = ("…" in clean_nm or "..." in clean_nm) and len(clean_nm) >= 6 and not clean_nm.startswith("添加备注")
        if (ATT_EXT_RE.search(clean_nm) or has_ellipsis) and clean_nm not in seen_names and not clean_nm.startswith("审批单详情截图"):
            size_text = ""
            for _, nn, _ in texts[i + 1 : i + 4]:
                if SIZE_TOKEN_RE.match(nn.replace(" ", "")) or SIZE_TOKEN_RE.match(nn):
                    size_text = nn.strip()
                    break
            if has_ellipsis and not ATT_EXT_RE.search(clean_nm) and not size_text:
                continue
            seen_names.add(clean_nm)
            declared.append({"name": clean_nm, "size_text": size_text})
            continue
        # WebView2 OCR 模式：一行里同时含文件名与大小（可能左侧粘有「附件（收款」等栏目名）
        for m_tok in OCR_ATT_TOKEN_RE.finditer(clean_nm):
            fname = m_tok.group(1).strip("（(【[]「")
            size_text = (m_tok.group(2) or "").strip()
            if not size_text:
                for _, nn, _ in texts[i + 1 : i + 3]:
                    if SIZE_TOKEN_RE.match(nn.replace(" ", "")):
                        size_text = nn.strip()
                        break
            # 排除表单标签本身被误吞（如标签后没有空格直接粘了文件名是允许的，仅排除非文件前缀粘连造成的脏串）
            if any(fname.startswith(p) and len(fname) > len(p) + 6 for p in non_file_prefixes):
                # 尝试从 fname 内部截取最后一个合法文件名片段
                sub_m = re.search(r"([\w\u4e00-\u9fa5()（）\-]+\.(?:pdf|xlsx?|docx?|zip|rar|png|jpe?g))$", fname, re.IGNORECASE)
                if sub_m:
                    fname = sub_m.group(1)
            if fname.startswith("审批单详情截图") or fname in seen_names or len(fname) < 5:
                continue
            seen_names.add(fname)
            declared.append({"name": fname, "size_text": size_text})

    flow: list[dict] = []
    flow_lines: list[str] = []
    in_flow = False
    for _, nm, _ in texts:
        raw_nm = str(nm).strip()
        if raw_nm == "审批流程":
            in_flow = True
            continue
        if in_flow:
            flow_lines.append(raw_nm)
    flow = parse_flow_lines(flow_lines)

    department = kv.get("所在部门") or kv.get("所属部门") or kv.get("部门", "")
    if not applicant:
        applicant = kv.get("申请人", "")
    if not applicant and title:
        m = re.match(r"^(.*?)(?:的报销|的费用|的采购|的付款|的出差|的申请)", title)
        if m and m.group(1).strip():
            applicant = m.group(1).strip()
    applicant = applicant or "未知申请人"

    combined_text = " ".join([title] + [f"{k} {v}" for k, v in kv.items()])
    # 类型判定只看单据标题、审批编号上方标题行、以及明确的表单标签（费用类型/报销类型/事由），
    # 避免「所在部门=采购订单组」「备注=采购付款」把普通付款单误判为采购申请。
    type_text = re.sub(r"\s+", "", f"{title} {kv.get('费用类型', '')} {kv.get('报销类型', '')} {kv.get('付款事由', '')}")
    compact = re.sub(r"\s+", "", f"{title} {kv.get('申请事由', '')} {kv.get('费用说明', '')}")
    if "付款申请" in type_text or ("付款金额" in kv and "费用金额" not in kv and "报销" not in title):
        approval_type = "付款申请"
    elif "采购申请" in type_text or "采购单" in type_text:
        approval_type = "采购申请"
    elif "采购" in type_text and "报销" not in title:
        approval_type = "采购申请"
    elif "出差申请" in compact or "差旅申请" in compact:
        approval_type = "出差申请"
    else:
        approval_type = "费用报销"

    submit_time = kv.get("提交时间") or kv.get("申请时间") or ""
    reason = next(
        (str(kv.get(k)).strip() for k in ("申请事由", "报销事由", "费用说明") if kv.get(k) and str(kv.get(k)).strip() not in ("无", "-")),
        kv.get("费用类型") or approval_type,
    )

    return {
        "external_approval_id": ext_id,
        "card_title": title,
        "applicant": applicant,
        "department": department,
        "amount": amount,
        "amount_from_summary": amount_from_summary,
        "approval_type": approval_type,
        "status": status,
        "submit_time": submit_time,
        "reason": reason,
        "kv": kv,
        "declared_attachments": declared,
        "declared_attachment_count": extract_declared_attachment_count(full_text, nodes),
        "flow": flow,
        "flow_lines": flow_lines,
        "full_text": full_text,
    }


def merge_parsed_snapshots(snaps: list[dict]) -> dict:
    """合并分段滚动各屏解析结果：顶部标题优先、汇总金额优先、附件并集、最长流程。"""
    if not snaps:
        return {}
    merged = dict(snaps[0])
    kv: dict[str, str] = {}
    declared: list[dict] = []
    seen_decl: set[str] = set()
    best_flow: list[dict] = []
    for p in snaps:
        for k, v in (p.get("kv") or {}).items():
            if v and (not kv.get(k) or k == "总费用金额"):
                kv[k] = v
        for d in p.get("declared_attachments", []):
            if d["name"] not in seen_decl:
                seen_decl.add(d["name"])
                declared.append(d)
        if len(p.get("flow") or []) > len(best_flow):
            best_flow = p["flow"]
    # 申请人/标题若顶部未抓到，用后续有效值补
    for p in snaps:
        if merged.get("applicant") in ("", "未知申请人") and p.get("applicant") not in ("", "未知申请人"):
            merged["applicant"] = p["applicant"]
        if merged.get("card_title") in ("", "审批单") and p.get("card_title") not in ("", "审批单"):
            merged["card_title"] = p["card_title"]
    merged["kv"] = kv
    merged["declared_attachments"] = declared
    # 声明附件总数：取各屏读到的最大值（附件栏展开后计数值不会减少）
    merged["declared_attachment_count"] = max(
        [int(p.get("declared_attachment_count") or 0) for p in snaps] or [0]
    )
    # 合并各屏「审批流程」行（处理跨屏重叠），比单纯取最长一屏更完整
    if any(p.get("flow_lines") for p in snaps):
        merged["flow"] = parse_flow_lines(["审批流程"] + merge_flow_line_chunks([p.get("flow_lines") or [] for p in snaps]))
    else:
        merged["flow"] = best_flow
    # 汇总金额优先
    for p in snaps:
        if p.get("amount") and p.get("amount_from_summary"):
            merged["amount"] = p["amount"]
            merged["amount_from_summary"] = True
            break
    return merged


EXT_ID_LABELS = ("审批编号", "审批单号", "单据编号")


def _looks_like_approval_detail(full_text: str, nodes: list[dict], ext_id: str) -> bool:
    """判断当前 UIA 页面是否是真实审批详情（而非“审批列表”/“审批提醒”页）。"""
    if not ext_id or not re.fullmatch(r"[A-Za-z0-9-]{6,40}", ext_id) or not any(ch.isdigit() for ch in ext_id):
        return False
    texts = " ".join(str(n.get("name") or "") for n in nodes) + " " + (full_text or "")
    # 列表页特征：含「全部审批」「我收到的」「我发起的」「搜索」等且无「审批编号」标签
    has_label = any(k in texts for k in ("审批编号", "审批单号", "单据编号", "申请编号"))
    if not has_label:
        return False
    if "待处理审批数" in texts and "提交时间" not in texts:
        return False
    return True


def extract_detail_status(nodes: list[dict]) -> str:
    """轻量读取详情页头部审批状态胶囊（如 审批中 / 已同意 / 已通过 / 已驳回 / 已撤回）。"""
    # 优先取顶部标题栏坐标区域（y 34~80）的状态文本
    for n in nodes:
        r = n.get("rect") or []
        nm = str(n.get("name") or "").strip()
        if nm in STATUS_WORDS and _has_rect(r) and 20 <= r[1] <= 90:
            return nm
    # 其次按 DOM 顺序：审批编号之前出现的第一个状态词
    for n in nodes:
        nm = str(n.get("name") or "").strip()
        if nm in EXT_ID_LABELS or "审批编号" in nm:
            break
        if nm in STATUS_WORDS:
            return nm
    # 再兜底全文匹配顶部状态词（排除「审批流程」下方的节点状态）
    return ""


def decide_scan_action(ext_id: str, status: str, existing_pending_ids: set[str], existing_all_ids: set[str], seen_batch_ids: set[str]) -> tuple[str, str]:
    """只抓「审批中」单据的增量扫描决策：
    返回 (action, reason)，action 取值：
    - 'capture'：新审批中单据，需要解析与下载附件；
    - 'sync_status'：库中已有单据，顺路更新其状态字段（不重复下载附件）；
    - 'stop'：遇到库中仍为「审批中」的已抓单据（或本次循环回绕），停止继续翻页；
    - 'skip'：已通过/驳回/撤回等非审批中单据，跳过并继续向更早翻页。
    """
    norm_st = (status or "审批中").strip()
    if norm_st in DONE_STATUSES:
        if ext_id in existing_all_ids:
            return "sync_status", f"单据 {ext_id} 当前状态为「{norm_st}」（已完成/结束），顺路更新库中状态"
        return "skip", f"单据 {ext_id} 状态为「{norm_st}」，非审批中，自动跳过"
    if norm_st != "审批中":
        # 未知状态按审批中处理或跳过？保守起见：非明确「审批中」不自动抓，跳过
        return "skip", f"单据 {ext_id} 状态为「{norm_st}」，非明确审批中，自动跳过"
    # 以下为审批中
    if ext_id in seen_batch_ids:
        return "stop", f"已遍历回到本次刚采集的审批中单据 {ext_id}，自动结束翻页"
    if ext_id in existing_pending_ids:
        return "stop", f"审批中单据 {ext_id} 此前已抓取过（仍在审批中），说明最新待审已采集完毕，结束翻页"
    if ext_id in existing_all_ids:
        # 库里有，但状态可能是旧的非审批中（例如后来又被重开/退回为审批中）-> 更新状态并按需要重抓
        return "sync_status", f"单据 {ext_id} 库中已有记录，顺路更新状态"
    return "capture", f"发现未抓取的「审批中」单据 {ext_id}"


def _mark_inactive_pending_in_db(db_path: Path, active_pending_ids: set[str]) -> int:
    """以官方「待处理」全集为准，把库中状态仍为「审批中」但已不在待处理集合里的单据更新为「已审批」。

    这样无需翻遍历史记录逐个查状态，即可在每次抓取后精确隐藏已同意/已驳回的旧单。
    返回更新的条数。
    """
    from sqlalchemy import select
    from persistence.db import Approval, get_session_factory, utc_now

    Session = get_session_factory(db_path)
    changed = 0
    with Session() as s:
        rows = list(s.scalars(select(Approval).where(Approval.source_app == "wecom_win_live", Approval.status == "审批中")).all())
        for ap in rows:
            if ap.external_approval_id not in active_pending_ids:
                ap.status = "已审批"
                ap.updated_at = utc_now()
                changed += 1
        if changed:
            s.commit()
    return changed


def update_approval_status_in_db(db_path: Path, ext_id: str, status: str) -> None:
    from sqlalchemy import select
    from persistence.db import Approval, get_session_factory, utc_now

    Session = get_session_factory(db_path)
    with Session() as s:
        for row in s.scalars(select(Approval).where(Approval.source_app == "wecom_win_live", Approval.external_approval_id == ext_id)).all():
            row.status = status
            row.updated_at = utc_now()
        s.commit()


def load_existing_pending_approval_ids(db_path: Path) -> set[str]:
    """返回库中当前状态仍为「审批中」的已抓审批编号集合。"""
    from sqlalchemy import select
    from persistence.db import Approval, get_session_factory

    Session = get_session_factory(db_path)
    with Session() as s:
        rows = s.scalars(
            select(Approval.external_approval_id).where(
                Approval.source_app == "wecom_win_live",
                Approval.status == "审批中",
            )
        ).all()
        return {str(r).strip() for r in rows if r}


def extract_approval_no(nodes: list[dict], full_text: str = "") -> str:
    """轻量读取详情页顶部审批编号（用于点开详情后先查重，不做分段滚屏解析）。"""
    parsed_id = parse_windows_detail(nodes, full_text)["external_approval_id"]
    if parsed_id:
        return parsed_id
    texts = [str(n.get("name") or "").strip() for n in nodes if str(n.get("name") or "").strip()]
    for i, t in enumerate(texts):
        if t.rstrip(":：") in EXT_ID_LABELS:
            for nxt in texts[i + 1 : i + 6]:
                m = re.fullmatch(r"([0-9A-Za-z-]{6,40})", nxt)
                if m and any(ch.isdigit() for ch in nxt):
                    return m.group(1)
    m = re.search(r"(?:审批编号|审批单号|单据编号)\s*[:：]?\s*([0-9A-Za-z-]{6,40})", full_text or "")
    return m.group(1) if m else ""


def load_existing_approval_ids(db_path: Path) -> set[str]:
    """查询本地库中已抓取入库的 Windows 审批编号（不区分核验结果状态，存在即视为已抓取）。"""
    from sqlalchemy import select
    from persistence.db import Approval, get_session_factory

    Session = get_session_factory(db_path)
    with Session() as s:
        rows = s.scalars(
            select(Approval.external_approval_id).where(Approval.source_app == "wecom_win_live")
        ).all()
        return {str(r).strip() for r in rows if r}


def build_catalog_entry(parsed: dict, biz_files: list[dict], screenshot_paths: list[str] | str, transcript_text: str) -> dict:
    ext_id = parsed["external_approval_id"]
    if isinstance(screenshot_paths, str):
        screenshot_paths = [screenshot_paths] if screenshot_paths else []
    kv = dict(parsed.get("kv") or {})
    declared_names = [d["name"] for d in parsed.get("declared_attachments", [])]
    cached_names = [b["name"] for b in biz_files]
    missing_names = [n for n in declared_names if n not in cached_names]

    fields = dict(kv)
    fields.update({
        "事由说明": parsed.get("reason") or parsed["approval_type"],
        "附件栏原始值": "、".join(declared_names) if declared_names else "无",
        "导入来源": "Windows 企业微信真实只读采集（悬停下载原件 + UIA 全文）",
    })
    if parsed.get("submit_time"):
        fields["提交时间"] = parsed["submit_time"]
    if missing_names:
        fields["未下载到原件的附件名"] = "、".join(missing_names)
    else:
        fields.pop("未下载到原件的附件名", None)

    raw_lines = [
        "来源：Windows 企业微信真实详情（只读采集）",
        f"单据标题：{parsed.get('card_title') or parsed['approval_type']}",
        f"单据类型：{parsed['approval_type']}｜审批状态：{parsed['status']}",
    ]
    for k, v in fields.items():
        raw_lines.append(f"{k}：{v}")
    if parsed.get("flow"):
        raw_lines.append("审批流程：" + "；".join(f"{f['node_name']} {f['approver']} {f['status']}" for f in parsed["flow"]))
    if parsed.get("full_text"):
        raw_lines.append("详情页原始文本：" + parsed["full_text"].strip())

    attachments = []
    for idx, bf in enumerate(biz_files):
        p = Path(bf["path"])
        attachments.append({
            "attachment_id": "winbiz_" + hashlib.md5(f"{ext_id}:{bf['name']}:{idx}".encode()).hexdigest()[:8],
            "name": bf["name"],
            "source_path": str(p),
            "size": p.stat().st_size,
        })
    for sidx, sp_str in enumerate(screenshot_paths):
        if sp_str and Path(sp_str).exists():
            sp = Path(sp_str)
            label = f"审批单详情截图{'' if len(screenshot_paths) == 1 else f'({sidx + 1})'}_{ext_id}.png"
            attachments.append({
                "attachment_id": "winshot_" + hashlib.md5(f"{ext_id}:{sidx}".encode()).hexdigest()[:8],
                "name": label,
                "source_path": str(sp),
                "size": sp.stat().st_size,
            })

    now = time.strftime("%Y-%m-%dT%H:%M:%S+08:00")
    return {
        "approval_id": ext_id,
        "approval_type": parsed["approval_type"],
        "applicant": parsed["applicant"],
        "department": parsed["department"],
        "amount": parsed["amount"] or "",
        "currency": "CNY",
        "status": parsed["status"],
        "created_at": parsed.get("submit_time") or now,
        "updated_at": now,
        "fields": fields,
        "flow": parsed["flow"],
        "raw_form_text": transcript_text or "\n".join(raw_lines),
        "attachments": attachments,
    }


# ---------------- 以下仅 Windows 运行时调用 ----------------


def _require_windows():
    if sys.platform != "win32":
        raise RuntimeError("Windows 实时采集仅支持在 Windows 系统运行")


def _user32():
    _require_windows()
    return ctypes.windll.user32


def has_login_window() -> bool:
    _require_windows()
    import win32gui

    found = []
    win32gui.EnumWindows(
        lambda h, a: (a.append(h) if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "WeChatLogin" else None) or True,
        found,
    )
    return bool(found)


def _post_click(hwnd: int, cx: int, cy: int):
    user32 = _user32()
    lp = ((int(cy) & 0xFFFF) << 16) | (int(cx) & 0xFFFF)
    user32.PostMessageW(hwnd, 0x0200, 0, lp)
    time.sleep(0.08)
    user32.PostMessageW(hwnd, 0x0201, 1, lp)
    time.sleep(0.07)
    user32.PostMessageW(hwnd, 0x0202, 0, lp)


def _post_click_screen_on_render(render_hwnd: int, screen_x: int, screen_y: int):
    pt = wintypes.POINT(int(screen_x), int(screen_y))
    _user32().ScreenToClient(render_hwnd, ctypes.byref(pt))
    _post_click(render_hwnd, pt.x, pt.y)


def _physical_click_screen(screen_x: int, screen_y: int):
    """临时借用鼠标光标做一次真实左键点击，点击后立即恢复用户原光标位置。

    用于企业微信新版 WebView2 内嵌页（无窗口渲染模式下不响应 PostMessage 鼠标消息）。
    """
    u32 = _user32()
    cur = wintypes.POINT()
    u32.GetCursorPos(ctypes.byref(cur))
    try:
        u32.SetCursorPos(int(screen_x), int(screen_y))
        time.sleep(0.12)
        u32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
        time.sleep(0.06)
        u32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP
    finally:
        time.sleep(0.05)
        u32.SetCursorPos(cur.x, cur.y)


def _smart_click_screen(screen_x: int, screen_y: int, render_hwnd: int | None = None, top_hwnd: int | None = None):
    """优先后台 PostMessage 点击；当目标页面为 WebView2（UIA 不可读）时走物理屏幕点击。"""
    import win32gui as _wg

    if render_hwnd and _uia_available_on_hwnd(render_hwnd):
        _post_click_screen_on_render(render_hwnd, screen_x, screen_y)
        return
    if top_hwnd and _wg.IsWindow(top_hwnd):
        try:
            _wg.SetForegroundWindow(top_hwnd)
            time.sleep(0.25)
        except Exception:
            pass
    _physical_click_screen(screen_x, screen_y)


def _uia_available_on_hwnd(hwnd: int) -> bool:
    """检查目标窗口的 UIA 树是否真实包含可读文本（WebView2 渲染下 UIA 通常为空）。"""
    import win32gui as _wg

    try:
        r = _wg.GetWindowRect(hwnd)
        _, nd = _read_detail_uia(hwnd, r[0], r[1], _no_fallback=True)
        return len(nd) >= 5
    except Exception:
        return False


def _print_window(hwnd: int):
    import win32gui
    import win32ui
    from PIL import Image

    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
    save_dc = mfc_dc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    try:
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bmp)
        ok = _user32().PrintWindow(hwnd, save_dc.GetSafeHdc(), 2)
        if not ok:
            raise RuntimeError("PrintWindow 截图失败")
        bmp_str = bmp.GetBitmapBits(True)
        im = Image.frombuffer("RGB", (bmp.GetInfo()["bmWidth"], bmp.GetInfo()["bmHeight"]), bmp_str, "raw", "BGRX", 0, 1)
        return im.copy()
    finally:
        save_dc.DeleteDC()
        mfc_dc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hwnd_dc)
        win32gui.DeleteObject(bmp.GetHandle())


def _grab_detail(dh: int):
    """详情窗口在前台无遮挡时的清晰原生截图。"""
    import win32gui
    from PIL import ImageGrab

    l, t, r, b = win32gui.GetWindowRect(dh)
    return ImageGrab.grab(bbox=(l, t, r, b), all_screens=True).convert("RGB")


def _bring_detail_front(dh: int):
    import win32gui

    if win32gui.IsIconic(dh):
        win32gui.ShowWindow(dh, 9)  # SW_RESTORE
        time.sleep(0.8)
    # HWND_TOP=0, SWP_NOMOVE|SWP_NOSIZE|SWP_SHOWWINDOW
    win32gui.SetWindowPos(dh, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
    try:
        win32gui.SetForegroundWindow(dh)
    except Exception:
        pass
    time.sleep(0.5)


def _find_windows_by_class(cls_name: str) -> list[int]:
    import win32gui

    out = []
    win32gui.EnumWindows(
        lambda h, a: (a.append(h) if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == cls_name else None) or True,
        out,
    )
    return out


def _find_popup_menu_item(label: str = "工作台") -> tuple[int, int] | None:
    """在企业微信「更多」弹出菜单（独立顶层 DuiMenuWnd）中按 OCR 找到菜单项并返回屏幕坐标。

    窗口缩小时左侧导航栏会把「工作台」收进「更多」弹层，该弹层不属于主窗口截图范围，
    必须枚举独立顶层窗口再 OCR。
    """
    import win32gui as _wg

    popups: list[int] = []
    _wg.EnumWindows(
        lambda h, a: (
            a.append(h)
            if _wg.IsWindowVisible(h) and _wg.GetClassName(h) in ("DuiMenuWnd", "DuiMenuWindow")
            else None
        )
        or True,
        popups,
    )
    for h in popups:
        try:
            r = _wg.GetWindowRect(h)
            if r[2] - r[0] > 600 or r[3] - r[1] > 600:
                continue
            im = _print_window(h)
            for (l, t, rr, bb, txt) in _ocr_lines_2x(im):
                if txt.strip() == label:
                    return r[0] + (l + rr) // 2, r[1] + (t + bb) // 2
        except Exception:
            continue
    return None


def _is_workbench_grid_text(text: str) -> bool:
    """判断 OCR 文本是否处于企业微信「工作台」宫格页（避免把聊天列表的「行业资讯」等误判为工作台）。"""
    t = text or ""
    return ("全部应用" in t) or ("选应用" in t)


def _approval_card_candidates(lines: list[tuple]) -> list[tuple[int, int, int, int]]:
    """从工作台宫格页 OCR 行中筛选「审批」应用卡片候选框（按匹配质量排序）。

    排除审批管理、审批编号、审批模板、聊天消息描述等长文本；
    允许 OCR 偶尔把左侧小图标字符混入标题（如「H审批」「E审批」）。
    """
    scored: list[tuple[int, int, int, tuple[int, int, int, int]]] = []
    for item in lines:
        if len(item) < 5:
            continue
        l, t, rr, bb, txt = item[:5]
        s = str(txt or "").strip().replace(" ", "")
        if l <= 65 or t <= 85 or not s:
            continue
        if any(k in s for k in ("管理", "编号", "模板", "详情", "流程", "单号", "已处理", "待处理", "我收到", "发起")):
            continue
        if s == "审批":
            score = 0
        elif s == "审批申请":
            score = 1
        elif len(s) <= 5 and "审批" in s and not s.startswith("审批"):
            # 形如 H审批 / E审批 的图标混入情况
            score = 2
        else:
            continue
        scored.append((score, t, l, (int(l), int(t), int(rr), int(bb))))
    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    return [box for _, _, _, box in scored]


def _wheel_at_screen_point(screen_x: int, screen_y: int, delta_units: int):
    """在指定屏幕坐标滚动滚轮，完成后恢复原光标位置。"""
    u32 = _user32()
    cur = wintypes.POINT()
    u32.GetCursorPos(ctypes.byref(cur))
    try:
        u32.SetCursorPos(int(screen_x), int(screen_y))
        time.sleep(0.1)
        _wheel(delta_units)
        time.sleep(0.05)
    finally:
        u32.SetCursorPos(cur.x, cur.y)


def _get_render_hwnd(dh: int) -> int | None:
    import win32gui

    rhs = []
    win32gui.EnumChildWindows(
        dh,
        lambda h, a: (a.append(h) if win32gui.GetClassName(h) == "Chrome_RenderWidgetHostHWND" else None) or True,
        rhs,
    )
    return rhs[0] if rhs else None


def _wheel(delta_units: int):
    """标准系统滚轮事件（delta_units 为 120 的倍数，正上负下）。"""
    _user32().mouse_event(0x0800, 0, 0, ctypes.c_ulong(int(delta_units) & 0xFFFFFFFF), 0)


def _wheel_step_at_neutral(dh: int, delta_units: int):
    """把物理光标放在详情左侧空白边距（非链接、非附件图标区）后滚一格。"""
    import win32gui

    dl, dt, dr, db = win32gui.GetWindowRect(dh)
    w, h = max(200, dr - dl), max(200, db - dt)
    _user32().SetCursorPos(dl + int(w * 0.06), dt + int(h * 0.4))
    time.sleep(0.06)
    _wheel(delta_units)


def _ui_cache_path() -> Path:
    return Path.cwd() / "data" / "ui_click_cache.json"


def _load_ui_cache() -> dict:
    try:
        p = _ui_cache_path()
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _save_ui_cache_entry(key: str, rx: float, ry: float):
    """持久化记录点击目标相对窗口左上角的比例坐标（窗口移动、改大小或 DPI 缩放均自适应）。"""
    try:
        p = _ui_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        cache = _load_ui_cache()
        cache[key] = {"rx": round(float(rx), 4), "ry": round(float(ry), 4), "updated_at": time.time()}
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _find_detail_next_btn_offset(dh: int, force_scan: bool = False) -> tuple[int, int]:
    """动态定位详情底部「>」翻下一页按钮相对窗口左上角的偏移（不写死像素，兼容任意窗口尺寸/DPI）。

    注意：首页时「<」常为灰色禁用（深阈值扫不到，只剩一个暗簇），「更多」文字块在右侧；
    不能盲目取簇列表第二个元素，否则会把「更多」当成「>」点错。
    """
    import win32gui

    l, t, r, b = win32gui.GetWindowRect(dh)
    w, h = max(320, r - l), max(240, b - t)
    try:
        im = _print_window(dh).convert("L")
        # 扫描左侧箭头区（x 在窗口宽度的 5%~27% 之间，避开右侧「更多」文字），按窄簇（箭头宽≤12px）识别
        y_band_top = max(0, h - int(round(h * 0.08)))
        y_band_bot = min(h - 1, h - int(round(h * 0.03)))
        x_start, x_end = max(12, int(w * 0.05)), min(w - 12, int(w * 0.27))
        active_xs: list[int] = []
        for x in range(x_start, x_end):
            cnt = sum(1 for yy in range(y_band_top, y_band_bot) if im.getpixel((x, yy)) < 215)
            if cnt >= 3:
                active_xs.append(x)
        clusters: list[list[int]] = []
        for x in active_xs:
            if not clusters or x - clusters[-1][-1] > 10:
                clusters.append([x])
            else:
                clusters[-1].append(x)
        narrow = [c for c in clusters if (c[-1] - c[0] + 1) <= 12]
        if len(narrow) >= 2:
            # 两个箭头簇都存在：第二簇（右侧那个）为「>」
            next_x = int(round((narrow[1][0] + narrow[1][-1]) / 2))
            cx0 = next_x
            ys = [yy for yy in range(y_band_top, y_band_bot) if im.getpixel((cx0, yy)) < 220]
            next_y = int(round(sum(ys) / len(ys))) if ys else (h - int(round(h * 0.047)))
            return next_x, next_y
        if len(narrow) == 1:
            cx = int(round((narrow[0][0] + narrow[0][-1]) / 2))
            if cx >= w * 0.15:
                # 只有一个暗箭头且偏右：它就是「>」（左侧「<」禁用变浅）
                ys = [yy for yy in range(y_band_top, y_band_bot) if im.getpixel((cx, yy)) < 220]
                next_y = int(round(sum(ys) / len(ys))) if ys else (h - int(round(h * 0.047)))
                return cx, next_y
            # 唯一的暗箭头是左侧「<」（说明已到最后一页），仍返回预期「>」位置让点击自然不生效结束
    except Exception:
        pass
    # 兜底：常见左排「>」位置比例约 0.17w（避免错误使用到「更多」的 0.28w）
    base_x = int(round(w * 0.17))
    base_y = h - int(round(h * 0.047))
    return base_x, base_y


def _ocr_lines_2x(image, ocr=None, tessdata_dir: str | None = None) -> list[tuple[int, int, int, int, str]]:
    """界面文字定位 OCR：统一使用本地 RapidOCR（无需 Tesseract），直接返回原图像素坐标。"""
    from ingestion.ocr import RapidOCRLocal

    return RapidOCRLocal.lines_from_image(image)


def _ocr_to_uia_like_nodes(image, offset_x: int = 0, offset_y: int = 0) -> tuple[str, list[dict]]:
    """把 RapidOCR 识别结果转换成与 _read_detail_uia 相同格式的 (full_text, nodes)。

    额外处理两点：
    - 将同一行中紧贴的「标签 + 值」（如 审批编号 2026xxx）拆成独立标签节点和值节点，便于 parse_windows_detail 配对；
    - 将「XX的报销申请 审批中」这类合并行拆分出独立的状态词节点。
    """
    ocr_lines = _ocr_lines_2x(image)
    nodes: list[dict] = []

    def add_node(txt: str, box: tuple[int, int, int, int]):
        t = txt.strip()
        if not t:
            return
        # 拆分「标签 + 值」同行的情况
        m_lbl = re.match(r"^(审批编号|审批单号|单据编号|提交时间|所在部门|付款事由|付款金额|付款日期|收款人全称|银行账号|开户行|费用金额|报销事由|报销类型|金额)\s*[:：]?\s*(.+)$", t)
        if m_lbl and len(m_lbl.group(2).strip()) > 0:
            lbl = m_lbl.group(1)
            val = m_lbl.group(2).strip()
            # 按比例估算标签与值的横向分界
            w_total = max(10, box[2] - box[0])
            ratio_l = max(0.25, min(0.6, len(lbl) / max(1, len(t))))
            mid_x = int(box[0] + w_total * ratio_l)
            nodes.append({"ct": 50020, "name": lbl, "rect": [box[0], box[1], mid_x - 4, box[3]]})
            nodes.append({"ct": 50020, "name": val, "rect": [mid_x, box[1], box[2], box[3]]})
            return
        # 拆分尾部状态词（如「李梦圆19128803356的付款申请单审批中」）
        for stw in STATUS_WORDS:
            if t.endswith(stw) and len(t) > len(stw) and any(k in t for k in ("报销", "付款", "申请", "采购", "出差")):
                main_part = t[: -len(stw)]
                w_total = max(10, box[2] - box[0])
                cut_x = int(box[0] + w_total * (len(main_part) / max(1, len(t))))
                # 进一步把「XXX的YY申请单」拆成「申请人」+「单据标题」，兼容 parse_windows_detail 的配对
                mt_title = re.match(r"^([\u4e00-\u9fa5A-Za-z0-9]{1,15})的(.{1,12}(?:申请|报销|审批).*)$", main_part)
                if mt_title:
                    who, what = mt_title.group(1), mt_title.group(2)
                    cut2 = int(box[0] + (cut_x - box[0]) * (len(who) / max(1, len(main_part))))
                    nodes.append({"ct": 50020, "name": who, "rect": [box[0], box[1], cut2 - 4, box[3]]})
                    # sn 需要以「的报销/的付款」开头才能匹配 title_part_re
                    nodes.append({"ct": 50020, "name": "的" + what, "rect": [cut2, box[1], cut_x - 4, box[3]]})
                else:
                    nodes.append({"ct": 50020, "name": main_part, "rect": [box[0], box[1], cut_x - 4, box[3]]})
                nodes.append({"ct": 50020, "name": stw, "rect": [cut_x, box[1], box[2], box[3]]})
                return
        nodes.append({"ct": 50020, "name": t, "rect": list(box)})

    for (l, t, r, b, txt) in ocr_lines:
        add_node(txt, (l + offset_x, t + offset_y, r + offset_x, b + offset_y))

    nodes.sort(key=lambda n: (round(n["rect"][1] / 8), n["rect"][0]))
    full_text = " ".join(n["name"] for n in nodes)
    return full_text, nodes


def _read_detail_uia(render_hwnd: int, detail_left: int, detail_top: int, _no_fallback: bool = False) -> tuple[str, list[dict]]:
    import win32gui as _wg

    from uiautomation.uiautomation import _AutomationClient

    inst = _AutomationClient.instance()
    uia = inst.IUIAutomation
    el = uia.ElementFromHandle(render_hwnd)
    full_text = ""
    tp_raw = el.GetCurrentPattern(10014)
    if tp_raw:
        from comtypes.gen.UIAutomationClient import IUIAutomationTextPattern

        full_text = tp_raw.QueryInterface(IUIAutomationTextPattern).DocumentRange.GetText(-1) or ""

    nodes: list[dict] = []
    try:
        els = el.FindAll(2, uia.CreateTrueCondition())
        count = els.Length if isinstance(els.Length, int) else len(els)
        for i in range(min(count, 1500)):
            e = els.GetElement(i)
            nm = (e.CurrentName or "").strip()
            if not nm:
                continue
            r = e.CurrentBoundingRectangle
            nodes.append({
                "ct": e.CurrentControlType,
                "name": nm,
                "rect": [int(r.left - detail_left), int(r.top - detail_top), int(r.right - detail_left), int(r.bottom - detail_top)],
            })
    except Exception:
        pass
    if len(nodes) >= 3:
        return full_text, nodes
    if _no_fallback:
        return full_text, nodes

    # WebView2 渲染兜底：用 PrintWindow 截图 + RapidOCR 读取（detail_left/top 对应的窗口左上角）
    try:
        target_hwnd = render_hwnd
        if detail_left and detail_top:
            # 找到包含 detail_left, detail_top 的顶层窗口（用于整窗截图并截取对应区域）
            owner = _wg.GetAncestor(render_hwnd, 2)
            if owner:
                target_hwnd = owner
        im = _print_window(target_hwnd)
        wl, wt, wr, wb = _wg.GetWindowRect(target_hwnd)
        # 渲染句柄相对窗口左上角的偏移
        rr = _wg.GetWindowRect(render_hwnd)
        ox = rr[0] - wl if target_hwnd != render_hwnd else 0
        oy = rr[1] - wt if target_hwnd != render_hwnd else 0
        # 裁剪出渲染句柄对应的区域（避免截到标题栏按钮）
        crop_w = max(50, rr[2] - rr[0])
        crop_h = max(50, rr[3] - rr[1])
        sub_im = im.crop((max(0, ox), max(0, oy), min(im.width, max(0, ox) + crop_w), min(im.height, max(0, oy) + crop_h)))
        # 使 OCR 节点的坐标系与 detail_left/top 保持一致（即 [0,0] 对应窗口左上角）
        ft_o, nd_o = _ocr_to_uia_like_nodes(sub_im, offset_x=(wl - detail_left) + max(0, ox), offset_y=(wt - detail_top) + max(0, oy))
        return ft_o, nd_o
    except Exception:
        return full_text, nodes


def _visible_anchor_y(nodes: list[dict]) -> tuple | None:
    """可见文本节点的位置签名（用于判断是否已滚动到顶/到底）。"""
    vis = sorted(
        (n["name"], int(round(n["rect"][1] / 10)))
        for n in nodes
        if _has_rect(n["rect"]) and 30 < n["rect"][1] < 580
    )
    return tuple(vis) if vis else None


def _scroll_detail_to_top(dh: int, guard, max_steps: int = 14):
    """小步向上滚动回顶部（每次滚 2 格，直到顶部字段锚点 y 稳定且不再上移）。"""
    import win32gui as _wg

    if not dh or not _wg.IsWindow(dh):
        return
    last_sig = None
    still = 0
    for _ in range(max_steps):
        guard()
        if not _wg.IsWindow(dh):
            return
        rh = _get_render_hwnd(dh)
        try:
            dl, dt, _, _ = _wg.GetWindowRect(dh)
        except Exception:
            return
        _, nodes = _read_detail_uia(rh, dl, dt) if rh else ("", [])
        lbl_y = next((n["rect"][1] for n in nodes if n["name"] in ("审批编号", "审批单号", "单据编号") and _has_rect(n["rect"])), None)
        if lbl_y is not None and 95 <= lbl_y <= 160:
            return
        sig = _visible_anchor_y(nodes)
        still = still + 1 if sig == last_sig else 0
        if still >= 2 and lbl_y is not None:
            return
        last_sig = sig
        _wheel_step_at_neutral(dh, +360)
        time.sleep(0.35)
    time.sleep(0.2)


def _capture_stepwise_screens(dh: int, guard, shots_dir: Path, ext_id_hint: str, on_snapshot, max_screens: int = 4) -> list[str]:
    """从顶部开始每次小滚约 1.5 格（-180）逐屏截图与读取，直到滚不动或页面编号切换为止。"""
    import win32gui

    screens: list[str] = []
    last_sig = None
    same_count = 0
    for idx in range(max_screens):
        guard()
        if not win32gui.IsWindow(dh):
            break
        rh = _get_render_hwnd(dh)
        try:
            dl, dt, _, _ = win32gui.GetWindowRect(dh)
        except Exception:
            break
        full_text, nodes = _read_detail_uia(rh, dl, dt) if rh else ("", [])
        # 防串单保护：本屏审批编号若与目标不一致（例如详情被外部操作切换到了下一单），立即停止本次截图
        cur_id = extract_approval_no(nodes, full_text)
        if cur_id and cur_id != ext_id_hint:
            break
        sig = _visible_anchor_y(nodes)
        if idx > 0 and sig is not None and sig == last_sig:
            same_count += 1
            if same_count >= 1:
                break
        else:
            same_count = 0
        last_sig = sig

        on_snapshot(full_text, nodes)
        # 用 PrintWindow 按句柄直接截取该详情窗口本身，避免被其他重叠详情窗/遮挡窗口污染截图
        im = _print_window(dh)
        sp = shots_dir / f"{ext_id_hint}_part_{idx + 1:02d}.png"
        im.save(sp)
        screens.append(str(sp))

        # 按需停止下滚：拿到金额与附件栏且屏幕已见「审批流程 / 请填写审批意见」，说明核心信息已采全
        compact_txt = (full_text or "").replace("\n", "")
        has_amt = any(k in compact_txt for k in ("费用金额", "付款金额", "总费用金额", "申请金额", "报销金额", "金额")) and any(ch.isdigit() for ch in compact_txt)
        has_att_label = any(k in compact_txt for k in ("附件", "费用凭证"))
        if has_amt and has_att_label and ("审批流程" in compact_txt or "请填写审批意见" in compact_txt):
            break
        if has_amt and has_att_label and idx >= 1:
            break

        # 小步向下滚动，缩短停顿（由 1.1s 降至 0.55s）
        _wheel_step_at_neutral(dh, -200)
        time.sleep(0.55)
    return screens


def _dismiss_stray_preview_if_any(dh: int, guard) -> None:
    """只安全清理残留的系统「另存为 / 保存」#32770 对话框，不碰其他应用或预览窗口（保护桌面状态）。"""
    try:
        import win32gui

        u32 = _user32()
        dlgs = []
        win32gui.EnumWindows(
            lambda h, a: (a.append(h) if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770" else None) or True,
            dlgs,
        )
        for dlg in dlgs:
            title = win32gui.GetWindowText(dlg) or ""
            if "另存" in title or "Save As" in title or title in ("保存", "Save"):
                kids = []
                win32gui.EnumChildWindows(dlg, lambda k, a: a.append((k, win32gui.GetClassName(k), win32gui.GetWindowText(k))) or True, kids)
                for k, cls, txt in kids:
                    if cls == "Button" and any(b in (txt or "") for b in ("取消", "Cancel")):
                        u32.PostMessageW(k, 0x00F5, 0, 0)
                        break
    except Exception:
        pass


def _find_download_icon_rect(dh: int, rh: int, cy: int, row_rect: list[int]) -> tuple[int, int, int, int] | None:
    """光标已在附件行悬停（且全程未移开）时，识别该行右侧出现的「下载」向下箭头按钮。

    企微附件行悬停后右侧常见 3 个图标：眼睛(预览) · 向下箭头(下载) · 立方体(收藏/详情)。
    必须选中向下箭头（3 个时固定是中间那个），绝不能误点最右立方体或最左预览。
    """
    from uiautomation.uiautomation import _AutomationClient

    icons = []
    try:
        uia = _AutomationClient.instance().IUIAutomation
        el = uia.ElementFromHandle(rh)
        els = el.FindAll(2, uia.CreateTrueCondition())
        for i in range(min(els.Length if isinstance(els.Length, int) else len(els), 2000)):
            e = els.GetElement(i)
            if e.CurrentControlType != 50006:  # ImageControl
                continue
            r = e.CurrentBoundingRectangle
            dl, dt, _, _ = __import__("win32gui").GetWindowRect(dh)
            rel = [int(r.left - dl), int(r.top - dt), int(r.right - dl), int(r.bottom - dt)]
            w, h = rel[2] - rel[0], rel[3] - rel[1]
            win_width = max(400, (r.right - r.left) and (__import__("win32gui").GetWindowRect(dh)[2] - __import__("win32gui").GetWindowRect(dh)[0]) or 680)
            if 10 <= w <= 28 and 10 <= h <= 28 and abs((rel[1] + rel[3]) / 2 - cy) <= 18 and rel[0] > int(win_width * 0.45):
                icons.append(tuple(rel))
    except Exception:
        icons = []
    # 去重并按横坐标排序
    uniq_icons = {}
    for r in icons:
        uniq_icons[(r[0] // 6, r[1] // 6)] = r
    icons = sorted(uniq_icons.values(), key=lambda x: x[0])

    if not icons:
        # WebView2 模式 UIA 无 ImageControl 节点：在行右侧区域按暗色像素簇识别图标位置
        try:
            im = _print_window(dh).convert("L")
            w_img, _ = im.size
            y1, y2 = max(0, cy - 13), min(im.height - 1, cy + 13)
            # 只扫描窗口右侧图标按钮专属带（w-230 ~ w-58），排除左侧文件名后面的「xx KB / MB」大小文字
            scan_left = max(100, w_img - 230)
            scan_right = max(scan_left + 20, w_img - 58)
            best_cols = []
            for x in range(scan_left, min(w_img - 5, scan_right)):
                dark = sum(1 for yy in range(y1, y2) if im.getpixel((x, yy)) < 185)
                if dark >= 2:
                    best_cols.append(x)
            if best_cols:
                clusters: list[list[int]] = []
                for x in best_cols:
                    if not clusters or x - clusters[-1][-1] > 10:
                        clusters.append([x])
                    else:
                        clusters[-1].append(x)
                # 过滤掉过窄的噪点列，并合并相邻间距过近的碎片
                clusters = [c for c in clusters if len(c) >= 2 or (c[-1] - c[0]) >= 1]
                if len(clusters) >= 3:
                    # 下载箭头固定在倒数第 2 个位置（右起：最右是收藏/立方体，倒数第二是下载，更左是预览）
                    chosen = clusters[-2]
                elif len(clusters) == 2:
                    # 2 个图标（预览 + 下载 或 下载 + 收藏）：用向下箭头的「竖线居中、左右对称横杆」特征识别
                    chosen = _pick_download_cluster_by_shape(im, clusters, cy)
                else:
                    chosen = clusters[0]
                cx = (chosen[0] + chosen[-1]) / 2
                return (int(cx - 9), cy - 10, int(cx + 9), cy + 10)
        except Exception:
            pass
        return None

    if len(icons) >= 3:
        # UIA 下 3 个图标按左中右排序，中间的即下载箭头
        return icons[1]
    if len(icons) == 2:
        # UIA 下 2 个图标：用模板匹配优先，失败时若图标间距适中选靠右（下载一般在预览右侧）
        try:
            im = _grab_detail(dh)
            tmpl = _template_image()
            best = _best_template_icon(im, tmpl, icons)
            if best is not None:
                return best
        except Exception:
            pass
        return icons[1]
    return icons[0]


def _pick_download_cluster_by_shape(im, clusters: list[list[int]], cy: int) -> list[int]:
    """2 个图标时按「向下箭头有居中竖杆 + 横向底杆」的几何特征挑选下载图标。"""
    best_c = clusters[-1]
    best_score = -1e9
    for c in clusters:
        x0, x1 = max(0, c[0] - 3), c[-1] + 4
        cx = int(round((x0 + x1) / 2))
        center_dark = sum(1 for yy in range(cy - 7, cy + 7) if im.getpixel((cx, yy)) < 190)
        width_px = x1 - x0
        score = center_dark * 3 + min(width_px, 18)
        if score > best_score:
            best_score = score
            best_c = c
    return best_c


def _best_template_icon(im, tmpl, icons):
    t_bytes = tmpl.tobytes()

    def score(ic):
        c = im.crop(ic).convert("RGB")
        if c.size != tmpl.size:
            c = c.resize(tmpl.size)
        b_bytes = c.tobytes()
        n = min(len(t_bytes), len(b_bytes))
        return sum(abs(t_bytes[i] - b_bytes[i]) for i in range(0, n, 3)) / max(1, n // 3)

    scored = [(score(ic), ic) for ic in icons]
    scored.sort(key=lambda kv: kv[0])
    # 模板匹配分数差距太小时交给位置规则
    if scored[0][0] < scored[-1][0] * 0.88 or scored[0][0] < 180:
        return scored[0][1]
    return None


def _bring_attachment_to_safe_band(dh: int, decl_name: str, guard, lo: int = 115, hi: int = 495, max_steps: int = 18):
    """小步滚动附件行到不被底部输入框遮挡的安全区，返回 (nodes, row_rect, rh)。"""
    import win32gui

    last_cy = None
    stall = 0
    for _ in range(max_steps):
        guard()
        rh = _get_render_hwnd(dh)
        if not rh:
            return [], None, None
        dl, dt, _, _ = win32gui.GetWindowRect(dh)
        _, nodes = _read_detail_uia(rh, dl, dt)
        # 模糊匹配附件行文字：兼容 OCR 同行粘了大小、文件名被截断等情形（排除审批单详情截图等留档名）
        stem_key = Path(decl_name).stem.replace(" ", "")
        norm_decl = decl_name.replace(" ", "")
        rows = []
        for n in nodes:
            nm = (n["name"] or "").replace(" ", "")
            if not nm or not _has_rect(n["rect"]):
                continue
            if nm == norm_decl or norm_decl in nm:
                rows.append(n["rect"])
            elif len(stem_key) >= 8 and stem_key[:10] in nm and any(ext in nm.lower() for ext in ('.pdf', '.xls', '.doc', '.jpg', '.png')):
                rows.append(n["rect"])
        if rows:
            r = sorted(rows, key=lambda x: abs((x[1] + x[3]) / 2 - 300))[0]
            cy = (r[1] + r[3]) / 2
            if lo <= cy <= hi:
                return nodes, r, rh
            cy_key = round(cy)
            stall = stall + 1 if cy_key == last_cy else 0
            last_cy = cy_key
            if stall >= 2:
                return nodes, r, rh
            # 行太靠下 -> 向上滚一点点（负 delta）；行太靠上 -> 向下滚一点点
            delta = -120 if cy > hi else +120
            _wheel_step_at_neutral(dh, delta)
            time.sleep(0.85)
        else:
            _wheel_step_at_neutral(dh, -120)
            time.sleep(0.85)
    rh = _get_render_hwnd(dh)
    dl, dt, _, _ = win32gui.GetWindowRect(dh)
    _, nodes = _read_detail_uia(rh, dl, dt) if rh else ("", [])
    return nodes, None, rh


def _find_saved_target_file(target_path: Path) -> Path | None:
    """查找另存对话框实际落盘的文件（兼容 Windows 自动补扩展名导致 xxx.xlsX 存成 xxx.xlsX.xlsx 的情况）。"""
    try:
        if target_path.exists() and target_path.stat().st_size > 0:
            return target_path
        # 兼容系统自动追加扩展名：查找目录下文件名以 target_path.name 开头且多一段扩展名的文件
        parent = target_path.parent
        if parent.is_dir():
            cands = [f for f in parent.glob(target_path.name + ".*") if f.is_file() and f.stat().st_size > 0]
            if len(cands) == 1:
                return cands[0]
    except OSError:
        pass
    return None


def _save_via_dialog(target_path: Path, timeout_sec: float = 20.0) -> bool:
    """处理系统「另存为」对话框（绝对路径写文件名框 + 点保存），直存到项目目录，自动处理错误弹窗与取消清理。"""
    import win32gui

    user32 = _user32()
    target_path = target_path.resolve()  # 必须绝对路径，否则另存对话框在「文档」目录下找不到相对路径子目录
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.exists():
        try:
            target_path.unlink()  # 仅清理我们自己上次同名下载的文件
        except OSError:
            pass

    handled: dict[int, float] = {}
    start = time.time()
    while time.time() - start < timeout_sec:
        time.sleep(0.5)
        dlgs = []
        win32gui.EnumWindows(
            lambda h, a: (a.append(h) if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770" else None) or True,
            dlgs,
        )
        for dlg in dlgs:
            title = win32gui.GetWindowText(dlg)
            kids = []
            win32gui.EnumChildWindows(dlg, lambda k, a: a.append((k, win32gui.GetClassName(k), win32gui.GetWindowText(k))) or True, kids)
            # 1) 处理「路径不存在 / 错误 / 确认覆盖」等提示弹窗：自动点「确定」或「是」，避免卡死后续所有下载
            if title in ("另存为", "Save As") or not title:
                # 主另存窗口（下面单独处理）
                pass
            else:
                has_ok = next((k for k, cls, txt in kids if cls == "Button" and txt.replace("&", "") in ("确定", "OK", "关闭", "Close")), None)
                has_yes = next((k for k, cls, txt in kids if cls == "Button" and ("是" in txt or "Yes" in txt)), None)
                if (has_ok or has_yes) and len(kids) < 20:
                    if dlg in handled and time.time() - handled[dlg] < 2.0:
                        continue
                    btn = has_yes if ("确认" in title or "Overwrite" in title or "替换" in title) and has_yes else (has_ok or has_yes)
                    user32.PostMessageW(btn, 0x00F5, 0, 0)
                    handled[dlg] = time.time()
                    continue

            if "另存" in title or "Save" in title:
                # 每个对话框在 2 秒内只尝试点一次保存，避免重入导致写两遍
                if dlg in handled and time.time() - handled[dlg] < 2.5:
                    continue
                # 选择最下方的 Edit 控件作为「文件名」输入框（上方搜索框 y 较小，文件名框在底部）
                edits = []
                save_btn = None
                cancel_btn = None
                for k, cls, txt in kids:
                    if cls == "Edit":
                        r = win32gui.GetWindowRect(k)
                        edits.append((r[1], r[2] - r[0], k))
                    if cls == "Button" and ("保存" in txt or "Save" in txt):
                        save_btn = k
                    if cls == "Button" and ("取消" in txt or "Cancel" in txt):
                        cancel_btn = k
                edits.sort(reverse=True)
                edit_hwnd = edits[0][2] if edits else None
                if edit_hwnd:
                    abs_str = str(target_path)
                    user32.SetForegroundWindow(dlg)
                    user32.SendMessageW(edit_hwnd, 0x000C, 0, abs_str)  # WM_SETTEXT
                    time.sleep(0.25)
                    if save_btn:
                        user32.PostMessageW(save_btn, 0x00F5, 0, 0)
                    else:
                        user32.PostMessageW(dlg, 0x0111, 1, 0)
                    handled[dlg] = time.time()

        real_fp = _find_saved_target_file(target_path)
        if real_fp is not None:
            s1 = real_fp.stat().st_size
            time.sleep(0.8)
            s2 = real_fp.stat().st_size
            rem = []
            win32gui.EnumWindows(
                lambda h, a: (a.append(h) if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770" and "另存" in win32gui.GetWindowText(h) else None) or True,
                rem,
            )
            # 文件大小稳定且另存窗口已关闭（或已不在可见列表）即认为成功
            if s1 == s2 and s2 > 0 and not any(h not in handled for h in rem):
                if real_fp != target_path:
                    try:
                        os.replace(real_fp, target_path)
                    except OSError:
                        pass
                return True

    # 超时兜底：另存窗口在超时时已把文件写入完成，只要文件大小稳定即视为成功
    real_fp = _find_saved_target_file(target_path)
    if real_fp is not None:
        try:
            s1 = real_fp.stat().st_size
            time.sleep(1.0)
            s2 = real_fp.stat().st_size
            if s1 == s2 and s2 > 0:
                if real_fp != target_path:
                    try:
                        os.replace(real_fp, target_path)
                    except OSError:
                        return True
                return True
        except OSError:
            pass

    # 超时安全清理：先关掉错误提示弹窗，再点「取消」关闭另存对话框，确保不残留任何弹窗
    dlgs = []
    win32gui.EnumWindows(
        lambda h, a: (a.append(h) if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770" else None) or True,
        dlgs,
    )
    for dlg in dlgs:
        kids = []
        win32gui.EnumChildWindows(dlg, lambda k, a: a.append((k, win32gui.GetClassName(k), win32gui.GetWindowText(k))) or True, kids)
        for btn_label in (("取消", "Cancel"), ("确定", "OK")):
            for k, cls, txt in kids:
                if cls == "Button" and any(b in txt for b in btn_label):
                    user32.PostMessageW(k, 0x00F5, 0, 0)
                    time.sleep(0.2)
                    break
        if win32gui.IsWindow(dlg):
            user32.PostMessageW(dlg, 0x0010, 0, 0)
    return False


def _build_cache_index() -> dict[str, list[tuple[Path, int]]]:
    """索引企业微信本地文件缓存（含完整大小与落盘时间，供严格缓存匹配优先使用）。"""
    index: dict[str, list[tuple[Path, int]]] = {}
    users_root = Path("C:/Users")
    if not users_root.is_dir():
        return index
    for user_dir in users_root.iterdir():
        wx_dir = user_dir / "Documents" / "WXWork"
        if not wx_dir.is_dir():
            continue
        try:
            for uin_dir in wx_dir.iterdir():
                cache_file = uin_dir / "Cache" / "File"
                if not cache_file.is_dir():
                    continue
                for month_dir in cache_file.iterdir():
                    if not month_dir.is_dir():
                        continue
                    try:
                        for f in month_dir.iterdir():
                            # Temp 目录是下载过程中的临时文件，不纳入缓存原件
                            if not f.is_file() or month_dir.name.lower() == "temp":
                                continue
                            st = f.stat()
                            if st.st_size > 0:
                                index.setdefault(f.name.lower(), []).append((f, st.st_size, st.st_mtime))
                    except PermissionError:
                        continue
        except PermissionError:
            continue
    return index


def _match_cached_original(decl: dict, cache_index: dict[str, list[tuple[Path, int]]], dest_dir: Path) -> dict | None:
    fname = Path(decl["name"]).name
    cands = cache_index.get(fname.lower(), [])
    if not cands:
        return None
    approx = _size_to_bytes(decl.get("size_text", ""))
    chosen = None
    if approx and approx > 0:
        close = [(p, sz) for p, sz in cands if abs(sz - approx) <= max(4096, approx * 0.08)]
        if close:
            chosen = max(close, key=lambda x: x[0].stat().st_mtime)
    if chosen is None and len(cands) == 1 and cands[0][1] > 0:
        chosen = cands[0]
    if chosen is None:
        return None
    src, _ = chosen
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dst = dest_dir / fname
        shutil.copyfile(src, dst)
        return {"name": fname, "path": str(dst)}
    except Exception:
        return None


def _save_status(job_dir: Path, st: dict):
    st["updated_at"] = time.time()
    # 加进程内锁 + 重试退避，避免与前端轮询读取 status.json 或心跳写入冲突导致 os.replace 报 WinError 5
    lock = getattr(_save_status, "_lock", None)
    if lock is None:
        import threading as _th
        lock = _th.Lock()
        _save_status._lock = lock
    payload = json.dumps(st, ensure_ascii=False, indent=2)
    with lock:
        for attempt in range(8):
            tmp = job_dir / f"status.{os.getpid()}.{attempt % 2}.tmp"
            try:
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, job_dir / "status.json")
                return
            except PermissionError:
                time.sleep(0.08 * (attempt + 1))
            except Exception:
                time.sleep(0.05)
        # 最终兜底直接覆盖写
        try:
            (job_dir / "status.json").write_text(payload, encoding="utf-8")
        except Exception:
            pass


class _FetchJournal:
    """把一次「点击抓取」的完整执行过程持久化到 task_runs + system_events。

    所有数据库操作都静默兜底，绝不能因为记录日志失败而中断企业微信只读采集。
    """

    def __init__(self, db_path: Path, run_id: str, job_id: str, max_cards: int, trigger: str = "manual_fetch"):
        from persistence.db import get_session_factory

        self.db_path = db_path
        self.run_id = run_id
        self.job_id = job_id
        self.max_cards = max_cards
        self.trigger = trigger or "manual_fetch"
        self.Session = get_session_factory(db_path)
        self.last_msg = ""
        self.summary = {
            "execution_kind": "fetch",
            "job_id": job_id,
            "max_cards": max_cards,
            "official_pending_total": 0,
            "seen_pending_count": 0,
            "new_collected": 0,
            "skipped_non_pending": 0,
            "synced_status_count": 0,
            "inactive_marked": 0,
            "outcome": "running",
            "result_note": "",
        }

    def start(self):
        from persistence.db import SystemEvent, TaskRun, utc_now

        now = utc_now()
        with self.Session() as s:
            run = s.get(TaskRun, self.run_id)
            if not run:
                run = TaskRun(run_id=self.run_id, started_at=now, status="RUNNING")
                s.add(run)
            run.started_at = run.started_at or now
            run.ended_at = ""
            run.trigger = self.trigger
            run.status = "RUNNING"
            run.source_adapter = "wecom_win_live"
            run.error_message = ""
            run.summary_json = json.dumps(self.summary, ensure_ascii=False)
            s.add(SystemEvent(
                event_id="ev_" + hashlib.md5(f"{self.run_id}:{now}:start".encode()).hexdigest()[:16],
                run_id=self.run_id, level="INFO", event_type="FETCH_START",
                message=f"点击「开始抓取」启动真实只读采集（本次最多新采 {self.max_cards} 张）", created_at=now,
            ))
            s.commit()

    def log(self, msg: str, level: str = "INFO"):
        from persistence.db import SystemEvent, utc_now

        text = (msg or "").strip()
        if not text or text == self.last_msg:
            return
        self.last_msg = text
        with self.Session() as s:
            s.add(SystemEvent(
                event_id="ev_" + uuid.uuid4().hex[:16],
                run_id=self.run_id, level=level, event_type="FETCH_PROGRESS",
                message=text, created_at=utc_now(),
            ))
            s.commit()

    def update_stats(self, **kw):
        from persistence.db import TaskRun

        self.summary.update(kw)
        with self.Session() as s:
            run = s.get(TaskRun, self.run_id)
            if run:
                merged = json.loads(run.summary_json or "{}")
                merged.update(self.summary)
                run.summary_json = json.dumps(merged, ensure_ascii=False)
                s.commit()

    def finish(self, run_status: str, message: str, outcome: str, level: str = "INFO", is_error: bool = False, extra_stats: dict | None = None):
        from persistence.db import SystemEvent, TaskRun, utc_now

        if extra_stats:
            self.summary.update(extra_stats)
        self.summary.update({"outcome": outcome, "result_note": message})
        now = utc_now()
        with self.Session() as s:
            run = s.get(TaskRun, self.run_id)
            if run:
                merged = json.loads(run.summary_json or "{}")
                merged.update(self.summary)
                run.summary_json = json.dumps(merged, ensure_ascii=False)
                run.status = run_status
                run.ended_at = now
                run.error_message = message[:500] if is_error else ""
            s.add(SystemEvent(
                event_id="ev_" + uuid.uuid4().hex[:16],
                run_id=self.run_id, level=level,
                event_type="FETCH_FAIL" if is_error else "FETCH_DONE",
                message=message, created_at=now,
            ))
            s.commit()

    def safe_start(self):
        try:
            self.start()
        except Exception:
            pass

    def safe_log(self, msg: str, level: str = "INFO"):
        try:
            self.log(msg, level)
        except Exception:
            pass

    def safe_stats(self, **kw):
        try:
            self.update_stats(**kw)
        except Exception:
            pass

    def safe_finish(self, *args, **kwargs):
        try:
            self.finish(*args, **kwargs)
        except Exception:
            pass


def _client_origin_offset(hwnd: int) -> tuple[int, int]:
    import win32gui

    l, t, _, _ = win32gui.GetWindowRect(hwnd)
    pt = wintypes.POINT(0, 0)
    _user32().ClientToScreen(hwnd, ctypes.byref(pt))
    return pt.x - l, pt.y - t


def _download_declared_attachments(
    dh: int, decls: list[dict], ext_id: str, job_dir: Path, cache_index: dict, guard, heartbeat, submit_time: str = ""
) -> tuple[list[dict], dict[str, str]]:
    """缓存严格命中优先（不碰鼠标），拿不准时才悬停走官方下载按钮，并全程恢复原光标位置。"""
    import win32gui

    user32 = _user32()
    dl_files: list[dict] = []
    notes: dict[str, str] = {}
    if not decls:
        return dl_files, notes

    # 整理成 (path, size, mtime) 列表供严格匹配使用
    flat_cache: list[tuple[Path, int, float]] = []
    for entries in cache_index.values():
        for item in entries:
            if len(item) >= 3:
                flat_cache.append((Path(item[0]), int(item[1]), float(item[2])))
            else:
                p, sz = Path(item[0]), int(item[1])
                try:
                    flat_cache.append((p, sz, p.stat().st_mtime))
                except OSError:
                    pass

    cur_saved = wintypes.POINT(0, 0)
    user32.GetCursorPos(ctypes.byref(cur_saved))
    exclude_paths: set[str] = set()
    brought_front = False

    used_names: set[str] = set()
    consecutive_failures = 0
    try:
        for idx, decl in enumerate(decls):
            guard()
            # 连续 3 个附件下载失败时熔断本轮下载（仍保留表单字段与截图入库，避免在异常窗口上空耗十几分钟）
            if consecutive_failures >= 3:
                notes[decl["name"]] = "连续多个附件下载失败，已熔断剩余附件下载，仅保留表单与截图"
                continue
            safe_name = Path(decl["name"]).name or f"att_{idx + 1}"
            base_stem, ext = os.path.splitext(safe_name)
            candidate = safe_name
            n = 2
            while candidate.lower() in used_names:
                candidate = f"{base_stem}_{n}{ext}"
                n += 1
            used_names.add(candidate.lower())

            target_file = job_dir / "downloads" / ext_id / candidate
            got_path = None

            # 1) 优先严格缓存匹配：命中即直接复制，完全不碰鼠标和下载弹窗
            cached_p, reason = match_cached_attachment_strict(
                decl, flat_cache, submit_time=submit_time, exclude_paths=exclude_paths
            )
            if cached_p is not None:
                target_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(cached_p, target_file)
                exclude_paths.add(str(cached_p).lower())
                dl_files.append({"name": safe_name, "path": str(target_file)})
                notes[decl["name"]] = reason
                heartbeat(f"附件 {idx + 1}/{len(decls)} 从本地缓存精确匹配原件（未操作鼠标）：{safe_name}")
                continue

            # 2) 缓存拿不准/没有：短暂借光标悬停走该单据自己的官方下载按钮，用完立刻恢复光标
            notes[decl["name"]] = reason + "，改用详情页下载按钮获取"
            try:
                if not brought_front:
                    _bring_detail_front(dh)
                    _scroll_detail_to_top(dh, guard)
                    brought_front = True
                dl, dt, _, _ = win32gui.GetWindowRect(dh)
                _, r, rh = _bring_attachment_to_safe_band(dh, decl["name"], guard)
                if r and rh:
                    cy = int(round((r[1] + r[3]) / 2))
                    row_x = min(max(int(r[0]) + 60, 210), 420)
                    icon_rect = None
                    clicked = False
                    # 光标一旦悬停到附件行上就保持不动，直到点击完成后再恢复（悬停按钮依赖光标停留）
                    user32.SetCursorPos(dl + row_x, dt + cy)
                    time.sleep(1.2)
                    for attempt in range(2):
                        guard()
                        icon_rect = _find_download_icon_rect(dh, rh, cy, r)
                        if icon_rect:
                            break
                        # 未找到图标时光标仍在行内，换个位置再悬停等 1 秒
                        user32.SetCursorPos(dl + row_x + (attempt + 1) * 24, dt + cy)
                        time.sleep(1.0)
                    if icon_rect:
                        icx = (icon_rect[0] + icon_rect[2]) // 2
                        icy = (icon_rect[1] + icon_rect[3]) // 2
                        heartbeat(f"悬停识别到下载图标，点击下载附件 {idx + 1}/{len(decls)}：{safe_name}")
                        # 真实物理点击：光标先移到图标坐标保持悬停，再按下抬起左键，确保企微识别为点击悬停按钮
                        user32.SetCursorPos(dl + icx, dt + icy)
                        time.sleep(0.35)
                        user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFT DOWN
                        time.sleep(0.08)
                        user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFT UP
                        time.sleep(0.4)
                        # 光标先停在当前位置直到另存窗口弹出（避免点击后图标消失导致误判），_save_via_dialog 结束后由 finally 恢复光标
                        if _save_via_dialog(target_file, timeout_sec=20.0):
                            got_path = target_file
                            consecutive_failures = 0
                            exclude_paths.add(str(target_file).lower())
                        else:
                            notes[decl["name"]] = notes[decl["name"]] + "；点击下载图标后未在限定时间内完成另存"
                            # 企微点下载后常先把文件静默下载到本地缓存（耗时数秒至十余秒），另存窗口未及时弹出时，从缓存取回。
                            time.sleep(3.0)
                            retry_cache = _build_cache_index()
                            fresh_flat = []
                            for entries in retry_cache.values():
                                for item in entries:
                                    fresh_flat.append((item[0], item[1], item[2]) if len(item) >= 3 else (item[0], item[1]))
                            cp, creason = match_cached_attachment_strict(
                                decl, fresh_flat, submit_time=submit_time, exclude_paths=exclude_paths
                            )
                            if cp and Path(cp).is_file() and Path(cp).stat().st_size > 0:
                                target_file.parent.mkdir(parents=True, exist_ok=True)
                                shutil.copyfile(cp, target_file)
                                got_path = target_file
                                exclude_paths.add(str(cp).lower())
                                notes[decl["name"]] = "点击下载后文件已进入本地缓存，已从缓存取回（" + creason + "）"
                                heartbeat(f"另存未完成但已从本地缓存取回原件：{safe_name}")
                        # 若误打开了文件预览窗口/详情窗口（未出现另存），尝试按 Esc / 关闭误开窗口恢复界面
                        _dismiss_stray_preview_if_any(dh, guard)
                    else:
                        notes[decl["name"]] = notes[decl["name"]] + "；悬停后未识别到下载按钮"
            except Exception as ex:
                notes[decl["name"]] = notes[decl["name"]] + f"；下载异常：{str(ex)[:80]}"
            finally:
                # 每个附件处理完再恢复用户原光标
                user32.SetCursorPos(cur_saved.x, cur_saved.y)

            if got_path and Path(got_path).exists() and Path(got_path).stat().st_size > 0:
                dl_files.append({"name": safe_name, "path": str(got_path)})
                consecutive_failures = 0
            elif decl["name"] not in notes or "熔断" not in notes.get(decl["name"], ""):
                if not got_path:
                    consecutive_failures += 1
            heartbeat(f"附件 {idx + 1}/{len(decls)} 处理完成：{'已获取原件' if got_path else '未获取原件'}（{safe_name}）")
    finally:
        user32.SetCursorPos(cur_saved.x, cur_saved.y)
    return dl_files, notes


_PREWARM_Q = None
_PREWARM_DONE = None
_LIVE_INGEST_CV = None
_LIVE_INGEST_PQ = None  # 小顶堆：(附件总字节数, 入队序号, entry)，小单优先解析出金额，大单不堵小单
_LIVE_INGEST_SEQ = 0
_LIVE_INGEST_STOP = False


def _live_ingest_dispatcher(cfg: dict, run_id: str, trigger: str):
    global _LIVE_INGEST_CV, _LIVE_INGEST_PQ, _LIVE_INGEST_STOP
    import heapq

    while True:
        with _LIVE_INGEST_CV:
            while (not _LIVE_INGEST_PQ) and (not _LIVE_INGEST_STOP):
                _LIVE_INGEST_CV.wait(timeout=0.5)
            if (not _LIVE_INGEST_PQ) and _LIVE_INGEST_STOP:
                return
            _, _, entry = heapq.heappop(_LIVE_INGEST_PQ)
        ext_id = entry["approval_id"]
        try:
            _ingest_entry_now(cfg, entry, run_id, trigger)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            print(f"[边抓边入库异常 {ext_id}] {exc}", flush=True)


def _ingest_entry_now(cfg: dict, entry: dict, run_id: str, trigger: str):
    """边抓边入库：抓完一单附件落盘立即在后台解析并执行规则核验，使代码金额提前弹出。

    注意：只使用本地已落盘的 catalog（MockWeComAdapter 回放），不操作企业微信窗口；
    同一主 run_id 幂等（已 AUDIT_DONE 的单后续合并核验会自动跳过重复解析）。
    """
    from orchestration.runner import BatchRunner
    ext_id = entry["approval_id"]
    c1 = {ext_id: entry}
    r1 = BatchRunner(cfg, c1, source_app="wecom_win_live")
    # 清理本单旧派生行（与整批清理逻辑一致）
    from sqlalchemy import delete, select
    from persistence.db import (
        Approval, ApprovalField, ApprovalFlow, Attachment, AuditEvidence, AuditResult,
        ExtractedDocument, ExtractedField, FileNode, InvoiceNumber, ReviewHistory, TaskStep,
    )

    with r1.Session() as s:
        pks = list(s.scalars(select(Approval.id).where(Approval.source_app == "wecom_win_live", Approval.external_approval_id == ext_id)).all())
        if pks:
            result_ids = list(s.scalars(select(AuditResult.id).where(AuditResult.approval_id.in_(pks))).all())
            if result_ids:
                s.execute(delete(AuditEvidence).where(AuditEvidence.audit_result_id.in_(result_ids)))
            s.execute(delete(AuditResult).where(AuditResult.approval_id.in_(pks)))
            s.execute(delete(ReviewHistory).where(ReviewHistory.approval_id.in_(pks)))
            s.execute(delete(ExtractedField).where(ExtractedField.approval_id.in_(pks)))
            s.execute(delete(InvoiceNumber).where(InvoiceNumber.approval_id.in_(pks)))
            s.execute(delete(ExtractedDocument).where(ExtractedDocument.approval_id.in_(pks)))
            s.execute(delete(FileNode).where(FileNode.approval_id.in_(pks)))
            s.execute(delete(Attachment).where(Attachment.approval_id.in_(pks)))
            s.execute(delete(ApprovalField).where(ApprovalField.approval_id.in_(pks)))
            s.execute(delete(ApprovalFlow).where(ApprovalFlow.approval_id.in_(pks)))
            s.execute(delete(Approval).where(Approval.id.in_(pks)))
        from orchestration.runner import _uuid_id as _mk_pk
        this_pk = _mk_pk("app", f"wecom_win_live:{ext_id}")
        s.execute(delete(TaskStep).where(TaskStep.run_id == run_id, TaskStep.approval_id.in_(list(pks) + [this_pk])))
        s.commit()
    r1.run(run_id=run_id, trigger=trigger if trigger != "manual_fetch" else "win_live_readonly", inject_transient_fault=False)


def _prewarm_worker():
    """后台预解析守护线程：边抓边把已下载附件的图片用本地 GPU/CPU OCR 写入哈希缓存（不写业务库）。"""
    import queue as _q, zipfile
    from core.config import load_config
    from ingestion.ocr import HybridOCR

    cfg = load_config()
    ocr = HybridOCR(cfg)
    while True:
        item = _PREWARM_Q.get()
        if item is None:
            _PREWARM_DONE.set()
            return
        try:
            files = item.get("files", [])
            media_dirs = {}
            pdfs_to_render = []
            for fp_str in files:
                p = Path(fp_str)
                if not p.is_file():
                    continue
                if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".tiff"):
                    try:
                        ocr.recognize(str(p))
                    except Exception:
                        pass
                elif p.suffix.lower() == ".pdf":
                    pdfs_to_render.append(str(p))
                elif p.suffix.lower() in (".docx", ".xlsx"):
                    mdir = p.parent / (p.stem + "_media")
                    media_dirs[str(mdir)] = True
                    with zipfile.ZipFile(str(p)) as zf:
                        for nm in zf.namelist():
                            if (nm.startswith("word/media/") or nm.startswith("xl/media/")) and not nm.endswith("/"):
                                out = mdir / Path(nm).name
                                mdir.mkdir(parents=True, exist_ok=True)
                                if not out.exists():
                                    out.write_bytes(zf.read(nm))
            # 统一并行预热所有内嵌图缓存（利用 pipeline 的多实例哈希预热机制，自动去重）
            for d_str in media_dirs:
                d = Path(d_str)
                imgs = [p for p in d.iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".tiff")]
                if imgs:
                    _prewarm_images_batch(ocr, imgs)
            if pdfs_to_render:
                try:
                    from audit.pdf_vision import render_many_pdfs_for_vision

                    render_many_pdfs_for_vision(pdfs_to_render, cfg, workers=3)
                except Exception:
                    pass
        except Exception as exc:
            print(f"[预解析缓存跳过] {exc}", flush=True)


def _prewarm_images_batch(ocr, imgs):
    # GPU 下单实例串行极快；CPU 下走 pipeline 的多 worker 并行预热
    if getattr(ocr, "use_gpu", False):
        for p in imgs:
            ocr.recognize(str(p))
    else:
        class _N:
            def __init__(self, p):
                self.storage_path = str(p)
        from ingestion.pipeline import IngestionPipeline
        pipe = IngestionPipeline.__new__(IngestionPipeline)
        pipe.ocr = ocr
        pipe.dirs = {"root": Path(ocr.cfg["app"]["data_dir"])}
        pipe.cfg = ocr.cfg
        pipe._parallel_prewarm_ocr([_N(p) for p in imgs])


def _enqueue_live_prewarm(entry: dict, job_dir: Path):
    global _PREWARM_Q, _PREWARM_DONE
    import queue, threading
    files = []
    for a in entry.get("attachments") or []:
        name = a.get("name") or ""
        if name.startswith("审批单详情截图"):
            continue  # 窗口截图不参与识别，跳过以省时间
        sp = a.get("source_path") or ""
        if sp:
            p = Path(sp)
            if not p.is_absolute():
                p = (Path.cwd() / p).resolve()
            if p.is_file():
                files.append(str(p))
    if not files:
        return
    if _PREWARM_Q is None:
        _PREWARM_Q = queue.Queue()
        _PREWARM_DONE = threading.Event()
        t = threading.Thread(target=_prewarm_worker, daemon=True, name="live-prewarm-ocr")
        t.start()
    _PREWARM_Q.put({"files": files})


def _click_in_main_bg_or_fg(main_hwnd: int, rel_x: int, rel_y: int) -> str:
    """点击主窗口内相对坐标（相对窗口左上角）。

    优先使用后台 PostMessage 鼠标消息发送到主窗口的 Chrome_RenderWidgetHostHWND：
    - 不激活窗口到前台、不移动鼠标光标，因此即使用户正在全屏游戏或其他窗口操作中也能准确点击（不被遮挡拦截）；
    - 返回 "bg" 表示后台点击已发送；若后台未找到渲染句柄则回退前台物理点击并返回 "fg"。
    """
    import win32gui as _wg

    ml, mt, _, _ = _wg.GetWindowRect(main_hwnd)
    sx, sy = ml + int(rel_x), mt + int(rel_y)
    rhs = []
    try:
        _wg.EnumChildWindows(main_hwnd, lambda c, a: (a.append(c) if _wg.GetClassName(c) == "Chrome_RenderWidgetHostHWND" else None) or True, rhs)
        # 挑尺寸最大的可见渲染句柄（审批页主渲染区）
        rhs = [h for h in rhs if _wg.GetWindowRect(h)[2] - _wg.GetWindowRect(h)[0] >= 300]
        rhs.sort(key=lambda h: (_wg.GetWindowRect(h)[2] - _wg.GetWindowRect(h)[0]) * (_wg.GetWindowRect(h)[3] - _wg.GetWindowRect(h)[1]), reverse=True)
    except Exception:
        rhs = []
    if rhs:
        _post_click_screen_on_render(rhs[0], sx, sy)
        return "bg"
    try:
        _wg.SetForegroundWindow(main_hwnd)
        time.sleep(0.2)
    except Exception:
        pass
    _physical_click_screen(sx, sy)
    return "fg"


def _is_processed_menu_selected(main_hwnd: int, ocr, tess_dir: str) -> tuple[bool, str]:
    """校验左侧菜单「已处理」是否已被选中（高亮背景判断）。

    企微左侧菜单选中项有一条蓝色圆角背景块，RGB 蓝色通道明显高于红/绿通道（如 B-R > 12）。
    对比「待处理」行与「已处理」行的中心背景色：谁偏蓝说明谁处于选中态。
    返回 (是否选中已处理, 诊断说明)。
    """
    try:
        im = _print_window(main_hwnd).convert("RGB")
        lines = _ocr_lines_2x(im, ocr, tess_dir)
        pend_y = None
        done_y = None
        pend_x = None
        done_x = None
        for (l, t, rr, bb, txt) in lines:
            s = txt.strip().replace(" ", "")
            if l < 170 and s.startswith("待处理") and len(s) <= 8 and 80 < t < 500:
                pend_x, pend_y = l, (t + bb) // 2
            if l < 170 and s.startswith("已处理") and not s.startswith("已提交") and len(s) <= 8 and 80 < t < 500:
                done_x, done_y = l, (t + bb) // 2
        if done_y is None:
            return False, "OCR 未识别到左侧「已处理」菜单"
        # 取文字左侧空白背景（避开黑色文字笔画），即行按钮背景色
        def _row_bg(y: int) -> tuple[int, int, int]:
            xs = [x for x in range(max(60, done_x - 20), min(205, done_x + 5), 2)] if done_x else list(range(72, 95, 2))
            samples = []
            for x in xs:
                for dy in (-14, 14):
                    try:
                        samples.append(im.getpixel((min(x, im.width - 1), max(0, min(y + dy, im.height - 1)))))
                    except Exception:
                        pass
            if not samples:
                return (255, 255, 255)
            samples.sort()
            return samples[len(samples) // 2]

        bg_done = _row_bg(done_y)
        bg_pend = _row_bg(pend_y) if pend_y is not None else (248, 249, 251)
        # 选中态：B - R >= 10（蓝色高亮底，如 (228, 238, 254)）
        done_sel = (bg_done[2] - bg_done[0]) >= 10
        pend_sel = (bg_pend[2] - bg_pend[0]) >= 10
        return (done_sel and not pend_sel), f"已处理背景RGB={bg_done}(B-R={bg_done[2]-bg_done[0]}), 待处理背景RGB={bg_pend}"
    except Exception as exc:
        return False, f"高亮检测异常：{exc}"


def _switch_to_processed_menu(main_hwnd: int, ocr, tess_dir: str, guard, heartbeat) -> bool:
    """在审批应用内把左侧菜单切到「已处理」，并验证高亮生效后才返回 True。

    注意：使用屏幕绝对坐标点击（不用局部函数 _click_main_rel），并在每次点击后验证切换成功，避免点错列表后抓错单。
    """
    for attempt in range(3):
        guard()
        ok_sel, diag = _is_processed_menu_selected(main_hwnd, ocr, tess_dir)
        if ok_sel:
            heartbeat("已确认当前处于「已处理」列表，开始抓取历史已处理单据…")
            return True

        click_pos = None
        # 1) 优先原生 UIA 找左侧「已处理」文本控件（宽度小于 150px，避免误抓整个页面容器 Document）
        try:
            from uiautomation import uiautomation as uia
            import win32gui as _wg

            rhs = []
            _wg.EnumChildWindows(main_hwnd, lambda c, a: (a.append(c) if _wg.GetClassName(c) == "Chrome_RenderWidgetHostHWND" else None) or True, rhs)
            for rh in rhs:
                if not click_pos:
                    root = uia.ControlFromHandle(rh)
                    found = []

                    def _walk(c, depth=0):
                        if depth > 9:
                            return
                        try:
                            nm = (c.Name or "").strip()
                            ct = c.ControlTypeName
                            r = c.BoundingRectangle
                            # 排除整个文档/面板大容器（宽度 > 150），只认宽度为菜单文字宽的独立 Text 控件
                            if nm == "已处理" and ct in ("TextControl", "MenuItemControl", "ButtonControl") and 10 < (r.right - r.left) < 150 and (r.bottom - r.top) < 50:
                                found.append(((r.left + r.right) // 2, (r.top + r.bottom) // 2))
                            for ch in c.GetChildren():
                                _walk(ch, depth + 1)
                        except Exception:
                            pass

                    _walk(root)
                    if found:
                        # 转换成相对主窗口左上角的偏移
                        ml, mt, _, _ = _wg.GetWindowRect(main_hwnd)
                        cx_abs, cy_abs = found[0]
                        click_pos = (cx_abs - ml, cy_abs - mt)
                        heartbeat(f"UIA 定位「已处理」菜单位于窗口内 ({click_pos[0]}, {click_pos[1]})…")
                        break
        except Exception:
            pass

        # 2) OCR 兜底：直接拿相对主窗口坐标的屏幕像素点，调 _click_screen_abs_in_main（不再调用未定义的 _click_main_rel）
        if click_pos is None:
            im = _print_window(main_hwnd)
            lines = _ocr_lines_2x(im, ocr, tess_dir)
            hits = []
            for (l, t, rr, bb, txt) in lines:
                s = txt.strip().replace(" ", "")
                if l < 165 and s.startswith("已处理") and not s.startswith("已提交") and len(s) <= 7 and 80 < t < 500:
                    hits.append((l, t, rr, bb))
            if hits:
                l, t, rr, bb = sorted(hits, key=lambda x: x[1])[0]
                click_pos = (int((l + min(rr, l + 60)) // 2), int((t + bb) // 2))
            else:
                # 没找到「已处理」，可能还没进审批应用 -> 先点「待处理」或「我收到的」进入审批应用
                pend_hit = next(
                    ((l, t, rr, bb) for (l, t, rr, bb, txt) in lines if l < 165 and txt.strip().startswith("待处理") and 80 < t < 500),
                    None,
                )
                if pend_hit:
                    l, t, rr, bb = pend_hit
                    click_pos = (l + 22, (t + bb) // 2)
                    heartbeat("尚未进入审批菜单，先点击「待处理」进入审批应用后再切到「已处理」…")
                else:
                    heartbeat("未识别到左侧「已处理」菜单，尝试重试定位…")
                    time.sleep(1.5)
                    continue

        heartbeat(f"点击切换到「已处理」菜单（第 {attempt + 1} 次尝试）…")
        _click_in_main_bg_or_fg(main_hwnd, click_pos[0], click_pos[1])
        time.sleep(2.0)

    ok_sel, diag = _is_processed_menu_selected(main_hwnd, ocr, tess_dir)
    if ok_sel:
        heartbeat("已确认当前处于「已处理」列表，开始抓取历史已处理单据…")
        return True
    heartbeat(f"⚠ 切换到「已处理」列表未生效（{diag}），为防抓错待处理单已停止")
    return False


def run_collect(job_dir: Path, job_id: str, max_cards: int = 10, interval_sec: float = 2.4, run_id: str = "", trigger: str = "manual_fetch", scope: str = "pending_only") -> dict:
    _require_windows()
    import win32gui

    import comtypes
    from core.config import load_config
    from ingestion.ocr import RapidOCRLocal
    from orchestration.runner import BatchRunner

    comtypes.CoInitialize()
    job_dir.mkdir(parents=True, exist_ok=True)
    max_cards = max(1, min(int(max_cards), 20))
    run_id = run_id or ("run_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6])
    st = {
        "job_id": job_id,
        "running": True,
        "done": False,
        "ok": False,
        "stage": "INIT",
        "message": "正在准备只读采集环境…",
        "processed": 0,
        "total": max_cards,
        "count": 0,
        "run_id": run_id,
        "started_at": time.time(),
    }
    _save_status(job_dir, st)
    journal: _FetchJournal | None = None

    detail_hwnds_to_close: set[int] = set()
    catalog: dict[str, dict] = {}
    old_cursor = wintypes.POINT(0, 0)
    _user32().GetCursorPos(ctypes.byref(old_cursor))

    def guard():
        if has_login_window():
            raise RuntimeError("检测到企业微信登录/安全验证窗口，采集已自动停止（未点击任何确认按钮）。请手动完成验证后再试。")

    def heartbeat(msg: str):
        st["message"] = msg
        _save_status(job_dir, st)
        if journal is not None:
            journal.safe_log(msg)

    try:
        guard()
        heartbeat("正在定位企业微信主窗口…")
        mains = _find_windows_by_class("WeWorkWindow")
        if not mains:
            hidden_mains: list[int] = []
            win32gui.EnumWindows(
                lambda h, a: (a.append(h) if win32gui.GetClassName(h) == "WeWorkWindow" else None) or True,
                hidden_mains,
            )
            for hm in hidden_mains:
                _user32().ShowWindow(hm, 4)
                time.sleep(1.0)
                if win32gui.IsWindowVisible(hm):
                    mains.append(hm)
            if not mains and hidden_mains:
                mains = hidden_mains
        if not mains:
            raise RuntimeError("未找到已登录的企业微信主窗口，请先登录企业微信并保持主窗口存在。")
        main_hwnd = mains[0]
        if not win32gui.IsWindowVisible(main_hwnd) or win32gui.IsIconic(main_hwnd) or win32gui.GetWindowRect(main_hwnd)[0] < -10000:
            _user32().ShowWindow(main_hwnd, 5)
            time.sleep(1.0)
            _user32().ShowWindow(main_hwnd, 4)  # SW_SHOWNOACTIVATE：恢复但不抢焦点
            win32gui.SetWindowPos(main_hwnd, 0, 100, 100, 0, 0, 0x0001 | 0x0010)  # 移回屏幕内可见区域
            time.sleep(2.5)

        for dh in _find_windows_by_class("ApprovalCefBrowserWindow"):
            _user32().PostMessageW(dh, 0x0010, 0, 0)
        time.sleep(1.0)

        cfg = load_config()
        db_path = Path(cfg["app"]["data_dir"]) / "database" / "auditor.db"
        journal = _FetchJournal(db_path, run_id, job_id, max_cards, trigger=trigger)
        journal.safe_start()
        journal.safe_log(st.get("message") or "正在初始化采集环境…")
        tess_dir = ""
        ocr = RapidOCRLocal(cfg)

        cache_index = _build_cache_index()
        guard()

        # 定位承载「官方待处理列表」的窗口与渲染句柄（支持两种形态：主窗口内嵌工作台页 / 独立「待处理」窗口）
        official_pending_total = 0
        reached_list_end = False
        seen_pending_in_official: set[str] = set()
        detail_hwnd = None
        pending_list_owner_hwnd = 0   # 详情列表所在顶层窗口句柄
        pending_list_rh = 0           # 承载待处理列表的 Chrome_RenderWidgetHostHWND

        def _collect_work_rh_list() -> list[int]:
            """收集所有可见的工作台/审批列表渲染句柄（仅用于兼容旧版 CEF 检查）。"""
            rhs: list[int] = []
            main_rhs: list[int] = []
            win32gui.EnumChildWindows(
                main_hwnd,
                lambda h, a: (a.append(h) if win32gui.GetClassName(h) == "Chrome_RenderWidgetHostHWND" else None) or True,
                main_rhs,
            )
            rhs.extend(main_rhs)
            for wh in _find_windows_by_class("WXworkWindow"):
                rh = _get_render_hwnd(wh)
                if rh and rh not in rhs:
                    rhs.append(rh)
            valid = []
            for rh in rhs:
                try:
                    r = win32gui.GetWindowRect(rh)
                    if r[0] > -10000 and r[2] - r[0] >= 400 and r[3] - r[1] >= 300:
                        valid.append(rh)
                except Exception:
                    pass
            return valid

        # WebView2 模式下列表渲染不暴露独立窗口句柄，统一以「显示列表的主窗口」作为列表宿主
        list_state: dict = {"mode": "uiia", "rh": 0, "owner": main_hwnd}

        def _main_ocr() -> tuple[list, int, int, str]:
            im = _print_window(main_hwnd)
            ml, mt, _, _ = win32gui.GetWindowRect(main_hwnd)
            lines = _ocr_lines_2x(im, ocr, tess_dir)
            ft = " ".join(x[4] for x in lines)
            return lines, ml, mt, ft

        def _is_pending_list_text(t: str) -> bool:
            in_app = ("我收到的" in t or "我收到" in t) and "待处理" in t and ("已处理" in t)
            list_view = (("模板名称" in t and ("到达日期" in t or "申请人" in t)) or "暂无待处理" in t or "暂无数据" in t
                         or (in_app and "审批中" in t))
            return bool(in_app and list_view)

        def _find_pending_list_target() -> tuple[int, int, str, list[dict]]:
            """兼容 CEF UIA 与 WebView2 OCR 双模式判断「待处理」列表页。"""
            # 先查旧版独立/内嵌渲染句柄（轻量、不抢光标）
            for rh in _collect_work_rh_list():
                try:
                    r = win32gui.GetWindowRect(rh)
                    ft, nd = _read_detail_uia(rh, r[0], r[1], _no_fallback=True)
                    t = ft or ""
                    if _is_pending_list_text(t):
                        list_state.update({"mode": "uia", "rh": rh, "owner": win32gui.GetAncestor(rh, 2) or main_hwnd})
                        owner = list_state["owner"]
                        return owner, rh, t, nd
                except Exception:
                    continue
            # 再查独立 WXworkWindow（含独立待处理弹窗）
            for wh in _find_windows_by_class("WXworkWindow"):
                try:
                    wr = win32gui.GetWindowRect(wh)
                    if wr[0] < -10000 or wr[2] - wr[0] < 400:
                        continue
                    wft, wnd = _read_detail_uia(wh, wr[0], wr[1], _no_fallback=True)
                    if _is_pending_list_text(wft or ""):
                        list_state.update({"mode": "uia", "rh": wh, "owner": wh})
                        return wh, wh, wft, wnd
                except Exception:
                    continue
            # 最后查主窗口纯截图 OCR（新版 WebView2 兼容模式）
            try:
                lines, ml, mt, ft = _main_ocr()
                if _is_pending_list_text(ft):
                    list_state.update({"mode": "ocr", "rh": 0, "owner": main_hwnd})
                    nd = [{"name": txt, "ct": 50020, "rect": [l, t, r, b]} for (l, t, r, b, txt) in lines]
                    return main_hwnd, main_hwnd, ft, nd
            except Exception:
                pass
            return 0, 0, "", []

        def _click_main_rel(rel_x: int, rel_y: int):
            """点击主窗口内相对坐标（相对窗口左上角）：优先用屏幕鼠标点击确保 WebView2/CEF 都生效。"""
            ml, mt, _, _ = win32gui.GetWindowRect(main_hwnd)
            sx, sy = ml + int(rel_x), mt + int(rel_y)
            try:
                win32gui.SetForegroundWindow(main_hwnd)
                time.sleep(0.2)
            except Exception:
                pass
            _physical_click_screen(sx, sy)

        def _click_main_ratio(rx: float, ry: float):
            ml, mt, mr, mb = win32gui.GetWindowRect(main_hwnd)
            _click_main_rel(int(round((mr - ml) * rx)), int(round((mb - mt) * ry)))

        # 默认固定比例种子（基于标准 1080x760 工作台窗口：工作台导航图标、横/竖排审批卡片常见位置、左侧「待处理」菜单）
        DEFAULT_FIXED_POS = {
            "workbench_rail": (0.028, 0.70),
            "approval_app_card": (0.84, 0.60),
            "pending_menu": (0.098, 0.252),
        }

        def _get_fixed_or_cached(key: str) -> tuple[float, float]:
            c = _load_ui_cache().get(key)
            if c and isinstance(c.get("rx"), (int, float)) and isinstance(c.get("ry"), (int, float)):
                return float(c["rx"]), float(c["ry"])
            return DEFAULT_FIXED_POS.get(key, (0.5, 0.5))

        def _record_main_rel_pos(key: str, rel_x: float, rel_y: float):
            ml, mt, mr, mb = win32gui.GetWindowRect(main_hwnd)
            w, h = max(1, mr - ml), max(1, mb - mt)
            _save_ui_cache_entry(key, rel_x / w, rel_y / h)

        def _navigate_to_official_pending():
            """按「固定/记忆坐标先试 -> 点完验证结果 -> 不对再视觉 OCR 找 -> 找到后记录坐标」自愈闭环导航。"""
            menu_misses = 0
            card_misses = 0
            card_scroll_attempts = 0
            more_fallback_used = False
            rail_attempts = 0
            for step in range(12):
                guard()
                owner, rh, ft, nd = _find_pending_list_target()
                if ft and _is_pending_list_text(ft):
                    return owner, rh, ft, nd

                # 若「更多」弹出菜单已经打开，直接点其中的「工作台」（窄窗口侧边栏收起场景）
                popup_workbench = _find_popup_menu_item("工作台")
                if popup_workbench:
                    heartbeat("检测到侧边栏「更多」菜单，点击其中的「工作台」…")
                    _physical_click_screen(*popup_workbench)
                    time.sleep(3.2)
                    continue

                lines, ml, mt, m_ft = _main_ocr()
                left_menu = [(l, (t + bb) // 2, txt.strip()) for (l, t, rr, bb, txt) in lines if l < 170 and 50 < t < 460]
                has_approval_menu = any(("我收到" in txt or "发起申请" in txt or "抄送我的" in txt) for _, _, txt in left_menu)

                if has_approval_menu:
                    # 1) 已在审批应用内：先按固定/记忆坐标点「待处理」，不对再 OCR 找
                    rx, ry = _get_fixed_or_cached("pending_menu")
                    # 如果记忆比例明显超出左侧菜单区域（如 >0.2），不直接用，防止误点主区域
                    use_fixed = (0.04 <= rx <= 0.18) and menu_misses == 0
                    if use_fixed:
                        click_x = int(round((win32gui.GetWindowRect(main_hwnd)[2] - ml) * rx))
                        click_y = int(round((win32gui.GetWindowRect(main_hwnd)[3] - mt) * ry))
                        # 验证当前点击位置附近是否有菜单文字，若无（窗口宽度变化导致比例偏了）直接走视觉
                        near_menu_txt = any(abs(l - click_x) < 55 and abs(t - click_y) < 30 for (l, t, txt) in left_menu)
                        if near_menu_txt:
                            heartbeat("按已记录的菜单位置尝试点击「待处理」…")
                            _click_main_rel(click_x, click_y)
                            time.sleep(2.5)
                            # 快速验证：OCR 检查是否已出现待处理列表特征（或无需等待 OCR 再进循环判断）
                            # 为节省 OCR 开销，进入下一轮循环的 _find_pending_list_target 验证；若仍在审批菜单则记 miss
                            menu_misses += 1
                            # 若点击后下一轮仍没进列表，下一轮就会走视觉修正；这里只尝试一次固定位置
                            continue

                    # 2) 视觉修正：OCR 找左侧菜单中的「待处理」并点击、记录位置
                    thit = next(((l, t, rr, bb) for (l, t, rr, bb, txt) in lines if l < 170 and txt.strip().startswith("待处理")), None)
                    if thit:
                        l, t, rr, bb = thit
                        click_x = (l + min(rr, l + 55)) // 2
                        click_y = (t + bb) // 2
                    else:
                        wol = next(((l, cy, txt) for (l, cy, txt) in left_menu if "我收到" in txt), None)
                        if wol:
                            click_x, click_y = wol[0] + 15, wol[1] + 34
                        else:
                            click_x, click_y = int((win32gui.GetWindowRect(main_hwnd)[2] - ml) * rx), int((win32gui.GetWindowRect(main_hwnd)[3] - mt) * ry)
                    heartbeat("视觉定位左侧「待处理」菜单并点击…")
                    _click_main_rel(click_x, click_y)
                    _record_main_rel_pos("pending_menu", click_x, click_y)
                    menu_misses = 0
                    time.sleep(3.0)
                    continue

                # 工作台宫格页特征必须足够严格：聊天列表里也有「行业资讯」等会话名，不能作为工作台特征。
                in_workbench_grid = _is_workbench_grid_text(m_ft)
                if in_workbench_grid and card_misses == 0:
                    rx, ry = _get_fixed_or_cached("approval_app_card")
                    # 若记忆点落在左侧栏（<0.06）则不用
                    if rx > 0.08:
                        click_x = int(round((win32gui.GetWindowRect(main_hwnd)[2] - ml) * rx))
                        click_y = int(round((win32gui.GetWindowRect(main_hwnd)[3] - mt) * ry))
                        # 只有记忆位置附近确实是「审批」文字时才直接点，避免窗口缩窄/布局变化后盲点空白
                        near_approval = any(
                            abs((l + rr) // 2 - click_x) < 70 and abs((t + bb) // 2 - click_y) < 45
                            for (l, t, rr, bb) in _approval_card_candidates(lines)
                        )
                        if near_approval:
                            heartbeat("按固定/已记录位置尝试点击工作台「审批」卡片…")
                            _click_main_rel(click_x, click_y)
                            card_misses += 1
                            time.sleep(3.5)
                            continue

                # 视觉找工作台里的「审批」卡片文字：必须确认当前确实在工作台宫格页，
                # 否则聊天列表里同名的「审批」会话会被误点。
                if in_workbench_grid:
                    ap_card = _approval_card_candidates(lines)
                    if ap_card:
                        l, t, rr, bb = sorted(ap_card, key=lambda x: (x[1], x[0]))[0]
                        click_x, click_y = (l + rr) // 2, (t + bb) // 2
                        heartbeat("视觉识别「审批」应用位置并点击…")
                        _click_main_rel(click_x, click_y)
                        _record_main_rel_pos("approval_app_card", click_x, click_y)
                        card_misses = 0
                        time.sleep(4.0)
                        continue
                    # 当前屏未看到「审批」卡片（例如窗口较窄、宫格排布紧凑或被滚到下方）：在宫格主区域小步滚动查找
                    if card_scroll_attempts < 4:
                        card_scroll_attempts += 1
                        ml_w = win32gui.GetWindowRect(main_hwnd)[2] - ml
                        mh_h = win32gui.GetWindowRect(main_hwnd)[3] - mt
                        heartbeat("工作台当前屏未看到「审批」卡片，滚动宫格继续查找…")
                        _wheel_at_screen_point(ml + int(ml_w * 0.6), mt + int(mh_h * 0.55), -180)
                        time.sleep(1.6)
                        continue

                # 不在工作台页（聊天页等）：先点固定/记忆「工作台」导航图标位置，必要时再视觉校准
                heartbeat("打开左侧导航栏「工作台」…")
                rx, ry = _get_fixed_or_cached("workbench_rail")
                rail = [(l, t, rr, bb) for (l, t, rr, bb, txt) in lines if l < 65 and "工作台" in txt and t > 80]
                if rail:
                    l, t, rr, bb = rail[0]
                    if rail_attempts == 0:
                        # 第一次点文字上方图标中心（图标中心距文字顶约 1.45 倍文字高度，避免点到图标下沿缝隙）
                        icon_off = max(20, int(round((bb - t) * 1.45)))
                        click_x, click_y = (l + rr) // 2, max(40, t - icon_off)
                    elif rail_attempts == 1:
                        # 部分客户端点击文字本身更灵敏，第二次改点文字中心
                        click_x, click_y = (l + rr) // 2, (t + bb) // 2
                    else:
                        mw_w = win32gui.GetWindowRect(main_hwnd)[2] - ml
                        mh_h = win32gui.GetWindowRect(main_hwnd)[3] - mt
                        click_x, click_y = int(round(mw_w * rx)), int(round(mh_h * ry))
                    if rail_attempts < 2:
                        _record_main_rel_pos("workbench_rail", click_x, click_y)
                    rail_attempts += 1
                else:
                    # 窗口较窄时左侧导航收起，左下角出现「更多」；先点它展开菜单，再在弹层里找「工作台」
                    mw_h = win32gui.GetWindowRect(main_hwnd)[3] - mt
                    more_hits = [(l, t, rr, bb) for (l, t, rr, bb, txt) in lines if l < 90 and txt.strip() == "更多" and t > mw_h * 0.55]
                    if more_hits:
                        l, t, rr, bb = more_hits[-1]
                        heartbeat("侧边栏已收起，点击「更多」展开工作台入口…")
                        _click_main_rel((l + rr) // 2, (t + bb) // 2)
                        time.sleep(1.4)
                        popup_workbench = _find_popup_menu_item("工作台")
                        if popup_workbench:
                            heartbeat("在「更多」菜单中选择「工作台」…")
                            _physical_click_screen(*popup_workbench)
                            time.sleep(3.2)
                        else:
                            time.sleep(0.8)
                        continue
                    # OCR 没识别到「更多」文字但窗口明显收窄：尝试左下角底部图标一次，并检查是否弹出工作台菜单
                    mw_w = win32gui.GetWindowRect(main_hwnd)[2] - ml
                    if mw_w < 1100 and not more_fallback_used:
                        more_fallback_used = True
                        heartbeat("侧边栏未识别到「更多」文字，尝试点击左下角「更多」图标…")
                        _click_main_ratio(0.028, 0.85)
                        time.sleep(1.4)
                        popup_workbench = _find_popup_menu_item("工作台")
                        if popup_workbench:
                            heartbeat("在「更多」菜单中选择「工作台」…")
                            _physical_click_screen(*popup_workbench)
                            time.sleep(3.2)
                        continue
                    click_x = int(round((win32gui.GetWindowRect(main_hwnd)[2] - ml) * rx))
                    click_y = int(round((win32gui.GetWindowRect(main_hwnd)[3] - mt) * ry))
                _click_main_rel(click_x, click_y)
                time.sleep(3.0)
                card_misses = 0

            return _find_pending_list_target()

        # 解析列表中的所有状态行坐标（默认只取「审批中」行；历史/不限状态模式下包含已通过/已同意/已驳回等所有单据行），
        # 返回 (cy, cx) 列表（cx/cy 为屏幕绝对坐标）
        def _get_pending_rows(allow_all_status: bool = False) -> list[tuple[int, int]]:
            rows: list[tuple[int, int]] = []
            row_status_words = {"审批中", "已通过", "已同意", "已驳回", "已撤回", "已完成", "已撤销"} if allow_all_status else {"审批中"}
            rh_candidates = list_state.get("rh") or pending_list_rh or 0
            if rh_candidates:
                try:
                    r0 = win32gui.GetWindowRect(rh_candidates)
                    _, nds = _read_detail_uia(rh_candidates, r0[0], r0[1])
                    for n in nds:
                        nm = (n.get("name") or "").strip()
                        # 注意：只匹配独立状态胶囊节点，排除「审批流程」区或标题合并文本；rect 是相对 render 坐标（见 _read_detail_uia）
                        if nm in row_status_words and _has_rect(n.get("rect") or []):
                            rr = n["rect"]
                            # 换算为屏幕绝对坐标（rect 是相对 rh 左上角的偏移），后续点击直接用绝对屏幕坐标
                            cy_abs = int(round(r0[1] + (rr[1] + rr[3]) / 2))
                            cx_abs = int(round(r0[0] + max(45, rr[0] - 45)))
                            if 0 < (cy_abs - r0[1]) < (r0[3] - r0[1]) and 0 < (cx_abs - r0[0]) < (r0[2] - r0[0]):
                                rows.append((cy_abs, cx_abs))
                except Exception:
                    rows = []
            if not rows:
                # OCR 模式：在主窗口列表区域找状态胶囊行
                lines, ml, mt, _ = _main_ocr()
                kw = row_status_words if allow_all_status else {"审批中"}
                hits = [(l, t, rr, bb, txt) for (l, t, rr, bb, txt) in lines if any(w in txt for w in kw) and l > 165]
                hits.sort(key=lambda x: x[1])
                for (l, t, rr, bb, txt) in hits:
                    cy = mt + (t + bb) // 2
                    row_w = max(40, min(rr - l, 260))
                    cx = ml + l + int(row_w * 0.35)
                    if rows and abs(rows[-1][0] - cy) < 40:
                        continue
                    rows.append((cy, cx))
            return rows

        pending_list_owner_hwnd, pending_list_rh, w_full, w_nodes = _navigate_to_official_pending()
        if not (w_full or pending_list_rh):
            st.update({
                "running": False, "done": True, "ok": True, "stage": "NO_CARDS",
                "count": 0, "run_id": run_id,
                "message": "未能自动进入官方「待处理」列表（已尝试打开工作台→审批→待处理）。请确认企业微信主窗口可正常显示后重试。",
            })
            journal.safe_finish("PARTIAL", st["message"], "nav_failed", level="WARN", is_error=True)
            _save_status(job_dir, st)
            return st

        scope_norm = scope if scope in ("pending_only", "history_done") else "pending_only"
        list_phase = "pending"  # 当前遍历的列表阶段："pending"（待处理）| "history"（已处理）

        # 若明确指定只抓「已处理」历史单，必须先确认已切到左侧「已处理」列表，否则直接停止，绝不去抓「待处理」列表
        if scope_norm == "history_done":
            list_phase = "history"
            switched_ok = _switch_to_processed_menu(main_hwnd, ocr, tess_dir, guard, heartbeat)
            if not switched_ok:
                st.update({
                    "running": False, "done": True, "ok": False, "stage": "ERROR",
                    "count": 0, "run_id": run_id,
                    "message": "未能成功切换到企业微信左侧「已处理」菜单（当前仍停留在「待处理」）。为防止抓错列表已自动停止，请检查企业微信窗口未被弹窗遮挡后重试。",
                })
                journal.safe_finish("FAILED", st["message"], "switch_processed_failed", level="ERROR", is_error=True)
                _save_status(job_dir, st)
                return st
            time.sleep(1.0)

        pending_rows = _get_pending_rows(allow_all_status=(list_phase == "history"))
        m_tot = re.search(r"待处理\s*(\d+)", w_full or "")
        if m_tot:
            official_pending_total = int(m_tot.group(1))
        if list_phase == "history":
            # 历史模式不做「库中审批中是否全覆盖」的状态清理（只抓了部分历史单，绝不能把其它审批中单误标已审批）
            official_pending_total = 0

        if not pending_rows and official_pending_total == 0 and list_phase != "history":
            st.update({
                "running": False, "done": True, "ok": True, "stage": "NO_NEW",
                "count": 0, "run_id": run_id,
                "message": "官方「待处理」列表为空，当前没有审批中的事项。",
            })
            _mark_inactive_pending_in_db(Path(cfg["app"]["data_dir"]) / "database" / "auditor.db", set())
            journal.safe_finish("COMPLETED", st["message"], "empty_pending", extra_stats={"official_pending_total": 0})
            _save_status(job_dir, st)
            for dh in _find_windows_by_class("ApprovalCefBrowserWindow"):
                _user32().PostMessageW(dh, 0x0010, 0, 0)
            return st

        # 点开第一行待处理单据（历史模式下若「已处理」为空也正常结束）
        if list_phase == "history" and not pending_rows:
            st.update({
                "running": False, "done": True, "ok": True, "stage": "NO_NEW",
                "count": 0, "run_id": run_id,
                "message": "官方「已处理」列表未识别到可点击的历史单据（可能暂无已处理记录）。",
            })
            journal.safe_finish("COMPLETED", st["message"], "no_new", extra_stats={"new_collected": 0})
            _save_status(job_dir, st)
            return st

        if not pending_rows:
            st.update({
                "running": False, "done": True, "ok": True, "stage": "NO_CARDS",
                "count": 0, "run_id": run_id,
                "message": "「待处理」列表存在待办标记但未识别到可点击的「审批中」行，请手动打开后重试。",
            })
            journal.safe_finish("PARTIAL", st["message"], "no_clickable_row", level="WARN", is_error=True, extra_stats={"official_pending_total": official_pending_total})
            _save_status(job_dir, st)
            return st

        first_ty, first_tx = pending_rows[0]
        guard()
        if list_state.get("mode") == "uia":
            r0f = win32gui.GetWindowRect(pending_list_rh)
            _post_click_screen_on_render(pending_list_rh, first_tx if first_tx > r0f[0] else r0f[0] + first_tx, first_ty if first_ty > r0f[1] else r0f[1] + first_ty)
        else:
            if list_phase == "history":
                _click_in_main_bg_or_fg(main_hwnd, first_tx - win32gui.GetWindowRect(main_hwnd)[0], first_ty - win32gui.GetWindowRect(main_hwnd)[1])
            else:
                _smart_click_screen(first_tx, first_ty, None, main_hwnd)
        detail_hwnd = None
        for _ in range(24):
            time.sleep(0.5)
            guard()
            cefs = _find_windows_by_class("ApprovalCefBrowserWindow")
            if cefs:
                detail_hwnd = max(cefs, key=lambda h: (lambda r: (r[2] - r[0]) * (r[3] - r[1]))(win32gui.GetWindowRect(h)))
                break
        # 若固定/缓存行位置没弹出详情，用 OCR 重新定位「审批中」行再点一次
        if not detail_hwnd:
            p_rows_retry = _get_pending_rows()
            if p_rows_retry:
                _smart_click_screen(p_rows_retry[0][1], p_rows_retry[0][0], None, main_hwnd)
                for _ in range(20):
                    time.sleep(0.5)
                    cefs = _find_windows_by_class("ApprovalCefBrowserWindow")
                    if cefs:
                        detail_hwnd = max(cefs, key=lambda h: (lambda r: (r[2] - r[0]) * (r[3] - r[1]))(win32gui.GetWindowRect(h)))
                        break
        if not detail_hwnd:
            st.update({
                "running": False, "done": True, "ok": True, "stage": "NO_CARDS",
                "count": 0, "run_id": run_id,
                "message": "已点击「待处理」列表第一行但未弹出详情窗口，请确认企业微信未被弹窗遮挡。",
            })
            journal.safe_finish("PARTIAL", st["message"], "detail_open_failed", level="WARN", is_error=True, extra_stats={"official_pending_total": official_pending_total})
            _save_status(job_dir, st)
            return st
        cur_list_label = "「已处理」列表（历史单复核）" if list_phase == "history" else "「待处理」列表"
        heartbeat(f"已通过官方{cur_list_label}打开审批详情（当前共 {len(pending_rows)} 行），开始按顺序检查…")
        detail_hwnds_to_close.add(detail_hwnd)
        time.sleep(3.5)

        db_path = Path(cfg["app"]["data_dir"]) / "database" / "auditor.db"
        existing_ids = load_existing_approval_ids(db_path)
        existing_pending_ids = load_existing_pending_approval_ids(db_path)
        shots_dir = job_dir / "shots"
        shots_dir.mkdir(parents=True, exist_ok=True)

        def _get_history_list_rows_with_text() -> list[tuple[int, int, str]]:
            """读取当前列表可见行：(cy, cx, 该卡片文本指纹)，严格按屏幕从上到下排序。
            指纹由「标题行 + 日期 + 状态 + 金额」组成，不受滚动后 y 坐标变化影响。"""
            out: list[tuple[int, int, str]] = []
            rh_use = list_state.get("rh") or pending_list_rh
            if rh_use:
                try:
                    r0 = win32gui.GetWindowRect(rh_use)
                    _, nds = _read_detail_uia(rh_use, r0[0], r0[1])
                    st_nodes = [
                        n for n in nds
                        if (n.get("name") or "").strip() in ("已通过", "已同意", "已驳回", "已撤回", "审批中", "已完成")
                        and _has_rect(n.get("rect") or [])
                    ]
                    st_nodes.sort(key=lambda n: n["rect"][1])
                    date_nodes = [n for n in nds if re.fullmatch(r"\d{4}[/-]\d{1,2}[/-]\d{1,2}", (n.get("name") or "").strip()) and _has_rect(n.get("rect") or [])]
                    money_nodes = [n for n in nds if "金额" in (n.get("name") or "") and any(ch.isdigit() for ch in (n.get("name") or "")) and _has_rect(n.get("rect") or [])]
                    text_nodes = [n for n in nds if (n.get("name") or "") and not (n.get("name") or "").strip().startswith(("付款", "费用", "金额")) and len(n.get("name") or "") >= 4 and _has_rect(n.get("rect") or [])]
                    for i, sn in enumerate(st_nodes):
                        y_top = sn["rect"][1]
                        y_bot = st_nodes[i + 1]["rect"][1] if i + 1 < len(st_nodes) else y_top + 220
                        dt_txt = next(((d.get("name") or "") for d in date_nodes if y_top <= d["rect"][1] < y_bot), "")
                        mn_txt = next(((m.get("name") or "") for m in money_nodes if y_top <= m["rect"][1] < y_bot), "")
                        # 同行标题前 16 字作为辅助指纹，避免两单同状态同金额同日时重复
                        title_txt = next(((t.get("name") or "")[:20] for t in text_nodes if abs(t["rect"][1] - y_top) <= 4), "")
                        fp_row = f"{title_txt}|{sn.get('name')}|{dt_txt}|{mn_txt}"
                        cy_abs = int(round(r0[1] + (sn["rect"][1] + sn["rect"][3]) / 2))
                        cx_abs = int(round(r0[0] + max(50, sn["rect"][0] - 40)))
                        if (r0[1] + 95) <= cy_abs <= (r0[3] - 30):
                            if not out or abs(out[-1][0] - cy_abs) >= 35:
                                out.append((cy_abs, cx_abs, fp_row))
                except Exception:
                    pass
            if not out:
                for (cy_r, cx_r) in _get_pending_rows(allow_all_status=True):
                    out.append((cy_r, cx_r, f"y:{cy_r}"))
            return out

        # 历史模式严格顺序游标状态：last_done_fp = 上一张已抓取单据在列表中的行指纹（只点它正下方的下一行）
        history_anchor_fp = ""
        history_seen_fps: set[str] = set()
        try:
            _init_vis = _get_history_list_rows_with_text()
            if _init_vis:
                history_anchor_fp = _init_vis[0][2]
                history_seen_fps.add(history_anchor_fp)
        except Exception:
            pass

        # 只抓「审批中」：直接遍历官方「待处理」列表对应的详情序列。
        # 详情页在「待处理」模式下用底部「>」依次遍历未完结待审单（已通过/驳回不在其中）。
        # 每次操作锁定同一个 detail_hwnd 句柄，截图与 UIA 都只从这个句柄读取，并做编号一致性校验。
        scanned_pages = 0
        max_scanned_pages = max(50, max_cards * 6)
        skipped_done = 0
        synced_status = 0

        def _close_other_details(keep_hwnd: int):
            for h in _find_windows_by_class("ApprovalCefBrowserWindow"):
                if h != keep_hwnd:
                    _user32().PostMessageW(h, 0x0010, 0, 0)
            time.sleep(0.5)

        while len(catalog) < max_cards and scanned_pages < max_scanned_pages:
            guard()
            if not win32gui.IsWindow(detail_hwnd):
                # 详情窗口被外部关闭：历史模式直接回列表按顺序打开下一行；待处理模式重新点开第一行未处理单据
                if list_phase == "history":
                    if _fallback_open_history_row_from_list():
                        continue
                    break
                if pending_list_rh:
                    p_rows = _get_pending_rows()
                    if not p_rows:
                        st["message"] = "「待处理」列表已无待审单据，全部处理完毕。"
                        reached_list_end = True
                        break
                    rr0 = win32gui.GetWindowRect(pending_list_rh)
                    if list_state.get("mode") == "uia":
                        _post_click_screen_on_render(pending_list_rh, rr0[0] + p_rows[0][1], rr0[1] + p_rows[0][0])
                    else:
                        _smart_click_screen(p_rows[0][1], p_rows[0][0], None, main_hwnd)
                    time.sleep(3.5)
                    cefs = _find_windows_by_class("ApprovalCefBrowserWindow")
                    if not cefs:
                        break
                    detail_hwnd = max(cefs, key=lambda h: (lambda r: (r[2] - r[0]) * (r[3] - r[1]))(win32gui.GetWindowRect(h)))
                    detail_hwnds_to_close.add(detail_hwnd)
                else:
                    break

            _close_other_details(detail_hwnd)
            _bring_detail_front(detail_hwnd)
            rh = _get_render_hwnd(detail_hwnd)
            if not rh:
                break

            _scroll_detail_to_top(detail_hwnd, guard)
            dl, dt, _, _ = win32gui.GetWindowRect(detail_hwnd)
            ft_now, nd_now = _read_detail_uia(rh, dl, dt)
            ext_id0 = extract_approval_no(nd_now, ft_now)
            if not (ext_id0 and _looks_like_approval_detail(ft_now, nd_now, ext_id0)):
                st["message"] = f"当前详情不是有效审批单（读到编号 {ext_id0 or '空'}），结束检查。"
                break

            status0 = extract_detail_status(nd_now) or parse_windows_detail(nd_now, ft_now)["status"]
            scanned_pages += 1
            if (list_phase == "pending") and (status0 == "审批中" or not status0):
                seen_pending_in_official.add(ext_id0)

            # 历史列表阶段：遇到本次已抓编号（回绕）才停；否则无论库里有没有、是什么状态都纳入复核抓取
            if list_phase == "history":
                if ext_id0 in catalog:
                    action, reason = "advance_history", f"当前详情单据 {ext_id0} 本次已采集过，直接顺移至下一行"
                else:
                    action, reason = "capture", f"历史单据 {ext_id0}（状态：{status0 or '未知'}）纳入复核抓取"
            else:
                action, reason = decide_scan_action(ext_id0, status0, existing_pending_ids, existing_ids, set(catalog.keys()))

            def _advance_or_stop(tail_msg: str) -> bool:
                """翻到待处理下一页：先试记忆/固定坐标，翻不动再用像素扫描重新定位 > 按钮并更新缓存；翻不动才结束。"""
                nonlocal detail_hwnd, rh, reached_list_end
                for attempt in range(2):
                    # 风控安全节流：两次「翻页点击」之间至少间隔 interval_sec（默认 2.4s，加随机抖动后 2.8~3.6s，
                    # 加上本地采集本身耗时，实际点击间隔约 4~6 秒，与人工正常翻页节奏一致，杜绝密集连点）；
                    # 省去的只是「页面早就加载完后的多余死等」，服务器收到的点击节奏反而更平滑。
                    time.sleep(interval_sec + random.uniform(0.4, 1.2))
                    guard()
                    if not win32gui.IsWindow(detail_hwnd):
                        st["message"] = tail_msg
                        reached_list_end = True
                        return True
                    rh_c = _get_render_hwnd(detail_hwnd) or rh
                    try:
                        dl_c, dt_c, _, _ = win32gui.GetWindowRect(detail_hwnd)
                    except Exception:
                        st["message"] = tail_msg
                        reached_list_end = True
                        return True
                    off_x, off_y = _find_detail_next_btn_offset(detail_hwnd, force_scan=(attempt > 0))
                    _smart_click_screen(dl_c + off_x, dt_c + off_y, rh_c if _uia_available_on_hwnd(rh_c) else None, detail_hwnd)
                    # 先给企微服务端一次正常的页面响应窗口（0.6s 后开始轮询 UIA，UIA 只读本机窗口，不发网络请求）
                    time.sleep(0.6)
                    for _ in range(14 if attempt == 0 else 10):
                        guard()
                        if not win32gui.IsWindow(detail_hwnd):
                            st["message"] = tail_msg
                            reached_list_end = True
                            return True
                        rh_c = _get_render_hwnd(detail_hwnd) or rh
                        try:
                            ft_c, nd_c = _read_detail_uia(rh_c, *win32gui.GetWindowRect(detail_hwnd)[:2])
                        except Exception:
                            time.sleep(0.3)
                            continue
                        nid = extract_approval_no(nd_c, ft_c)
                        if nid and nid != ext_id0 and _looks_like_approval_detail(ft_c, nd_c, nid):
                            time.sleep(0.6)
                            return False
                        time.sleep(0.3)
                st["message"] = tail_msg
                reached_list_end = True
                return True

            def _fallback_open_history_row_from_list() -> bool:
                """严格按列表顺序抓取下一行：只点「上一张已抓行（锚点）正下方」的那一行。

                - 绝不回点上一行、绝不把屏幕顶部的行重开一遍；
                - 锚点不在当前屏幕时向下滚动列表直到锚点出现；
                - 点击后若发现详情编号已抓过（极小概率列表刷新导致），直接标记该指纹已见并继续顺移下一行。
                """
                nonlocal detail_hwnd, rh, history_anchor_fp
                for scroll_round in range(20):
                    guard()
                    # 后台消息点击不需要把主窗口强行切到前台（用户可在其它窗口正常工作）
                    time.sleep(0.5)
                    vis = _get_history_list_rows_with_text()
                    if not vis:
                        return False

                    next_candidate = None
                    fps_visible = [r[2] for r in vis]
                    # 1) 锚点在当前屏幕：只取它正下方那一行（若正下方那行指纹已见过则继续往下顺延到未见行）
                    if history_anchor_fp and history_anchor_fp in fps_visible:
                        idx_a = fps_visible.index(history_anchor_fp)
                        for cand in vis[idx_a + 1:]:
                            if cand[2] not in history_seen_fps:
                                next_candidate = cand
                                break
                    else:
                        # 2) 锚点不在当前屏：先看屏幕里有没有「首个未见过的新行」（通常在锚点下方刚滚进来的新行）
                        for cand in vis:
                            if cand[2] not in history_seen_fps:
                                next_candidate = cand
                                break

                    if next_candidate is not None:
                        cy_r, cx_r, fp_r = next_candidate
                        history_seen_fps.add(fp_r)
                        heartbeat(f"按顺序点开列表第 {len(catalog) + 1} 张单据…")
                        # 后台消息点击主窗口列表行（不抢前台，不受前面窗口遮挡影响）
                        _click_in_main_bg_or_fg(main_hwnd, cx_r - win32gui.GetWindowRect(main_hwnd)[0], cy_r - win32gui.GetWindowRect(main_hwnd)[1])
                        for _ in range(14):
                            time.sleep(0.45)
                            cefs = _find_windows_by_class("ApprovalCefBrowserWindow")
                            if not cefs:
                                continue
                            cand_dh = max(cefs, key=lambda h: (lambda r: (r[2] - r[0]) * (r[3] - r[1]))(win32gui.GetWindowRect(h)))
                            rh_c2 = _get_render_hwnd(cand_dh)
                            if not rh_c2:
                                break
                            try:
                                ft_c2, nd_c2 = _read_detail_uia(rh_c2, *win32gui.GetWindowRect(cand_dh)[:2])
                            except Exception:
                                continue
                            nid_c2 = extract_approval_no(nd_c2, ft_c2)
                            if nid_c2 and _looks_like_approval_detail(ft_c2, nd_c2, nid_c2):
                                if nid_c2 in catalog:
                                    # 万一详情编号已抓过，更新锚点到这一行并继续顺移下一行（绝不重抓）
                                    history_anchor_fp = fp_r
                                    break
                                # 新单打开成功：更新锚点为刚点开的这一行，保证下一轮回列表只点它下面那行！
                                history_anchor_fp = fp_r
                                for old_h in list(_find_windows_by_class("ApprovalCefBrowserWindow")):
                                    if old_h != cand_dh:
                                        _user32().PostMessageW(old_h, 0x0010, 0, 0)
                                detail_hwnd = cand_dh
                                rh = rh_c2
                                detail_hwnds_to_close.add(detail_hwnd)
                                time.sleep(1.2)
                                return True
                        # 本行点开失败或已抓过，继续循环处理下一候选行
                        continue

                    # 3) 当前屏在锚点下方没有新行 -> 向下滚动列表加载更下面的单据
                    anchor_y = None
                    if history_anchor_fp in fps_visible:
                        anchor_y = next(r[0] for r in vis if r[2] == history_anchor_fp)
                    scroll_point_x = vis[-1][1] if vis else 300
                    scroll_point_y = int((anchor_y or vis[-1][0]) + 40)
                    scroll_point_y = min(scroll_point_y, 560)
                    im_before = _print_window(main_hwnd).crop((210, 150, 700, 560)).tobytes()
                    _wheel_at_screen_point(scroll_point_x, scroll_point_y, -360)
                    time.sleep(1.4)
                    im_after = _print_window(main_hwnd).crop((210, 150, 700, 560)).tobytes()
                    if im_before == im_after and scroll_round >= 2:
                        # 画面完全滚不动，且没有未见过的新行 -> 真正到底
                        vis_after = _get_history_list_rows_with_text()
                        if not any(r[2] not in history_seen_fps for r in vis_after):
                            return False
                return False

            if action == "advance_history":
                if _fallback_open_history_row_from_list():
                    continue
                st["message"] = f"已遍历完「已处理」列表（本次共采集 {len(catalog)} 张单据）"
                break

            if action == "stop":
                # 官方待处理列表模式下：若官方页签显示还有待审数量未覆盖，继续翻完待处理列表，防止漏掉夹在中间的已抓单之后的新单
                if official_pending_total and len(seen_pending_in_official) < official_pending_total:
                    heartbeat(f"单据 {ext_id0} 已抓取过，继续检查官方待处理列表后续项（已见 {len(seen_pending_in_official)}/{official_pending_total}）…")
                    if _advance_or_stop(f"已检查完官方待处理列表（本次新采集 {len(catalog)} 张）。"):
                        break
                    continue
                st["message"] = f"{reason}（本次新采集 {len(catalog)} 张）。"
                heartbeat(st["message"])
                # 若官方总数未知或已覆盖，说明后续没有新的未抓待审单，但为了准确清理完结状态仍可再确认总数覆盖
                if official_pending_total and len(seen_pending_in_official) >= official_pending_total:
                    reached_list_end = True
                break

            if action == "skip":
                skipped_done += 1
                heartbeat(f"跳过非「审批中」单据：{reason}")
                if _advance_or_stop(f"已翻到待处理列表末尾（跳过非审批中 {skipped_done} 张，本次新采集 {len(catalog)} 张）。"):
                    break
                continue

            if action == "sync_status":
                update_approval_status_in_db(db_path, ext_id0, status0)
                existing_pending_ids.discard(ext_id0)
                synced_status += 1
                heartbeat(f"顺路同步状态：{reason}")
                if _advance_or_stop(f"已翻到待处理列表末尾（本次新采集 {len(catalog)} 张，更新状态 {synced_status} 张）。"):
                    break
                continue

            # action == "capture"：采集当前这张新审批中单
            heartbeat(f"正在采集新的审批中单据 {ext_id0}…")
            snaps: list[dict] = []

            def on_snap(ft, nd):
                snaps.append(parse_windows_detail(nd, ft))

            screenshot_paths = _capture_stepwise_screens(detail_hwnd, guard, shots_dir, ext_id0, on_snap, max_screens=3)
            # 附件完整性保险 ①：若页面声明的附件总数 > 已读到的文件名个数，继续向下滚屏补读附件名单（最多再滚 12 屏）
            declared_cnt = max(int(s.get("declared_attachment_count") or 0) for s in snaps) if snaps else 0
            stagnant = 0
            prev_name_cnt = len({d["name"] for s in snaps for d in (s.get("declared_attachments") or [])})
            for _extra in range(12):
                cur_names = {d["name"] for s in snaps for d in (s.get("declared_attachments") or [])}
                if not declared_cnt or len(cur_names) >= declared_cnt or stagnant >= 2:
                    break
                guard()
                if not win32gui.IsWindow(detail_hwnd):
                    break
                prev_sig = _visible_anchor_y(_read_detail_uia(_get_render_hwnd(detail_hwnd), *win32gui.GetWindowRect(detail_hwnd)[:2])[1])
                _wheel_step_at_neutral(detail_hwnd, -220)
                time.sleep(0.45)
                rh_e = _get_render_hwnd(detail_hwnd)
                ft_e, nd_e = _read_detail_uia(rh_e, *win32gui.GetWindowRect(detail_hwnd)[:2]) if rh_e else ("", [])
                cid_e = extract_approval_no(nd_e, ft_e)
                if cid_e and cid_e != ext_id0:
                    break
                snaps.append(parse_windows_detail(nd_e, ft_e))
                new_name_cnt = len({d["name"] for s in snaps for d in (s.get("declared_attachments") or [])})
                stagnant = (stagnant + 1) if new_name_cnt <= prev_name_cnt else 0
                prev_name_cnt = new_name_cnt
                new_sig = _visible_anchor_y(nd_e)
                if prev_sig is not None and new_sig == prev_sig and stagnant >= 2:
                    break
            # 若因窗口被外部关闭触发重新打开（待处理列表第 1 行重开），且打开的是已抓过的单，走游标推进而不是循环卡死
            # 仅合并与 ext_id0 编号一致的快照（彻底防止串单）
            valid_snaps = [p for p in snaps if (p.get("external_approval_id") or "") in ("", ext_id0)]
            parsed = merge_parsed_snapshots(valid_snaps) if valid_snaps else parse_windows_detail(nd_now, ft_now)
            parsed["external_approval_id"] = ext_id0
            # 过滤本次属于 ext_id0 的截图文件（文件名以 ext_id0 开头，排除上一轮残留的旧截图）
            screenshot_paths = [sp for sp in screenshot_paths if Path(sp).name.startswith(ext_id0 + "_") and Path(sp).exists()]

            # 再次核对详情当前仍停留在 ext_id0
            rh_chk = _get_render_hwnd(detail_hwnd)
            dl_c, dt_c, _, _ = win32gui.GetWindowRect(detail_hwnd)
            ft_chk, nd_chk = _read_detail_uia(rh_chk, dl_c, dt_c) if rh_chk else ("", [])
            id_chk = extract_approval_no(nd_chk, ft_chk)
            if id_chk and id_chk != ext_id0:
                # 详情中途被外部切走：本次附件还没下载，直接丢弃以新编号继续，不串数据
                heartbeat(f"详情页中途切换到了 {id_chk}（原计划 {ext_id0}），放弃缓存结果，直接处理当前页 {id_chk}。")
                continue

            biz_files, att_notes = _download_declared_attachments(
                detail_hwnd, parsed["declared_attachments"], ext_id0, job_dir, cache_index, guard,
                lambda m, eid=ext_id0: heartbeat(f"[新审批中 {eid}] {m}"),
                submit_time=parsed.get("submit_time") or "",
            )
            # 附件完整性保险 ②：实际拿到的原件数少于页面声明的附件总数时，按提交时间窗从企微缓存补齐漏读文件名的原件
            target_cnt = int(parsed.get("declared_attachment_count") or len(parsed.get("declared_attachments") or []))
            if target_cnt and len(biz_files) < target_cnt:
                # 若声明数来自更早期的屏幕、而最终 merged declared 更多，以 max 为准
                target_cnt = max(target_cnt, len(parsed.get("declared_attachments") or []))
            if target_cnt and len(biz_files) < target_cnt:
                got_paths = [b.get("path", "") for b in biz_files]
                extra_cached = match_cached_attachments_by_time_window(
                    target_cnt, got_paths, cache_index, submit_time=parsed.get("submit_time") or ""
                )
                for ep in extra_cached:
                    safe_n = ep.name
                    dst = job_dir / "downloads" / ext_id0 / safe_n
                    if dst.exists():
                        dst = job_dir / "downloads" / ext_id0 / (ep.stem + "_extra" + ep.suffix)
                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(ep, dst)
                        biz_files.append({"name": safe_n, "path": str(dst)})
                        att_notes[safe_n] = "附件完整性保险：UIA未展开全部附件名，按页面声明总数从企微缓存同批时间簇补齐"
                    except Exception:
                        pass
            if target_cnt and len(biz_files) < target_cnt:
                heartbeat(f"⚠ 附件完整性提醒：{ext_id0} 页面声明 {target_cnt} 个附件，当前仅获取到 {len(biz_files)} 个，请人工确认是否遗漏。")
            # 下载附件后再做一次编号确认（若下载中窗口被切换，不写入错误单据）
            rh_chk2 = _get_render_hwnd(detail_hwnd)
            ft_chk2, nd_chk2 = _read_detail_uia(rh_chk2, *win32gui.GetWindowRect(detail_hwnd)[:2]) if rh_chk2 else ("", [])
            if extract_approval_no(nd_chk2, ft_chk2) not in (ext_id0, ""):
                heartbeat(f"附件处理过程中详情切换到其他单据，{ext_id0} 本次结果作废以防串单。")
                continue

            _bring_detail_front(detail_hwnd)
            _scroll_detail_to_top(detail_hwnd, guard)
            transcript_text = "\n".join(
                ["来源：Windows 企业微信只读详情（分段 UIA 原文）"]
                + [f"{k}：{v}" for k, v in (parsed.get("kv") or {}).items()]
            )
            if status0:
                parsed["status"] = status0
            entry = build_catalog_entry(parsed, biz_files, screenshot_paths, transcript_text)
            entry["approval_id"] = ext_id0
            catalog[ext_id0] = entry
            if list_phase == "pending":
                seen_pending_in_official.add(ext_id0)
            # 后台边抓边入库：立即把本单（已下载完整附件）交给本地解析+规则核验出金额，与下一单的抓取同时进行。
            # 附件完整性门禁：本单只有入库跑完变成 AUDIT_DONE/MANUAL_REVIEW 后，纯 AI 才会启动（本单附件已全量齐全）。
            import threading as _bg_th
            import heapq as _hq

            global _LIVE_INGEST_CV, _LIVE_INGEST_PQ, _LIVE_INGEST_SEQ, _LIVE_INGEST_STOP
            # 用单例 Condition 保护小顶堆队列（小单优先入库，大单不堵后面小单）
            if _LIVE_INGEST_CV is None:
                _LIVE_INGEST_CV = _bg_th.Condition()
            with _LIVE_INGEST_CV:
                if _LIVE_INGEST_PQ is None:
                    _LIVE_INGEST_PQ = []
                    _LIVE_INGEST_STOP = False
                    _bg_th.Thread(target=_live_ingest_dispatcher, args=(cfg, run_id, trigger), daemon=True, name="live-ingest-dispatcher").start()
                total_sz = sum((Path(a.get("path") or "").stat().st_size if a.get("path") and Path(a.get("path") or "").is_file() else 0) for a in (entry.get("attachments") or []))
                _LIVE_INGEST_SEQ += 1
                _hq.heappush(_LIVE_INGEST_PQ, (total_sz, _LIVE_INGEST_SEQ, entry))
                _LIVE_INGEST_CV.notify_all()
            # 不再重复跑预 OCR 队列（边抓边入库自身就会解析全部附件并写入哈希缓存，避免两个后台抢显卡锁拖慢入库）

            st.update({
                "processed": scanned_pages,
                "stage": "COLLECTING",
                "count": len(catalog),
                "message": f"已采集 {len(catalog)} 张单据（{parsed.get('card_title', '')} {ext_id0}，状态：{parsed.get('status') or '未知'}，附件原件 {len(biz_files)}/{len(parsed['declared_attachments'])}）",
            })
            _save_status(job_dir, st)

            if len(catalog) >= max_cards:
                st["message"] = f"已达到本次抓取上限（{max_cards} 张单据）。"
                break

            if list_phase == "history":
                # 「已处理」列表打开的是独立详情弹窗（无底部「>」翻页按钮），不再浪费时间试翻页，
                # 直接回「已处理」列表选取下一张未抓过的单据（不够会自动滚动加载更早历史单）。
                heartbeat("返回「已处理」列表继续选取下一张历史单…")
                if _fallback_open_history_row_from_list():
                    continue
                st["message"] = f"已遍历完「已处理」列表可访问的历史单据（本次共采集 {len(catalog)} 张）。"
                break

            if _advance_or_stop(f"已采集完当前列表内的新待审单据（本次新采集 {len(catalog)} 张）。"):
                break
            time.sleep(1.0)

        # 同步已完结单据状态：只有当「已翻到待处理列表末尾」或「已覆盖官方页签上的待处理总数」时，
        # 才把库中仍为「审批中」但不在本次已见待审集合里的旧单标记为「已审批」，避免提前抓满 max_cards 时误伤未扫到的待办。
        inactive_marked = 0
        # 安全约束：只有真正覆盖了官方待办总数（或官方列表为空）时才隐藏其它旧单；
        # 绝不能因为单次翻页按钮点不动（reached_list_end）就把其余未看到的待办误判成已审批而隐藏！
        full_coverage = (
            scope_norm == "pending_only" and (
                (official_pending_total > 0 and len(seen_pending_in_official) >= official_pending_total)
                or (official_pending_total == 0 and not catalog and not seen_pending_in_official)
            )
        )
        if full_coverage:
            inactive_marked = _mark_inactive_pending_in_db(db_path, seen_pending_in_official)
        if inactive_marked:
            st["message"] = (st.get("message") or "") + f"（已将 {inactive_marked} 张已审批完结的旧单从待审列表隐藏）"

        if not catalog:
            # 保留真实结束原因（遇到已抓审批中单 / 全部已审批 / 无卡片等），不覆盖为笼统提示
            cur_msg = st.get("message") or ""
            if not cur_msg or cur_msg.startswith("正在准备") or cur_msg.startswith("正在定位") or cur_msg.startswith("已后台打开"):
                st["message"] = "本次没有新单据需要抓取，已结束。"
            # 没有新单据属于正常增量结果：直接结束，不跑核验流水线，也不报错
            st.update({
                "running": False,
                "done": True,
                "ok": True,
                "stage": "NO_NEW",
                "count": 0,
                "run_id": run_id,
            })
            journal.safe_finish(
                "COMPLETED", st["message"], "no_new",
                extra_stats={
                    "official_pending_total": official_pending_total,
                    "seen_pending_count": len(seen_pending_in_official),
                    "inactive_marked": inactive_marked,
                    "skipped_non_pending": int(locals().get("skipped_done", 0) or 0),
                    "synced_status_count": int(locals().get("synced_status", 0) or 0),
                    "new_collected": 0,
                },
            )
            _save_status(job_dir, st)
            return st
        _save_status(job_dir, st)

        (job_dir / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
        st.update({"stage": "AUDITING", "message": f"采集完成，正在对 {len(catalog)} 张真实单据与附件原件执行规则核验与解析…"})
        _save_status(job_dir, st)

        # 先等后台「边抓边入库」线程把尚在途中的单跑完（此前抓完的单早已出金额了！），
        # 再跑一次整批合并（已完成单直接跳过 EXTRACT，仅统一重算跨审批发票查重并出正式报告）。
        if _LIVE_INGEST_CV is not None:
            with _LIVE_INGEST_CV:
                _LIVE_INGEST_STOP = True
                _LIVE_INGEST_CV.notify_all()
            for _ in range(300):
                import threading as _th
                still_running = any(t.name == "live-ingest-dispatcher" and t.is_alive() for t in _th.enumerate())
                if not still_running:
                    break
                time.sleep(1.0)
        if _PREWARM_Q is not None and _PREWARM_DONE is not None:
            # 给预解析 OCR 队列收尾（仅后台缓存，不阻塞金额展示）
            _PREWARM_Q.put(None)
            st["message"] = f"正在合并核验 {len(catalog)} 张单据与生成报告…"
        else:
            st["message"] = f"正在合并核验 {len(catalog)} 张单据与生成报告…"
        cfg["automation"]["simulate_action_delay_ms"] = 0
        runner = BatchRunner(cfg, catalog, source_app="wecom_win_live")

        # 全新实时采集批次：清理本来源同编号的历史派生缓存行并重置为 PENDING，确保新抓到的详情与附件原件入库
        from sqlalchemy import delete, select
        from persistence.db import (
            Approval, ApprovalField, ApprovalFlow, Attachment,
            AuditEvidence, AuditResult, ExtractedDocument, ExtractedField,
            FileNode, InvoiceNumber, ReviewHistory,
        )

        # 增量合并：已由「边抓边入库」跑完（AUDIT_DONE / MANUAL_REVIEW）且已有解析节点的单据保留成果，
        # 最后一批统一在 runner 第 6 步对全部单据重算规则（覆盖跨审批重复发票规则），不重复做 OCR/解压。
        ext_ids = list(catalog.keys())
        with runner.Session() as s:
            from persistence.db import TaskStep
            for ap in s.scalars(select(Approval).where(Approval.source_app == "wecom_win_live", Approval.external_approval_id.in_(ext_ids))).all():
                entry = catalog.get(ap.external_approval_id)
                has_nodes = s.query(FileNode).filter(FileNode.approval_id == ap.id).first() is not None
                already_done = ap.pipeline_status in ("AUDIT_DONE", "MANUAL_REVIEW") and has_nodes
                if not already_done:
                    result_ids = list(s.scalars(select(AuditResult.id).where(AuditResult.approval_id == ap.id)).all())
                    if result_ids:
                        s.execute(delete(AuditEvidence).where(AuditEvidence.audit_result_id.in_(result_ids)))
                    s.execute(delete(AuditResult).where(AuditResult.approval_id == ap.id))
                    s.execute(delete(ReviewHistory).where(ReviewHistory.approval_id == ap.id))
                    s.execute(delete(ExtractedField).where(ExtractedField.approval_id == ap.id))
                    s.execute(delete(InvoiceNumber).where(InvoiceNumber.approval_id == ap.id))
                    s.execute(delete(ExtractedDocument).where(ExtractedDocument.approval_id == ap.id))
                    s.execute(delete(FileNode).where(FileNode.approval_id == ap.id))
                    s.execute(delete(Attachment).where(Attachment.approval_id == ap.id))
                    s.execute(delete(ApprovalField).where(ApprovalField.approval_id == ap.id))
                    s.execute(delete(ApprovalFlow).where(ApprovalFlow.approval_id == ap.id))
                    s.execute(delete(TaskStep).where(TaskStep.approval_id == ap.id, TaskStep.step_name.in_(("DETAIL_CAPTURE", "DOWNLOAD_VERIFY", "EXTRACT"))))
                    ap.pipeline_status = "PENDING"
                if entry:
                    ap.run_id = run_id
                    ap.applicant = entry["applicant"]
                    ap.approval_type = entry["approval_type"]
                    ap.department = entry["department"]
                    ap.amount = entry["amount"]
            s.commit()

        res = runner.run(run_id=run_id, trigger=trigger if trigger != "manual_fetch" else "win_live_readonly", inject_transient_fault=False)
        scope_desc = {"pending_only": "审批中新单", "history_done": "历史已处理单", "all_status": "不限状态单据"}.get(locals().get("scope_norm", "pending_only"), "单据")
        final_msg = (
            f"真实只读采集完成：本次采集 {len(catalog)} 张{scope_desc}，规则核验与报告已生成"
            + (f"；另有 {inactive_marked} 张已完结旧单已归档隐藏" if inactive_marked else "")
            + "。"
        )
        runner_status = "COMPLETED" if res.get("status") == "COMPLETED" else "PARTIAL"
        journal.safe_finish(
            runner_status,
            final_msg if runner_status == "COMPLETED" else (res.get("message") or final_msg),
            "new_collected",
            extra_stats={
                "official_pending_total": official_pending_total,
                "seen_pending_count": len(seen_pending_in_official),
                "new_collected": len(catalog),
                "inactive_marked": inactive_marked,
                "skipped_non_pending": int(locals().get("skipped_done", 0) or 0),
                "synced_status_count": int(locals().get("synced_status", 0) or 0),
            },
        )
        st.update({
            "running": False,
            "done": True,
            "ok": runner_status == "COMPLETED",
            "stage": "DONE",
            "run_id": res.get("run_id", ""),
            "count": len(catalog),
            "message": final_msg,
        })
        _save_status(job_dir, st)
        return st
    except Exception as exc:
        if journal is not None:
            journal.safe_finish("FAILED", str(exc)[:500], "error", level="ERROR", is_error=True, extra_stats={"new_collected": len(catalog)})
        st.update({
            "running": False,
            "done": True,
            "ok": False,
            "stage": "ERROR",
            "message": str(exc)[:500],
        })
        _save_status(job_dir, st)
        raise
    finally:
        _user32().SetCursorPos(old_cursor.x, old_cursor.y)
        for dh in detail_hwnds_to_close:
            try:
                if win32gui.IsWindow(dh):
                    _user32().PostMessageW(dh, 0x0010, 0, 0)
            except Exception:
                pass
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser(description="Windows 企业微信真实只读采集")
    parser.add_argument("--job-dir", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--max-cards", type=int, default=10)
    parser.add_argument("--interval", type=float, default=2.4)
    parser.add_argument("--run-id", default="")
    parser.add_argument("--trigger", default="manual_fetch")
    parser.add_argument("--scope", default="pending_only", choices=["pending_only", "history_done"])
    args = parser.parse_args()
    run_collect(Path(args.job_dir), args.job_id, max_cards=args.max_cards, interval_sec=args.interval, run_id=args.run_id, trigger=args.trigger, scope=args.scope)


if __name__ == "__main__":
    main()
