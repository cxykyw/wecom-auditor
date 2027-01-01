from app.fetch_config import normalize_fetch_config, load_fetch_config, save_fetch_config


def test_fetch_config_defaults_and_clamp(tmp_path):
    cfg = {"app": {"data_dir": str(tmp_path)}}
    d = load_fetch_config(cfg)
    assert d["scope"] == "pending_only" and d["max_cards"] == 10

    s = save_fetch_config(cfg, {"scope": "history_done", "max_cards": 35})
    assert s["scope"] == "history_done" and s["max_cards"] == 35
    assert load_fetch_config(cfg) == s

    # 上限夹紧到 50，下限 1，非法 scope 回退
    assert normalize_fetch_config({"scope": "bad", "max_cards": 200}) == {"scope": "pending_only", "max_cards": 50}
    assert normalize_fetch_config({"max_cards": 0})["max_cards"] == 1
