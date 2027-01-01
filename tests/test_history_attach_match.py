import time
from adapters.wecom_win.live_collector import match_cached_attachment_strict, _find_saved_target_file


def test_short_tail_truncated_filename_does_not_match_wrong_file(tmp_path):
    """形如「36).xlsx」的截断尾巴文件名不应无条件下严格匹配同名短文件，而应匹配真实以 36).xlsx 结尾的大文件名。"""
    real1 = tmp_path / "报销明细表12月(36).xlsx"
    real1.write_bytes(b"A" * 20480)
    short_decoy = tmp_path / "36).xlsx"
    short_decoy.write_bytes(b"B" * 100)

    now = time.time()
    entries = [
        (real1, real1.stat().st_size, now - 120),
        (short_decoy, short_decoy.stat().st_size, now - 120),
    ]
    decl = {"name": "36).xlsx", "size_text": "20KB"}
    hit, reason = match_cached_attachment_strict(decl, entries, submit_time="", now_ts=now)
    assert hit is not None
    assert hit.name == "报销明细表12月(36).xlsx"


def test_find_saved_target_file_with_auto_appended_ext(tmp_path):
    want = tmp_path / "货拉拉运费报销明细表.xlsX"
    actual = tmp_path / "货拉拉运费报销明细表.xlsX.xlsx"
    actual.write_bytes(b"hello")
    found = _find_saved_target_file(want)
    assert found == actual
