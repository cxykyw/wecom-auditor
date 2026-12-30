from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

from PIL import Image, ImageOps


class RapidOCRLocal:
    """本地离线 OCR：基于 RapidOCR（PP-OCRv4 中文检测+识别 ONNX 模型），完全离线、无需安装 Tesseract。"""

    name = "rapidocr_local"
    _rapid_instance = None

    def __init__(self, cfg: dict):
        ocr_cfg = cfg.get("ocr", {})
        self.cfg = cfg
        self.backend = str(ocr_cfg.get("backend", "rapid")).lower()
        self.timeout = int(ocr_cfg.get("timeout_sec", 90))
        self.vision_fallback = bool(ocr_cfg.get("vision_fallback", True))
        self.cache_dir = Path(cfg.get("app", {}).get("data_dir", "./data")) / "ocr_cache"
        self.last_vision_used = False

    @classmethod
    def _get_engine(cls):
        if cls._rapid_instance is None:
            from rapidocr_onnxruntime import RapidOCR

            cls._rapid_instance = RapidOCR()
        return cls._rapid_instance

    @staticmethod
    def _rapid_to_blocks(res) -> tuple[list[dict], float]:
        """把 RapidOCR 按框返回的结果聚合为按行排列的文本块（兼容 blocks 契约）。"""
        if not res:
            return [], 0.0
        items = []
        for box, text, score in res:
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
            h = max(10.0, bottom - top)
            items.append({"text": str(text).strip(), "confidence": round(float(score), 4), "bbox": [int(left), int(top), int(right), int(bottom)], "_cy": (top + bottom) / 2, "_h": h})
        items.sort(key=lambda x: (round(x["_cy"] / 18), x["bbox"][0]))
        lines: list[list[dict]] = []
        line_cy: list[float] = []
        for it in sorted(items, key=lambda x: (x["_cy"], x["bbox"][0])):
            placed = False
            for li, cy in enumerate(line_cy):
                if abs(it["_cy"] - cy) <= max(10.0, min(it["_h"], 22) * 0.55):
                    lines[li].append(it)
                    line_cy[li] = (line_cy[li] + it["_cy"]) / 2
                    placed = True
                    break
            if not placed:
                lines.append([it])
                line_cy.append(it["_cy"])
        blocks: list[dict] = []
        all_confs: list[float] = []
        for ln in lines:
            ln.sort(key=lambda x: x["bbox"][0])
            parts: list[str] = []
            prev_r = None
            for w in ln:
                l, t, r, b = w["bbox"]
                if prev_r is not None and (l - prev_r) > max(18, w["_h"] * 1.1):
                    parts.append(" ")
                parts.append(w["text"])
                prev_r = r
                all_confs.append(w["confidence"])
            blocks.append({
                "text": "".join(parts).strip(),
                "confidence": round(sum(w["confidence"] for w in ln) / len(ln), 4),
                "bbox": [min(w["bbox"][0] for w in ln), min(w["bbox"][1] for w in ln), max(w["bbox"][2] for w in ln), max(w["bbox"][3] for w in ln)],
            })
        blocks.sort(key=lambda b: (b["bbox"][1], b["bbox"][0]))
        mean_conf = round(sum(all_confs) / len(all_confs), 4) if all_confs else 0.0
        return blocks, mean_conf

    def recognize(self, image_path: str) -> tuple[list[dict], float]:
        engine = self._get_engine()
        try:
            res, _ = engine(str(Path(image_path).resolve()))
            blocks, mean_conf = self._rapid_to_blocks(res)
            if blocks:
                return blocks, mean_conf
        except Exception:
            pass
        try:
            import numpy as np

            with Image.open(image_path) as im:
                arr = np.array(im.convert("RGB"))[:, :, ::-1]
            res, _ = engine(arr)
            return self._rapid_to_blocks(res)
        except Exception:
            return [], 0.0

    def recognize_enhanced(self, image_path: str) -> tuple[list[dict], float]:
        """针对浅底、小字号的机打票据做灰度放大与对比度增强后补充识别。"""
        try:
            with Image.open(image_path) as im:
                w0 = im.width
                g = im.convert("L")
                g = g.resize((int(g.width * 1.5), int(g.height * 1.5)), Image.LANCZOS)
                g = ImageOps.autocontrast(g, cutoff=1)
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                    tmp_name = tf.name
                try:
                    g.save(tmp_name)
                    blocks, conf = self.recognize(tmp_name)
                    scale = g.width / max(1, w0)
                    for b in blocks:
                        b["bbox"] = [int(v / scale) for v in b["bbox"]]
                    return blocks, conf
                finally:
                    try:
                        Path(tmp_name).unlink()
                    except OSError:
                        pass
        except Exception:
            return self.recognize(image_path)

    @classmethod
    def lines_from_image(cls, image) -> list[tuple[int, int, int, int, str]]:
        """供界面定位使用：直接对 PIL Image 做 OCR，返回 (left, top, right, bottom, text) 列表。"""
        import numpy as np

        arr = np.array(image.convert("RGB"))[:, :, ::-1]
        engine = cls._get_engine()
        res, _ = engine(arr)
        out: list[tuple[int, int, int, int, str]] = []
        for box, text, score in res or []:
            txt = str(text).strip()
            if not txt:
                continue
            xs = [int(p[0]) for p in box]
            ys = [int(p[1]) for p in box]
            out.append((min(xs), min(ys), max(xs), max(ys), txt))
        out.sort(key=lambda x: (x[1], x[0]))
        return out


class HybridOCR(RapidOCRLocal):
    """混合 OCR（保留类名向后兼容）：
    1. 本地 RapidOCR 离线识别所有图片/扫描 PDF，不再依赖 Tesseract；
    2. 关键票据字段缺失时可选调用视觉大模型补全（带非空结果缓存）。
    """

    name = "hybrid_ocr"

    def _rapid_engine(self):
        return self._get_engine()

    def vision_extract_invoice_fields(self, image_path: str, file_key_hint: str = "") -> dict:
        """视觉大模型读原图提取发票要素（带本地磁盘缓存；未配置或失败时静默返回空字典）。"""
        self.last_vision_used = False
        from audit.ai_assist import get_ai_config

        ai = get_ai_config(self.cfg)
        if not self.vision_fallback or not ai.get("api_key") or not ai.get("base_url"):
            return {}
        p = Path(image_path)
        if not p.is_file():
            return {}
        h = hashlib.sha256(p.read_bytes() + (file_key_hint + ai.get("model", "")).encode("utf-8")).hexdigest()[:32]
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cache_fp = self.cache_dir / f"{h}.json"
        if cache_fp.is_file():
            try:
                cached_obj = json.loads(cache_fp.read_text(encoding="utf-8"))
                if isinstance(cached_obj, dict) and cached_obj:
                    return cached_obj
            except Exception:
                pass

        import base64
        import urllib.request

        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        ext = p.suffix.lower().lstrip(".")
        mime = "jpeg" if ext in ("jpg", "jpeg") else ext
        prompt = (
            "请仔细识别这张票据/发票原图，直接给出最终答案，只输出纯JSON对象（不要输出思考过程或解释）："
            '{"invoice_no": "发票号码（20位或6-8位数字，无空格）", '
            '"invoice_total": "价税合计(小写)或票价金额，纯数字保留2位小数，例如 80.00", '
            '"invoice_date": "开票日期YYYY-MM-DD（看不清则为null）", '
            '"buyer_title": "购买方名称全称（出租车票等无购买方的则为null）"}。'
            "如果图片不是发票（例如只是报销单截图、聊天界面或纯表单），所有值返回 null。"
        )
        payload = {
            "model": ai.get("model", "kimi-k3.2-flash"),
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/{mime};base64,{b64}"}},
            ]}],
            "max_tokens": 4096,
        }
        req = urllib.request.Request(
            str(ai["base_url"]).rstrip("/") + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + str(ai["api_key"])},
            method="POST",
        )
        try:
            timeout = min(int(ai.get("timeout_sec", 90)), 60)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            msg_obj = (data.get("choices") or [{}])[0].get("message", {}) or {}
            content = msg_obj.get("content", "") or ""
            if not content.strip():
                # 部分推理模型若 content 为空，尝试从 reasoning_content 末尾提取 JSON
                content = msg_obj.get("reasoning_content", "") or ""
            import re as _re

            m = _re.search(r"\{.*\}", content, _re.S)
            if not m:
                return {}
            raw = json.loads(m.group(0))
            clean: dict = {}
            no = str(raw.get("invoice_no") or "").strip().replace(" ", "")
            if no.isdigit() and (len(no) == 20 or 6 <= len(no) <= 8):
                clean["invoice_no"] = no
            from audit.normalize import parse_money

            amt = parse_money(str(raw.get("invoice_total") or "")) if raw.get("invoice_total") is not None else None
            if amt is not None and amt > 0:
                clean["invoice_total"] = f"{amt:.2f}"
            dt = str(raw.get("invoice_date") or "").strip()
            if _re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
                clean["invoice_date"] = dt
            bt = str(raw.get("buyer_title") or "").strip()
            if len(bt) >= 4:
                clean["buyer_title"] = bt
            # 仅在提取到有效字段时缓存；空结果不缓存，避免临时失败被永久缓存
            if clean:
                cache_fp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
                self.last_vision_used = True
            return clean
        except Exception:
            return {}
