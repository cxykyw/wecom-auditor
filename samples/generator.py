from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

from docx import Document
from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from core.config import PROJECT_ROOT

_FONT_CANDIDATES = [
    "/System/Library/Fonts/STHeiti Medium.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
]
FONT_PATH = next((p for p in _FONT_CANDIDATES if Path(p).is_file()), _FONT_CANDIDATES[0])
FONT_REGISTERED = False


def _ensure_font():
    global FONT_REGISTERED
    if not FONT_REGISTERED:
        pdfmetrics.registerFont(TTFont("STHeiti", FONT_PATH, subfontIndex=0))
        FONT_REGISTERED = True


def make_invoice_pdf(path: Path, *, invoice_no: str, date_cn: str, total: str, item: str = "技术服务费", buyer: str = "示例科技有限公司"):
    _ensure_font()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    c.setTitle("电子发票")
    c.setFont("STHeiti", 20)
    c.drawString(50, 770, "电子发票（普通发票）")
    c.setFont("STHeiti", 13)
    lines = [
        f"发票号码：{invoice_no}",
        f"开票日期：{date_cn}",
        f"购买方名称：{buyer}",
        f"销售方名称：华东示例服务有限公司",
        f"项目名称：{item}",
        f"价税合计（小写）：¥{total}",
        "备注：本票据为本地虚构测试样本，不具税务效力。",
    ]
    for i, line in enumerate(lines):
        c.drawString(50, 700 - i * 44, line)
    c.save()


def make_quote_pdf(path: Path, *, total: str, supplier: str = "精工设备供应商"):
    _ensure_font()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    c.setFont("STHeiti", 20)
    c.drawString(50, 770, "产品采购报价单")
    c.setFont("STHeiti", 13)
    for i, line in enumerate([
        f"报价单位：{supplier}",
        "报价日期：2026年12月20日",
        "产品明细：工业级传感器及安装辅材一批",
        f"报价总额：{total}元（含税、含运费）",
        "报价有效期：30天",
    ]):
        c.drawString(50, 700 - i * 42, line)
    c.save()


def make_invoice_png(path: Path, *, invoice_no: str, date_cn: str, total: str, item: str = "住宿费"):
    path.parent.mkdir(parents=True, exist_ok=True)
    font = ImageFont.truetype(FONT_PATH, 32)
    im = Image.new("RGB", (1200, 640), "white")
    d = ImageDraw.Draw(im)
    lines = [
        "电子发票（普通发票）",
        f"发票号码：{invoice_no}",
        f"开票日期：{date_cn}",
        "购买方名称：示例科技有限公司",
        f"价税合计（小写）：¥{total}",
        f"项目名称：{item}",
    ]
    for i, line in enumerate(lines):
        d.text((50, 35 + i * 92), line, font=font, fill="black")
    im.save(path)


def make_note_docx(path: Path, *, amount: str, embed_image: Path | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    doc.add_heading("费用报销情况说明", level=1)
    doc.add_paragraph(f"本次费用报销金额：{amount}，用于项目日常运营支出。")
    doc.add_paragraph("报销事由真实、票据齐全，具体明细见随附凭证。")
    if embed_image:
        doc.add_paragraph("附：票据影像件如下")
        doc.add_picture(str(embed_image))
    doc.save(path)


def make_quote_xlsx(path: Path, *, items: list[tuple[str, int, float, float]], stated_total: float):
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "采购清单"
    ws.append(["商品名称", "数量", "单价", "金额"])
    for row in items:
        ws.append(list(row))
    ws.append(["合计", "", "", "报价合计：" + f"{stated_total:.2f}元"])
    wb.save(path)


def _flow(status: str) -> list[dict]:
    done = status == "已通过"
    return [
        {"node_name": "发起申请", "approver": "申请人", "action": "提交", "comment": "请审批", "acted_at": "2026-12-20 09:15:00", "status": "已完成"},
        {"node_name": "部门负责人审批", "approver": "王主管", "action": "同意", "comment": "同意办理", "acted_at": "2026-12-20 10:05:00", "status": "已完成"},
        {"node_name": "财务复核", "approver": "李会计", "action": "同意" if done else "待处理", "comment": "" if not done else "复核无误", "acted_at": "2026-12-21 14:20:00" if done else "", "status": "已完成" if done else "处理中"},
    ]


def build_sample_catalog(force: bool = False) -> dict[str, dict]:
    base = Path(PROJECT_ROOT) / "data" / "mock_source"
    marker = base / ".generated_v2"
    if force and base.exists():
        shutil.rmtree(base)
    if marker.exists():
        # 直接读取缓存清单。
        import json

        return json.loads((base / "catalog.json").read_text(encoding="utf-8"))

    base.mkdir(parents=True, exist_ok=True)
    catalog: dict[str, dict] = {}

    def add(aid, kind, applicant, dept, amount, status, files: list[Path], fields: dict, note: str):
        catalog[aid] = {
            "approval_id": aid,
            "approval_type": kind,
            "applicant": applicant,
            "department": dept,
            "amount": str(amount),
            "currency": "CNY",
            "status": status,
            "created_at": "2026-12-20T09:15:00+08:00",
            "updated_at": "2026-12-21T14:20:00+08:00",
            "fields": {"事由说明": note, **fields},
            "flow": _flow(status),
            "raw_form_text": f"{aid} {kind} {applicant} 金额 {amount} {note}",
            "attachments": [
                {
                    "attachment_id": f"att_{aid[-4:]}_{i:02d}",
                    "name": p.name,
                    "source_path": str(p),
                    "size": p.stat().st_size,
                }
                for i, p in enumerate(files)
            ],
        }

    # 1. 正常费用报销：PDF 文本发票 + 含内嵌非票据图片的 Word 说明。
    a1 = base / "BX-2026-0001"
    inv1 = a1 / "发票_技术服务费_2580.pdf"
    make_invoice_pdf(inv1, invoice_no="24312000000111111111", date_cn="2026年12月10日", total="2580.00")
    checkin_img = a1 / "签到现场.png"
    im = Image.new("RGB", (900, 300), "white")
    ImageDraw.Draw(im).text((40, 100), "技术交流会现场签到记录", font=ImageFont.truetype(FONT_PATH, 36), fill="black")
    im.save(checkin_img)
    doc1 = a1 / "报销情况说明.docx"
    make_note_docx(doc1, amount="2580.00", embed_image=checkin_img)
    add("BX-2026-0001", "费用报销", "林晓", "产品部", "2580.00", "已通过", [inv1, doc1], {"费用类别": "技术服务费", "事由": "项目技术咨询"}, "正常报销基准样本（首次下载模拟一次超时后自动重试成功）")

    # 2. 金额不符：申请 3200，票据 2580。
    a2 = base / "BX-2026-0002"
    inv2 = a2 / "发票_差旅服务_2580.pdf"
    make_invoice_pdf(inv2, invoice_no="24312000000222222222", date_cn="2026年12月11日", total="2580.00", item="差旅服务")
    add("BX-2026-0002", "费用报销", "陈宇", "市场部", "3200.00", "审批中", [inv2], {"费用类别": "差旅费"}, "申请金额高于发票金额 620 元")

    # 3 & 4. 跨审批重复发票号码（PDF + 图片 OCR）。
    a3 = base / "BX-2026-0003"
    inv3 = a3 / "发票_快递服务费_880.pdf"
    make_invoice_pdf(inv3, invoice_no="24312000000666666666", date_cn="2026年12月12日", total="880.00", item="快递服务")
    add("BX-2026-0003", "费用报销", "赵敏", "行政部", "880.00", "审批中", [inv3], {"费用类别": "办公费"}, "与 0012 以外另一审批存在相同发票号码")

    a4 = base / "BX-2026-0004"
    inv4 = a4 / "发票_快递服务费_扫描件.png"
    make_invoice_png(inv4, invoice_no="24312000000666666666", date_cn="2026年12月12日", total="880.00", item="快递服务")
    add("BX-2026-0004", "费用报销", "钱芳", "行政部", "880.00", "审批中", [inv4], {"费用类别": "办公费"}, "扫描图片发票，OCR 识别后与 BX-2026-0003 发票号码重复")

    # 5. 文件字节级重复（SHA-256 与 0001 发票一致）。
    a5 = base / "BX-2026-0005"
    inv5 = a5 / "补传发票_技术服务费_2580.pdf"
    inv5.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(inv1, inv5)
    add("BX-2026-0005", "费用报销", "孙倩", "财务部", "2580.00", "审批中", [inv5], {"费用类别": "技术服务费"}, "附件字节与 BX-2026-0001 完全相同")

    # 6. 缺少必要附件。
    add("BX-2026-0006", "费用报销", "周航", "研发部", "560.00", "审批中", [], {"费用类别": "市内交通"}, "未上传任何票据附件")

    # 7. 嵌套 ZIP + DOCX 内嵌发票图片 OCR + 内层 ZIP。
    a7 = base / "BX-2026-0007"
    emb_dir = a7 / "build"
    inner_inv_png = emb_dir / "住宿发票截图.png"
    make_invoice_png(inner_inv_png, invoice_no="24312000000777777777", date_cn="2026年12月14日", total="1500.00", item="住宿费")
    inner_docx = emb_dir / "报销说明.docx"
    make_note_docx(inner_docx, amount="1500.00", embed_image=inner_inv_png)
    inner_zip = emb_dir / "行程单_第二层.zip"
    with zipfile.ZipFile(inner_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("行程说明.txt", "酒店住宿两晚，行程日期 2026-12-13 至 2026-12-14，费用合计：1500.00元")
    outer_zip = a7 / "票据及说明_嵌套.zip"
    with zipfile.ZipFile(outer_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(inner_docx, "说明/报销说明.docx")
        zf.write(inner_zip, "票据包/行程单_第二层.zip")
    add("BX-2026-0007", "费用报销", "吴迪", "销售部", "1500.00", "审批中", [outer_zip], {"费用类别": "住宿费"}, "嵌套 ZIP + Word 内嵌发票图片 OCR 提取金额")

    # 8. 正常采购申请：预算覆盖报价，报价单与 Excel 清单一致。
    a8 = base / "BX-2026-0008"
    q8 = a8 / "供应商报价单.pdf"
    make_quote_pdf(q8, total="18600.00")
    x8 = a8 / "采购清单.xlsx"
    make_quote_xlsx(x8, items=[("工业传感器", 20, 700.00, 14000.00), ("安装辅材包", 1, 4600.00, 4600.00)], stated_total=18600.00)
    add("BX-2026-0008", "采购申请", "郑凯", "采购部", "20000.00", "审批中", [q8, x8], {"供应商": "精工设备供应商", "采购内容": "工业传感器 20 只及辅材"}, "预算 20000，报价与清单均为 18600")

    # 9. 采购异常：报价超预算 + 报价单与 Excel 清单金额不一致。
    a9 = base / "BX-2026-0009"
    q9 = a9 / "报价单A_修订版.pdf"
    make_quote_pdf(q9, total="16800.00", supplier="华南工业配套商")
    x9 = a9 / "采购清单B_初稿.xlsx"
    make_quote_xlsx(x9, items=[("精密导轨", 10, 1200.00, 12000.00), ("伺服电机", 3, 1300.00, 3900.00)], stated_total=15900.00)
    add("BX-2026-0009", "采购申请", "钱峰", "工程部", "15000.00", "审批中", [q9, x9], {"供应商": "华南工业配套商", "采购内容": "精密导轨与伺服电机"}, "报价 16800 超预算 15000，且与清单 15900 不一致")

    # 10. 正常出差申请：预算 5000，票据 3260（不强制相等）。
    a10 = base / "BX-2026-0010"
    inv10 = a10 / "交通住宿发票_3260.pdf"
    make_invoice_pdf(inv10, invoice_no="24312000001010101010", date_cn="2026年12月16日", total="3260.00", item="交通住宿费")
    add("BX-2026-0010", "出差申请", "何佳", "销售部", "5000.00", "已通过", [inv10], {"出差地点": "上海", "出差日期": "2026-12-14 至 2026-12-16"}, "预算与实际票据分开判断，不强制相等")

    # 11. 安全边界测试：Zip Slip + 扩展名伪装 + 脚本文件 + 一张正常发票兜底。
    a11 = base / "BX-2026-0011"
    a11.mkdir(parents=True, exist_ok=True)
    slip_zip = a11 / "恶意测试压缩包.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../evil_outside.txt", "SHOULD NEVER BE WRITTEN OUTSIDE")
        zf.writestr("正常目录/说明.txt", "正常成员")
    fake_pdf = a11 / "伪装发票_实际是图片.pdf"
    fake_pdf.parent.mkdir(parents=True, exist_ok=True)
    fake_src = a11 / "普通说明截图_独立字节.png"
    im_fake = Image.new("RGB", (700, 220), "#f4f8ff")
    ImageDraw.Draw(im_fake).text((40, 80), "普通说明文档截图（非 PDF）", font=ImageFont.truetype(FONT_PATH, 30), fill="#234")
    im_fake.save(fake_src)
    shutil.copyfile(fake_src, fake_pdf)
    bat = a11 / "恶意脚本示例.bat"
    bat.write_text("@echo off\nrem 测试样本：平台绝不执行\n", encoding="utf-8")
    ok11 = a11 / "合规发票_999.pdf"
    make_invoice_pdf(ok11, invoice_no="24312000001111111111", date_cn="2026年12月18日", total="999.00", item="软件服务费")
    add("BX-2026-0011", "费用报销", "罗成", "运维部", "999.00", "审批中", [slip_zip, fake_pdf, bat, ok11], {"费用类别": "软件服务费"}, "Zip Slip、伪装 PDF、bat 脚本均只拦截不执行")

    # 12. 出差超预算：返回 REVIEW 而非硬异常。
    a12 = base / "BX-2026-0012"
    inv12 = a12 / "行程票据_3680.pdf"
    make_invoice_pdf(inv12, invoice_no="24312000001212121212", date_cn="2026年12月19日", total="3680.00", item="机票改签及住宿")
    add("BX-2026-0012", "出差申请", "唐宁", "市场部", "3000.00", "审批中", [inv12], {"出差地点": "深圳", "出差日期": "2026-12-18 至 2026-12-19"}, "识别费用超预算，应进入人工复核而非直接判错")

    import json

    (base / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    marker.write_text("ok", encoding="utf-8")
    return catalog
