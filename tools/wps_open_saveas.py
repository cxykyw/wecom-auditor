import sys, time, json, subprocess
from pathlib import Path
PROJECT_ROOT = Path("/Users/kyw/project/kimi-project/wecom-auditor")
sys.path.insert(0, str(PROJECT_ROOT))
import AppKit, ApplicationServices as AS
from tools.mac_wecom_reader import ax_get, ax_point_size

app = next((a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.processIdentifier() == 31615), None)
if app: app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
time.sleep(0.5)

wps = AS.AXUIElementCreateApplication(31615)
AS.AXUIElementSetMessagingTimeout(wps, 4.0)

# 找到另存为菜单项
saveas = None
stack = [(wps, 0)]
while stack and not saveas:
    el, d = stack.pop()
    if d > 8: continue
    role = ax_get(el, AS.kAXRoleAttribute)
    t = ax_get(el, AS.kAXTitleAttribute)
    if role == "AXMenuItem" and isinstance(t, str) and "另存为" in t:
        saveas = el
        break
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:100]:
        stack.append((c, d+1))

log = {"found_saveas": bool(saveas), "dialogs": []}
if saveas:
    AS.AXUIElementPerformAction(saveas, "AXPress")
    time.sleep(2.5)

wins = ax_get(wins_el := wps, AS.kAXWindowsAttribute) or []
for w in wins:
    x, y, ww, wh = ax_point_size(w)
    title = str(ax_get(w, AS.kAXTitleAttribute) or "")
    nodes = []
    def walk(el, d=0):
        if d > 12: return
        role = str(ax_get(el, AS.kAXRoleAttribute) or "")
        t = ax_get(el, AS.kAXTitleAttribute)
        v = ax_get(el, AS.kAXValueAttribute)
        if role in ("AXButton", "AXTextField", "AXComboBox", "AXStaticText", "AXCheckBox") or (role == "AXSheet"):
            bx, by, bw, bh = ax_point_size(el)
            nodes.append({"role": role, "bbox": [round(vv,1) for vv in (bx,by,bw,bh)], "title": str(t) if t else "", "value": str(v)[:150] if v is not None else ""})
        for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]:
            walk(c, d+1)
    walk(w)
    # 同时收集 window 的 sheet 子元素
    sheets = ax_get(w, "AXSheets") or []
    for s in sheets:
        def walk2(el, d=0):
            if d > 12: return
            role = str(ax_get(el, AS.kAXRoleAttribute) or "")
            t = ax_get(el, AS.kAXTitleAttribute)
            v = ax_get(el, AS.kAXValueAttribute)
            if role in ("AXButton", "AXTextField", "AXComboBox", "AXStaticText", "AXCheckBox"):
                bx, by, bw, bh = ax_point_size(el)
                nodes.append({"role": role, "bbox": [round(vv,1) for vv in (bx,by,bw,bh)], "title": str(t) if t else "", "value": str(v)[:150] if v is not None else ""})
            for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]:
                walk2(c, d+1)
        walk2(s)
    if any(k in title.lower() for k in ("save", "另存", "保存")) or any(n["title"] in ("保存", "取消") or "保存为" in n["title"] for n in nodes):
        log["dialogs"].append({"title": title, "bbox": [round(v,1) for v in (x,y,ww,wh)], "nodes": nodes[:150]})

log["window_titles"] = [str(ax_get(w, AS.kAXTitleAttribute) or "") for w in wins]
Path("data/mac_bridge/saveas_dialog.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
print("done dialogs:", len(log["dialogs"]), flush=True)
