import sys, time, json, subprocess
from pathlib import Path
PROJECT_ROOT = Path("/Users/kyw/project/kimi-project/wecom-auditor")
sys.path.insert(0, str(PROJECT_ROOT))
import AppKit, ApplicationServices as AS, Quartz
from tools.mac_wecom_reader import ax_get, ax_point_size, OUT_DIR
from tools.mac_wecom_open_pdf2 import ensure_unobstructed, all_large_windows

log = {"steps": []}
app = next((a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac"), None)
pid = int(app.processIdentifier())
app_el = AS.AXUIElementCreateApplication(pid)
AS.AXUIElementSetMessagingTimeout(app_el, 4.0)

def find_detail_and_pdf():
    for w in (ax_get(app_el, AS.kAXWindowsAttribute) or []):
        x, y, ww, wh = ax_point_size(w)
        if ww < 400 or ww > 900 or wh < 300: continue
        pdf_info = [None]
        def walk(el, d=0):
            if pdf_info[0] or d > 22: return
            v = ax_get(el, AS.kAXTitleAttribute) or ax_get(el, AS.kAXValueAttribute)
            if isinstance(v, str) and ".pdf" in v.lower():
                pdf_info[0] = (el, ax_point_size(el), v)
                return
            for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:300]:
                walk(c, d+1)
        walk(w)
        if pdf_info[0]:
            return w, pdf_info[0]
    return None, None

win_el, pdf_info = find_detail_and_pdf()
log["steps"].append(f"detail open={win_el is not None}")
if not win_el:
    (OUT_DIR / "att_btn_probe.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    sys.exit(0)

wx, wy, ww, wh = ax_point_size(win_el)
px, py, pw, ph = pdf_info[1]
log["steps"].append(f"pdf node bbox={[px, py, pw, ph]} win bbox={[wx, wy, ww, wh]}")

# 1. 悬停前，收集附件行附近 (y 在 py-45 到 py+45) 所有节点（含无文字图标）
def collect_row_nodes(tag):
    nodes = []
    def walk_all(el, d=0):
        if d > 25: return
        bx, by, bw, bh = ax_point_size(el)
        if by + bh >= py - 45 and by <= py + 45 and bw <= 120 and bh <= 60:
            role = str(ax_get(el, AS.kAXRoleAttribute) or "")
            t = ax_get(el, AS.kAXTitleAttribute)
            v = ax_get(el, AS.kAXValueAttribute)
            dsc = ax_get(el, AS.kAXDescriptionAttribute)
            err, acts = AS.AXUIElementCopyActionNames(el, None)
            actions = list(acts) if err == 0 and acts else []
            nodes.append({"tag": tag, "role": role, "bbox": [round(vv,1) for vv in (bx,by,bw,bh)], "title": str(t) if t else "", "value": str(v)[:80] if v is not None and not isinstance(v, bool) else "", "desc": str(dsc) if dsc else "", "actions": actions})
        for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]:
            walk_all(c, d+1)
    walk_all(win_el)
    return nodes

before = collect_row_nodes("before_hover")

# 2. 鼠标移入附件行触发 hover（只移动，不点击）
move_pt = (px - 20 if px - 20 > wx else px + 10, py + ph / 2)
pt = Quartz.CGPointMake(*move_pt)
mv = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, pt, Quartz.kCGMouseButtonLeft)
Quartz.CGEventPost(Quartz.kCGHIDEventTap, mv)
time.sleep(1.2)

after = collect_row_nodes("after_hover")

# 截整个详情窗看附件行右侧图标
from adapters.wecom_mac import mac_bridge
cw_list = mac_bridge.get_status().get("windows", [])
detail_cg = next((c for c in cw_list if abs(c["x"] - wx) < 3 and abs(c["y"] - wy) < 3 and abs(c["width"] - ww) < 5), None)
shot = ""
if detail_cg:
    sp = OUT_DIR / f"att_row_hover_{int(time.time())}.png"
    subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(detail_cg["window_id"]), str(sp)], capture_output=True)
    shot = str(sp) if sp.exists() else ""

log["before"] = before
log["after"] = after
log["shot"] = shot
(OUT_DIR / "att_btn_probe.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
print("done before=", len(before), "after=", len(after), flush=True)
