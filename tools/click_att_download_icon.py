import sys, time, json, hashlib, subprocess
from pathlib import Path
PROJECT_ROOT = Path("/Users/kyw/project/kimi-project/wecom-auditor")
sys.path.insert(0, str(PROJECT_ROOT))
import AppKit, ApplicationServices as AS, Quartz
from tools.mac_wecom_reader import ax_get, ax_point_size
from tools.mac_wecom_open_pdf2 import ensure_unobstructed, post_click, all_large_windows

app = next(a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications() if a.bundleIdentifier() == "com.tencent.WeWorkMac")
pid = int(app.processIdentifier())
app_el = AS.AXUIElementCreateApplication(pid)
AS.AXUIElementSetMessagingTimeout(app_el, 4.0)

log = {"steps": [], "downloads_dir": str(Path.home() / "Downloads")}
dl_dir = Path.home() / "Downloads"
before_snap = {p.name: (p.stat().st_size, p.stat().st_mtime) for p in dl_dir.iterdir() if p.is_file()}

# 找详情窗
det_el, win_rect = None, None
for w in (ax_get(app_el, AS.kAXWindowsAttribute) or []):
    x, y, ww, wh = ax_point_size(w)
    if 600 < ww < 760 and 550 < wh < 700:
        texts = []
        def walk_t(el, d=0):
            if d > 18: return
            v = ax_get(el, AS.kAXValueAttribute) or ax_get(el, AS.kAXTitleAttribute)
            if isinstance(v, str): texts.append(v)
            for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]: walk_t(c, d+1)
        walk_t(w)
        if any("费用凭证" in t for t in texts):
            det_el, win_rect = w, (x, y, ww, wh)
            break

if not det_el:
    log["steps"].append("详情窗口未打开")
    (log_path := PROJECT_ROOT / "data/mac_bridge/download_icon_result.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    sys.exit(0)

# 1. 鼠标先移到附件行触发 hover
app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
time.sleep(0.5)
pt = (1076.2, 696.5)
mv = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, Quartz.CGPointMake(pt[0], pt[1]), Quartz.kCGMouseButtonLeft)
Quartz.CGEventPost(Quartz.kCGHIDEventTap, mv)
time.sleep(1.0)

cg_wins = all_large_windows()
cw_target = next((w for w in cg_wins if w["pid"] == pid and abs(w["bbox"][0]-win_rect[0])<4 and abs(w["bbox"][1]-win_rect[1])<4), None)
ok, top_id, top_owner = ensure_unobstructed(app, det_el, pt, cw_target["id"] if cw_target else None)
# 确保鼠标停在下载图标上保持 hover
Quartz.CGEventPost(Quartz.kCGHIDEventTap, Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, Quartz.CGPointMake(*pt), Quartz.kCGMouseButtonLeft))
time.sleep(0.5)
ok2, top_id2, top_owner2 = ensure_unobstructed(app, det_el, pt, cw_target["id"] if cw_target else None)
log["steps"].append(f"下载图标点击点 {pt} 遮挡自检 ok={ok and ok2} top={top_owner2}")

if ok and ok2:
    # 再移动一次保持 hover，然后立即点
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, Quartz.CGPointMake(*pt), Quartz.kCGMouseButtonLeft))
    time.sleep(0.2)
    post_click(pt)
    time.sleep(4.0)

# 2. 检查是否弹出了保存面板（含“保存”按钮且 role=AXButton）
clicked_save = False
def find_save_btn(el, d=0):
    global clicked_save
    if clicked_save or d > 22: return
    role = ax_get(el, AS.kAXRoleAttribute)
    t = ax_get(el, AS.kAXTitleAttribute)
    if role == "AXButton" and t == "保存":
        err, acts = AS.AXUIElementCopyActionNames(el, None)
        if err == 0 and acts and "AXPress" in list(acts):
            AS.AXUIElementPerformAction(el, "AXPress")
            clicked_save = True
            return
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]:
        find_save_btn(c, d+1)

find_save_btn(app_el)
if clicked_save:
    log["steps"].append("检测到保存面板，已点击保存")
    time.sleep(6.0)

# 3. 对比下载目录新增/变更文件
after_files = []
for p in dl_dir.iterdir():
    if not p.is_file(): continue
    b = before_snap.get(p.name)
    cur = (p.stat().st_size, p.stat().st_mtime)
    if b != cur and time.time() - cur[1] < 120:
        data = p.read_bytes()
        after_files.append({"path": str(p), "name": p.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "magic": data[:5].decode('latin1')})
log["new_downloads"] = after_files
log["clicked_save_panel"] = clicked_save
PROJECT_ROOT.joinpath("data/mac_bridge/download_icon_result.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(log, ensure_ascii=False), flush=True)
