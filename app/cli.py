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
    from core.config import ensure_data_dirs

    dirs = ensure_data_dirs(cfg)
    ocr = cfg.get("ocr", {})
    tess_bin = ocr.get("tesseract_bin", "/opt/homebrew/bin/tesseract")
    pdftoppm_bin = ocr.get("pdftoppm_bin", "/opt/homebrew/bin/pdftoppm")
    checks = [
        ("Python", sys.version.split()[0], sys.version_info >= (3, 11)),
        ("Tesseract OCR", tess_bin, Path(tess_bin).exists() or shutil.which("tesseract") is not None),
        ("中文 OCR 模型 chi_sim", str(Path(ocr.get("tessdata_dir", "")) / "chi_sim.traineddata"), (Path(ocr.get("tessdata_dir", "")) / "chi_sim.traineddata").exists()),
        ("PDF 渲染器 pdftoppm", pdftoppm_bin, Path(pdftoppm_bin).exists() or shutil.which("pdftoppm") is not None),
        ("数据目录可写", str(dirs["root"]), dirs["root"].exists()),
    ]
    print("== Mac MVP 环境自检 ==")
    all_ok = True
    for name, detail, ok in checks:
        all_ok = all_ok and ok
        print(f"  [{'OK' if ok else 'FAIL'}] {name}: {detail}")
    wecom_installed = Path("/Applications/企业微信.app").exists()
    print(f"  [INFO] Mac 企业微信客户端: {'已安装' if wecom_installed else '未安装（当前为个人微信/其他环境）'}")
    print("  [边界] 按说明书第 16 章，正式桌面 UIA RPA 以 Windows 11 为验收环境；Mac MVP 提供模拟适配器 + 本地材料导入 + Mac 企业微信只读桥接（截图 OCR 免权限、授权后导出 AX 控件树）。")
    if not all_ok:
        sys.exit(2)


if __name__ == "__main__":
    main()
