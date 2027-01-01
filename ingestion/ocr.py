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
    _rapid_key = None
    _fallback_note = ""

    def __init__(self, cfg: dict):
        ocr_cfg = cfg.get("ocr", {})
        self.cfg = cfg
        self.backend = str(ocr_cfg.get("backend", "rapid")).lower()
        self.timeout = int(ocr_cfg.get("timeout_sec", 90))
        self.vision_fallback = bool(ocr_cfg.get("vision_fallback", True))
        # use_gpu 支持 True（强制开）/ False（强制关）/ "auto"（默认：检测到可用显卡自动开启，否则走 CPU）
        raw_gpu = ocr_cfg.get("use_gpu", "auto")
        self.gpu_mode = "auto" if (raw_gpu is None or str(raw_gpu).lower() == "auto") else ("on" if raw_gpu is True or str(raw_gpu).lower() == "true" else "off")
        self._effective_gpu = None
        self.num_threads = int(ocr_cfg.get("intra_threads", 0) or 0)
        self.cache_dir = Path(cfg.get("app", {}).get("data_dir", "./data")) / "ocr_cache"
        self.result_cache_dir = Path(cfg.get("app", {}).get("data_dir", "./data")) / "ocr_result_cache"
        self.last_vision_used = False

    @staticmethod
    def gpu_status() -> dict:
        """检测当前环境是否具备可用的 GPU 推理后端（CUDA 或 DirectML）。"""
        try:
            import onnxruntime as ort
            provs = ort.get_available_providers()
        except Exception as exc:
            return {"installed": False, "cuda": False, "directml": False, "providers": [], "note": f"onnxruntime 读取失败：{exc}"}
        cuda = "CUDAExecutionProvider" in provs
        dml = "DmlExecutionProvider" in provs
        note = "已检测到显卡加速支持（CUDA），开启后由显卡识别" if cuda else (
            "已检测到显卡加速支持（DirectML），开启后由显卡识别，无需安装 CUDA" if dml else "未安装 GPU 加速库，当前使用 CPU 识别（Windows 可装 onnxruntime-directml 免 CUDA 开启显卡加速）"
        )
        return {"installed": cuda or dml, "cuda": cuda, "directml": dml, "providers": provs, "note": note}

    def _effective_use_gpu(self) -> bool:
        if self._effective_gpu is not None:
            return self._effective_gpu
        if self.gpu_mode == "off":
            self._effective_gpu = False
        elif self.gpu_mode == "on":
            self._effective_gpu = bool(self.gpu_status().get("installed"))
        else:
            # auto 模式：本机有 CUDA 或 DirectML 推理后端即自动启用显卡
            self._effective_gpu = bool(self.gpu_status().get("installed"))
        return self._effective_gpu

    @property
    def use_gpu(self) -> bool:
        return self._effective_use_gpu()

    def _engine_key(self):
        # 显卡推理不依赖 CPU 线程数参数，key 不含 num_threads，避免不同 intra_threads 实例来回重建显卡引擎导致 DirectML 驱动崩溃
        if self._effective_use_gpu() or self.gpu_mode != "off":
            # 检查是否具备 GPU 推理后端（只建一个 GPU 引擎）
            if self.gpu_mode != "off" and self.gpu_status().get("installed"):
                return ("gpu",)
        return ("cpu", self.num_threads)

    @classmethod
    def _get_infer_lock(cls):
        # 全局唯一互斥锁：硬编码挂在基类 RapidOCRLocal 上，绝不按子类（如 HybridOCR）各自建锁！
        import threading
        base = RapidOCRLocal
        if getattr(base, "_global_infer_lock", None) is None:
            base._global_infer_lock = threading.RLock()
        return base._global_infer_lock

    def _get_engine(self):
        with RapidOCRLocal._get_infer_lock():
            pool = getattr(RapidOCRLocal, "_engine_pool", None)
            if pool is None:
                pool = {}
                RapidOCRLocal._engine_pool = pool
            key = self._engine_key()
            if key not in pool:
                want_gpu = (key == ("gpu",))
                eng = self._build_engine(want_gpu, 0 if want_gpu else self.num_threads)
                pool[key] = eng  # 保持强引用，永不销毁重建，交给进程生命周期管理
            return pool[key]

    @staticmethod
    def _build_engine(use_gpu: bool, num_threads: int = 0):
        from rapidocr_onnxruntime import RapidOCR

        kw: dict = {}
        if num_threads and num_threads > 0:
            # 多 worker 并行时限制单实例线程数，避免 CPU 线程超额争抢
            kw["intra_op_num_threads"] = max(1, int(num_threads))
            kw["inter_op_num_threads"] = 1
        if use_gpu:
            st = RapidOCRLocal.gpu_status()
            if st["cuda"]:
                try:
                    eng = RapidOCR(det_use_cuda=True, cls_use_cuda=True, rec_use_cuda=True, **kw)
                    RapidOCRLocal._fallback_note = "GPU(CUDA) 加速已启用"
                    return eng
                except Exception as exc:
                    RapidOCRLocal._fallback_note = f"CUDA 初始化失败，已自动回退 CPU：{str(exc)[:80]}"
            elif st["directml"]:
                try:
                    eng = RapidOCR(det_use_dml=True, cls_use_dml=True, rec_use_dml=True, **kw)
                    RapidOCRLocal._fallback_note = "GPU(DirectML) 加速已启用"
                    return eng
                except Exception as exc:
                    RapidOCRLocal._fallback_note = f"DirectML 初始化失败，已自动回退 CPU：{str(exc)[:80]}"
            else:
                RapidOCRLocal._fallback_note = "未安装 onnxruntime-gpu（无可用 CUDA 推理环境），已自动使用 CPU"
        else:
            RapidOCRLocal._fallback_note = ""
        return RapidOCR(**kw)

    def backend_note(self) -> str:
        self._get_engine()
        return RapidOCRLocal._fallback_note

    def _ocr_cache_key(self, image_path: str, enhanced: bool = False) -> str:
        p = Path(image_path)
        raw = p.read_bytes()
        return hashlib.sha256(raw + (b"|enh" if enhanced else b"|raw") + f"|gpu={int(self.use_gpu)}".encode("utf-8")).hexdigest()[:32]

    def _cache_get_blocks(self, key: str) -> tuple[list[dict], float] | None:
        try:
            fp = self.result_cache_dir / f"{key}.json"
            if fp.is_file():
                obj = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(obj, dict) and "blocks" in obj:
                    return obj["blocks"], float(obj.get("conf", 0.0))
        except Exception:
            pass
        return None

    def _cache_put_blocks(self, key: str, blocks: list[dict], conf: float):
        if not blocks:
            return
        try:
            self.result_cache_dir.mkdir(parents=True, exist_ok=True)
            clean = [{k: b[k] for k in ("text", "confidence", "bbox") if k in b} for b in blocks]
            fp = self.result_cache_dir / f"{key}.json"
            tmp = self.result_cache_dir / f"{key}.tmp"
            tmp.write_text(json.dumps({"blocks": clean, "conf": conf}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(fp)
        except Exception:
            pass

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

    def _run_local_raw(self, image_path: str) -> tuple[list[dict], float]:
        # 全局可重入互斥锁保证同一时刻只有一个线程调用 OCR 引擎，杜绝多实例/多线程并发导致 DirectML 驱动崩溃
        with self._get_infer_lock():
            engine = self._get_engine()
            try:
                res, _ = engine(str(Path(image_path).resolve()))
                return self._rapid_to_blocks(res)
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

    def recognize(self, image_path: str) -> tuple[list[dict], float]:
        # 按图片内容哈希持久缓存：清理单据或重复重抓时直接命中缓存秒出，不重复跑 OCR
        try:
            ck = self._ocr_cache_key(image_path, enhanced=False)
            hit = self._cache_get_blocks(ck)
            if hit is not None:
                return hit
        except Exception:
            ck = None
        blocks, mean_conf = self._run_local_raw(image_path)
        if blocks and ck:
            self._cache_put_blocks(ck, blocks, mean_conf)
        return blocks, mean_conf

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
        with RapidOCRLocal._get_infer_lock():
            if not hasattr(RapidOCRLocal, "_ui_ocr_inst") or RapidOCRLocal._ui_ocr_inst is None:
                RapidOCRLocal._ui_ocr_inst = RapidOCRLocal({"ocr": {"use_gpu": "auto"}})
            engine = RapidOCRLocal._ui_ocr_inst._get_engine()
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
            try:
                from app.token_usage import record_usage_from_resp
                record_usage_from_resp(data, "vision_ocr")
            except Exception:
                pass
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
