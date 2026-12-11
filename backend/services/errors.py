"""Service-level errors with stable codes and safe messages."""

from __future__ import annotations


class AuthError(Exception):
    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class PermissionDenied(Exception):
    def __init__(self, message: str = "You do not have permission to do that.") -> None:
        super().__init__(message)
        self.code = "permission_denied"


class IngestionError(Exception):
    def __init__(self, message: str, code: str = "invalid_dataset") -> None:
        super().__init__(message)
        self.code = code


class StorageError(Exception):
    def __init__(self, message: str, code: str = "storage_error") -> None:
        super().__init__(message)
        self.code = code


class QualityError(Exception):
    def __init__(self, message: str, code: str = "invalid_rule") -> None:
        super().__init__(message)
        self.code = code


class CleaningError(Exception):
    def __init__(self, message: str, code: str = "cleaning_error") -> None:
        super().__init__(message)
        self.code = code


class AnalyticsError(Exception):
    def __init__(self, message: str, code: str = "analytics_error") -> None:
        super().__init__(message)
        self.code = code


class AnomalyError(Exception):
    def __init__(self, message: str, code: str = "anomaly_error") -> None:
        super().__init__(message)
        self.code = code


class PipelineError(Exception):
    def __init__(self, message: str, code: str = "pipeline_error") -> None:
        super().__init__(message)
        self.code = code


class AiError(Exception):
    def __init__(self, message: str, code: str = "ai_error") -> None:
        super().__init__(message)
        self.code = code


class ReportError(Exception):
    def __init__(self, message: str, code: str = "report_error") -> None:
        super().__init__(message)
        self.code = code
