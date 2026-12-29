import sys, time, json, subprocess
from pathlib import Path
PROJECT_ROOT = Path("/Users/kyw/project/kimi-project/wecom-auditor")
sys.path.insert(0, str(PROJECT_ROOT))
import AppKit, ApplicationServices as AS
from tools.mac_wecom_reader import ax_get, ax_point_size

app_el = AS.AXUIElementCreateApplication(24790)
AS.AXUIElementSetMessagingTimeout(app_el, 4.0)
log = {"windows": [], "find_result": ""}

for w in (ax_get(app_el, AS.kAXWindowsAttribute) or []):
    x, y, ww, wh = ax_point_size(w)
    texts = []
    def walk(el, d=0):
        if d > 20: return
        for a in (AS.kAXTitleAttribute, AS.kAXValueAttribute):
            v = ax_get(el, a)
            if isinstance(v, str) and v.strip() and len(v) < 120 and not v.startswith("http"):
                texts.append(v.strip())
                break
        for c in (ax_get(el, AS.kAXChildrenAttribute) or [])[:200]: walk(c, d+1)
    walk(w)
    log["windows"].append({"bbox": [round(v,1) for v in (x,y,ww,wh)], "texts": list(dict.fromkeys(texts))[:100]})

r = subprocess.run(["find", "/Users/kyw/Library/Containers/com.tencent.WeWorkMac/Data", "-type", "f", "-mmin", "-12"], capture_output=True, text=True, timeout=15)
log["find_result"] = {"rc": r.returncode, "out": r.stdout[:3000], "err": r.stderr[:500]}

lsof = subprocess.run(["bash", "-c", "lsof -p 24790 | grep -iE 'pdf|download' | tail -20"], capture_output=True, text=True, timeout=10)
log["lsof_tail"] = lsof.stdout

Path("data/mac_bridge/after_dl_check.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
print("done", flush=True)
