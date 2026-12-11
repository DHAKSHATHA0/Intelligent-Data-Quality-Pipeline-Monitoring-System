"""Integration tests for Data Quality persistence, history comparison, and RBAC."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models import (
    AccessPermission,
    DatasetVersion,
    QualityDimension,
    RuleSeverity,
    UserRole,
    ValidationResult,
    ValidationRun,
    VersionKind,
)
from backend.ingestion.storage import LocalDatasetStorage, generate_storage_key
from backend.services.auth_service import create_user
from backend.services.dataset_service import grant_dataset_access, upload_dataset
from backend.services.errors import PermissionDenied
from backend.services.quality_service import (
    compare_validation_history,
    create_validation_rule,
    delete_validation_rule,
    generate_starter_rules,
    get_validation_run,
    list_validation_rules,
    list_validation_runs,
    run_validation,
    update_validation_rule,
)


def test_validation_rules_persistence_history_and_comparison(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="dq-owner@example.com",
        username="dqowner",
        full_name="DQ Owner",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)

    raw_v1 = b"order_id,email,price\n1,alice@example.com,25.0\n2,bad-email,-5.0\n"
    ds = upload_dataset(db, owner, filename="orders.csv", data=raw_v1, storage=storage)

    rules = generate_starter_rules(db, owner, ds.id)
    assert len(rules) >= 4

    custom_rule = create_validation_rule(
        db,
        owner,
        ds.id,
        name="Price max 1000",
        dimension=QualityDimension.VALIDITY,
        rule_type="numeric_range",
        column_name="price",
        config={"min_value": 0.01, "max_value": 1000.0},
        severity=RuleSeverity.CRITICAL,
        weight=20.0,
    )

    run1 = run_validation(db, owner, ds.id, storage=storage)
    assert run1.summary.quality_score is not None
    assert run1.summary.has_critical_failure is True
    assert run1.summary.failed_count >= 1
    assert storage.get_bytes(ds.storage_key) == raw_v1

    # Verify DB rows persisted
    assert db.scalar(select(ValidationRun).where(ValidationRun.id == run1.summary.id)) is not None
    persisted_results = db.scalars(select(ValidationResult).where(ValidationResult.run_id == run1.summary.id)).all()
    assert len(persisted_results) == len(rules) + 1

    # Add a clean v2 version and re-run validation
    v2_key = generate_storage_key(ds.id, 2, "orders.csv", prefix="processed")
    storage.put_bytes(v2_key, b"order_id,email,price\n1,alice@example.com,25.0\n2,bob@example.com,15.0\n")
    v2 = DatasetVersion(
        dataset_id=ds.id,
        version_number=2,
        kind=VersionKind.CLEANED,
        storage_key=v2_key,
        row_count=2,
        column_count=3,
        created_by=owner.id,
    )
    db.add(v2)
    db.commit()

    run2 = run_validation(db, owner, ds.id, version_id=v2.id, storage=storage)
    assert run2.summary.quality_score == 100.0
    assert run2.summary.has_critical_failure is False

    cmp_res = compare_validation_history(db, owner, ds.id, run1.summary.id, run2.summary.id)
    assert cmp_res.comparison["quality_score_delta"] > 0
    assert len(cmp_res.comparison["resolved_failures"]) >= 1

    # Update & delete rule
    updated = update_validation_rule(db, owner, ds.id, custom_rule.id, enabled=False, severity=RuleSeverity.WARNING)
    assert updated.enabled is False
    assert updated.severity == RuleSeverity.WARNING
    delete_validation_rule(db, owner, ds.id, custom_rule.id)


def test_quality_authorization_blocks_unauthorized_rule_and_failed_row_access(db: Session, tmp_path) -> None:
    admin = create_user(
        db,
        email="dq-admin@example.com",
        username="dqadmin",
        full_name="DQ Admin",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    owner = create_user(
        db,
        email="dq-user@example.com",
        username="dquser",
        full_name="DQ User",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    reader = create_user(
        db,
        email="dq-reader@example.com",
        username="dqreader",
        full_name="DQ Reader",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    stranger = create_user(
        db,
        email="dq-stranger@example.com",
        username="dqstranger",
        full_name="DQ Stranger",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)

    ds = upload_dataset(db, owner, filename="secret.csv", data=b"id,email\n1,bad\n", storage=storage)
    generate_starter_rules(db, owner, ds.id)
    run = run_validation(db, owner, ds.id, storage=storage)

    # Stranger blocked from rules, validation execution, and failed-row samples
    with pytest.raises(PermissionDenied):
        list_validation_rules(db, stranger, ds.id)
    with pytest.raises(PermissionDenied):
        list_validation_runs(db, stranger, ds.id)
    with pytest.raises(PermissionDenied):
        get_validation_run(db, stranger, ds.id, run.summary.id)
    with pytest.raises(PermissionDenied):
        run_validation(db, stranger, ds.id, storage=storage)

    # Read grant allows reading reports and failed-row samples, but blocks editing rules or running validation
    grant_dataset_access(db, owner, ds.id, target_user_id=reader.id, permission=AccessPermission.READ)
    assert len(list_validation_rules(db, reader, ds.id)) >= 1
    assert get_validation_run(db, reader, ds.id, run.summary.id).summary.id == run.summary.id
    with pytest.raises(PermissionDenied):
        run_validation(db, reader, ds.id, storage=storage)
    with pytest.raises(PermissionDenied):
        create_validation_rule(
            db,
            reader,
            ds.id,
            name="Reader rule",
            dimension=QualityDimension.COMPLETENESS,
            rule_type="min_row_count",
            config={"min_rows": 1},
        )

    # Admin can validate any dataset
    admin_run = run_validation(db, admin, ds.id, storage=storage)
    assert admin_run.summary.dataset_id == ds.id
