"""powerbi reporting views

Revision ID: 7b3c9e1a2d40
Revises: 4f5ed1b779f5
Create Date: 2026-11-27 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

revision: str = "7b3c9e1a2d40"
down_revision: Union[str, None] = "4f5ed1b779f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE VIEW pbi_dataset_overview AS
        SELECT
            d.id AS dataset_id,
            d.name AS dataset_name,
            d.original_filename,
            d.file_format::text AS file_format,
            d.file_size_bytes,
            d.status::text AS dataset_status,
            u.username AS owner_username,
            dv.version_number,
            dv.kind::text AS version_kind,
            dv.row_count,
            dv.column_count,
            d.created_at AS uploaded_at
        FROM datasets d
        JOIN users u ON u.id = d.owner_id
        LEFT JOIN dataset_versions dv ON dv.dataset_id = d.id;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE VIEW pbi_validation_summary AS
        SELECT
            vr.id AS validation_run_id,
            vr.dataset_id,
            d.name AS dataset_name,
            dv.version_number,
            vr.status::text AS run_status,
            vr.quality_score,
            vr.has_critical_failure,
            vr.passed_count,
            vr.failed_count,
            vr.warning_count,
            vr.skipped_count,
            vr.unavailable_count,
            vr.created_at AS validated_at
        FROM validation_runs vr
        JOIN datasets d ON d.id = vr.dataset_id
        JOIN dataset_versions dv ON dv.id = vr.version_id;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE VIEW pbi_analytics_kpis AS
        SELECT
            ar.id AS analytics_run_id,
            ar.dataset_id,
            d.name AS dataset_name,
            dv.version_number,
            ar.status::text AS run_status,
            res.metric_key,
            res.metric_json,
            ar.finished_at
        FROM analytics_runs ar
        JOIN datasets d ON d.id = ar.dataset_id
        JOIN dataset_versions dv ON dv.id = ar.version_id
        JOIN analytics_results res ON res.run_id = ar.id;
        """
    )


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS pbi_analytics_kpis;")
    op.execute("DROP VIEW IF EXISTS pbi_validation_summary;")
    op.execute("DROP VIEW IF EXISTS pbi_dataset_overview;")
