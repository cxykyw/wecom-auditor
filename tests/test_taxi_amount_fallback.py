from audit.normalize import extract_candidates_from_blocks, supplement_invoice_candidates
from audit.ai_full_parse import PureAIParser


def _get_invoice_total(filename: str, text: str):
    blocks = [{"text": ln, "confidence": 0.95} for ln in text.splitlines() if ln.strip()]
    base = extract_candidates_from_blocks(blocks, locator_prefix="test")
    sup = supplement_invoice_candidates(blocks, base, filename)
    vals = [x["normalized_value"] for x in base + sup if x["field_name"] == "invoice_total"]
    return vals[0] if vals else None


def test_pdf_total_separated_and_suffix_yen():
    txt = (
        "电子发票（普通发票） 发票号码：\n开票日期：\n价税合计（大写） （小写）\n"
        "91310120MABW1N4D6W\n12.94¥\n黄一一\n0.38¥\n壹拾贰圆玖角肆分\n"
        "享道出行（上海）科技股份有限公司\n26317000004618259149\n12.56¥\n*交通运输服务*客运服务费 12.56 0.381 12.56 3%"
    )
    assert _get_invoice_total("12.94元-高德打车电子发票12.17.pdf", txt) == "12.94"


def test_taxi_che_yen_amount():
    txt = "发票号码10372887\n单价： 2.70元\n里程： 6.2公里\n金额：\n车￥19.00元\nIC卡号"
    assert _get_invoice_total("8edf0f188ee66ef139229c017e145426.jpg", txt) == "19.00"


def test_taxi_amount_before_yuan_row():
    txt = "发票号码：00107454\n车费发票\n单价 4.31元\n里程 23.3km\n等候 00:27.34\n117.00元\n金额元 0元"
    assert _get_invoice_total("1798169997755.jpg", txt) == "117.00"


def test_taxi_amount_before_mileage_label():
    txt = "发票号码：072629\nTAXI 车费发票\n80.00元\n车元 0元\n手写\n里程\n等候"
    assert _get_invoice_total("1798169997328.jpg", txt) == "80.00"


def test_local_diff_fuzzy_invoice_no():
    code_rules = [{"rule": "AMOUNT_MATCH", "receipt_items": [{"name": "26927000000289821582.pdf", "invoice_no": "26927000000289821582", "amount": "144.00"}]}]
    ledger = [{"name": "26927000000289821582.pdf", "doc_kind": "invoice", "invoice_no": "2692700000289821582", "invoice_total": "144.00"}]
    d = PureAIParser._build_local_diff(code_rules, ledger)
    assert d["两线已对上发票张数"] == 1
    assert not d["仅代码线识别到的有号发票（纯AI漏读或票号读错）"]
    assert not d["仅纯AI识别到的有号发票（代码可能漏识别/多页票拆分）"]
