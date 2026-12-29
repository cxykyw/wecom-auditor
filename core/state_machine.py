BATCH_TRANSITIONS = {
    "CREATED": {"CONNECTING", "CANCELLED"},
    "CONNECTING": {"DISCOVERING", "BLOCKED", "FAILED"},
    "DISCOVERING": {"PROCESSING", "COMPLETED", "PARTIAL", "FAILED"},
    "PROCESSING": {"PROCESSING", "PAUSED", "PARTIAL", "COMPLETED", "FAILED"},
    "PAUSED": {"PROCESSING", "CANCELLED"},
    "PARTIAL": {"PROCESSING", "COMPLETED"},
    "COMPLETED": set(),
    "FAILED": set(),
    "BLOCKED": set(),
    "CANCELLED": set(),
}

ITEM_TRANSITIONS = {
    "PENDING": {"DETAIL_CAPTURED", "RETRYABLE", "BLOCKED", "FAILED"},
    "DETAIL_CAPTURED": {"ATTACHMENTS_ENUMERATED", "RETRYABLE", "FAILED"},
    "ATTACHMENTS_ENUMERATED": {"DOWNLOADING", "DOWNLOAD_VERIFIED", "RETRYABLE", "FAILED"},
    "DOWNLOADING": {"DOWNLOAD_VERIFIED", "RETRYABLE", "FAILED"},
    "DOWNLOAD_VERIFIED": {"EXTRACTION_RUNNING"},
    "EXTRACTION_RUNNING": {"AUDIT_DONE", "MANUAL_REVIEW", "RETRYABLE", "FAILED"},
    "AUDIT_DONE": {"EXTRACTION_RUNNING"},
    "MANUAL_REVIEW": {"EXTRACTION_RUNNING"},
    "RETRYABLE": {"PENDING", "DETAIL_CAPTURED", "ATTACHMENTS_ENUMERATED", "FAILED"},
    "BLOCKED": {"PENDING"},
    "FAILED": {"PENDING"},
}


def can_transition(current: str, target: str, table: dict | None = None) -> bool:
    t = table or BATCH_TRANSITIONS
    return target in t.get(current, set()) or current == target


def advance(current: str, target: str, table: dict | None = None) -> str:
    t = table or BATCH_TRANSITIONS
    if target not in t.get(current, set()) and current != target:
        # Allow restart of failed/partial items from their checkpoint stage.
        if current in {"FAILED", "RETRYABLE", "BLOCKED", "PAUSED", "PARTIAL"} and target in {"PENDING", "PROCESSING", "CONNECTING"}:
            return target
        raise ValueError(f"非法状态迁移: {current} -> {target}")
    return target
