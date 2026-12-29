"""由 macOS「终端」执行的「开始抓取」真实只读采集任务。

只读红线：
- 只点击聊天区审批卡片标题、详情窗右上角导出链接、附件行下载箭头、系统保存框的「保存/替换」、详情窗关闭按钮。
- 绝不点击「同意 / 驳回 / 提交 / 催办 / 办理」等业务审批按钮；不移动或删除 ~/Downloads 中的原文件。
- 结果 JSON 原子写入 job 目录 status.json，供后端状态接口读取。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ---------------- 纯文本/控件解析（可单测，不依赖系统权限） ----------------

KNOWN_LABELS = [
    "申请人部门", "所在部门", "所属部门", "申请人", "提交时间", "申请时间", "当前审批状态",
    "审批编号", "审批单号", "费用类型", "报销类型", "申请事由", "报销事由", "事由说明",
    "总费用金额", "费用金额", "报销金额", "申请金额", "发生日期", "发生时间", "费用说明",
    "备注说明", "备注", "费用凭证", "附件", "付款方式", "收款方式", "费用归属", "报销明细汇总",
]

STATUS_WORDS = ("已同意", "已通过", "审批中", "已驳回", "已撤回", "待办理", "待审批", "处理中", "未开始")


def _clean_val(v: str) -> str:
    v = re.sub(r"^[\s:：]+", "", (v or "").strip())
    v = re.sub(r"\s{2,}", " ", v).strip()
    return v


def _split_kv_line(line: str, out: dict[str, str]):
    labels = sorted(KNOWN_LABELS, key=len, reverse=True)
    pat = re.compile(r"(?<![\u4e00-\u9fa5A-Za-z0-9])(" + "|".join(re.escape(x) for x in labels) + r")(?=\s*[:：]|\s)")
    ms = list(pat.finditer(line))
    for idx, m in enumerate(ms):
        end = ms[idx + 1].start() if idx + 1 < len(ms) else len(line)
        val = _clean_val(line[m.end():end])
        if val and m.group(1) not in out:
            out[m.group(1)] = val


def parse_official_form_text(text: str) -> dict:
    """解析企业微信官方导出审批单 PDF 的文本层。"""
    text = text or ""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("审批流程") or line.startswith("审批节点"):
            continue
        _split_kv_line(line, out)
    out = {k: v for k, v in out.items() if v not in KNOWN_LABELS and not v.startswith("附件 ")}

    ext_id = out.get("审批编号", "") or out.get("审批单号", "")
    m_id = re.search(r"审批编号\s*[:：]?\s*([A-Za-z0-9-]{5,40})", text)
    if not ext_id and m_id:
        ext_id = m_id.group(1)

    amount = ""
    upper = ""
    m_amt = re.search(r"(?:费用金额|总费用金额|报销金额|申请金额)\s+([0-9][0-9,]*(?:\.\d{1,2})?)\s*元?(?:（([^）]+)）)?", text)
    if m_amt:
        amount = m_amt.group(1).replace(",", "")
        upper = (m_amt.group(2) or "").replace(" ", "")
    elif out.get("费用金额") or out.get("总费用金额"):
        raw_a = out.get("费用金额") or out.get("总费用金额") or ""
        m2 = re.search(r"([0-9][0-9,\.]+)", raw_a)
        if m2:
            amount = m2.group(1).replace(",", "")

    applicant = out.get("申请人", "")
    m_ap = re.search(r"申请人\s+(\S+)\s+申请人部门", text)
    if m_ap:
        applicant = m_ap.group(1)
    dept = out.get("所在部门") or out.get("申请人部门") or out.get("所属部门") or ""

    status = out.get("当前审批状态", "")
    if not status:
        ms = re.search(r"当前审批状态\s*([^\s]+)", text)
        status = ms.group(1) if ms else "审批中"

    first_lines = " ".join(text.splitlines()[:4])
    if "报销类型" in out or "报销" in first_lines:
        kind = "费用报销"
    elif "采购" in (out.get("费用类型", "") + first_lines) or "费用类型" in out:
        kind = "采购申请"
    else:
        kind = "费用报销" if "报销" in text else "采购申请"

    submit_time = out.get("提交时间", "")
    mt = re.search(r"提交时间\s+([0-9]{4}[/-][0-9]{1,2}[/-][0-9]{1,2}\s+[0-9]{1,2}:[0-9]{2})", text)
    if mt:
        submit_time = mt.group(1)

    kv = {k: v for k, v in out.items() if k not in ("审批编号", "审批单号", "当前审批状态", "申请人部门")}
    if submit_time:
        kv["提交时间"] = submit_time
    if dept:
        kv.setdefault("所在部门", dept)
    if amount:
        kv["费用金额"] = amount

    return {
        "external_approval_id": ext_id,
        "approval_type": kind,
        "applicant": applicant,
        "department": dept,
        "amount": amount,
        "status": status,
        "submit_time": submit_time,
        "upper_amount": upper,
        "kv": kv,
    }


def parse_ax_form_items(items: list[dict], win_bbox: list[float]) -> tuple[dict[str, str], str, str]:
    """从详情窗 AX 文本节点提取同行标签->值、标题行、审批状态。items 元素含 text/bbox。"""
    wx, wy = float(win_bbox[0]), float(win_bbox[1])
    norm = []
    for it in items:
        t = (it.get("text") or "").strip()
        if not t:
            continue
        bx, by, bw, bh = it["bbox"]
        # 同坐标重复控件去重
        if any(n["text"] == t and abs(bx - n["bx"]) <= 3 and abs(by - n["by"]) <= 3 for n in norm):
            continue
        norm.append({"text": t, "bx": bx, "by": by, "bw": bw, "bh": bh, "rx": bx - wx, "ry": by - wy})

    label_set = set(KNOWN_LABELS)
    label_items = []
    for n in norm:
        t_clean = n["text"].rstrip(":：").strip()
        if n["ry"] < 95:
            continue
        is_lbl = t_clean in label_set or (
            2 <= len(t_clean) <= 10 and n["bw"] < 130
            and any(t_clean.endswith(suf) for suf in ("类型", "事由", "金额", "日期", "时间", "说明", "备注", "部门", "编号"))
        )
        if is_lbl:
            n["lbl"] = t_clean
            label_items.append(n)

    kv: dict[str, str] = {}
    all_lbl_ys = [n["by"] for n in label_items]
    for n in label_items:
        ly, lx = n["by"], n["bx"]
        if n["lbl"] in kv:
            continue
        cands = []
        for v in norm:
            if "lbl" in v or v["text"] in label_set:
                continue
            if not (abs(v["by"] - ly) <= 6 and lx + 35 <= v["bx"] <= lx + 400):
                continue
            t = v["text"]
            if t.startswith("大写：") or t in STATUS_WORDS or t.endswith("...") or t == "更多":
                continue
            # 避免把下一行标签的尾巴当值
            if any(abs(v["by"] - yy) <= 4 for yy in all_lbl_ys if yy != ly) and any(abs(v["bx"] - l2["bx"]) < 5 for l2 in label_items):
                continue
            cands.append((v["bx"], t))
        if cands:
            cands.sort(key=lambda x: x[0])
            kv[n["lbl"]] = _clean_val(cands[0][1])

    # 顶部标题行（如张三 / 的费用 / 审批中 或 日月的报销申请）
    head_items = sorted([n for n in norm if 35 <= n["ry"] <= 105 and n["rx"] > 60], key=lambda n: n["bx"])
    head_all = " ".join(n["text"] for n in head_items)
    status = ""
    if "审批中" in head_all:
        status = "审批中"
    elif "已通过" in head_all or "已同意" in head_all:
        status = "已通过"
    elif "已驳回" in head_all:
        status = "已驳回"
    header_clean = "".join(n["text"] for n in head_items if n["text"] not in STATUS_WORDS)
    return kv, header_clean, status


def parse_declared_attachments(text: str) -> list[str]:
    """从官方导出 PDF 文本里提取表单中声明的业务附件文件名（兼容标签同行或下一行）。"""
    names: list[str] = []
    in_att_section = False
    for raw in (text or "").splitlines():
        ln = raw.strip()
        if ln.startswith(("审批流程", "审批节点", "备注信息")):
            break
        if not ln or len(ln) > 180 or "：" in ln or ":" in ln:
            continue
        m_lbl = re.match(r"^(费用凭证|附件)\s*(.*)$", ln)
        if m_lbl:
            rest = m_lbl.group(2).strip()
            in_att_section = True
            if file_like(rest) and rest not in names:
                names.append(rest)
            continue
        # 遇到其他表单标签则离开附件区
        if any(ln.startswith(lbl + " ") for lbl in KNOWN_LABELS):
            in_att_section = False
        if file_like(ln) and not ln.startswith(("官方导出", "审批单详情截图")):
            if ln not in names:
                names.append(ln)
    return names


def card_fingerprint(title: str, time_label: str, kv_lines: list[str]) -> str:
    payload = json.dumps([title or "", time_label or "", list(kv_lines or [])[:4]], ensure_ascii=False)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def parse_official_flow(text: str) -> list[dict]:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    try:
        start = next(i for i, ln in enumerate(lines) if ln.startswith("审批节点"))
    except StopIteration:
        return []
    seg = []
    for ln in lines[start + 1:]:
        if ln.startswith("备注信息"):
            break
        seg.append(ln)

    status_re = re.compile(r"^(" + "|".join(STATUS_WORDS) + r")(?:\s+(.*))?$")
    flow = []
    cur_node = "审批人"
    i = 0
    while i < len(seg):
        ln = seg[i]
        m = status_re.match(ln)
        if m:
            st = m.group(1)
            rest = (m.group(2) or "").strip()
            approver = ""
            acted = ""
            if rest and rest != "/":
                parts = rest.split()
                approver = parts[0] if parts else ""
                tm = re.search(r"(\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2})", rest)
                acted = tm.group(1) if tm else ""
                i += 1
            else:
                j = i + 1
                names = []
                while j < len(seg):
                    nl = seg[j]
                    if status_re.match(nl):
                        break
                    if nl.endswith("/"):
                        nm = nl[:-1].strip()
                        if nm:
                            names.append(nm)
                        j += 1
                    else:
                        break
                approver = "、".join(names)
                i = j
            flow.append({
                "node_name": cur_node,
                "approver": approver or "待处理",
                "action": st,
                "comment": "",
                "acted_at": acted,
                "status": st if st != "已通过" else "已同意",
            })
        else:
            if len(ln) <= 24 and "/" not in ln and not re.search(r"\d{1,2}:\d{2}", ln):
                cur_node = ln.replace(" (", "(")
            i += 1
    return flow[:12]


def build_catalog_entry(
    ext_id: str,
    card_title: str,
    official: dict,
    ax_kv: dict[str, str],
    ax_header: str,
    ax_status: str,
    official_pdf_path: str,
    biz_files: list[dict],
    screenshot_path: str = "",
) -> dict:
    kv = dict(official.get("kv") or {})
    for k, v in (ax_kv or {}).items():
        if v and k != "费用金额" and not kv.get(k):
            kv[k] = v

    applicant = official.get("applicant") or re.split(r"的(报销|费用|采购|付款|出差)", ax_header or "")[0].strip() or "未知"
    department = kv.get("所在部门") or official.get("department") or ""
    if department:
        kv["所在部门"] = department

    # 金额统一存纯数字字符串
    amount = official.get("amount") or ""
    if not amount:
        m = re.search(r"([0-9][0-9,\.]+)", str(ax_kv.get("费用金额") or ax_kv.get("总费用金额") or ""))
        if m:
            amount = m.group(1).replace(",", "")
    if amount:
        kv["费用金额"] = amount

    submit_time = official.get("submit_time") or ax_kv.get("提交时间") or ""
    if submit_time:
        kv["提交时间"] = submit_time

    kind = official.get("approval_type") or ""
    if not kind:
        kind = "费用报销" if ("报销类型" in kv or "报销" in (card_title or "")) else "采购申请"

    status = official.get("status") or ax_status or "审批中"
    reason = next((str(kv.get(k) or "").strip() for k in ("申请事由", "报销事由", "费用说明") if kv.get(k) and str(kv.get(k)).strip() not in ("无", "-")), "") or kv.get("费用类型") or kind
    extra_hint = []
    if kv.get("报销类型"):
        extra_hint.append(f"报销类型：{kv['报销类型']}")
    if kv.get("费用类型"):
        extra_hint.append(f"费用类型：{kv['费用类型']}")
    summary_reason = reason or kind
    reason_text = f"{summary_reason}（{'；'.join(extra_hint)}）" if extra_hint else summary_reason

    att_names = [f["name"] for f in biz_files]
    declared_att = (kv.get("附件") or kv.get("费用凭证") or "").strip()
    if att_names:
        att_field_val = "、".join(att_names)
    elif declared_att and declared_att != "无":
        att_field_val = f"{declared_att}（原件下载未成功，未纳入本次比对）"
    else:
        att_field_val = "无"
    fields = dict(kv)
    fields.update({
        "事由说明": reason_text,
        "附件栏原始值": att_field_val,
        "导入来源": "Mac 企业微信真实只读采集（开始抓取）",
    })
    if att_names:
        fields["上游凭证附件名"] = att_names[0]

    raw_lines = ["来源：Mac 企业微信真实详情（只读采集）", f"单据标题：{card_title or kind}"]
    for k in sorted(fields.keys()):
        raw_lines.append(f"{k}：{fields[k]}")

    attachments = []
    if official_pdf_path and Path(official_pdf_path).exists():
        op = Path(official_pdf_path)
        attachments.append({
            "attachment_id": "off_" + hashlib.md5(ext_id.encode()).hexdigest()[:8],
            "name": f"{ext_id}_官方导出审批单.pdf",
            "source_path": str(op),
            "size": op.stat().st_size,
        })
    for idx, bf in enumerate(biz_files):
        p = Path(bf["path"])
        attachments.append({
            "attachment_id": "biz_" + hashlib.md5(f"{ext_id}:{bf['name']}:{idx}".encode()).hexdigest()[:8],
            "name": bf["name"],
            "source_path": str(p),
            "size": p.stat().st_size,
        })
    if not official_pdf_path and screenshot_path and Path(screenshot_path).exists():
        sp = Path(screenshot_path)
        attachments.append({
            "attachment_id": "shot_" + hashlib.md5(ext_id.encode()).hexdigest()[:8],
            "name": f"审批单详情截图_{ext_id}.png",
            "source_path": str(sp),
            "size": sp.stat().st_size,
        })

    flow = parse_official_flow(Path(official_pdf_path).exists() and _safe_pdf_text(official_pdf_path) or "")
    return {
        "approval_id": ext_id,
        "approval_type": kind,
        "applicant": applicant,
        "department": department,
        "amount": amount or "",
        "currency": "CNY",
        "status": status,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "fields": fields,
        "flow": flow,
        "raw_form_text": "\n".join(raw_lines),
        "attachments": attachments,
    }


def _safe_pdf_text(path: str) -> str:
    try:
        from pypdf import PdfReader

        r = PdfReader(path)
        return "\n".join((p.extract_text() or "") for p in r.pages)
    except Exception:
        return ""


# ---------------- 终端内 macOS AX / 鼠标操作 ----------------


class MacLiveCollector:
    def __init__(self, job_dir: Path, max_cards: int = 5, job_id: str = ""):
        self.job_dir = job_dir
        self.files_root = job_dir / "files"
        self.files_root.mkdir(parents=True, exist_ok=True)
        self.max_cards = max_cards
        self.job_id = job_id or job_dir.name
        self.status_path = job_dir / "status.json"
        self.warnings: list[str] = []
        self.state = {
            "job_id": self.job_id,
            "running": True,
            "done": False,
            "ok": False,
            "stage": "PREPARE",
            "message": "正在启动企业微信采集…",
            "processed": 0,
            "total": 0,
            "current_card": "",
            "run_id": "",
            "count": 0,
            "warnings": [],
            "updated_at": time.time(),
        }

    def publish(self, **kw):
        self.state.update(kw)
        self.state["updated_at"] = time.time()
        self.state["warnings"] = self.warnings[-30:]
        tmp = self.status_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.status_path)

    def run(self):
        import AppKit
        import ApplicationServices as AS
        import Quartz
        from adapters.wecom_mac import mac_bridge
        from tools.mac_wecom_reader import ax_get, ax_point_size
        from tools.mac_wecom_open_pdf2 import post_click, ensure_unobstructed, all_large_windows

        self.AS = AS
        self.ax_get = ax_get
        self.ax_point_size = ax_point_size
        self.post_click = post_click
        self.ensure_unobstructed = ensure_unobstructed
        self.all_large_windows = all_large_windows
        self.Quartz = Quartz
        self.publish(stage="INIT", message="正在连接企业微信窗口…")

        # 0. 打开并检查企业微信
        subprocess.run(["open", "-a", "企业微信"], check=False)
        app = None
        for _ in range(20):
            app = next((a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"), None)
            if app:
                break
            time.sleep(0.5)
        if not app:
            self.publish(running=False, done=True, ok=False, stage="ERROR", message="企业微信未运行，请先打开并登录企业微信后再抓取")
            return
        if not AS.AXIsProcessTrusted():
            self.publish(running=False, done=True, ok=False, stage="ERROR", message="「终端」还没有辅助功能权限，请在系统设置 → 隐私与安全性 → 辅助功能里勾选终端")
            return

        pid = int(app.processIdentifier())
        self.app = app
        self.pid = pid
        self.app_el = AS.AXUIElementCreateApplication(pid)
        AS.AXUIElementSetMessagingTimeout(self.app_el, 5.0)
        app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        time.sleep(1.0)

        # 1. 找主窗口与聊天流里的审批卡片
        main_win = self._main_window()
        if not main_win:
            self.publish(running=False, done=True, ok=False, stage="ERROR", message="没找到企业微信主窗口，请先把企业微信主窗口打开")
            return
        AS.AXUIElementPerformAction(main_win, "AXRaise")
        time.sleep(0.5)

        # 先关闭残留的所有审批详情窗，避免多窗重叠挡住卡片或串窗
        self._close_all_details()
        time.sleep(0.5)

        # 平滑滚动扫描整个聊天列表（不跳变），不因当前屏幕只显示几张而漏单
        self.publish(stage="DISCOVER", message="正在查找聊天里的审批卡片…")
        candidates = self._discover_all_cards(main_win)
        pre_detail = self._detail_window()

        if not candidates and pre_detail is None:
            self.publish(
                running=False, done=True, ok=False, stage="NO_CARDS",
                message="这个聊天窗口里没找到审批卡片，请先切到有审批单的会话再点",
            )
            return

        from core.config import load_config
        from persistence.db import (
            Approval, Attachment, FileNode, ExtractedDocument, ExtractedField, utc_now,
            get_session_factory,
        )
        from sqlalchemy import select, delete

        cfg = load_config()
        Session = get_session_factory(Path(cfg["app"]["data_dir"]) / "database" / "auditor.db")

        # 已完整落库的审批（官方 PDF + 声明附件均已下载验证），直接复用不重抓
        complete_ext_ids, cached_entries = self._load_complete_live(Session)
        card_cache = self._load_card_cache(complete_ext_ids)

        if candidates and pre_detail is not None:
            self._close_detail(pre_detail)
            time.sleep(0.6)

        self._close_all_details()
        entries: dict[str, dict] = {}
        seen_ext: set[str] = set()
        skipped_known = 0
        newly_done = 0

        if candidates:
            for card in candidates:
                # 卡片指纹直接命中完整缓存：连详情窗都不打开
                if card_cache.get(card["fp"]) in complete_ext_ids:
                    skipped_known += 1
                    continue
                if newly_done >= self.max_cards:
                    break
                title = card["text"]
                self.publish(
                    stage="OPEN_CARD", current_card=title, processed=newly_done, total=max(newly_done + 1, self.max_cards),
                    message=f"正在定位卡片：{title}（已新抓 {newly_done} 张，跳过旧单 {skipped_known} 张）",
                )
                det = self._open_candidate_card(main_win, card)
                if det is None:
                    self.warnings.append(f"未能打开卡片：{title}")
                    continue
                try:
                    ext_quick = self._quick_ext_id(det)
                    # 详情编号已完整入库：立刻关窗跳过，不导出、不下载附件
                    if ext_quick and ext_quick in complete_ext_ids:
                        card_cache[card["fp"]] = ext_quick
                        self._save_card_cache(card_cache)
                        skipped_known += 1
                        continue
                    self.publish(stage="COLLECT", current_card=title, processed=newly_done, message=f"正在采集新单：{title}")
                    entry = self._collect_open_detail(det, card_title=title)
                    ext_id = entry["approval_id"]
                    card_cache[card["fp"]] = ext_id
                    self._save_card_cache(card_cache)
                    if ext_id in seen_ext or ext_id in cached_entries:
                        skipped_known += 1
                        continue
                    seen_ext.add(ext_id)
                    entries[ext_id] = entry
                    newly_done += 1
                    self.publish(processed=newly_done, message=f"已新抓 {newly_done} 张（自动跳过已收录 {skipped_known} 张）")
                except Exception as exc:
                    (self.job_dir / f"err_{int(time.time())}.log").write_text(traceback.format_exc(), encoding="utf-8")
                    self.warnings.append(f"读取「{title}」时出错：{str(exc)[:80]}")
                finally:
                    self._close_detail(det)
                    time.sleep(0.6)
        elif pre_detail is not None:
            # 兜底：聊天流没找到卡但当前开着一张详情小窗
            self.publish(stage="OPEN_CARD", total=1, current_card="当前打开的审批详情", message="正在读取当前已打开的审批详情…")
            try:
                entry = self._collect_open_detail(pre_detail, card_title="当前打开的审批详情")
                if entry and entry.get("approval_id"):
                    entries[entry["approval_id"]] = entry
            finally:
                self._close_detail(pre_detail)
            self.publish(processed=1)

        if not entries and not cached_entries:
            self.publish(
                running=False, done=True, ok=False, stage="EMPTY", total=0,
                message="本次没有新采集到审批单，请确认企业微信窗口未被遮挡后重试",
            )
            return

        self.publish(stage="PIPELINE", message=f"新抓 {len(entries)} 张、复用已收录 {len(cached_entries)} 张，正在核验并生成汇总…")
        if entries:
            with Session() as s:
                aps = s.scalars(select(Approval).where(Approval.source_app == "wecom_mac_live", Approval.external_approval_id.in_(list(entries.keys())))).all()
                for ap in aps:
                    ap.pipeline_status = "PENDING"
                    ap.updated_at = utc_now()
                    s.execute(delete(Attachment).where(Attachment.approval_id == ap.id))
                    node_ids = list(s.scalars(select(FileNode.id).where(FileNode.approval_id == ap.id)).all())
                    if node_ids:
                        s.execute(delete(ExtractedField).where(ExtractedField.file_node_id.in_(node_ids)))
                        s.execute(delete(ExtractedDocument).where(ExtractedDocument.file_node_id.in_(node_ids)))
                    s.execute(delete(FileNode).where(FileNode.approval_id == ap.id))
                s.commit()

        from orchestration.runner import BatchRunner

        catalog = dict(cached_entries)
        catalog.update(entries)
        for eid, ent in entries.items():
            catalog[eid] = ent
        runner = BatchRunner(cfg, catalog, source_app="wecom_mac_live")
        res = runner.run(trigger="mac_live_incremental", page_size=max(len(catalog), 20), max_retries=1, inject_transient_fault=False)

        run_id = res.get("run_id", "")
        ok_count = 0
        with Session() as s:
            aps = s.scalars(select(Approval).where(Approval.run_id == run_id)).all()
            ok_count = sum(1 for a in aps if a.pipeline_status in ("AUDIT_DONE", "MANUAL_REVIEW"))

        fail_att = sum(1 for x in self.warnings if "附件下载未完成" in x)
        msg = f"抓取完成：新抓 {len(entries)} 张"
        if cached_entries:
            msg += f"，已收录 {len(cached_entries)} 张"
        if fail_att:
            msg += f"，{fail_att} 个附件未下成"
        else:
            msg += "，AI 复核中"
        self.publish(
            running=False, done=True, ok=bool(run_id and ok_count > 0), stage="DONE",
            run_id=run_id, count=len(catalog), total=len(catalog), processed=len(catalog),
            message=msg,
        )

    # ---------- 增量去重与聊天列表滚动扫描 ----------

    def _card_cache_path(self) -> Path:
        base = self.job_dir.parent.parent if self.job_dir.parent.name == "fetch_jobs" else self.job_dir
        return base / "card_cache.json"

    def _load_card_cache(self, complete_ext_ids: set[str]) -> dict[str, str]:
        fp = self._card_cache_path()
        if not fp.is_file():
            return {}
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if v in complete_ext_ids}
        except Exception:
            pass
        return {}

    def _save_card_cache(self, cache: dict[str, str]):
        try:
            fp = self._card_cache_path()
            tmp = fp.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(fp)
        except Exception:
            pass

    def _load_complete_live(self, Session) -> tuple[set[str], dict[str, dict]]:
        from persistence.db import Approval, Attachment
        from sqlalchemy import select

        complete: set[str] = set()
        entries: dict[str, dict] = {}
        with Session() as s:
            aps = s.scalars(select(Approval).where(Approval.source_app == "wecom_mac_live")).all()
            for ap in aps:
                if ap.pipeline_status not in ("AUDIT_DONE", "MANUAL_REVIEW"):
                    continue
                atts = s.scalars(select(Attachment).where(Attachment.approval_id == ap.id)).all()
                off_row = next((a for a in atts if "官方导出审批单" in (a.source_name or "") and a.download_status == "VERIFIED" and a.storage_path and Path(a.storage_path).exists()), None)
                if off_row is None:
                    continue
                off_text = _safe_pdf_text(off_row.storage_path)
                declared = parse_declared_attachments_from_pdf(off_row.storage_path, off_text)
                biz_ok = {
                    a.source_name for a in atts
                    if a.download_status == "VERIFIED" and a.storage_path and Path(a.storage_path).exists()
                    and "官方导出审批单" not in (a.source_name or "") and not (a.source_name or "").startswith("审批单详情截图")
                }
                if not all(name in biz_ok for name in declared):
                    continue  # 还有声明附件没拿到（如上次被底部栏遮住的附件），下次重抓补齐
                ext_id = ap.external_approval_id
                complete.add(ext_id)
                try:
                    extra = json.loads(ap.form_extra_json or "{}")
                except Exception:
                    extra = {}
                entries[ext_id] = {
                    "approval_id": ext_id,
                    "approval_type": ap.approval_type or "费用报销",
                    "applicant": ap.applicant or "未知",
                    "department": ap.department or "",
                    "amount": ap.amount or "",
                    "currency": ap.currency or "CNY",
                    "status": ap.status or "审批中",
                    "created_at": ap.created_at or "",
                    "updated_at": ap.updated_at or "",
                    "fields": extra,
                    "flow": [],
                    "raw_form_text": ap.raw_form_text or "",
                    "attachments": [],
                }
        return complete, entries

    def _chat_scroll_info(self, main_win):
        AS = self.AS
        wx, wy, ww, wh = self.ax_point_size(main_win)
        nodes = self._walk_nodes(main_win)
        sa_info = None
        for n in nodes:
            if n["role"] == "AXScrollArea":
                rx, ry = n["bbox"][0] - wx, n["bbox"][1] - wy
                if 280 <= rx <= 420 and n["bbox"][2] >= 500 and n["bbox"][3] >= 350:
                    sa_info = n["bbox"]
                    break
        if sa_info is None:
            return None, None, []
        sa_x, sa_y, sa_w, sa_h = sa_info
        sa_right = sa_x + sa_w
        sbs = []
        for n in nodes:
            if n["role"] == "AXScrollBar" and n["bbox"][2] < 30 and n["bbox"][3] > 300:
                if abs(n["bbox"][0] - (sa_right - 16)) < 35 and self.ax_get(n["el"], AS.kAXValueAttribute) is not None:
                    sbs.append(n["el"])
        return sa_info, sbs

    def _chat_scroll_pos(self, sbs) -> float:
        AS = self.AS
        for sb in sbs:
            kids = self.ax_get(sb, AS.kAXChildrenAttribute) or []
            if kids:
                v = self.ax_get(sb, AS.kAXValueAttribute)
                if isinstance(v, (int, float)):
                    return float(v)
        if sbs:
            v = self.ax_get(sbs[0], AS.kAXValueAttribute)
            if isinstance(v, (int, float)):
                return float(v)
        return 1.0

    def _set_chat_scroll(self, sbs, val: float, delay: float = 0.12) -> float | None:
        AS = self.AS
        for sb in sbs:
            try:
                AS.AXUIElementSetAttributeValue(sb, AS.kAXValueAttribute, float(val))
            except Exception:
                pass
        time.sleep(delay)
        return self._chat_scroll_pos(sbs) if sbs else None

    def _smooth_chat_scroll_to(self, sbs, target: float, step: float = 0.045, delay: float = 0.09):
        AS = self.AS
        cur = self._chat_scroll_pos(sbs)
        for i in range(90):
            if abs(cur - target) <= 0.004:
                break
            nxt = min(target, cur + step) if target > cur else max(target, cur - step)
            for sb in sbs:
                try:
                    AS.AXUIElementSetAttributeValue(sb, AS.kAXValueAttribute, float(nxt))
                except Exception:
                    pass
            time.sleep(delay)
            cur = self._chat_scroll_pos(sbs) if i % 6 == 5 else nxt
        return self._set_chat_scroll(sbs, target, delay=0.1)

    def _visible_card_candidates(self, main_win, sa_bbox: list[float]) -> list[dict]:
        AS = self.AS
        wx, wy, ww, wh = self.ax_point_size(main_win)
        sx, sy, sw, sh = sa_bbox
        nodes = self._walk_nodes(main_win)
        out = []
        seen_fp = set()
        for n in nodes:
            t = (n["text"] or "").strip()
            if n["role"] not in ("AXStaticText", "AXButton", "AXLink") or not self._is_card_title(t):
                continue
            bx, by, bw, bh = n["bbox"]
            if not (sx + 40 <= bx and bx + min(bw, 120) <= sx + sw - 20):
                continue
            if by < sy + 8 or by + bh > sy + sh - 12:
                continue  # 标题必须完整落在聊天可视区内，避免点到被上下栏截断的半张卡

            # 向上找所属消息行容器（AXCell / AXRow）以提取时间与卡片内字段摘要
            cell_box = None
            cur = n["el"]
            for _ in range(6):
                par = self.ax_get(cur, AS.kAXParentAttribute)
                if par is None:
                    break
                pr = str(self.ax_get(par, AS.kAXRoleAttribute) or "")
                pb = self.ax_point_size(par)
                if pr in ("AXCell", "AXRow") and pb[2] >= 400:
                    cell_box = pb
                    break
                cur = par

            if cell_box is not None:
                cx, cy, cw, ch = cell_box
                cell_texts = [
                    m for m in nodes
                    if m["role"] == "AXStaticText" and m["text"] and m["bbox"][0] >= cx - 5 and m["bbox"][0] <= cx + cw - 10
                    and m["bbox"][1] >= cy - 5 and m["bbox"][1] <= cy + ch - 5
                ]
            else:
                cell_texts = [m for m in nodes if m["role"] == "AXStaticText" and m["text"] and by - 65 <= m["bbox"][1] <= by + 175 and bx - 200 <= m["bbox"][0] <= bx + 420]

            time_label = ""
            kv_lines = []
            for m in sorted(cell_texts, key=lambda m: (m["bbox"][1], m["bbox"][0])):
                mt = m["text"].strip()
                if m["bbox"][1] < by - 4 and re.fullmatch(r"\d{1,2}:\d{2}", mt) and not time_label:
                    time_label = mt
                if "：" in mt and not mt.startswith(("请填写", "添加备注")) and mt not in kv_lines:
                    kv_lines.append(mt)
            fp = card_fingerprint(t, time_label, kv_lines)
            if fp in seen_fp:
                continue
            seen_fp.add(fp)
            out.append({
                "fp": fp, "text": t, "bbox": bbox_tuple(n["bbox"]), "el": n["el"],
                "time_label": time_label, "card_kv": kv_lines[:4],
            })
        out.sort(key=lambda c: c["bbox"][1])
        return out

    def _collect_visible_at(self, main_win, sa_bbox, by_fp: dict):
        cur = self._chat_scroll_pos(self._cur_sbs) if getattr(self, "_cur_sbs", None) else 1.0
        for c in self._visible_card_candidates(main_win, sa_bbox):
            if c["fp"] not in by_fp:
                c["scroll_val"] = cur
                by_fp[c["fp"]] = c

    def _discover_all_cards(self, main_win) -> list[dict]:
        sa_bbox, sbs = self._chat_scroll_info(main_win)
        if not sa_bbox or not sbs:
            return self._visible_card_candidates(main_win, self.ax_point_size(main_win))

        self._cur_sbs = sbs
        by_fp: dict[str, dict] = {}
        orig_val = self._chat_scroll_pos(sbs)

        AS = self.AS

        def smooth_sweep(start_v: float, end_v: float, step: float = 0.045):
            cur = self._chat_scroll_pos(sbs)
            direction = 1.0 if end_v > cur else -1.0
            for i in range(60):
                self._collect_visible_at(main_win, sa_bbox, by_fp)
                if abs(cur - end_v) <= 0.004:
                    break
                nxt = min(end_v, cur + step) if direction > 0 else max(end_v, cur - step)
                for sb in sbs:
                    try:
                        AS.AXUIElementSetAttributeValue(sb, AS.kAXValueAttribute, float(nxt))
                    except Exception:
                        pass
                time.sleep(0.1)
                cur = nxt

        # 先从当前位置平滑滚到顶部（0.0），再从顶部平滑滚回底部（1.0），全程小步无跳变
        smooth_sweep(orig_val, 0.0)
        # 顶部稍停，给懒加载历史消息一点时间
        time.sleep(0.5)
        self._collect_visible_at(main_win, sa_bbox, by_fp)
        smooth_sweep(0.0, 1.0)
        time.sleep(0.3)

        out = sorted(by_fp.values(), key=lambda c: -float(c.get("scroll_val", 0)))
        return out

    def _open_candidate_card(self, main_win, card: dict, pos_values: list[float] | None = None):
        import AppKit

        sa_bbox, sbs = self._chat_scroll_info(main_win)
        target_fp = card["fp"]

        def find_vis():
            mw = self._main_window() or main_win
            return next((c for c in self._visible_card_candidates(mw, sa_bbox) if c["fp"] == target_fp), None) if sa_bbox else None

        if sbs:
            anchor = float(card.get("scroll_val", self._chat_scroll_pos(sbs)))
            self._smooth_chat_scroll_to(sbs, anchor, step=0.045, delay=0.08)
            target = find_vis()
            if target is None:
                # 锚点附近 ±0.15 小步平滑微调（每步约 38px）
                AS = self.AS
                cur = self._chat_scroll_pos(sbs)
                for probe_target in (anchor - 0.06, anchor + 0.06, anchor - 0.12, anchor + 0.12):
                    self._smooth_chat_scroll_to(sbs, max(0.0, min(1.0, probe_target)), step=0.03, delay=0.09)
                    target = find_vis()
                    if target is not None:
                        break
            if target is None:
                val = self._chat_scroll_pos(sbs)
                for sweep_target in (0.0, 1.0):
                    cur = val
                    direction = 1.0 if sweep_target > cur else -1.0
                    for _ in range(30):
                        nxt = min(1.0, max(0.0, cur + direction * 0.045))
                        val = self._set_chat_scroll(sbs, nxt, delay=0.1) or nxt
                        target = find_vis()
                        if target is not None or abs(val - sweep_target) <= 0.005:
                            break
                        cur = val
                    if target is not None:
                        break
        else:
            target = find_vis()

        if target is None:
            return None
        main_win_el = self._main_window() or main_win
        bx, by, bw, bh = target["bbox"]
        pt = (bx + min(35.0, max(12.0, bw * 0.15)), by + bh / 2)
        cg_id = self._win_cg_id(main_win_el)
        self.app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        ok, _, _ = self.ensure_unobstructed(self.app, main_win_el, pt, cg_id)
        if not ok:
            time.sleep(0.6)
            ok, _, _ = self.ensure_unobstructed(self.app, main_win_el, pt, cg_id)
        if not ok:
            return None
        self.post_click(pt)
        time.sleep(2.4)
        det = self._wait_detail(timeout=6.0)
        if det is not None:
            self._close_other_details(det)
        return det

    def _quick_ext_id(self, det) -> str:
        nodes = self._walk_nodes(det)
        wx, wy, ww, wh = self.ax_point_size(det)
        texts = [n for n in nodes if n["text"]]
        # 优先「审批编号」右侧同行纯数字
        for n in texts:
            if n["text"].rstrip(":：") in ("审批编号", "审批单号"):
                ly = n["bbox"][1]
                cands = [m["text"].strip() for m in texts if abs(m["bbox"][1] - ly) <= 8 and n["bbox"][0] + 30 <= m["bbox"][0] <= n["bbox"][0] + 260 and re.search(r"\d{8,}", m["text"])]
                if cands:
                    m = re.search(r"\d{8,}", cands[0])
                    if m:
                        return m.group(0)
        for n in texts:
            m = re.fullmatch(r"(20\d{10,})", n["text"].strip())
            if m and wy + 80 < n["bbox"][1] < wy + wh - 120:
                return m.group(1)
        return ""

    # ---------- 窗口与节点工具 ----------

    def _win_cg_id(self, win_el):
        wx, wy, ww, wh = self.ax_point_size(win_el)
        cands = [w for w in self.all_large_windows() if w["pid"] == self.pid and abs(w["bbox"][0] - wx) < 5 and abs(w["bbox"][1] - wy) < 5]
        return cands[0]["id"] if cands else None

    def _main_window(self):
        wins = self.ax_get(self.app_el, self.AS.kAXWindowsAttribute) or []
        cands = []
        for w in wins:
            x, y, ww, wh = self.ax_point_size(w)
            if ww >= 900 and wh >= 500:
                cands.append((ww * wh, w))
        cands.sort(key=lambda t: -t[0])
        return cands[0][1] if cands else None

    def _walk_nodes(self, root_el, max_depth=24):
        AS = self.AS
        out = []
        stack = [(root_el, 0)]
        while stack:
            el, d = stack.pop()
            if d > max_depth:
                continue
            role = str(self.ax_get(el, AS.kAXRoleAttribute) or "")
            t = self.ax_get(el, AS.kAXTitleAttribute)
            v = self.ax_get(el, AS.kAXValueAttribute)
            lbl = next((str(x).strip() for x in (t, v) if isinstance(x, str) and x.strip()), "")
            bbox = self.ax_point_size(el)
            subrole = str(self.ax_get(el, AS.kAXSubroleAttribute) or "")
            out.append({"el": el, "role": role, "subrole": subrole, "text": lbl, "bbox": bbox})
            children = self.ax_get(el, AS.kAXChildrenAttribute) or []
            if children and len(children) < 3000:
                for c in reversed(children[:400]):
                    stack.append((c, d + 1))
        return out

    def _detail_window(self):
        wins = self.ax_get(self.app_el, self.AS.kAXWindowsAttribute) or []
        cands = []
        for w in wins:
            x, y, ww, wh = self.ax_point_size(w)
            if 520 <= ww <= 860 and 440 <= wh <= 860:
                nodes = self._walk_nodes(w)
                if any("审批编号" in n["text"] and len(n["text"]) <= 12 for n in nodes):
                    cands.append((ww * wh, w))
        cands.sort(key=lambda t: -t[0])
        return cands[0][1] if cands else None

    def _is_card_title(self, text: str) -> bool:
        t = (text or "").strip()
        if not (4 <= len(t) <= 32) or "：" in t or ":" in t or t.startswith("审批流程"):
            return False
        return t.endswith(("申请", "审批单", "报销审批", "审批", "报销"))

    def _find_cards(self, main_win, max_cards=5):
        wx, wy, ww, wh = self.ax_point_size(main_win)
        nodes = self._walk_nodes(main_win)
        found = []
        for n in nodes:
            if n["role"] not in ("AXStaticText", "AXButton", "AXLink"):
                continue
            bx, by, bw, bh = n["bbox"]
            rx, ry = bx - wx, by - wy
            # 聊天消息流在右侧区域（左侧会话列表约 <320），卡片标题在窗口可视高度内
            if rx < 330 or rx > ww - 120:
                continue
            if by < wy + 50 or by + bh > wy + wh - 25:
                continue
            if not self._is_card_title(n["text"]):
                continue
            if any(abs(bx - f["bbox"][0]) < 15 and abs(by - f["bbox"][1]) < 15 for f in found):
                continue
            found.append({"text": n["text"].strip(), "bbox": bbox_tuple(n["bbox"]), "el": n["el"]})
        found.sort(key=lambda f: (round(f["bbox"][1] / 10), f["bbox"][0]))
        return found

    def _open_card_and_get_detail(self, main_win, title: str, card_hint: dict):
        import AppKit

        for attempt in range(2):
            main_win_el = self._main_window() or main_win
            fresh_cards = self._find_cards(main_win_el, max_cards=30)
            # 按原 y 顺序优先匹配未处理过的同名卡：直接按标题 + 接近原 y 坐标匹配
            target = None
            for c in fresh_cards:
                if c["text"] == title and abs(c["bbox"][1] - card_hint["bbox"][1]) < 60:
                    target = c
                    break
            if target is None:
                target = next((c for c in fresh_cards if c["text"] == title), None)
            if target is None and attempt == 0 and card_hint.get("el") is not None:
                try:
                    self.AS.AXUIElementPerformAction(card_hint["el"], "AXScrollToVisible")
                    time.sleep(0.8)
                    fresh_cards = self._find_cards(self._main_window() or main_win_el, max_cards=30)
                    target = next((c for c in fresh_cards if c["text"] == title), None)
                except Exception:
                    pass
            if target is None:
                continue

            bx, by, bw, bh = target["bbox"]
            pt = (bx + min(max(bw * 0.25, 12), 80), by + bh / 2)
            cg_id = self._win_cg_id(main_win_el)
            self.app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
            ok, _, _ = self.ensure_unobstructed(self.app, main_win_el, pt, cg_id)
            if not ok:
                time.sleep(0.8)
                continue
            self.post_click(pt)
            time.sleep(3.0)
            det = self._wait_detail(timeout=6.0)
            if det is not None:
                return det
        return None

    def _wait_detail(self, timeout=6.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            d = self._detail_window()
            if d is not None:
                return d
            time.sleep(0.4)
        return None

    def _close_detail(self, det):
        if det is None:
            return
        try:
            AS = self.AS
            nodes = self._walk_nodes(det, max_depth=14)
            wx, wy, ww, wh = self.ax_point_size(det)
            close_btn = None
            for n in nodes:
                if n["role"] == "AXButton" and (n["subrole"] == "AXCloseButton" or (n["bbox"][0] - wx < 30 and n["bbox"][1] - wy < 30 and n["bbox"][2] <= 20)):
                    close_btn = n["el"]
                    break
            if close_btn is not None:
                AS.AXUIElementPerformAction(close_btn, "AXPress")
                time.sleep(0.6)
        except Exception:
            pass

    def _is_detail_win(self, w) -> bool:
        try:
            x, y, ww, wh = self.ax_point_size(w)
            return 520 <= ww <= 860 and 440 <= wh <= 860
        except Exception:
            return False

    def _close_other_details(self, keep_det):
        try:
            for w in list(self.ax_get(self.app_el, self.AS.kAXWindowsAttribute) or []):
                if self._is_detail_win(w) and w != keep_det:
                    self._close_detail(w)
        except Exception:
            pass

    def _close_all_details(self):
        for w in list(self.ax_get(self.app_el, self.AS.kAXWindowsAttribute) or []):
            if self._is_detail_win(w):
                self._close_detail(w)
        time.sleep(0.4)

    def _bounded_buttons_and_fields(self):
        """快速有界遍历 AX（限深限节点数，避免卡死），返回 (保存按钮列表, 文本框列表, 替换按钮列表)。"""
        AS = self.AS
        saves, tfs, reps = [], [], []
        wins = self.ax_get(self.app_el, AS.kAXWindowsAttribute) or []
        for w in wins:
            stack = [(w, 0)]
            cnt = 0
            while stack and cnt < 900:
                el, d = stack.pop()
                cnt += 1
                if d > 18:
                    continue
                role = str(self.ax_get(el, AS.kAXRoleAttribute) or "")
                if role == "AXButton":
                    t = self.ax_get(el, AS.kAXTitleAttribute)
                    b = self.ax_point_size(el)
                    if t == "保存" and b[2] >= 45 and b[0] > 0:
                        saves.append((el, b))
                    elif t == "替换" and b[2] >= 45 and b[0] > 0:
                        reps.append((el, b))
                elif role == "AXTextField":
                    b = self.ax_point_size(el)
                    tfs.append((el, b))
                for c in (self.ax_get(el, AS.kAXChildrenAttribute) or [])[:150]:
                    stack.append((c, d + 1))
        return saves, tfs, reps

    def _move_mouse(self, pt, hold=0.2):
        Q = self.Quartz
        mv = Q.CGEventCreateMouseEvent(None, Q.kCGEventMouseMoved, Q.CGPointMake(*pt), Q.kCGMouseButtonLeft)
        Q.CGEventPost(Q.kCGHIDEventTap, mv)
        time.sleep(hold)

    def _save_via_unique_name(self, ext_id: str, suffix: str, dirs, timeout=16.0) -> Path | None:
        """在系统保存面板中填入唯一临时文件名（避开「替换」确认框，实测 2 秒内落盘），再把文件移到 job 临时目录返回。"""
        AS = self.AS
        suffix = suffix.lower()
        unique_name = f"wa_tmp_{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}{suffix}"
        dl_dirs = [Path(d) for d in dirs]

        # 1. 等保存面板出现（最多 8 秒）
        t0 = time.time()
        saves = []
        tfs = []
        while time.time() - t0 < 8.0:
            saves, tfs, _ = self._bounded_buttons_and_fields()
            if saves:
                break
            time.sleep(0.3)
        if not saves:
            return None
        sb_box = max([b for _, b in saves], key=lambda b: b[0])

        # 2. 填唯一文件名（只选「保存为」那一行：y 最小且在保存按钮左上方区域，避开 y 偏下的「标签」栏）
        set_ok = False
        cand_tfs = [
            (b[1], el, b) for el, b in tfs
            if sb_box[0] - 290 <= b[0] <= sb_box[0] - 20 and sb_box[1] - 180 <= b[1] <= sb_box[1] - 35 and b[2] >= 120
        ]
        cand_tfs.sort(key=lambda x: x[0])
        for _ in range(4):
            if cand_tfs:
                _, fel, fb = cand_tfs[0]
                try:
                    AS.AXUIElementSetAttributeValue(fel, AS.kAXValueAttribute, unique_name)
                    time.sleep(0.2)
                    cur = str(self.ax_get(fel, AS.kAXValueAttribute) or "")
                    if unique_name in cur:
                        set_ok = True
                        break
                except Exception:
                    pass
            time.sleep(0.3)
            _, tfs2, _ = self._bounded_buttons_and_fields()
            cand_tfs = sorted(
                [(b[1], el, b) for el, b in tfs2 if sb_box[0] - 290 <= b[0] <= sb_box[0] - 20 and sb_box[1] - 180 <= b[1] <= sb_box[1] - 35 and b[2] >= 120],
                key=lambda x: x[0],
            )

        before_snap = self._snapshot_dir_files(dl_dirs)
        t_save = time.time()
        last_click_save = 0.0
        last_rep_click = 0.0
        deadline = t_save + timeout
        last_sig = None
        stable_since = None

        while time.time() < deadline:
            now = time.time()
            if not set_ok and now - t_save > 2.0:
                # 兜底：真实鼠标点保存一次（若触发替换框再处理）
                pass

            saves_now, _, reps_now = self._bounded_buttons_and_fields()

            # 查找目标文件（不按 mtime 过滤，因为企业微信会保留原始文件旧 mtime）
            found_path = None
            for d in dl_dirs:
                p = d / unique_name
                if set_ok and p.exists() and p.is_file() and p.stat().st_size > 0:
                    found_path = p
                    break
            if found_path is None and not set_ok:
                cands = []
                for d in dl_dirs:
                    for p in d.iterdir():
                        if not p.is_file() or p.name.startswith("."):
                            continue
                        if p.suffix.lower() != suffix:
                            continue
                        if str(p) not in before_snap:
                            cands.append(p)
                if cands:
                    found_path = cands[0]

            if found_path is not None:
                sig = (str(found_path), found_path.stat().st_size)
                if sig != last_sig:
                    last_sig = sig
                    stable_since = now
                elif stable_since and now - stable_since >= 0.6 and not reps_now:
                    # 移走我们刚产生的临时文件（不留在用户下载目录）
                    tmp_dest_dir = self.job_dir / "downloaded_tmp"
                    tmp_dest_dir.mkdir(parents=True, exist_ok=True)
                    dest = tmp_dest_dir / unique_name
                    shutil.move(str(found_path), str(dest))
                    return dest

            # 点击保存：优先 AXPress，找不到时再真实鼠标点击
            if saves_now and (not last_click_save or now - last_click_save > 3.5):
                el_s, b = max(saves_now, key=lambda pair: pair[1][0])
                try:
                    err_p = AS.AXUIElementPerformAction(el_s, "AXPress")
                except Exception:
                    err_p = -1
                if err_p != 0:
                    pt = (b[0] + b[2] / 2, b[1] + b[3] / 2)
                    self._move_mouse(pt, 0.2)
                    self.post_click(pt)
                last_click_save = now
                time.sleep(0.9)
                continue

            # 兜底替换确认（只有 set_ok 失败时才可能弹）
            if reps_now and (not last_rep_click or now - last_rep_click > 4.0):
                el_r, b = reps_now[0]
                try:
                    if AS.AXUIElementPerformAction(el_r, "AXPress") != 0:
                        raise RuntimeError("press fail")
                except Exception:
                    pt = (b[0] + b[2] / 2, b[1] + b[3] / 2)
                    self._move_mouse(pt, 0.2)
                    self.post_click(pt)
                last_rep_click = now
                time.sleep(0.8)
            time.sleep(0.35)

        self._press_escape_once()
        time.sleep(0.4)
        saves_left, _, _ = self._bounded_buttons_and_fields()
        if saves_left:
            self._press_escape_once()
        return None

    def _safe_copy(self, src: Path, dst: Path) -> Path | None:
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            return dst if dst.exists() and dst.stat().st_size > 0 else None
        except Exception:
            return None

    def _post_wheel(self, pt, delta_lines: int):
        Q = self.Quartz
        ev = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitLine, 1, int(delta_lines))
        Q.CGEventSetLocation(ev, Q.CGPointMake(*pt))
        Q.CGEventPost(Q.kCGHIDEventTap, ev)

    def _detail_ref_ry(self, det) -> float | None:
        wx, wy, ww, wh = self.ax_point_size(det)
        for n in self._walk_nodes(det):
            if n["text"].rstrip(":：") in ("审批编号", "审批单号"):
                return n["bbox"][1] - wy
        for n in self._walk_nodes(det):
            if n["text"].rstrip(":：") == "提交时间":
                return n["bbox"][1] - wy
        return None

    def _post_wheel_px(self, pt, delta_px: int):
        Q = self.Quartz
        ev = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitPixel, 1, int(delta_px))
        Q.CGEventSetLocation(ev, Q.CGPointMake(*pt))
        Q.CGEventPost(Q.kCGHIDEventTap, ev)

    def _detail_top_ref_ry(self, det) -> float | None:
        wx, wy, ww, wh = self.ax_point_size(det)
        ys = [n["bbox"][1] - wy for n in self._walk_nodes(det) if n["text"].rstrip(":：") in ("审批编号", "审批单号")]
        return min(ys) if ys else None

    def _scroll_detail_to_top(self, det):
        import AppKit

        wx, wy, ww, wh = self.ax_point_size(det)
        self.app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        self.AS.AXUIElementPerformAction(det, "AXRaise")
        time.sleep(0.4)
        self._move_mouse((wx + 330, wy + 260), 0.2)
        target_ry = 124.5  # 实测详情在最顶部时「审批编号」标签 rel y≈124.5
        for _ in range(25):
            ry = self._detail_top_ref_ry(det)
            if ry is not None and abs(ry - target_ry) <= 4:
                return
            delta = int(target_ry - ry) if ry is not None else 140
            delta = max(-40, min(150, delta))
            self._post_wheel_px((wx + 330, wy + 260), delta)
            time.sleep(0.25)

    def _match_row_nodes(self, nodes, fname: str):
        out = []
        seen_y: list[float] = []
        for n in sorted(nodes, key=lambda x: x["bbox"][1]):
            t = (n["text"] or "").strip()
            bx, by, bw, bh = n["bbox"]
            if n["role"] != "AXStaticText" or bw <= 0 or bw > 540:
                continue
            ok = t == fname
            if not ok and t.endswith(("...", "…")):
                pref = t.rstrip(".…").strip()
                if len(pref) >= 6 and fname.startswith(pref):
                    ok = True
            if not ok and file_like(t):
                # 有时 AX 给出的是完整文本但带尾随空格已 strip，或被匹配 fname 互为前缀（需足够长）
                if len(t) >= 18 and fname.startswith(t):
                    ok = True
            if ok and not any(abs(by - yy) <= 4 for yy in seen_y):
                seen_y.append(by)
                out.append(n)
        return out

    def _scroll_row_into_band(self, det, fname: str, hint_bbox=None):
        """像素级闭环滚动：把目标附件行滚到 cy_rel∈[185, 390]（底部固定审批栏从 rel y≈490 起遮挡，绝不点到栏上）。"""
        wx, wy, ww, wh = self.ax_point_size(det)
        target_cy = 285.0
        last_cy = None
        no_progress = 0
        for _ in range(24):
            wx, wy, ww, wh = self.ax_point_size(det)
            nodes = self._walk_nodes(det)
            cands = self._match_row_nodes(nodes, fname)
            # 优先选当前就在可视区内的行
            cands.sort(key=lambda n: abs((n["bbox"][1] + n["bbox"][3] / 2) - wy - target_cy))
            target = cands[0] if cands else None
            if target is None:
                self._post_wheel_px((wx + 330, wy + 260), -110)
                time.sleep(0.28)
                continue
            bx, by, bw, bh = target["bbox"]
            cy_rel = (by + bh / 2) - wy
            if 185 <= cy_rel <= 390 and wx + 40 <= bx <= wx + ww - 60:
                return (bx, by, bw, bh), (wx, wy, ww, wh)
            if last_cy is not None and abs(cy_rel - last_cy) < 2.0:
                no_progress += 1
            else:
                no_progress = 0
            if no_progress >= 4:
                return None  # 已到详情滚动尽头仍找不到该行可见位置
            last_cy = cy_rel
            delta = max(-110, min(110, int(round(target_cy - cy_rel))))
            self._post_wheel_px((wx + 330, wy + 260), delta)
            time.sleep(0.28)
        return None

    def _collect_open_detail(self, det, card_title: str) -> dict:
        self._close_other_details(det)
        self._scroll_detail_to_top(det)
        wx, wy, ww, wh = self.ax_point_size(det)
        dl_dirs = [Path.home() / "Downloads", Path.home() / "Desktop"]

        nodes_top = self._walk_nodes(det)
        ax_kv_top, ax_header, ax_status = parse_ax_form_items([{"text": n["text"], "bbox": n["bbox"]} for n in nodes_top if n["text"]], [wx, wy, ww, wh])
        kv_acc: dict[str, str] = {k: v for k, v in ax_kv_top.items() if v}
        ext_hint = ax_kv_top.get("审批编号") or ""

        # 详情窗顶部截图留档
        shot_path = ""
        cg_id = self._win_cg_id(det)
        if cg_id:
            sp = self.job_dir / f"detail_{int(time.time())}.png"
            r = subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(cg_id), str(sp)], capture_output=True)
            if r.returncode == 0 and sp.exists() and sp.stat().st_size > 3000:
                shot_path = str(sp)

        # 1. 官方导出审批单 PDF（右上角最右侧 AXLink）——PDF 含完整表单字段与附件清单
        official_pdf_copy = ""
        official_text = ""
        export_el = None
        best_lx = -1
        for n in nodes_top:
            bx, by, bw, bh = n["bbox"]
            if n["role"] == "AXLink" and (by - wy) < 105 and (bx - wx) > ww * 0.5:
                if bx > best_lx:
                    best_lx = bx
                    export_el = n["el"]
        if export_el is not None:
            self.publish(message=f"正在导出「{card_title}」官方审批单…")
            self.AS.AXUIElementPerformAction(export_el, "AXPress")
            m_ext = re.search(r"\d{10,}", ext_hint)
            id_pat = m_ext.group(0) if m_ext else (ext_hint if len(ext_hint) >= 6 else "")
            exported = self._save_via_unique_name(ext_hint or "off", ".pdf", dl_dirs, timeout=22.0)
            if exported is not None:
                pdf_txt = _safe_pdf_text(str(exported))
                if id_pat and pdf_txt and id_pat not in pdf_txt:
                    exported.unlink(missing_ok=True)
                    exported = None
            if exported is not None:
                official_text = _safe_pdf_text(str(exported))
                off_info_tmp = parse_official_form_text(official_text)
                real_ext_tmp = off_info_tmp.get("external_approval_id") or ext_hint or "UNKNOWN"
                final_dir_tmp = self.files_root / real_ext_tmp
                final_dir_tmp.mkdir(parents=True, exist_ok=True)
                final_off_tmp = final_dir_tmp / f"{real_ext_tmp}_官方导出审批单.pdf"
                shutil.copy2(str(exported), str(final_off_tmp))
                exported.unlink(missing_ok=True)
                official_pdf_copy = str(final_off_tmp)
        else:
            self.warnings.append(f"{card_title}：未找到右上角导出按钮")

        off_info = parse_official_form_text(official_text) if official_text else {}
        ext_id = off_info.get("external_approval_id") or ext_hint
        if not ext_id:
            m_e = re.search(r"\d{10,}", ax_header or "")
            ext_id = m_e.group(0) if m_e else ""
        if not ext_id:
            raise RuntimeError("未识别到审批编号")
        declared_names = parse_declared_attachments_from_pdf(official_pdf_copy, official_text) if official_pdf_copy else parse_declared_attachments(official_text)

        # 导出保存后稍候，确保保存面板完全关闭、详情窗焦点恢复
        time.sleep(1.2)
        self._close_other_details(det)
        self.AS.AXUIElementPerformAction(det, "AXRaise")

        # 2. 分段向下滚动详情，合并下方字段与所有附件行（含被底部固定栏遮住的行）
        att_map: dict[str, dict] = {}
        size_re = re.compile(r"^\d+(?:\.\d+)?\s*(?:KB|MB|GB|B)$", re.I)

        def match_att_name(t: str) -> str:
            t = t.strip()
            if t in declared_names:
                return t
            if t.endswith(("...", "…")):
                pref = t.rstrip(".…").strip()
                if len(pref) >= 6:
                    hits = [dn for dn in declared_names if dn.startswith(pref)]
                    if len(hits) == 1:
                        return hits[0]
            if file_like(t) and not t.endswith(("...", "…")):
                # 纯片段（如 PDF 换行碎片或文件名尾部）不当作独立附件
                if not any(t != dn and dn.endswith(t) for dn in declared_names):
                    return t
            return ""

        def scan_once():
            nonlocal kv_acc
            wxx, wyy, www, whh = self.ax_point_size(det)
            ns = self._walk_nodes(det)
            ax_kv_i, _, _ = parse_ax_form_items([{"text": n["text"], "bbox": n["bbox"]} for n in ns if n["text"]], [wxx, wyy, www, whh])
            for k, v in ax_kv_i.items():
                if v:
                    kv_acc.setdefault(k, v)
            sig_parts = []
            for n in sorted([m for m in ns if m["role"] == "AXStaticText" and m["text"]], key=lambda m: (m["bbox"][1], m["bbox"][0]))[:30]:
                sig_parts.append((n["text"][:20], round((n["bbox"][1] - wyy) / 8)))
            for n in ns:
                t = (n["text"] or "").strip()
                bx, by, bw, bh = n["bbox"]
                ry = by - wyy
                if n["role"] not in ("AXStaticText", "AXLink") or not t or len(t) > 160 or bw > 560 or ry < 95:
                    continue
                if any(x in t for x in ("官方导出", "审批单详情截图", "添加备注", "请填写")):
                    continue
                full_name = match_att_name(t)
                if not full_name:
                    continue
                size_label = ""
                for m in ns:
                    mb = m["bbox"]
                    if m["text"] and abs(mb[1] - by) <= 8 and mb[0] >= bx + bw - 4 and mb[0] <= bx + bw + 120 and size_re.match(m["text"].strip()):
                        size_label = m["text"].strip()
                        break
                if full_name not in att_map or (not att_map[full_name].get("bbox") and bw):
                    att_map[full_name] = {"name": full_name, "bbox": bbox_tuple(n["bbox"]), "size_label": size_label}
            return tuple(sig_parts)

        prev_sig = None
        stagnant = 0
        for step in range(24):
            sig = scan_once()
            if step > 0 and sig == prev_sig:
                stagnant += 1
                if stagnant >= 2:
                    break
            else:
                stagnant = 0
            prev_sig = sig
            # 每次像素级向下滚 150px，保证附件行不会跳过可视区
            self._post_wheel_px((wx + 330, wy + 260), -150)
            time.sleep(0.28)

        # 以官方 PDF 声明的完整文件名为准；额外补充带文件大小标识、且非声明名碎片的 AX 附件行
        ordered_names = []
        for dn in declared_names:
            if dn not in ordered_names:
                ordered_names.append(dn)
        for nm, rec in att_map.items():
            if nm in ordered_names or Path(nm).name != nm:
                continue
            if any(nm != dn and (nm in dn) for dn in declared_names):
                continue
            if declared_names and not rec.get("size_label"):
                continue
            ordered_names.append(nm)
        ordered_names = [Path(n).name for n in ordered_names if n][:20]

        biz_files = []
        for idx, raw_name in enumerate(ordered_names, start=1):
            fname = Path(raw_name).name
            rec = att_map.get(raw_name) or att_map.get(fname) or {}
            short = fname if len(fname) <= 20 else fname[:10] + "…" + fname[-7:]
            self.publish(message=f"正在下载附件 {idx}/{len(ordered_names)}：{short}")
            got = self._download_one_attachment(det, fname, rec.get("bbox"), dl_dirs, size_label=rec.get("size_label", ""))
            if got is not None:
                dst_dir = self.files_root / ext_id
                dst_dir.mkdir(parents=True, exist_ok=True)
                dst = dst_dir / fname
                if dst.exists():
                    dst.unlink()
                copied = self._safe_copy(got, dst)
                if copied is not None and copied.stat().st_size > 0:
                    biz_files.append({"name": fname, "path": str(copied)})
                    continue
            self._press_escape_once()
            self._close_other_details(det)
            # 自动补抓：第一张附件偶发因导出保存框刚关闭焦点未稳而失败，再独立重试一轮
            self.publish(message=f"正在补抓附件：{short}")
            time.sleep(0.8)
            got_retry = self._download_one_attachment(det, fname, rec.get("bbox"), dl_dirs, size_label=rec.get("size_label", ""))
            if got_retry is not None and got_retry.exists():
                dst_dir = self.files_root / ext_id
                dst_dir.mkdir(parents=True, exist_ok=True)
                dst = dst_dir / fname
                if dst.exists():
                    dst.unlink()
                copied = self._safe_copy(got_retry, dst)
                if copied is not None and copied.stat().st_size > 0:
                    biz_files.append({"name": fname, "path": str(copied)})
                    continue
            self.warnings.append(f"{ext_id} 附件下载未完成：{fname}")

        # AX 原文留档（仅备查，不进业务附件卡片）
        ax_dump = self.files_root / ext_id / f"审批单控件树原文_{ext_id}.txt"
        ax_dump.parent.mkdir(parents=True, exist_ok=True)
        ax_dump.write_text("\n".join(sorted(kv_acc.keys()) and [f"{k}：{v}" for k, v in kv_acc.items()] or []), encoding="utf-8")

        return build_catalog_entry(
            ext_id=ext_id,
            card_title=card_title,
            official=off_info,
            ax_kv=kv_acc,
            ax_header=ax_header,
            ax_status=ax_status,
            official_pdf_path=official_pdf_copy,
            biz_files=biz_files,
            screenshot_path=shot_path,
        )

    def _snapshot_dir_files(self, dirs):
        snap = {}
        for d in dirs:
            try:
                for p in Path(d).iterdir():
                    if p.is_file() and not p.name.startswith("."):
                        st = p.stat()
                        snap[str(p)] = (st.st_size, st.st_mtime)
            except Exception:
                pass
        return snap

    def _row_right_edge(self, det, px: float, py: float, pw: float, ww: float) -> float:
        """向上找附件灰色行容器的右边界（宽约 410pt，x 起点 rel≈177）。"""
        AS = self.AS
        wx, wy, _, _ = self.ax_point_size(det)
        node_el = None
        for n in self._walk_nodes(det):
            if abs(n["bbox"][0] - px) < 2 and abs(n["bbox"][1] - py) < 2:
                node_el = n["el"]
                break
        if node_el is not None:
            for _ in range(5):
                par = self.ax_get(node_el, AS.kAXParentAttribute)
                if par is None:
                    break
                b = self.ax_point_size(par)
                rx_rel, bw = b[0] - wx, b[2]
                if 150 <= rx_rel <= 215 and 340 <= bw <= 480:
                    return b[0] + bw
                node_el = par
        return wx + ww - 93.5  # 680 宽详情窗附件框右缘 rel≈586.5

    def _download_one_attachment(self, det, fname: str, hint_bbox, dl_dirs, size_label: str = "") -> Path | None:
        import AppKit
        from tools.mac_wecom_open_pdf2 import top_window_at

        AS = self.AS
        self._close_other_details(det)
        for pos_try in range(2):
            placed = self._scroll_row_into_band(det, fname)
            if placed is None:
                return None
            target_bbox, win_b = placed
            wx, wy, ww, wh = win_b
            px, py, pw, ph = target_bbox
            cy = py + ph / 2
            if not (180 <= cy - wy <= 395):
                continue

            right_edge = self._row_right_edge(det, px, py, pw, ww)
            icon_x = right_edge - 46.5  # 实测三图标：预览 right-76.5 / 下载 right-46.5 / 立方体 right-16.5
            icon_pt = (icon_x, cy)
            cg_wid = self._win_cg_id(det)

            self.app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
            AS.AXUIElementPerformAction(det, "AXRaise")
            time.sleep(0.45)

            # 先悬停文件名区域触发行内按钮渲染
            hover_x = px + min(55.0, max(20.0, pw * 0.35))
            self._move_mouse((hover_x, cy), 1.1)
            row_top, _ = top_window_at((hover_x, cy))
            if cg_wid and row_top != cg_wid:
                AS.AXUIElementPerformAction(det, "AXRaise")
                time.sleep(0.5)
                self._move_mouse((hover_x, cy), 1.1)

            # 分段平滑滑到下载箭头正上方（保持悬停不中断）
            for xstep in (hover_x + (icon_x - hover_x) * 0.4, hover_x + (icon_x - hover_x) * 0.75, icon_x - 10, icon_x):
                self._move_mouse((xstep, cy), 0.22)
            time.sleep(0.4)

            top_id, _ = top_window_at(icon_pt)
            if cg_wid and top_id != cg_wid:
                continue

            self.post_click(icon_pt)
            time.sleep(0.5)
            suf = Path(fname).suffix or ".pdf"
            got = self._save_via_unique_name(f"{wx:.0f}", suf, dl_dirs, timeout=32.0)
            if got is not None:
                return got
            self._press_escape_once()
        return None

    def _press_escape_once(self):
        Q = self.Quartz
        try:
            for t in (Q.kCGEventKeyDown, Q.kCGEventKeyUp):
                ev = Q.CGEventCreateKeyboardEvent(None, 53, t == Q.kCGEventKeyDown)
                Q.CGEventPost(Q.kCGHIDEventTap, ev)
            time.sleep(0.3)
        except Exception:
            pass


ATT_EXT = r"(?:pdf|xlsx?|docx?|csv|ofd|zip|rar|7z|pptx?|png|jpe?g|webp|txt|xml)"
FILE_BLOB_RE = re.compile(r".+?\." + ATT_EXT, re.I)
FILE_END_RE = re.compile(r"\." + ATT_EXT + r"$", re.I)


def file_like(t: str) -> bool:
    return bool(FILE_END_RE.search((t or "").strip()))


def _split_att_blob(s: str) -> list[str]:
    out: list[str] = []
    for m in FILE_BLOB_RE.finditer(s or ""):
        part = m.group(0).strip()
        if file_like(part) and part not in out:
            out.append(part)
    return out


def _extract_pdf_parts(pdf_path: str) -> list[tuple[float, float, str]]:
    from pypdf import PdfReader

    parts: list[tuple[float, float, str]] = []

    def visitor(text, cm, tm, font_dict, font_size):
        t = (text or "").strip()
        if t:
            parts.append((round(float(tm[4]), 1), round(float(tm[5]), 1), t))

    for pg in PdfReader(pdf_path).pages:
        pg.extract_text(visitor_text=visitor)
    return parts


def parse_declared_attachments_from_parts(parts: list[tuple[float, float, str]]) -> list[str]:
    names: list[str] = []

    def add(p: str):
        p = (p or "").strip()
        if p and p != "无" and file_like(p) and p not in names:
            names.append(p)

    # A. 报销明细表格的「附件」列：按精确 x/y 坐标取出该列所有换行碎片并拼接
    for x, y, t in parts:
        if t.strip() != "附件":
            continue
        row_mates = [rt for rx, ry, rt in parts if abs(ry - y) <= 4]
        if not any("费用类型" in rt or "发生时间" in rt for rt in row_mates):
            continue
        below_breaks = [by for bx, by, bt in parts if by > y + 8 and (bt.startswith("总费用金额") or bt.startswith("审批流程"))]
        if not below_breaks:
            continue
        bot_y = min(below_breaks)
        cell = [(cy, cx, ct) for cx, cy, ct in parts if y + 8 < cy < bot_y - 4 and cx > x - 65]
        cell.sort(key=lambda z: (round(z[0], 0), z[1]))
        blob = "".join(ct for _, _, ct in cell).strip()
        if blob and blob != "无":
            for p in _split_att_blob(blob):
                add(p)
        break

    # B. 非表格「费用凭证 / 附件」字段
    left_ys = sorted({ly for lx, ly, lt in parts if lx < 125 and any(lt.startswith(k) for k in KNOWN_LABELS)}
                     | {y for _, y, t in parts if t.startswith("审批流程") or t.startswith("总费用金额")})
    for lx, ly, lt in parts:
        if lt.strip() not in ("费用凭证", "附件") or lx > 120:
            continue
        right_xs = [round(px, 0) for px, py, pt in parts if abs(py - ly) < 120 and lx + 50 < px < lx + 220 and pt.strip()]
        if not right_xs:
            continue
        val_x = max(set(right_xs), key=right_xs.count)
        prev_y = max([yy for yy in left_ys if yy < ly - 2], default=ly - 80)
        next_y = min([yy for yy in left_ys if yy > ly + 2], default=ly + 120)
        vals = [(vy, vt.strip()) for vx, vy, vt in parts if abs(vx - val_x) < 22 and prev_y + 3 < vy < next_y - 3 and vt.strip()]
        vals.sort(key=lambda z: z[0])
        buf = ""
        for _, vt in vals:
            buf += vt
            if file_like(buf):
                for p in _split_att_blob(buf):
                    add(p)
                buf = ""
        if buf and file_like(buf):
            add(buf)

    # 去掉只是其他完整文件名末尾子串的碎片
    return [n for n in names if not any(n != m and m.endswith(n) for m in names)]


def parse_declared_attachments_from_pdf(pdf_path: str, fallback_text: str = "") -> list[str]:
    try:
        names = parse_declared_attachments_from_parts(_extract_pdf_parts(pdf_path))
        if names or "附件" in (fallback_text or "") or "费用凭证" in (fallback_text or ""):
            return names
    except Exception:
        pass
    return parse_declared_attachments(fallback_text)


def bbox_tuple(b):
    return (float(b[0]), float(b[1]), float(b[2]), float(b[3]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--job-dir", required=True)
    ap.add_argument("--max-cards", type=int, default=5)
    ap.add_argument("--job-id", default="")
    args = ap.parse_args()

    job_dir = Path(args.job_dir).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    job = MacLiveCollector(job_dir, max_cards=args.max_cards, job_id=args.job_id or job_dir.name)
    try:
        job.run()
    except Exception as exc:
        (job_dir / "traceback.log").write_text(traceback.format_exc(), encoding="utf-8")
        msg = str(exc) or exc.__class__.__name__
        job.publish(running=False, done=True, ok=False, stage="ERROR", message=f"抓取中断：{msg[:90]}")


if __name__ == "__main__":
    main()
