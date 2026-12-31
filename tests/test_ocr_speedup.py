from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ingestion.ocr import RapidOCRLocal


def test_ocr_hash_cache_skips_engine(tmp_path):
    cfg = {"app": {"data_dir": str(tmp_path)}, "ocr": {"use_gpu": False}}
    ocr_test = None
    ocr = RapidOCRLocal(cfg)
    # 构造一张真实 PNG 图片
    from PIL import Image
    img_path = tmp_path / "sample.png"
    Image.new("RGB", (200, 80), (255, 255, 255)).save(img_path)

    # 预写入一个哈希缓存条目，并把本地引擎调用标记为禁止执行
    # use_gpu=False 时不需要初始化任何引擎，纯离线缓存测试
    ocr._effective_gpu = False
    key = ocr._ocr_cache_key(str(img_path), enhanced=False)
    (tmp_path / "ocr_result_cache").mkdir(parents=True, exist_ok=True)
    (tmp_path / "ocr_result_cache" / f"{key}.json").write_text(
        json.dumps({"blocks": [{"text": "测试金额 100.00", "confidence": 0.99, "bbox": [0, 0, 100, 20]}], "conf": 0.99}),
        encoding="utf-8",
    )

    def boom(self):
        raise RuntimeError("不应在命中缓存时调用本地 OCR 引擎")

    monkeypatch_engine = ocr._get_engine
    ocr._get_engine = lambda: (_ for _ in ()).throw(RuntimeError("engine called"))
    try:
        blocks, conf = ocr.recognize(str(img_path))
        assert conf == 0.99
        assert blocks[0]["text"] == "测试金额 100.00"
    finally:
        ocr._get_engine = monkeypatch_engine


def test_gpu_status_detection_shape():
    st = RapidOCRLocal.gpu_status()
    assert "installed" in st and "cuda" in st and "note" in st and isinstance(st["providers"], list)
