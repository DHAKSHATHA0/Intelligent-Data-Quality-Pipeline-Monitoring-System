"""Application service for validation rules, execution, persistence, and history comparison."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models import (
    CheckStatus,
    Dataset,
    DatasetColumn,
    DatasetVersion,
    QualityDimension,
    RuleSeverity,
    RunStatus,
    StorageBackend,
    ValidationResult,
    ValidationRule,
    ValidationRun,
)
from backend.ingestion.readers import load_dataframe_from_bytes
from backend.ingestion.storage import DatasetStorage, resolve_storage_backend
from backend.quality.comparison import compare_validation_runs
from backend.quality.engine import DataQualityEngine
from backend.quality.rules import RuleSpec, validate_rule_definition
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset, user_can_write_dataset
from backend.services.errors import PermissionDenied, QualityError, StorageError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ValidationRuleInfo:
    id: uuid.UUID
    dataset_id: uuid.UUID | None
    owner_id: uuid.UUID
    name: str
    dimension: QualityDimension
    rule_type: str
    column_name: str | None
    config_json: dict[str, Any]
    severity: RuleSeverity
    weight: float
    enabled: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ValidationResultInfo:
    id: uuid.UUID
    rule_id: uuid.UUID | None
    rule_name: str
    dimension: QualityDimension
    severity: RuleSeverity
    weight: float
    status: CheckStatus
    failed_row_count: int
    details_json: dict[str, Any]


@dataclass(frozen=True)
class ValidationRunSummary:
    id: uuid.UUID
    dataset_id: uuid.UUID
    version_id: uuid.UUID
    version_number: int
    pipeline_run_id: uuid.UUID | None
    status: RunStatus
    quality_score: float | None
    has_critical_failure: bool
    passed_count: int
    failed_count: int
    warning_count: int
    skipped_count: int
    unavailable_count: int
    summary_json: dict[str, Any]
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class ValidationRunDetail:
    summary: ValidationRunSummary
    results: tuple[ValidationResultInfo, ...]


@dataclass(frozen=True)
class ValidationComparisonResult:
    baseline: ValidationRunSummary
    current: ValidationRunSummary
    comparison: dict[str, Any]


def list_validation_rules(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
) -> list[ValidationRuleInfo]:
    """List validation rules configured for `dataset_id` (read permission required)."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    rows = session.scalars(
        select(ValidationRule)
        .where(ValidationRule.dataset_id == dataset_id)
        .order_by(ValidationRule.created_at.asc(), ValidationRule.name.asc())
    ).all()
    return [_to_rule_info(r) for r in rows]


def create_validation_rule(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    name: str,
    dimension: QualityDimension,
    rule_type: str,
    column_name: str | None = None,
    config: dict[str, Any] | None = None,
    severity: RuleSeverity = RuleSeverity.CRITICAL,
    weight: float = 10.0,
    enabled: bool = True,
) -> ValidationRuleInfo:
    """Create and persist a validation rule for `dataset_id` (write permission required)."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission.")

    clean_col = column_name.strip() if column_name and column_name.strip() else None
    clean_cfg = validate_rule_definition(
        name=name,
        dimension=dimension,
        rule_type=rule_type,
        column_name=clean_col,
        config=config,
        weight=float(weight),
    )
    rule = ValidationRule(
        dataset_id=dataset_id,
        owner_id=actor.id,
        name=" ".join(name.split()),
        dimension=dimension,
        rule_type=rule_type,
        column_name=clean_col,
        config_json=clean_cfg,
        severity=severity,
        weight=float(weight),
        enabled=bool(enabled),
    )
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return _to_rule_info(rule)


def update_validation_rule(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    rule_id: uuid.UUID,
    *,
    name: str | None = None,
    severity: RuleSeverity | None = None,
    weight: float | None = None,
    enabled: bool | None = None,
    config: dict[str, Any] | None = None,
) -> ValidationRuleInfo:
    """Update an existing validation rule for `dataset_id` (write permission required)."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission.")

    rule = session.scalar(
        select(ValidationRule).where(
            ValidationRule.id == rule_id,
            ValidationRule.dataset_id == dataset_id,
        )
    )
    if rule is None:
        raise QualityError("Validation rule was not found for this dataset.", "rule_not_found")

    new_name = " ".join(name.split()) if name is not None else rule.name
    new_weight = float(weight) if weight is not None else float(rule.weight)
    new_cfg = config if config is not None else dict(rule.config_json or {})
    validated_cfg = validate_rule_definition(
        name=new_name,
        dimension=rule.dimension,
        rule_type=rule.rule_type,
        column_name=rule.column_name,
        config=new_cfg,
        weight=new_weight,
    )
    rule.name = new_name
    rule.weight = new_weight
    rule.config_json = validated_cfg
    if severity is not None:
        rule.severity = severity
    if enabled is not None:
        rule.enabled = bool(enabled)

    session.commit()
    session.refresh(rule)
    return _to_rule_info(rule)


def delete_validation_rule(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    rule_id: uuid.UUID,
) -> None:
    """Delete a validation rule for `dataset_id` (write permission required)."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission.")

    rule = session.scalar(
        select(ValidationRule).where(
            ValidationRule.id == rule_id,
            ValidationRule.dataset_id == dataset_id,
        )
    )
    if rule is None:
        raise QualityError("Validation rule was not found for this dataset.", "rule_not_found")

    session.delete(rule)
    session.commit()


def generate_starter_rules(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
) -> list[ValidationRuleInfo]:
    """Create starter rules from registered schema columns without duplicating existing names."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission.")

    latest_version = _resolve_version(session, dataset_id, version_id=None)
    columns = session.scalars(
        select(DatasetColumn)
        .where(DatasetColumn.version_id == latest_version.id)
        .order_by(DatasetColumn.position.asc())
    ).all()

    existing_names = {
        r.name
        for r in session.scalars(select(ValidationRule).where(ValidationRule.dataset_id == dataset_id)).all()
    }

    candidates: list[dict[str, Any]] = [
        {
            "name": "Dataset must have at least 1 row",
            "dimension": QualityDimension.COMPLETENESS,
            "rule_type": "min_row_count",
            "column_name": None,
            "config_json": {"min_rows": 1},
            "severity": RuleSeverity.CRITICAL,
            "weight": 15.0,
        },
        {
            "name": "No duplicate rows",
            "dimension": QualityDimension.UNIQUENESS,
            "rule_type": "no_duplicate_rows",
            "column_name": None,
            "config_json": {},
            "severity": RuleSeverity.WARNING,
            "weight": 10.0,
        },
    ]

    for col in columns:
        candidates.append(
            {
                "name": f"Required column '{col.name}' exists",
                "dimension": QualityDimension.COMPLETENESS,
                "rule_type": "column_exists",
                "column_name": col.name,
                "config_json": {},
                "severity": RuleSeverity.CRITICAL,
                "weight": 10.0,
            }
        )
        lowered = col.name.lower()
        if lowered in {"id", "order_id", "customer_id", "user_id"}:
            candidates.append(
                {
                    "name": f"'{col.name}' must not be null",
                    "dimension": QualityDimension.COMPLETENESS,
                    "rule_type": "not_null",
                    "column_name": col.name,
                    "config_json": {"max_null_pct": 0.0},
                    "severity": RuleSeverity.CRITICAL,
                    "weight": 15.0,
                }
            )
            candidates.append(
                {
                    "name": f"'{col.name}' must be unique",
                    "dimension": QualityDimension.UNIQUENESS,
                    "rule_type": "unique_column",
                    "column_name": col.name,
                    "config_json": {"allow_nulls": False},
                    "severity": RuleSeverity.CRITICAL,
                    "weight": 15.0,
                }
            )
        elif "email" in lowered:
            candidates.append(
                {
                    "name": f"'{col.name}' valid email format",
                    "dimension": QualityDimension.VALIDITY,
                    "rule_type": "regex_match",
                    "column_name": col.name,
                    "config_json": {"pattern": r"^[^@\s]+@[^@\s]+\.[^@\s]+$"},
                    "severity": RuleSeverity.WARNING,
                    "weight": 10.0,
                }
            )
        elif any(tok in lowered for tok in ("price", "amount", "revenue", "qty", "quantity", "total")):
            if col.inferred_type in {"integer", "float"}:
                candidates.append(
                    {
                        "name": f"'{col.name}' must be positive",
                        "dimension": QualityDimension.VALIDITY,
                        "rule_type": "positive_values",
                        "column_name": col.name,
                        "config_json": {"allow_zero": False},
                        "severity": RuleSeverity.WARNING,
                        "weight": 10.0,
                    }
                )
        elif col.inferred_type == "datetime":
            candidates.append(
                {
                    "name": f"'{col.name}' valid date format",
                    "dimension": QualityDimension.VALIDITY,
                    "rule_type": "date_format",
                    "column_name": col.name,
                    "config_json": {},
                    "severity": RuleSeverity.WARNING,
                    "weight": 10.0,
                }
            )

    created: list[ValidationRule] = []
    for item in candidates:
        if item["name"] in existing_names:
            continue
        rule = ValidationRule(
            dataset_id=dataset_id,
            owner_id=actor.id,
            name=item["name"],
            dimension=item["dimension"],
            rule_type=item["rule_type"],
            column_name=item["column_name"],
            config_json=item["config_json"],
            severity=item["severity"],
            weight=item["weight"],
            enabled=True,
        )
        session.add(rule)
        created.append(rule)

    if created:
        session.commit()
        for r in created:
            session.refresh(r)

    return list_validation_rules(session, actor, dataset_id)


def run_validation(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None = None,
    pipeline_run_id: uuid.UUID | None = None,
    engine_mode: str = "auto",
    storage: DatasetStorage | None = None,
    reference_time: datetime | None = None,
) -> ValidationRunDetail:
    """Validate a dataset version against configured rules and persist results."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission to validate it.")

    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have write permission to validate it.")

    version = _resolve_version(session, dataset.id, version_id=version_id)
    active_storage = _resolve_storage(dataset, storage)
    raw_bytes = active_storage.get_bytes(version.storage_key)
    config = version.config_json or {}
    df, _read_cfg = load_dataframe_from_bytes(
        dataset.file_format,
        raw_bytes,
        sheet_name=config.get("selected_sheet"),
        encoding=config.get("encoding"),
    )

    rule_rows = session.scalars(
        select(ValidationRule)
        .where(ValidationRule.dataset_id == dataset.id)
        .order_by(ValidationRule.created_at.asc(), ValidationRule.name.asc())
    ).all()

    specs = [
        RuleSpec(
            id=r.id,
            name=r.name,
            dimension=r.dimension,
            rule_type=r.rule_type,
            column_name=r.column_name,
            config=dict(r.config_json or {}),
            severity=r.severity,
            weight=float(r.weight),
            enabled=bool(r.enabled),
        )
        for r in rule_rows
    ]

    started_at = datetime.now(timezone.utc)
    outcomes, score_summary = DataQualityEngine().evaluate(
        df,
        specs,
        engine_mode=engine_mode,
        reference_time=reference_time,
    )
    finished_at = datetime.now(timezone.utc)

    summary_payload = {
        "quality_score": score_summary.quality_score,
        "has_critical_failure": score_summary.has_critical_failure,
        "engine_mode": engine_mode,
        "dimension_scores": score_summary.dimension_scores,
        "explainable_breakdown": score_summary.explainable_breakdown,
    }

    run = ValidationRun(
        dataset_id=dataset.id,
        version_id=version.id,
        pipeline_run_id=pipeline_run_id,
        created_by=actor.id,
        status=RunStatus.SUCCEEDED,
        quality_score=score_summary.quality_score,
        has_critical_failure=score_summary.has_critical_failure,
        passed_count=score_summary.passed_count,
        failed_count=score_summary.failed_count,
        warning_count=score_summary.warning_count,
        skipped_count=score_summary.skipped_count,
        unavailable_count=score_summary.unavailable_count,
        summary_json=summary_payload,
        started_at=started_at,
        finished_at=finished_at,
    )
    session.add(run)
    session.flush()

    result_rows: list[ValidationResult] = []
    for outcome in outcomes:
        res = ValidationResult(
            run_id=run.id,
            rule_id=outcome.rule_id,
            rule_name=outcome.rule_name,
            dimension=outcome.dimension,
            severity=outcome.severity,
            weight=outcome.weight,
            status=outcome.status,
            failed_row_count=outcome.failed_row_count,
            details_json=outcome.details,
        )
        session.add(res)
        result_rows.append(res)

    session.commit()
    session.refresh(run)
    for res in result_rows:
        session.refresh(res)

    logger.info(
        "dataset_validated dataset_id=%s run_id=%s score=%s critical=%s",
        dataset.id,
        run.id,
        run.quality_score,
        run.has_critical_failure,
    )
    return ValidationRunDetail(
        summary=_to_run_summary(run, version.version_number),
        results=tuple(_to_result_info(r) for r in result_rows),
    )


def list_validation_runs(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    limit: int = 50,
) -> list[ValidationRunSummary]:
    """List validation runs for `dataset_id` newest first (read permission required)."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    clamped = max(1, min(limit, 200))
    rows = session.execute(
        select(ValidationRun, DatasetVersion.version_number)
        .join(DatasetVersion, DatasetVersion.id == ValidationRun.version_id)
        .where(ValidationRun.dataset_id == dataset_id)
        .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .limit(clamped)
    ).all()
    return [_to_run_summary(run, ver_num) for run, ver_num in rows]


def get_validation_run(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    run_id: uuid.UUID,
) -> ValidationRunDetail:
    """Retrieve one validation run and its rule results (read permission required)."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    row = session.execute(
        select(ValidationRun, DatasetVersion.version_number)
        .join(DatasetVersion, DatasetVersion.id == ValidationRun.version_id)
        .where(ValidationRun.id == run_id, ValidationRun.dataset_id == dataset_id)
    ).one_or_none()
    if row is None:
        raise QualityError("Validation run was not found for this dataset.", "run_not_found")
    run, ver_num = row

    result_rows = session.scalars(
        select(ValidationResult)
        .where(ValidationResult.run_id == run.id)
        .order_by(ValidationResult.created_at.asc(), ValidationResult.rule_name.asc())
    ).all()
    return ValidationRunDetail(
        summary=_to_run_summary(run, ver_num),
        results=tuple(_to_result_info(r) for r in result_rows),
    )


def compare_validation_history(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    baseline_run_id: uuid.UUID,
    current_run_id: uuid.UUID,
) -> ValidationComparisonResult:
    """Compare baseline and current validation runs (read permission required)."""
    baseline = get_validation_run(session, actor, dataset_id, baseline_run_id)
    current = get_validation_run(session, actor, dataset_id, current_run_id)
    diff = compare_validation_runs(
        baseline.summary.summary_json,
        [
            {"rule_name": r.rule_name, "status": r.status.value, "failed_row_count": r.failed_row_count}
            for r in baseline.results
        ],
        current.summary.summary_json,
        [
            {"rule_name": r.rule_name, "status": r.status.value, "failed_row_count": r.failed_row_count}
            for r in current.results
        ],
    )
    return ValidationComparisonResult(
        baseline=baseline.summary,
        current=current.summary,
        comparison=diff,
    )


def _resolve_version(
    session: Session,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None,
) -> DatasetVersion:
    if version_id is not None:
        version = session.scalar(
            select(DatasetVersion).where(
                DatasetVersion.id == version_id,
                DatasetVersion.dataset_id == dataset_id,
            )
        )
    else:
        version = session.scalar(
            select(DatasetVersion)
            .where(DatasetVersion.dataset_id == dataset_id)
            .order_by(DatasetVersion.version_number.desc())
        )
    if version is None:
        raise StorageError("Dataset version record was not found.", "version_not_found")
    return version


def _resolve_storage(dataset: Dataset, override: DatasetStorage | None) -> DatasetStorage:
    return resolve_storage_backend(dataset.storage_backend, override=override)


def _to_rule_info(rule: ValidationRule) -> ValidationRuleInfo:
    return ValidationRuleInfo(
        id=rule.id,
        dataset_id=rule.dataset_id,
        owner_id=rule.owner_id,
        name=rule.name,
        dimension=rule.dimension,
        rule_type=rule.rule_type,
        column_name=rule.column_name,
        config_json=dict(rule.config_json or {}),
        severity=rule.severity,
        weight=float(rule.weight),
        enabled=bool(rule.enabled),
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def _to_result_info(res: ValidationResult) -> ValidationResultInfo:
    return ValidationResultInfo(
        id=res.id,
        rule_id=res.rule_id,
        rule_name=res.rule_name,
        dimension=res.dimension,
        severity=res.severity,
        weight=float(res.weight),
        status=res.status,
        failed_row_count=int(res.failed_row_count),
        details_json=dict(res.details_json or {}),
    )


def _to_run_summary(run: ValidationRun, version_number: int) -> ValidationRunSummary:
    return ValidationRunSummary(
        id=run.id,
        dataset_id=run.dataset_id,
        version_id=run.version_id,
        version_number=version_number,
        pipeline_run_id=run.pipeline_run_id,
        status=run.status,
        quality_score=float(run.quality_score) if run.quality_score is not None else None,
        has_critical_failure=bool(run.has_critical_failure),
        passed_count=int(run.passed_count),
        failed_count=int(run.failed_count),
        warning_count=int(run.warning_count),
        skipped_count=int(run.skipped_count),
        unavailable_count=int(run.unavailable_count),
        summary_json=dict(run.summary_json or {}),
        started_at=run.started_at,
        finished_at=run.finished_at,
        created_at=run.created_at,
    )
