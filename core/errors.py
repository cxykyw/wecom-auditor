class AuditorError(Exception):
    error_code = "AUDITOR_ERROR"
    retryable = False

    def __init__(self, message: str = "", *, error_code: str | None = None, retryable: bool | None = None):
        super().__init__(message or self.error_code)
        if error_code:
            self.error_code = error_code
        if retryable is not None:
            self.retryable = retryable
        self.message = message or self.error_code


class RetryableDownloadError(AuditorError):
    error_code = "DOWNLOAD_TIMEOUT"
    retryable = True


class ApprovalNotAccessibleError(AuditorError):
    error_code = "APPROVAL_NOT_ACCESSIBLE"
    retryable = False


class ArchiveLimitError(AuditorError):
    error_code = "ARCHIVE_LIMIT_EXCEEDED"
    retryable = False


class FileSignatureError(AuditorError):
    error_code = "FILE_SIGNATURE_MISMATCH"
    retryable = False
