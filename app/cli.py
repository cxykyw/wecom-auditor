from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def main():
    parser = argparse.ArgumentParser(description="企业微信审批自动化采集与核验平台 · Mac MVP")
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="启动本地核验工作台（浏览器访问）")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--open", action="store_true", help="启动后自动打开浏览器")

    p_run = sub.add_parser("run", help="在命令行直接运行模拟采集与核验批次")
    p_run.add_argument("--interrupt-after", type=int, default=None, help="处理 N 条后模拟中断，用于验证断点续跑")
    p_run.add_argument("--resume-run", default=None, help="指定要续跑的 run_id")

    sub.add_parser("doctor", help="检查本机 OCR、PDF 渲染与运行环境")

    args = parser.parse_args()
    from core.config import load_config

    cfg = load_config()

    if args.command == "doctor":
        doctor(cfg)
        return
    if args.command == "run":
        from orchestration.runner import BatchRunner
        from samples.generator import build_sample_catalog

        runner = BatchRunner(cfg, build_sample_catalog())
        run_id = args.resume_run
        res = runner.run(run_id=run_id, resume=bool(run_id), interrupt_after=args.interrupt_after)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if args.command == "serve":
        from app.server import serve

        serve(cfg, host=args.host, port=args.port, open_browser=args.open)
        return

    parser.print_help()


def doctor(cfg: dict):
    from adapters.wecom_mac.mac_bridge import APP_PATH
    from core.config import ensure_data_dirs
    from core.platform_tools import (
        platform_name,
        resolve_pdftoppm_bin,
        resolve_tessdata_dir,
        resolve_tesseract_bin,
        valid_traineddata,
    )

    dirs = ensure_data_dirs(cfg)
    ocr = cfg.get("ocr", {})
    tess_bin = resolve_tesseract_bin(cfg)
    pdftoppm_bin = resolve_pdftoppm_bin(cfg)
    tessdata_dir = Path(resolve_tessdata_dir(ocr, tess_bin, cfg.get("app", {}).get("data_dir")))
    plat = platform_name()
    tesseract_ok = Path(tess_bin).is_file() or shutil.which("tesseract") is not None
    pdftoppm_ok = Path(pdftoppm_bin).is_file() or shutil.which("pdftoppm") is not None
    checks = [
        ("Python", sys.version.split()[0], sys.version_info >= (3, 11)),
        ("Tesseract OCR", tess_bin, tesseract_ok),
        ("中文 OCR 模型 chi_sim", str(tessdata_dir / "chi_sim.traineddata"), valid_traineddata(tessdata_dir / "chi_sim.traineddata")),
        ("PDF 渲染器 pdftoppm", pdftoppm_bin, pdftoppm_ok),
        ("数据目录可写", str(dirs["root"]), dirs["root"].exists()),
    ]
    print(f"== {plat} 版环境自检 ==")
    all_ok = True
    for name, detail, ok in checks:
        all_ok = all_ok and ok
        print(f"  [{'OK' if ok else 'FAIL'}] {name}: {detail}")
    if plat == "Windows":
        from adapters.wecom_win.win_bridge import is_wecom_installed

        wecom_installed = is_wecom_installed()
        print(f"  [INFO] 企业微信客户端: {'已安装' if wecom_installed else '未安装或未检测到'}")
        print("  [边界] Windows 版支持后台只读采集真实审批（PostMessage+UIA，非注入键鼠、限速防风控、安全弹窗熔断）、本地材料导入与截图 OCR；仅只读不审批。")
    else:
        wecom_installed = APP_PATH.exists()
        print(f"  [INFO] Mac 企业微信客户端: {'已安装' if wecom_installed else '未安装'}")
        print("  [边界] Mac MVP 提供模拟适配器 + 本地材料导入 + Mac 企业微信只读桥接。")
    if not all_ok:
        sys.exit(2)


if __name__ == "__main__":
    main()
