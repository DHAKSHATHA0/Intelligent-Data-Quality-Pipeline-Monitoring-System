"""Configurable data cleaning operations, transformation pipeline, and serializers."""

from __future__ import annotations

from backend.cleaning.operations import (
    SUPPORTED_OPERATIONS,
    OperationSpec,
    apply_operation,
    is_risky_operation,
    validate_operations,
)
from backend.cleaning.pipeline import (
    CleaningExecutionError,
    CleaningExecutionResult,
    CleaningPipeline,
    CleaningPreviewResult,
    OperationReport,
)
from backend.cleaning.serializer import serialize_dataframe

__all__ = [
    "CleaningExecutionError",
    "CleaningExecutionResult",
    "CleaningPipeline",
    "CleaningPreviewResult",
    "OperationReport",
    "OperationSpec",
    "SUPPORTED_OPERATIONS",
    "apply_operation",
    "is_risky_operation",
    "serialize_dataframe",
    "validate_operations",
]
