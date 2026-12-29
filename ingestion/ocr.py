from __future__ import annotations

import csv
import io
import subprocess
from pathlib import Path

from core.platform_tools import resolve_tessdata_dir, resolve_tesseract_bin


class TesseractOCR:
    """本地离线 OCR：只调用本机 tesseract 进程，不上传任何图像。"""

    name = "tesseract_local"

    def __init__(self, cfg: dict):
        ocr_cfg = cfg.get("ocr", {})
        self.bin = resolve_tesseract_bin(cfg)
        self.tessdata_dir = resolve_tessdata_dir(ocr_cfg, self.bin, cfg.get("app", {}).get("data_dir"))
        self.langs = ocr_cfg.get("languages", "chi_sim+eng")
        self.timeout = int(ocr_cfg.get("timeout_sec", 90))

    def recognize(self, image_path: str) -> tuple[list[dict], float]:
        return self._recognize_psm(image_path, 6)

    def recognize_enhanced(self, image_path: str) -> tuple[list[dict], float]:
        """针对浅底、小字号的机打票据（如铁路电子客票）做灰度放大与二值化后稀疏文本识别。"""
        import os
        import tempfile
        from PIL import Image, ImageOps

        with Image.open(image_path) as im:
            g = im.convert("L")
            g = g.resize((g.width * 2, g.height * 2), Image.LANCZOS)
            g = ImageOps.autocontrast(g, cutoff=1).point(lambda x: 0 if x < 175 else 255)
            fd, tmp_name = tempfile.mkstemp(suffix=".png")
            os.close(fd)
        try:
            g.save(tmp_name)
            resolved = str(Path(tmp_name).resolve())
            return self._recognize_psm(resolved, 11)
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    def _recognize_psm(self, image_path: str, psm: int) -> tuple[list[dict], float]:
        cmd = [
            self.bin,
            str(Path(image_path).resolve()),
            "stdout",
            "-l",
            self.langs,
            "--psm",
            str(psm),
            "-c",
            "tessedit_create_tsv=1",
        ]
        if self.tessdata_dir:
            cmd[3:3] = ["--tessdata-dir", self.tessdata_dir]
        proc = subprocess.run(cmd, capture_output=True, timeout=self.timeout)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.decode("utf-8", errors="replace")[:300] or "tesseract failed")
        raw = proc.stdout.decode("utf-8", errors="replace")
        rows = list(csv.DictReader(io.StringIO(raw), delimiter="\t"))
        lines: dict[tuple, list[dict]] = {}
        order: list[tuple] = []
        for r in rows:
            if r.get("level") != "5":
                continue
            text = (r.get("text") or "").strip()
            if not text:
                continue
            key = (r.get("block_num"), r.get("par_num"), r.get("line_num"))
            if key not in lines:
                lines[key] = []
                order.append(key)
            lines[key].append(r)

        blocks: list[dict] = []
        all_confs: list[float] = []
        for key in order:
            words = sorted(lines[key], key=lambda x: int(x["left"]))
            text_parts: list[str] = []
            prev_right = None
            lefts, tops, rights, bottoms = [], [], [], []
            confs = []
            for w in words:
                l, t, width, h = int(w["left"]), int(w["top"]), int(w["width"]), int(w["height"])
                if prev_right is not None and (l - prev_right) > max(10, h * 0.45):
                    text_parts.append(" ")
                text_parts.append(w["text"])
                prev_right = l + width
                lefts.append(l)
                tops.append(t)
                rights.append(l + width)
                bottoms.append(t + h)
                try:
                    c = float(w.get("conf", "0"))
                    if c >= 0:
                        confs.append(c / 100.0)
                except ValueError:
                    pass
            text = "".join(text_parts).strip()
            if not text:
                continue
            conf = sum(confs) / len(confs) if confs else 0.5
            all_confs.extend(confs)
            blocks.append(
                {
                    "text": text,
                    "confidence": round(conf, 4),
                    "bbox": [min(lefts), min(tops), max(rights), max(bottoms)],
                }
            )
        mean_conf = round(sum(all_confs) / len(all_confs), 4) if all_confs else 0.0
        return blocks, mean_conf
