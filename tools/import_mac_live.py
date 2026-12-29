"""把通过 Mac 终端桥接读取到的真实审批详情（AX 控件文字 + 截图 OCR）导入正式核验流水线。"""
from __future__ import annotations

import json
import shutil
import sys
import uuid
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.config import load_config
from persistence.db import utc_now
from orchestration.runner import BatchRunner
from adapters.wecom_mac.mac_bridge import extract_form_hints_from_text

LABELS = [
    "审批编号", "提交时间", "所在部门", "所属部门", "报销类型", "报销事由", "报销明细",
    "费用类型", "发生时间", "费用金额", "费用说明", "附件", "总费用金额", "报销明细汇总",
]


def parse_ax_window(win: dict) -> tuple[dict[str, str], list[str]]:
    lines = win["lines"]
    # 每行文本已经按 (y, x) 排好，但标签有两份重叠控件，先按 (y±2, x±2) 去重
    dedup = []
    for it in lines:
        t, b = it["text"], it["bbox"]
        if any(t == d["text"] and abs(b[0] - d["bbox"][0]) <= 3 and abs(b[1] - d["bbox"][1]) <= 3 for d in dedup):
            continue
        dedup.append(it)

    kv: dict[str, str] = {}
    for lbl in LABELS:
        for it in dedup:
            if it["text"] == lbl:
                lx, ly = it["bbox"][0], it["bbox"][1]
                cands = [
                    v for v in dedup
                    if v["text"] not in LABELS
                    and abs(v["bbox"][1] - ly) <= 5
                    and lx + 65 <= v["bbox"][0] <= lx + 260
                    and "审批意见" not in v["text"]
                ]
                if cands:
                    cands.sort(key=lambda v: v["bbox"][0])
                    kv[lbl] = cands[0]["text"]
                break

    # 标题行拼接（例如 rick + 的报销 + 审批中）
    header_parts = [it["text"] for it in sorted(dedup, key=lambda i: i["bbox"][0]) if abs(it["bbox"][1] - 298) <= 8]
    header_line = "".join(header_parts)
    applicant = ""
    for it in dedup:
        if it["bbox"][1] < 320 and "的报销" in it["text"]:
            applicant = it["text"].split("的报销")[0].strip()
            break
    if not applicant:
        applicant = header_line.split("的报销")[0].strip() or "未知申请人"

    status = "审批中" if "审批中" in header_line or "审批中" in json.dumps(lines, ensure_ascii=False) else ""
    return {"applicant": applicant, "status": status, "header": header_line, "kv": kv}, [it["text"] for it in dedup]


def main():
    data = json.loads((PROJECT_ROOT / "data/mac_bridge/win_dump.json").read_text(encoding="utf-8"))
    detail_win = next(w for w in data["ax_windows"] if 500 < w["bbox"][2] < 800)
    parsed, flat_lines = parse_ax_window(detail_win)
    kv = parsed["kv"]

    detail_shot = next(s for s in data["shots"] if 500 < s["window"]["width"] < 800)
    ocr_hints = extract_form_hints_from_text(detail_shot["ocr_text"])
    kv_hints = extract_form_hints_from_text("\n".join(f"{k} {v}" for k, v in kv.items()))
    ext_id = kv.get("审批编号") or ocr_hints.get("external_approval_id") or kv_hints.get("external_approval_id")
    if not ext_id:
        raise RuntimeError("未能从真实审批详情中识别审批编号")
    amount_str = kv.get("总费用金额", "").split("（")[0] or kv.get("费用金额", "")
    amount = extract_form_hints_from_text(f"总费用金额 {amount_str}").get("amount") or ocr_hints.get("amount")
    department = kv.get("所在部门") or kv.get("所属部门") or ocr_hints.get("department", "")
    kind = extract_form_hints_from_text("\n".join(f"{k} {v}" for k, v in kv.items())).get("approval_type", "费用报销")
    status = parsed["status"] or "审批中"

    in_dir = PROJECT_ROOT / "data/mac_bridge/archive_inputs"
    in_dir.mkdir(parents=True, exist_ok=True)
    shot_copy = in_dir / f"审批单详情窗口截图_{ext_id}.png"
    shutil.copy2(detail_shot["path"], shot_copy)
    ax_txt = in_dir / f"审批单控件树原文_{ext_id}.txt"
    ax_txt.write_text(
        "来源：Mac 真实企业微信只读桥接（AX 控件树 + 本地 OCR）\n"
        f"读取时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"单据标题：{kv.get('报销类型', '')}｜{ext_id}\n"
        + "\n".join(f"{k}：{v}" for k, v in kv.items())
        + f"\n截图 OCR 原文：\n{detail_shot['ocr_text']}\n",
        encoding="utf-8",
    )

    attachments = [
        {"attachment_id": f"att_mac_{uuid.uuid4().hex[:8]}", "name": shot_copy.name, "source_path": str(shot_copy), "size": shot_copy.stat().st_size},
        {"attachment_id": f"att_mac_{uuid.uuid4().hex[:8]}", "name": ax_txt.name, "source_path": str(ax_txt), "size": ax_txt.stat().st_size},
    ]
    flow = [
        {"node_name": "审批人", "approver": "康玉伟", "action": "审批中", "comment": "", "acted_at": "", "status": "审批中"},
        {"node_name": "办理人", "approver": "康玉伟", "action": "待办理", "comment": "", "acted_at": "", "status": "未开始"},
        {"node_name": "抄送人", "approver": "康玉伟", "action": "抄送", "comment": "", "acted_at": "", "status": "未开始"},
    ]
    entry = {
        "approval_id": ext_id,
        "approval_type": kind,
        "applicant": parsed["applicant"],
        "department": department,
        "amount": amount,
        "currency": "CNY",
        "status": status,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "fields": {
            "事由说明": f"{kv.get('费用说明', '')}（报销类型：{kv.get('报销类型', '')}；报销事由：{kv.get('报销事由', '')}）",
            "提交时间": kv.get("提交时间", ""),
            "附件栏原始值": kv.get("附件", ""),
            "导入来源": "Mac 企业微信真实只读桥接（AX+OCR）",
        },
        "flow": flow,
        "raw_form_text": ax_txt.read_text(encoding="utf-8"),
        "attachments": attachments,
    }
    catalog = {ext_id: entry}
    cfg = load_config()
    runner = BatchRunner(cfg, catalog, source_app="wecom_mac_live")
    res = runner.run(trigger="mac_live_bridge", inject_transient_fault=False)
    (PROJECT_ROOT / "data/mac_bridge/imported_run.json").write_text(json.dumps({"entry": entry, "run_result": res}, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("IMPORT_RESULT:", json.dumps(res, ensure_ascii=False, default=str))

    from persistence.db import get_session_factory, Approval, AuditResult
    from sqlalchemy import select

    sf = get_session_factory(Path(cfg["app"]["data_dir"]) / "database" / "auditor.db")
    with sf() as s:
        ap = s.scalar(select(Approval).where(Approval.external_approval_id == ext_id).order_by(Approval.created_at.desc()))
        if ap:
            rows = s.scalars(select(AuditResult).where(AuditResult.approval_id == ap.id)).all()
            for r in rows:
                print(f"  RULE {r.rule_id} -> {r.status} ({r.severity}) : {r.message}")
    report = Path(cfg["app"]["data_dir"]) / "reports"
    matches = sorted(report.glob(f"*/*/approval_audit.xlsx"), key=lambda p: p.stat().st_mtime, reverse=True)
    if matches:
        print("LATEST_REPORT:", matches[0])


if __name__ == "__main__":
    main()
