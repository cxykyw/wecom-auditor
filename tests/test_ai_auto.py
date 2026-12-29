from __future__ import annotations

import time

from audit.ai_assist import compute_context_hash
from audit.ai_auto import AutoReviewer


def _detail(aid: str, amount: str = "100.00") -> dict:
    return {
        "approval": {"id": aid, "external_approval_id": "2026001", "amount": amount},
        "documents": [], "file_tree": [], "results": [], "fields": [], "flow": [], "attachments": [],
    }


def _wait_until(pred, timeout: float = 4.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def test_auto_reviewer_caches_and_refreshes_on_change(tmp_path):
    cfg = {"ai_assist": {"enabled": True, "auto": True, "model": "mock-model", "api_key": "k"}}
    details = {"a1": _detail("a1"), "a2": _detail("a2")}
    calls: list[str] = []

    def fake_review(detail, _cfg):
        aid = detail["approval"]["id"]
        calls.append(aid)
        return {"approval_id": aid, "model": "mock-model", "context_hash": compute_context_hash(detail, _cfg), "is_demo": False, "result": {"summary": f"{aid} ok", "suggestions": []}}

    mgr = AutoReviewer(cfg, lambda aid: details.get(aid), tmp_path / "ai", workers=2, review_fn=fake_review)
    mgr.ensure_for_ids(["a1", "a2"])
    assert _wait_until(lambda: len(calls) == 2 and not mgr.is_pending("a1") and not mgr.is_pending("a2"))
    assert mgr.read_saved("a1")["result"]["summary"] == "a1 ok"

    # 内容未变化时，再次触发不重复调用模型
    mgr.ensure_for_detail(details["a1"])
    time.sleep(0.3)
    assert sorted(calls) == ["a1", "a2"]

    # 金额或规则材料变化后自动重算
    details["a1"] = _detail("a1", amount="200.00")
    mgr.ensure_for_detail(details["a1"])
    assert _wait_until(lambda: len(calls) == 3)
    assert sorted(calls) == ["a1", "a1", "a2"]


def test_auto_reviewer_records_error_and_clears_pending(tmp_path):
    cfg = {"ai_assist": {"enabled": True, "auto": True, "model": "mock-model", "api_key": "k"}}

    def bad_review(detail, _cfg):
        raise RuntimeError("上游超时")

    mgr = AutoReviewer(cfg, lambda aid: _detail(aid), tmp_path / "ai", workers=1, review_fn=bad_review)
    assert mgr.enqueue("a9", force=True)
    assert _wait_until(lambda: not mgr.is_pending("a9"))
    assert "上游超时" in mgr.get_error("a9")
    assert mgr.read_saved("a9") is None
