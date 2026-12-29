from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

from core.contracts import ApprovalFlowItem, ApprovalSnapshot, AttachmentRef
from core.errors import ApprovalNotAccessibleError, RetryableDownloadError


class MockWeComAdapter:
    """模拟企业微信适配器：分页、搜索、打开详情前校验编号、附件下载与幂等。"""

    source_app = "mock_wecom"

    def __init__(self, catalog: dict[str, dict], driver, *, page_size: int = 3, fault_map: dict[str, int] | None = None, max_retries: int = 3, backoff: float = 0.4, source_app: str | None = None):
        self.source_app = source_app or self.source_app
        self.catalog = catalog
        self.driver = driver
        self.page_size = page_size
        self.fault_map = dict(fault_map or {})  # attachment_id -> 需要失败的次数（模拟短暂网络错误）
        self._initial_fault_map = dict(self.fault_map)
        self.max_retries = max_retries
        self.backoff = backoff
        self.current_approval_id: str | None = None
        self.page_token: str | None = None

    def connect(self) -> None:
        self.driver.connect()

    def navigate_to_approvals(self) -> None:
        self.driver.click({"label": "工作台 → 审批"})
        self.driver.current_page = "审批列表页"
        self.page_token = "page:1"
        self.driver.log_event("RPA_NAVIGATE", "已进入模拟审批列表")

    def get_approval_page(self, page_token: str | None = None) -> tuple[list[dict], str | None]:
        token = page_token or self.page_token or "page:1"
        page_no = int(token.split(":")[1])
        items = sorted(self.catalog.values(), key=lambda x: x["approval_id"])
        start = (page_no - 1) * self.page_size
        chunk = items[start : start + self.page_size]
        has_next = start + self.page_size < len(items)
        next_token = f"page:{page_no + 1}" if has_next else None
        self.page_token = next_token or token
        self.driver.click({"label": f"审批列表第 {page_no} 页"})
        self.driver.log_event("RPA_DISCOVER", f"读取列表第 {page_no} 页：{len(chunk)} 条")
        return [
            {
                "approval_id": x["approval_id"],
                "approval_type": x["approval_type"],
                "applicant": x["applicant"],
                "department": x.get("department", ""),
                "amount": str(x.get("amount", "")),
                "status": x.get("status", "审批中"),
                "created_at": x.get("created_at", ""),
            }
            for x in chunk
        ], next_token

    def open_approval(self, approval_id: str) -> None:
        if approval_id not in self.catalog:
            raise ApprovalNotAccessibleError(f"审批 {approval_id} 不存在或当前账号无权查看")
        self.driver.click({"label": f"打开审批 {approval_id}"})
        self.current_approval_id = approval_id
        self.driver.current_page = f"审批详情 {approval_id}"

    def read_approval_detail(self) -> ApprovalSnapshot:
        aid = self.current_approval_id
        item = self.catalog[aid]
        # 前置检查：确认当前详情页编号与目标一致。
        page_shown_id = item["approval_id"]
        if page_shown_id != aid:
            self.driver.dump_tree(f"data/screenshots/mismatch_{aid}")
            raise ApprovalNotAccessibleError(f"详情页编号 {page_shown_id} 与目标 {aid} 不一致")
        from decimal import Decimal

        self.driver.click({"label": f"读取表单字段 {aid}"})
        self.driver.log_event("RPA_DETAIL", f"已读取审批 {aid} 表单与 {len(item.get('flow', []))} 个流程节点")
        return ApprovalSnapshot(
            source_app=self.source_app,
            approval_id=aid,
            approval_type=item["approval_type"],
            applicant=item["applicant"],
            department=item.get("department", ""),
            amount=Decimal(str(item["amount"])) if item.get("amount") not in (None, "") else None,
            currency=item.get("currency", "CNY"),
            status=item.get("status", "审批中"),
            created_at=item.get("created_at", ""),
            updated_at=item.get("updated_at", item.get("created_at", "")),
            fields=item.get("fields", {}),
            flow=[ApprovalFlowItem(**f) for f in item.get("flow", [])],
            raw_form_text=item.get("raw_form_text", ""),
        )

    def get_attachments(self) -> list[AttachmentRef]:
        item = self.catalog[self.current_approval_id]
        refs = [
            AttachmentRef(
                attachment_id=a["attachment_id"],
                name=a["name"],
                source_ref=a["source_path"],
                size=a.get("size"),
                source_order=i,
            )
            for i, a in enumerate(item.get("attachments", []))
        ]
        self.driver.click({"label": f"读取附件清单 ({len(refs)} 个)"})
        return refs

    def download_attachment(self, attachment: AttachmentRef, target_dir: str) -> str:
        src = Path(attachment.source_ref)
        tmp_dir = Path(target_dir).parent / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_file = tmp_dir / f"{attachment.attachment_id}_{attachment.name}.part"
        if not src.exists():
            raise RetryableDownloadError(f"模拟文件暂不可达: {attachment.name}", error_code="DOWNLOAD_TIMEOUT", retryable=True)
        self.driver.click({"label": f"下载附件 {attachment.name}"})
        if self.consume_download_fault(attachment.attachment_id):
            # 模拟首次下载超时，部分临时文件残留；重试时从干净临时文件重新开始。
            if tmp_file.exists():
                tmp_file.unlink()
            raise RetryableDownloadError(f"模拟网络超时：{attachment.name}（将按有限重试策略自动恢复）")
        shutil.copyfile(src, tmp_file)
        # 验证临时文件大小稳定后再返回，由编排层计算哈希并原子归档。
        s1 = tmp_file.stat().st_size
        time.sleep(0.02)
        s2 = tmp_file.stat().st_size
        if s1 == 0 or s1 != s2:
            raise RetryableDownloadError(f"文件大小未稳定: {attachment.name}", error_code="DOWNLOAD_TIMEOUT", retryable=True)
        return str(tmp_file)

    def consume_download_fault(self, attachment_id: str) -> bool:
        remaining = self.fault_map.get(attachment_id, 0)
        if remaining > 0:
            self.fault_map[attachment_id] = remaining - 1
            return True
        return False

    def return_to_list(self) -> None:
        self.driver.click({"label": "返回审批列表"})
        self.driver.current_page = "审批列表页"
        self.current_approval_id = None
