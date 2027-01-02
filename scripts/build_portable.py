"""构建 Windows 绿色免安装包（内置 Python 3.12 运行时 + RapidOCR 模型 + 最小 Poppler）。

用法（在项目根目录执行）：
    .venv\\Scripts\\python.exe -X utf8 scripts/build_portable.py

输出目录：release/审批核验平台
压缩包：release/审批核验平台_绿色免安装版.zip
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASE_DIR = ROOT / "release"
BUILD_DIR = RELEASE_DIR / "审批核验平台"
ZIP_PATH = RELEASE_DIR / "审批核验平台_绿色免安装版.zip"

# 运行时必需的 site-packages 顶层包/模块（其余如 pip、pytest、pygments 等不打包）
INCLUDE_PKGS = {
    "adodbapi", "annotated_types", "charset_normalizer", "colorama", "comtypes",
    "cv2", "docx", "et_xmlfile", "flatbuffers", "google", "isapi", "lxml",
    "numpy", "numpy.libs", "onnxruntime", "openpyxl", "packaging", "PIL", "pptx",
    "pyclipper", "pydantic", "pydantic_core", "pypdf", "pythonwin", "pywin32_system32",
    "rapidocr_onnxruntime", "reportlab", "shapely", "shapely.libs", "sqlalchemy",
    "tqdm", "typing_inspection", "uiautomation", "win32", "win32com", "win32comext",
    "xlsxwriter", "yaml", "_yaml",
}
INCLUDE_PY_FILES = {
    "typing_extensions.py", "pythoncom.py", "pywintypes.py", "win32com", "pywin32_bootstrap.py",
}

# 经实测验证 pdftoppm 渲染 PDF 必需的 Poppler 动态库（去掉 api-ms 系统转发与未用到的测试库）
POPPLER_REQUIRED_DLLS = [
    "Lerc.dll", "deflate.dll", "freetype.dll", "icudt78.dll", "icuuc78.dll", "jpeg8.dll",
    "lcms2.dll", "libcrypto-3-x64.dll", "libcurl.dll", "liblzma.dll", "libpng16.dll",
    "libssh2.dll", "openjp2.dll", "poppler.dll", "psl-5.dll", "tiff.dll", "zlib.dll", "zstd.dll",
]

# 项目源码与脚本目录
SOURCE_DIRS = ["app", "adapters", "audit", "automation", "ingestion", "orchestration", "core", "persistence", "reporting", "samples", "config", "scripts"]
SOURCE_FILES = ["requirements/base.txt", "requirements/optional-gpu.txt", "启动项目.bat", "停止服务.bat", "README.md"]


def _copy_tree_filtered(src: Path, dst: Path, skip_names: set[str]):
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in skip_names or item.name == "__pycache__" or item.suffix in (".pyc", ".pyo"):
            continue
        target = dst / item.name
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            _copy_tree_filtered(item, target, skip_names)
        else:
            shutil.copy2(item, target)


def build_python_runtime(target: Path):
    base = Path(sys.base_prefix)
    target.mkdir(parents=True, exist_ok=True)
    for fname in ["python.exe", "pythonw.exe", "python3.dll", "python312.dll", "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt"]:
        src = base / fname
        if src.is_file():
            shutil.copy2(src, target / fname)
    # 附带 VC++ 运行库核心 DLL，避免未安装 VC++ Redist 的新电脑缺少 msvcp140.dll
    sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    for fname in ["msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "concrt140.dll", "vcomp140.dll"]:
        src = sys32 / fname
        if not src.is_file():
            # 回退从 poppler bin 目录取
            m = list((ROOT / "vendor" / "poppler").rglob(fname))
            src = m[0] if m else src
        if src.is_file():
            shutil.copy2(src, target / fname)
    # DLLs 目录（去掉 tkinter 图形界面相关库）
    _copy_tree_filtered(
        base / "DLLs", target / "DLLs",
        {"_tkinter.pyd", "tk86t.dll", "tcl86t.dll"},
    )
    # 标准库 Lib（去掉 site-packages、文档、测试、IDLE 等）
    _copy_tree_filtered(
        base / "Lib", target / "Lib",
        {"site-packages", "test", "tests", "idlelib", "tkinter", "turtledemo", "turtle.py", "ensurepip"},
    )

    # 复制 .venv 中已安装的依赖包（带 .dist-info 以满足 importlib.metadata 版本查询）
    src_sp = ROOT / ".venv" / "Lib" / "site-packages"
    dst_sp = target / "Lib" / "site-packages"
    dst_sp.mkdir(parents=True, exist_ok=True)
    for item in src_sp.iterdir():
        name = item.name
        base_pkg = name.split("-")[0].split(".")[0]
        keep = name in INCLUDE_PKGS or base_pkg in INCLUDE_PKGS or name in INCLUDE_PY_FILES
        if name.endswith(".dist-info"):
            # 只保留对应已选包或依赖的 dist-info
            keep = any(name.lower().startswith(k.lower().replace("_", "-")) for k in INCLUDE_PKGS)
        if name.endswith(".pth") and ("pywin32" in name.lower() or "win32" in name.lower()):
            keep = True
        if not keep:
            continue
        dst_item = dst_sp / name
        if item.is_dir():
            skip = {"__pycache__", "tests", "test"}
            if name == "cv2":
                skip.update({"opencv_videoio_ffmpeg510_64.dll", "opencv_videoio_ffmpeg_64.dll"})
            _copy_tree_filtered(item, dst_item, skip)
        else:
            shutil.copy2(item, dst_item)


def build_minimal_poppler(target: Path):
    src_root = ROOT / "vendor" / "poppler"
    matches = sorted(src_root.rglob("pdftoppm.exe"))
    if not matches:
        raise RuntimeError("未在项目 vendor/poppler 下找到 pdftoppm.exe，无法打包最小 PDF 渲染器")
    bin_dir = matches[0].parent
    dst_bin = target / "vendor" / "poppler" / "bin"
    dst_bin.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bin_dir / "pdftoppm.exe", dst_bin / "pdftoppm.exe")
    # 同步打包 pdftotext.exe：部分铁路客票 PDF xref 损坏时用它读取完整文本层，无需 OCR
    if (bin_dir / "pdftotext.exe").is_file():
        shutil.copy2(bin_dir / "pdftotext.exe", dst_bin / "pdftotext.exe")
    # 复制非 api-ms 的核心依赖 + 验证过的附加库；api-ms 转发库 Windows 10/11 自带，不需要带
    for dll_name in POPPLER_REQUIRED_DLLS:
        src = bin_dir / dll_name
        if src.is_file():
            shutil.copy2(src, dst_bin / dll_name)


def copy_sources(target: Path):
    for d in SOURCE_DIRS:
        _copy_tree_filtered(ROOT / d, target / d, {"__pycache__", ".pytest_cache", "*.pyc"})
    for f in SOURCE_FILES:
        src = ROOT / f
        if src.is_file():
            (target / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target / f)
    # 内置企业微信官方 wecom-cli 独立二进制（智能机器人免建群私聊推送用，无需 Node 环境）
    wc_exe = ROOT / "vendor" / "wecom-cli" / "wecom-cli.exe"
    if wc_exe.is_file():
        wc_dst = target / "vendor" / "wecom-cli"
        wc_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(wc_exe, wc_dst / "wecom-cli.exe")
    # 本机私有视觉模型配置（仅打包到本地绿色压缩包供本人换电脑使用；切勿把 release 上传公开仓库）
    local_cfg = ROOT / "config" / "local.yaml"
    if local_cfg.is_file():
        shutil.copy2(local_cfg, target / "config" / "local.yaml")

    # 写入精简版说明
    readme = (
        "审批核验平台 - Windows 绿色免安装版\r\n"
        "=====================================\r\n\r\n"
        "【使用方法】\r\n"
        "1. 在目标电脑登录企业微信（审批人账号），保持企业微信已登录状态。\r\n"
        "2. 双击「启动项目.bat」，首次打开浏览器会自动弹出 http://127.0.0.1:8765/ 。\r\n"
        "3. 需要关闭服务时，双击「停止服务.bat」。\r\n\r\n"
        "【无需安装的环境】\r\n"
        "- 已内置 Python 3.12 运行时与全部依赖，目标电脑无需安装 Python。\r\n"
        "- 已内置 RapidOCR 中文离线模型（PP-OCRv4）与最小 PDF 渲染器，无需安装 Tesseract。\r\n"
        "- 视觉大模型兜底使用 config/local.yaml 中的配置（已随包附带，请妥善保管压缩包，不要外传密钥）。\r\n\r\n"
        "【常见问题】\r\n"
        "- 若提示缺少 VCRUNTIME140.dll 或无法加载 onnxruntime：安装微软 VC++ 2015-2022 x64 运行库（一般 Win10/Win11 已自带）。\r\n"
        "- 所有抓取数据和数据库均保存在本目录下的 data\\ 文件夹中。\r\n"
    )
    (target / "使用说明.txt").write_text(readme, encoding="utf-8")


def verify_runtime(target: Path):
    """在剔除外部 PATH 干扰的干净环境中验证运行时可独立启动、OCR、PDF 渲染。"""
    runtime_py = target / "runtime" / "python.exe"
    env = {
        "PATH": str((target / "runtime" / "DLLs").resolve()),
        "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
        "TEMP": os.environ.get("TEMP", ""),
        "PYTHONUTF8": "1",
        "PYTHONPATH": str(target),
    }
    test_code = (
        "import yaml, sqlalchemy, openpyxl, docx, pptx, reportlab, PIL, pypdf, win32gui, uiautomation; "
        "import app.server, app.compare, app.notify, app.wecom_aibot_push, app.scheduler, app.fetch_config, app.token_usage, audit.ai_full_parse, audit.payment_voucher, audit.pdf_vision; "
        "import orchestration.runner, reporting, automation; "
        "import adapters.wecom_win.live_collector; "
        "import cv2, shapely, pyclipper; "
        "from ingestion.ocr import RapidOCRLocal; "
        "from core.config import load_config; "
        "from core.platform_tools import resolve_pdftoppm_bin; "
        "from pathlib import Path; "
        "import subprocess; "
        "cfg = load_config(); "
        "pp = resolve_pdftoppm_bin(cfg); "
        "print('pdftoppm resolved:', pp); "
        "assert Path(pp).is_file(), 'pdftoppm missing'; "
        "o = RapidOCRLocal(cfg); "
        "from PIL import Image, ImageDraw; "
        "im = Image.new('RGB', (420, 90), 'white'); d = ImageDraw.Draw(im); d.text((10, 30), 'hello 12345', fill='black'); "
        "p = Path('runtime_smoke_ocr.png'); im.save(p); "
        "blocks, conf = o.recognize(str(p)); p.unlink(); "
        "print('RapidOCR offline smoke ok, blocks:', len(blocks), 'conf:', conf); "
        "assert len(blocks) > 0, 'OCR returned 0 blocks'; "
        "print('ALL_PORTABLE_SMOKE_OK')"
    )
    proc = subprocess.run([str(runtime_py), "-X", "utf8", "-c", test_code], cwd=str(target), env=env, capture_output=True, timeout=180)
    print(proc.stdout.decode("utf-8", errors="replace"))
    if proc.returncode != 0 or b"ALL_PORTABLE_SMOKE_OK" not in proc.stdout:
        print(proc.stderr.decode("utf-8", errors="replace"), file=sys.stderr)
        raise RuntimeError("绿色包独立环境自检失败！")

    # 额外验证 pdftoppm 在干净 PATH 下确实能渲染真实 PDF 页面
    pdf_src = next((ROOT / "data" / "raw").rglob("*.pdf"), None)
    if pdf_src:
        tmp_pdf = target / "runtime_test_page.pdf"
        shutil.copy2(pdf_src, tmp_pdf)
        pdftoppm = target / "vendor" / "poppler" / "bin" / "pdftoppm.exe"
        r2 = subprocess.run([str(pdftoppm), "-png", "-r", "150", "-f", "1", "-l", "1", str(tmp_pdf.resolve()), str((target / "runtime_pdf_test").resolve())], env={"PATH": str((target / "vendor" / "poppler" / "bin").resolve()), "SystemRoot": env["SystemRoot"]}, capture_output=True, timeout=60)
        tmp_pdf.unlink(missing_ok=True)
        for f in target.glob("runtime_pdf_test*.png"):
            f.unlink()
        if r2.returncode != 0:
            raise RuntimeError("绿色包内 pdftoppm 在干净 PATH 下渲染 PDF 失败：" + r2.stderr.decode("utf-8", errors="replace"))
        print("pdftoppm minimal bundle render OK")


def main():
    global BUILD_DIR, ZIP_PATH
    if os.environ.get("PORTABLE_BUILD_DIR"):
        BUILD_DIR = Path(os.environ["PORTABLE_BUILD_DIR"])
    if os.environ.get("PORTABLE_ZIP_PATH"):
        ZIP_PATH = Path(os.environ["PORTABLE_ZIP_PATH"])
    build_dir.parent.mkdir(parents=True, exist_ok=True)
    if build_dir.exists():
        shutil.rmtree(build_dir)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    print("1/5 正在组装内置 Python 运行时与依赖…")
    build_python_runtime(BUILD_DIR / "runtime")
    print("2/5 正在复制最小 Poppler 渲染器…")
    build_minimal_poppler(BUILD_DIR)
    print("3/5 正在复制项目代码与配置…")
    copy_sources(BUILD_DIR)
    print("4/5 正在干净 PATH 环境下做独立自检…")
    verify_runtime(BUILD_DIR)
    print("5/5 正在压缩为绿色免安装 ZIP…")
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for fp in sorted(BUILD_DIR.rglob("*")):
            if fp.is_file() and "data" not in fp.relative_to(BUILD_DIR).parts[:1]:
                zf.write(fp, fp.relative_to(BUILD_DIR.parent))
    folder_mb = sum(f.stat().st_size for f in BUILD_DIR.rglob("*") if f.is_file()) / 1024 / 1024
    zip_mb = ZIP_PATH.stat().st_size / 1024 / 1024
    print(f"打包完成！文件夹大小: {folder_mb:.1f} MB，ZIP 压缩包: {zip_mb:.1f} MB")
    print(f"ZIP 路径: {ZIP_PATH}")


if __name__ == "__main__":
    main()
