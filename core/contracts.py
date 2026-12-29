from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol


@dataclass
class AttachmentRef:
    attachment_id: str
    name: str
    source_ref: str
    size: int | None = None
    source_order: int = 0
    download_hint: str = ""
    parent_id: str | None = None


@dataclass
class ApprovalFlowItem:
    node_name: str
    approver: str
    action: str
    comment: str = ""
    acted_at: str = ""
    status: str = ""


@dataclass
class ApprovalSnapshot:
    source_app: str
    approval_id: str
    approval_type: str
    applicant: str
    department: str
    amount: Decimal | None
    currency: str = "CNY"
    status: str = "审批中"
    created_at: str = ""
    updated_at: str = ""
    fields: dict[str, Any] = field(default_factory=dict)
    flow: list[ApprovalFlowItem] = field(default_factory=list)
    raw_form_text: str = ""


class DesktopDriver(Protocol):
    def connect(self) -> None: ...
    def find_window(self, title_or_process: str) -> Any: ...
    def click(self, control: Any) -> None: ...
    def set_text(self, control: Any, value: str) -> None: ...
    def read_text(self, control: Any) -> str: ...
    def wait_until(self, predicate, timeout: float) -> bool: ...
    def screenshot(self, path: str) -> str: ...
    def dump_tree(self, path: str) -> str: ...


class ApprovalApplicationAdapter(Protocol):
    source_app: str

    def connect(self) -> None: ...
    def navigate_to_approvals(self) -> None: ...
    def get_approval_page(self, page_token: str | None = None) -> tuple[list[dict], str | None]: ...
    def open_approval(self, approval_id: str) -> None: ...
    def read_approval_detail(self) -> ApprovalSnapshot: ...
    def get_attachments(self) -> list[AttachmentRef]: ...
    def download_attachment(self, attachment: AttachmentRef, target_dir: str) -> str: ...
    def return_to_list(self) -> None: ...


class OcrProvider(Protocol):
    name: str

    def recognize(self, image_path: str) -> tuple[list[dict], float]: ...
