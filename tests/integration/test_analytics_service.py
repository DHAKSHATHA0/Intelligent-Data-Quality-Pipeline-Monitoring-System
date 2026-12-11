"""Integration tests for analytics persistence, safe PostgreSQL SQL execution, and Power BI views."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.analytics.kpi import ColumnMapping
from backend.database.models import AccessPermission, DatasetVersion, UserRole, VersionKind
from backend.ingestion.storage import LocalDatasetStorage, generate_storage_key
from backend.services.analytics_service import (
    compare_analytics_runs,
    execute_readonly_sql,
    get_analytics_run,
    list_analytics_runs,
    run_analytics,
)
from backend.services.auth_service import create_user
from backend.services.dataset_service import grant_dataset_access, upload_dataset
from backend.services.errors import AnalyticsError, PermissionDenied
from backend.services.profiling_service import run_profiling


def test_analytics_persistence_snapshot_reuse_and_powerbi_views(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="ana-owner@example.com",
        username="anaowner",
        full_name="Analytics Owner",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    storage = LocalDatasetStorage(tmp_path)

    raw = (
        b"order_id,customer_id,category,revenue,order_date\n"
        b"O1,C1,Electronics,100.0,2026-01-10\n"
        b"O2,C1,Home,50.0,2026-02-10\n"
    )
    ds = upload_dataset(db, owner, filename="sales.csv", data=raw, storage=storage)
    run_profiling(db, owner, ds.id, storage=storage)

    mapping = ColumnMapping(
        revenue_col="revenue",
        order_id_col="order_id",
        customer_id_col="customer_id",
        category_col="category",
        date_col="order_date",
    )
    run1 = run_analytics(db, owner, ds.id, mapping=mapping, storage=storage)
    assert run1.metrics["eda"]["reused_profiling_snapshot"] is True
    assert run1.metrics["kpis"]["kpis"]["total_revenue"]["value"] == 150.0
    assert storage.get_bytes(ds.storage_key) == raw

    # Add v2 with higher revenue and compare runs
    v2_key = generate_storage_key(ds.id, 2, "sales.csv", prefix="processed")
    storage.put_bytes(
        v2_key,
        b"order_id,customer_id,category,revenue,order_date\nO1,C1,Electronics,100.0,2026-01-10\nO2,C1,Home,200.0,2026-02-10\n",
    )
    v2 = DatasetVersion(
        dataset_id=ds.id,
        version_number=2,
        kind=VersionKind.CLEANED,
        storage_key=v2_key,
        row_count=2,
        column_count=5,
        created_by=owner.id,
    )
    db.add(v2)
    db.commit()

    run2 = run_analytics(db, owner, ds.id, version_id=v2.id, mapping=mapping, storage=storage)
    runs = list_analytics_runs(db, owner, ds.id)
    assert len(runs) == 2
    assert get_analytics_run(db, owner, ds.id, run2.summary.id).summary.version_number == 2

    cmp_data = compare_analytics_runs(db, owner, ds.id, run1.summary.id, run2.summary.id)
    rev_delta = next(item for item in cmp_data["kpi_deltas"] if item["kpi"] == "Total revenue")
    assert rev_delta["delta"] == 150.0

    # Verify Power BI PostgreSQL views return real rows
    pbi_rows = db.execute(
        text("SELECT dataset_name, version_number FROM pbi_dataset_overview WHERE dataset_id = :did ORDER BY version_number"),
        {"did": ds.id},
    ).fetchall()
    assert len(pbi_rows) == 2
    kpi_view_rows = db.execute(
        text("SELECT metric_key FROM pbi_analytics_kpis WHERE analytics_run_id = :rid"),
        {"rid": run2.summary.id},
    ).fetchall()
    assert len(kpi_view_rows) >= 3


def test_safe_readonly_sql_execution_timeout_limits_and_authorization(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="sql-owner@example.com",
        username="sqlowner",
        full_name="SQL Owner",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    reader = create_user(
        db,
        email="sql-reader@example.com",
        username="sqlreader",
        full_name="SQL Reader",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    stranger = create_user(
        db,
        email="sql-stranger@example.com",
        username="sqlstranger",
        full_name="SQL Stranger",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    storage = LocalDatasetStorage(tmp_path)

    rows_csv = ["id,category,amount"] + [f"{i},Cat{i % 3},{i * 10}" for i in range(1, 51)]
    ds = upload_dataset(db, owner, filename="metrics.csv", data="\n".join(rows_csv).encode("utf-8"), storage=storage)

    # Parameterized SELECT + row limit clamping
    res = execute_readonly_sql(
        db,
        owner,
        ds.id,
        "SELECT category, SUM(amount) AS total_amt FROM dataset WHERE amount >= :min_amt GROUP BY category ORDER BY total_amt DESC",
        params={"min_amt": 100},
        row_limit=2,
        storage=storage,
    )
    assert res.applied_limit == 2
    assert res.row_count == 2

    # Statement timeout enforced by PostgreSQL on heavy cross-join
    with pytest.raises(AnalyticsError) as timeout_exc:
        execute_readonly_sql(
            db,
            owner,
            ds.id,
            "SELECT COUNT(*) AS c FROM dataset a CROSS JOIN dataset b CROSS JOIN dataset c CROSS JOIN dataset d",
            timeout_ms=2,
            storage=storage,
        )
    assert timeout_exc.value.code == "query_timeout"

    # Unauthorized stranger cannot query or run analytics
    with pytest.raises(PermissionDenied):
        execute_readonly_sql(db, stranger, ds.id, "SELECT * FROM dataset", storage=storage)
    with pytest.raises(PermissionDenied):
        run_analytics(db, stranger, ds.id, storage=storage)

    # Read grant allows read-only SQL
    grant_dataset_access(db, owner, ds.id, target_user_id=reader.id, permission=AccessPermission.READ)
    reader_res = execute_readonly_sql(db, reader, ds.id, "SELECT COUNT(*) AS cnt FROM dataset", storage=storage)
    assert reader_res.rows[0]["cnt"] == 50
