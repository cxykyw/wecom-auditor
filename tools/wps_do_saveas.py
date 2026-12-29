import sys, time, json
from pathlib import Path
PROJECT_ROOT = Path("/Users/kyw/project/kimi-project/wecom-auditor")
sys.path.insert(0, str(PROJECT_ROOT))
import AppKit, ApplicationServices as AS, Quartz
from tools.mac_wecom_reader import ax_get, ax_point_size
from tools.mac_wecom_open_pdf2 import ensure_unobstructed, post_click, all_large_windows

app = next((a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.processIdentifier() == 31615), None)
app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
time.sleep(0.5)

wps = AS.AXUIElementCreateApplication(31615)
AS.AXUIElementSetMessagingTimeout(wps, 4.0)
log = {"steps": []}

dlg = next((w for w in (ax_get(wps, AS.kAXWindowsAttribute) or []) if ax_get(w, AS.kAXTitleAttribute) == "另存为"), None)
if dlg is None:
    log["steps"].append("未找到另存为窗口")
    Path("data/mac_bridge/wps_saveas_result.json").write_text(json.dumps(log, ensure_ascii=False), encoding="utf-8")
    sys.exit(0)

# 找侧边栏“下载”与“保存”按钮
dl_node, save_btn = None, None
stack = [(dlg, 0)]
while stack:
    el, d = stack.pop()
    if d > 14: continue
    role = str(ax_get(el, AS.kAXRoleAttribute) or "")
    t = ax_get(el, AS.kAXTitleAttribute)
    v = ax_get(el, AS.kAXValueAttribute)
    bx, by, bw, bh = ax_point_size(el)
    if role == "AXButton" and t == "保存" and by > 700:
        save_btn = (el, (bx, by, bw, bh))
    if role == "AXStaticText" and (v == "下载" or t == "下载") and abs(bx - 394) < 15 and abs(by - 517) < 20:
        dl_node = (el, (bx, by, bw, bh))
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]:
        stack.append((c, d+1))

dlg_rect = ax_point_size(dlg)
cw_list = all_large_windows()
target_cg = next((w for w in cw_list if w["pid"] == 31615 and abs(w["bbox"][0] - dlg_rect[0]) < 5 and abs(w["bbox"][1] - dlg_rect[1]) < 5), None)
tid = target_cg["id"] if target_cg else None

if dl_node:
    _, (bx, by, bw, bh) = dl_node
    pt = (bx + 30, by + bh / 2)
    ok, top_id, top_owner = ensure_unobstructed(app, dlg, pt, tid)
    log["steps"].append(f"点击左侧下载目录遮挡自检 ok={ok} top_owner={top_owner}")
    if ok:
        post_click(pt)
        time.sleep(1.5)
else:
    log["steps"].append("未找到左侧下载节点")

if save_btn:
    # 保存按钮用 AXPress（不依赖遮挡）
    AS.AXUIElementPerformAction(save_btn[0], "AXPress")
    log["steps"].append("已点击保存按钮")
    time.sleep(5.0)

expected = Path.home() / "Downloads" / "202612280025_张三13800000000的付款申请单.pdf"
log["expected_exists"] = expected.exists()
log["expected_size"] = expected.stat().st_size if expected.exists() else 0
# 检查是否有覆盖确认弹窗
still_open = any(ax_get(w, AS.kAXTitleAttribute) == "另存为" for w in (ax_get(wps, AS.kAXWindowsAttribute) or []))
log["save_dialog_still_open"] = still_open
Path("data/mac_bridge/wps_saveas_result.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(log, ensure_ascii=False), flush=True)
