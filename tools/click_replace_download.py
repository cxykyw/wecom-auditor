import sys, time, json, hashlib, shutil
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
    if clicked or d > 30: return
    role = ax_get(el, AS.kAXRoleAttribute)
    t = ax_get(el, AS.kAXTitleAttribute)
    if role == "AXButton" and t == "替换":
        err, acts = AS.AXUIElementCopyActionNames(el, None)
        if err == 0 and acts and "AXPress" in list(acts):
            AS.AXUIElementPerformAction(el, "AXPress")
            clicked = True
            return
    for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:300]:
        walk(c, d+1)
walk(app)
time.sleep(5.0)

src = Path.home() / "Downloads" / "202612280025_张三13800000000的付款申请单.pdf"
res = {"clicked_replace": clicked, "exists": src.exists()}
if src.exists():
    b = src.read_bytes()
    res.update({"size": len(b), "sha256": hashlib.sha256(b).hexdigest(), "mtime": src.stat().st_mtime})
    # 复制到项目，不覆盖之前 WPS 副本，保留两个版本做对比
    dst = PROJECT_ROOT / "data/mac_bridge/downloads/202612280025_原生下载原文件.pdf"
    shutil.copy2(src, dst)
    res["project_copy"] = str(dst)
Path("data/mac_bridge/replace_dl_result.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(res, ensure_ascii=False), flush=True)
