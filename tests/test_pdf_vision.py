import json
import pytest

from audit.pdf_vision import pdf_vision_page_plan
from app.compare import CompareManager, extract_json_from_message


def test_pdf_vision_page_plan_tiers():
    assert pdf_vision_page_plan(0) == 0
    assert pdf_vision_page_plan(1) == 1
    assert pdf_vision_page_plan(2) == 2
    assert pdf_vision_page_plan(5) == 5
    assert pdf_vision_page_plan(6) == 6
    assert pdf_vision_page_plan(8) == 8
    assert pdf_vision_page_plan(9) == 8
    assert pdf_vision_page_plan(20) == 8
    assert pdf_vision_page_plan(21) == 1
    assert pdf_vision_page_plan(100) == 1


def test_extract_json_from_message_ignores_reasoning_content():
    # content 为空时不能误抓 reasoning_content 里的思考片段
    with pytest.raises(ValueError):
        extract_json_from_message({"content": "", "reasoning_content": '{"doc_kind": "invoice"}'})
    d = extract_json_from_message({"content": '```json\n{"doc_kind": "invoice", "invoice_total": "88.00"}\n```'})
    assert d["invoice_total"] == "88.00"


def test_compare_cache_ignores_v1_and_error(tmp_path):
    cm = CompareManager(None, tmp_path, lambda: {})
    cm._write_cache("k1", {"key": "k1", "result": {"invoice_total": "10.00"}})
    assert cm.read_cached("k1") == {}
    cm._write_cache("k1", {"v": 2, "key": "k1", "error": "HTTP 500"})
    assert cm.read_cached("k1") == {}
    cm._write_cache("k1", {"v": 2, "key": "k1", "result": {"invoice_total": "10.00"}})
    assert cm.read_cached("k1")["result"]["invoice_total"] == "10.00"
