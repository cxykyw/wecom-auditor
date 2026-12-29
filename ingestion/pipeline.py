from __future__ import annotations

import uuid
from pathlib import Path

from sqlalchemy import delete, select

from core.config import ensure_data_dirs
from ingestion.archive import ZipSecurityError, expand_rar_safely, expand_zip_safely
from ingestion.extractors import parse_file_to_ir
from ingestion.files import DANGEROUS_EXTS, detect_type, expected_type_matches, sha256_file
from persistence.db import (
    Attachment,
    ExtractedDocument,
    ExtractedField,
    FileNode,
    utc_now,
)


TERMINAL_NODE_STATUS = {"OK", "UNSUPPORTED", "PARTIAL", "REJECTED_SECURITY", "QUARANTINED"}


class IngestionPipeline:
    def __init__(self, session_factory, cfg: dict, ocr):
        self.Session = session_factory
        self.cfg = cfg
        self.ocr = ocr
        self.dirs = ensure_data_dirs(cfg)
        ing = cfg.get("ingestion", {})
        self.max_depth = int(ing.get("max_archive_depth", 5))
        self.max_files = int(ing.get("max_files_per_approval", 2000))
        self.max_single_mb = int(ing.get("max_single_file_mb", 100))
        self.max_total_mb = int(ing.get("max_unpacked_per_approval_mb", 500))
        self.max_ratio = int(ing.get("max_compression_ratio", 200))

    def extract_approval(self, approval_id: str, progress_cb=None) -> dict:
        stats = {"roots_processed": 0, "roots_skipped": 0, "nodes": 0, "errors": 0}
        with self.Session() as s:
            atts = s.scalars(
                select(Attachment).where(Attachment.approval_id == approval_id, Attachment.download_status == "VERIFIED").order_by(Attachment.source_order)
            ).all()
            approval_pk = approval_id
            budget = {"paths": [], "bytes": 0}
            for att in atts:
                if progress_cb:
                    progress_cb(f"正在解析附件：{att.source_name}", approval_pk)
                existing = s.scalars(
                    select(FileNode).where(
                        FileNode.approval_id == approval_pk,
                        FileNode.root_attachment_id == att.id,
                        FileNode.depth == 0,
                    )
                ).all()
                if existing and all(n.extract_status in TERMINAL_NODE_STATUS for n in existing):
                    # 已完成解析的附件不重复 OCR；仅检查是否有未完成的子节点。
                    all_nodes = s.scalars(
                        select(FileNode).where(FileNode.approval_id == approval_pk, FileNode.root_attachment_id == att.id)
                    ).all()
                    if all(n.extract_status in TERMINAL_NODE_STATUS for n in all_nodes):
                        stats["roots_skipped"] += 1
                        continue
                self._clear_attachment_tree(s, approval_pk, att.id)
                s.commit()
                root = FileNode(
                    id="fn_" + uuid.uuid4().hex[:16],
                    parent_id="",
                    root_attachment_id=att.id,
                    approval_id=approval_pk,
                    relative_path=att.source_name,
                    format=att.detected_type,
                    depth=0,
                    size=att.size,
                    sha256=att.sha256,
                    storage_path=att.storage_path,
                    extract_status="PENDING",
                )
                s.add(root)
                s.commit()
                stats["roots_processed"] += 1
                self._process_node(s, root, budget, stats)
            self._harmonize_buyer_titles(s, approval_id)
            return stats

    def _harmonize_buyer_titles(self, s, approval_id: str):
        """同批报销购买方一致：用文本层票据的干净购买方校准 OCR 票据的错字（如同音字或形近字被误识别）。"""
        from collections import Counter
        import json as _json

        docs = s.scalars(select(ExtractedDocument).where(ExtractedDocument.approval_id == approval_id)).all()
        if not docs:
            return
        doc_map = {d.id: d for d in docs}
        fields = s.scalars(select(ExtractedField).where(ExtractedField.approval_id == approval_id, ExtractedField.field_name == "buyer_title")).all()
        clean_votes = [f.normalized_value for f in fields if f.document_id in doc_map and not doc_map[f.document_id].ocr_used and "有限公司" in f.normalized_value]
        if not clean_votes:
            return
        canonical = Counter(clean_votes).most_common(1)[0][0]
        ocr_docs = {d.id: d for d in docs if d.ocr_used}
        by_doc: dict[str, list[ExtractedField]] = {}
        for f in s.scalars(select(ExtractedField).where(ExtractedField.approval_id == approval_id)).all():
            by_doc.setdefault(f.document_id, []).append(f)
        changed = False
        for did, d in ocr_docs.items():
            dfs = by_doc.get(did, [])
            no_f = next((x for x in dfs if x.field_name == "invoice_no" and x.normalized_value), None)
            if not no_f:
                continue
            bt_f = next((x for x in dfs if x.field_name == "buyer_title"), None)
            if bt_f is not None:
                if bt_f.normalized_value != canonical:
                    bt_f.normalized_value = canonical
                    bt_f.confidence = max(float(bt_f.confidence or 0), 0.92)
                    changed = True
            else:
                s.add(
                    ExtractedField(
                        document_id=did,
                        file_node_id=no_f.file_node_id,
                        approval_id=approval_id,
                        field_name="buyer_title",
                        raw_value=canonical,
                        normalized_value=canonical,
                        confidence=0.92,
                        source_locator="同批票据购买方交叉校验",
                        excerpt=f"购买方名称与同批文本层发票一致：{canonical}",
                        evidence_file=no_f.evidence_file,
                        bbox_json=_json.dumps([], ensure_ascii=False),
                    )
                )
                changed = True
        if changed:
            s.commit()

    def _clear_attachment_tree(self, s, approval_id: str, root_att_id: str):
        node_ids = [
            n.id
            for n in s.scalars(
                select(FileNode).where(FileNode.approval_id == approval_id, FileNode.root_attachment_id == root_att_id)
            ).all()
        ]
        if not node_ids:
            return
        doc_ids = [d.id for d in s.scalars(select(ExtractedDocument).where(ExtractedDocument.file_node_id.in_(node_ids))).all()]
        s.execute(delete(ExtractedField).where(ExtractedField.file_node_id.in_(node_ids)))
        if doc_ids:
            s.execute(delete(ExtractedDocument).where(ExtractedDocument.id.in_(doc_ids)))
        s.execute(delete(FileNode).where(FileNode.id.in_(node_ids)))

    def _process_node(self, s, node: FileNode, budget: dict, stats: dict):
        stats["nodes"] += 1
        path = Path(node.storage_path)
        if not path.exists() or path.stat().st_size == 0:
            node.extract_status = "REJECTED_SECURITY"
            node.error_code = "EMPTY_FILE"
            node.message = "文件不存在或为零字节，转人工处理"
            s.commit()
            return

        actual_fmt = detect_type(path)
        ext = path.suffix.lower()
        if ext in DANGEROUS_EXTS or actual_fmt == "exe":
            node.format = actual_fmt
            node.extract_status = "UNSUPPORTED"
            node.error_code = "DANGEROUS_FILE_IGNORED"
            node.message = "可执行/脚本类文件仅登记归档，绝不执行或解析"
            s.commit()
            return

        if not expected_type_matches(Path(node.relative_path).name, actual_fmt):
            qdir = self.dirs["quarantine"] / node.approval_id
            qdir.mkdir(parents=True, exist_ok=True)
            qpath = qdir / f"{node.id}_{Path(node.relative_path).name}"
            import shutil

            shutil.copy2(path, qpath)
            node.format = actual_fmt
            node.extract_status = "QUARANTINED"
            node.error_code = "FILE_SIGNATURE_MISMATCH"
            node.message = f"声明扩展名 {ext} 与实际格式 {actual_fmt} 不符，已复制隔离（原件未改动）"
            s.commit()
            return

        node.format = actual_fmt
        if actual_fmt in ("zip", "rar"):
            unpack_dir = self.dirs["extracted"] / node.approval_id / node.id / "unpacked"
            try:
                expander = expand_zip_safely if actual_fmt == "zip" else expand_rar_safely
                members = expander(
                    path,
                    unpack_dir,
                    depth=node.depth,
                    max_depth=self.max_depth,
                    max_single_mb=self.max_single_mb,
                    max_ratio=self.max_ratio,
                    budget=budget,
                    max_files=self.max_files,
                    max_total_mb=self.max_total_mb,
                )
            except ZipSecurityError as exc:
                node.extract_status = "REJECTED_SECURITY"
                node.error_code = exc.code
                node.message = exc.message
                s.commit()
                return

            node.extract_status = "OK" if members else "PARTIAL"
            node.message = f"安全解压出 {len(members)} 个文件成员（未执行任何内容）"
            s.commit()
            for rel, member_path in members:
                mp = Path(member_path)
                child = FileNode(
                    id="fn_" + uuid.uuid4().hex[:16],
                    parent_id=node.id,
                    root_attachment_id=node.root_attachment_id,
                    approval_id=node.approval_id,
                    relative_path=f"{node.relative_path}!/{rel}",
                    format=detect_type(mp),
                    depth=node.depth + 1,
                    size=mp.stat().st_size,
                    sha256=sha256_file(mp),
                    storage_path=str(mp),
                    extract_status="PENDING",
                )
                s.add(child)
                s.commit()
                self._process_node(s, child, budget, stats)
            return

        node_dir = self.dirs["extracted"] / node.approval_id / node.id
        try:
            ir, embedded = parse_file_to_ir(path, actual_fmt, node_dir, self.ocr, self.cfg)
        except Exception as exc:
            node.extract_status = "PARTIAL"
            node.error_code = "PARSER_ERROR"
            node.message = str(exc)[:300]
            s.commit()
            return

        node.extract_status = "OK" if ir["status"] == "OK" else "UNSUPPORTED"
        if node.extract_status == "UNSUPPORTED":
            node.error_code = "PARSER_UNSUPPORTED"
            node.message = ir.get("notes", "格式不支持")
        else:
            node.message = f"{ir['parser']} 解析成功，字段候选 {len(ir['field_candidates'])} 个，OCR={'是' if ir.get('ocr_used') else '否'}"
        doc = ExtractedDocument(
            id=ir["document_id"],
            file_node_id=node.id,
            approval_id=node.approval_id,
            parser_id=ir["parser"],
            parser_version=ir["parser_version"],
            ir_path=ir.get("_ir_path", ""),
            status=ir["status"],
            page_count=len(ir["pages"]),
            ocr_used=bool(ir.get("ocr_used")),
            full_text="\n".join(b["text"] for p in ir["pages"] for b in p["text_blocks"]),
            created_at=utc_now(),
        )
        s.add(doc)
        for f in ir["field_candidates"]:
            import json

            s.add(
                ExtractedField(
                    document_id=doc.id,
                    file_node_id=node.id,
                    approval_id=node.approval_id,
                    field_name=f["field_name"],
                    raw_value=f["raw_value"],
                    normalized_value=str(f["normalized_value"]),
                    confidence=float(f["confidence"]),
                    source_locator=f["source_locator"],
                    excerpt=f["excerpt"],
                    evidence_file=f.get("evidence_file", ""),
                    bbox_json=json.dumps(f.get("bbox") or [], ensure_ascii=False),
                )
            )
        s.commit()

        for img in embedded:
            p = Path(img)
            child = FileNode(
                id="fn_" + uuid.uuid4().hex[:16],
                parent_id=node.id,
                root_attachment_id=node.root_attachment_id,
                approval_id=node.approval_id,
                relative_path=f"{node.relative_path} -> 内嵌图片/{p.name}",
                format=detect_type(p),
                depth=node.depth + 1,
                size=p.stat().st_size,
                sha256=sha256_file(p),
                storage_path=str(p),
                extract_status="PENDING",
            )
            s.add(child)
            s.commit()
            self._process_node(s, child, budget, stats)
