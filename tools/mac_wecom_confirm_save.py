import sys, time, json
from pathlib import Path
PROJECT_ROOT = Path("/Users/kyw/project/kimi-project/wecom-auditor")
sys.path.insert(0, str(PROJECT_ROOT))
import ApplicationServices as AS
from tools.mac_wecom_reader import ax_get, ax_point_size

app = AS.AXUIElementCreateApplication(24790)
AS.AXUIElementSetMessagingTimeout(app, 4.0)
clicked = False
def walk(el, d=0):
    global clicked
    if clicked or d > 25: return
    role = ax_get(el, AS.kAXRoleAttribute)
    t = ax_get(el, AS.kAXTitleAttribute)
    if role == "AXButton" and t == "保存":
        bx, by, bw, bh = ax_point_size(el)
        # 保存面板按钮（排除窗口标题栏之类）且支持 AXPress
        err, acts = AS.AXUIElementCopyActionNames(el, None)
        if err == 0 and acts and "AXPress" in list(acts):
            AS.AXUIElementPerformAction(el, "AXPress")
            clicked = True
            return
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:300]:
        walk(c, d+1)
walk(app)
time.sleep(3.0)
dl = [p for p in Path.home().joinpath("Downloads").glob("*202612290002*")]
Path("data/mac_bridge/save_confirm.json").write_text(json.dumps({"clicked": clicked, "saved_files": [str(p) for p in dl]}, ensure_ascii=False), encoding="utf-8")
print("saved:", clicked, [str(p) for p in dl], flush=True)
