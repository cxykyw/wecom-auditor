import sys, time, json, subprocess
from pathlib import Path
PROJECT_ROOT = Path("/Users/kyw/project/kimi-project/wecom-auditor")
sys.path.insert(0, str(PROJECT_ROOT))
import AppKit, ApplicationServices as AS, Quartz
from tools.mac_wecom_reader import ax_get, ax_point_size, OUT_DIR
from tools.mac_wecom_open_pdf2 import ensure_unobstructed, post_click, all_large_windows

app = next(a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac")
pid = int(app.processIdentifier())
app_el = AS.AXUIElementCreateApplication(pid)
AS.AXUIElementSetMessagingTimeout(app_el, 4.0)

app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
time.sleep(0.8)

def find_main_win():
    for w in (ax_get(app_el, AS.kAXWindowsAttribute) or []):
        x, y, ww, wh = ax_point_size(w)
        if ww > 900:
            return w
    return None

mw = find_main_win()
mw_x = ax_point_size(mw)[0]
card_pt = None
stack = [(mw, 0)]
while stack and not card_pt:
    el, d = stack.pop()
    if d > 22: continue
    v = ax_get(el, AS.kAXTitleAttribute) or ax_get(el, AS.kAXValueAttribute)
    bx, by, bw, bh = ax_point_size(el)
    if isinstance(v, str) and v.strip() == "rick的费用申请" and bx > mw_x + 350:
        card_pt = (bx + 40, by + bh / 2)
        break
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:300]:
        stack.append((c, d+1))

log = {"card_pt": card_pt, "steps": []}
if card_pt:
    cg_wins = all_large_windows()
    mx, my, mww, mwh = ax_point_size(mw)
    mw_cg = next((w for w in cg_wins if w["pid"] == pid and abs(w["bbox"][0]-mx) < 5 and abs(w["bbox"][1]-my) < 5), None)
    ok, tid, towner = ensure_unobstructed(app, mw, card_pt, mw_cg["id"] if mw_cg else None)
    log["steps"].append(f"点卡片前遮挡自检 ok={ok} top_owner={towner}")
    if ok:
        post_click(card_pt)
        time.sleep(3.5)

# 找详情窗口
det_el, pdf_box = None, None
for w in (ax_get(app_el, AS.kAXWindowsAttribute) or []):
    x, y, ww, wh = ax_point_size(w)
    if ww < 400 or ww > 900 or wh < 300: continue
    found = [None]
    def find_pdf(el, d=0):
        if found[0] or d > 22: return
        v = ax_get(el, AS.kAXTitleAttribute) or ax_get(el, AS.kAXValueAttribute)
        if isinstance(v, str) and ".pdf" in v.lower():
            b = ax_point_size(el)
            if b[2] < 450:
                found[0] = b
                return
        for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:300]:
            find_pdf(c, d+1)
    find_pdf(w)
    if found[0]:
        det_el, pdf_box = w, found[0]
        break

log["detail_open"] = det_el is not None
if det_el:
    px, py, pw, ph = pdf_box
    # 移动鼠标到附件行左侧中部触发 hover
    hpt = Quartz.CGPointMake(px + 50, py + ph / 2)
    mv = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, hpt, Quartz.kCGMouseButtonLeft)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, mv)
    time.sleep(1.5)

    nodes = []
    def walk_row(el, d=0):
        if d > 26: return
        bx, by, bw, bh = ax_point_size(el)
        if by + bh >= py - 35 and by <= py + 45 and bw <= 150 and bh <= 70:
            role = str(ax_get(el, AS.kAXRoleAttribute) or "")
            t = ax_get(el, AS.kAXTitleAttribute)
            v = ax_get(el, AS.kAXValueAttribute)
            dsc = ax_get(el, AS.kAXDescriptionAttribute)
            err, acts = AS.AXUIElementCopyActionNames(el, None)
            actions = list(acts) if err == 0 and acts else []
            nodes.append({"role": role, "bbox": [round(vv,1) for vv in (bx,by,bw,bh)], "title": str(t) if t else "", "value": str(v)[:60] if isinstance(v, str) else "", "desc": str(dsc) if dsc else "", "actions": actions})
        for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]:
            walk_row(c, d+1)
    walk_row(det_el)
    log["row_nodes_after_hover"] = nodes

    cg_now = all_large_windows()
    dx, dy, dw, dh = ax_point_size(det_el)
    dcw = next((w for w in cg_now if w["pid"] == pid and abs(w["bbox"][0]-dx)<4 and abs(w["bbox"][1]-dy)<4), None)
    if dcw:
        sp = OUT_DIR / f"det_hover_{int(time.time())}.png"
        subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(dcw["id"]), str(sp)], capture_output=True)
        log["shot"] = str(sp)

(OUT_DIR / "open_card2_hover.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
print("done", log.get("detail_open"), len(log.get("row_nodes_after_hover", [])), flush=True)
