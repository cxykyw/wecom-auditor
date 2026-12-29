import sys, time, json
from pathlib import Path
PROJECT_ROOT = Path("/Users/kyw/project/kimi-project/wecom-auditor")
sys.path.insert(0, str(PROJECT_ROOT))
import ApplicationServices as AS
from tools.mac_wecom_reader import ax_get, ax_point_size

wps = AS.AXUIElementCreateApplication(31615)
AS.AXUIElementSetMessagingTimeout(wps, 4.0)
mb = ax_get(wps, "AXMenuBar")
if mb is None:
    mb = next((c for c in (ax_get(wps, AS.kAXChildrenAttribute) or []) if ax_get(c, AS.kAXRoleAttribute) == "AXMenuBar"), None)

res = []
if mb is not None:
    for item in (ax_get(mb, AS.kAXChildrenAttribute) or []):
        t = ax_get(item, AS.kAXTitleAttribute)
        if t in ("文件", "File"):
            # 展开文件菜单读取菜单项
            AS.AXUIElementPerformAction(item, "AXPress")
            time.sleep(0.8)
            menus = ax_get(item, AS.kAXChildrenAttribute) or []
            items = []
            for m in menus:
                for mi in (ax_get(m, AS.kAXChildrenAttribute) or []):
                    mt = ax_get(mi, AS.kAXTitleAttribute)
                    enabled = ax_get(mi, "AXEnabled")
                    if mt:
                        items.append({"title": str(mt), "enabled": enabled})
            res = items
            break
Path("data/mac_bridge/wps_menu.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(res, ensure_ascii=False), flush=True)
