import sys, json
from pathlib import Path
PROJECT_ROOT = Path("/Users/kyw/project/kimi-project/wecom-auditor")
sys.path.insert(0, str(PROJECT_ROOT))
import ApplicationServices as AS
from tools.mac_wecom_reader import ax_get, ax_point_size, OUT_DIR

app = AS.AXUIElementCreateApplication(24790)
AS.AXUIElementSetMessagingTimeout(app, 4.0)
res = []
def walk(el, d=0):
    if d > 16: return
    x, y, w, h = ax_point_size(el)
    if y < 340 and x > 900 and w < 100 and h < 60:
        role = ax_get(el, AS.kAXRoleAttribute)
        title = ax_get(el, AS.kAXTitleAttribute)
        desc = ax_get(el, AS.kAXDescriptionAttribute)
        help_ = ax_get(el, AS.kAXHelpAttribute)
        err, a2 = AS.AXUIElementCopyActionNames(el, None)
        res.append({"role": str(role or ""), "bbox": [round(v,1) for v in (x,y,w,h)], "title": title, "desc": desc, "help": help_, "actions": list(a2) if err==0 and a2 else []})
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]:
        walk(c, d+1)
walk(app)
(OUT_DIR / "header_icons.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
print("found", len(res), flush=True)
