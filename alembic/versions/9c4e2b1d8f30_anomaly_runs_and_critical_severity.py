"""anomaly runs and critical severity

Revision ID: 9c4e2b1d8f30
Revises: 7b3c9e1a2d40
Create Date: 2026-11-27 10:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "9c4e2b1d8f30"
down_revision: Union[str, None] = "7b3c9e1a2d40"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE anomaly_severity ADD VALUE IF NOT EXISTS 'critical'")

    op.create_table(
        "anomaly_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=True),
        sa.Column("pipeline_run_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column(
            "status",
            postgresql.ENUM("pending", "running", "succeeded", "failed", "cancelled", name="run_status", create_type=False),
            nullable=False,
        ),
        sa.Column("config_json", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("summary_json", postgresql.JSONB(), nullable=True),
        sa.Column("anomaly_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], name=op.f("fk_anomaly_runs_created_by_users"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["dataset_id"], ["datasets.id"], name=op.f("fk_anomaly_runs_dataset_id_datasets"), ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["pipeline_run_id"], ["pipeline_runs.id"], name=op.f("fk_anomaly_runs_pipeline_run_id_pipeline_runs"), ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["version_id"], ["dataset_versions.id"], name=op.f("fk_anomaly_runs_version_id_dataset_versions"), ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_anomaly_runs")),
    )
    op.create_index(op.f("ix_anomaly_runs_dataset_id"), "anomaly_runs", ["dataset_id"], unique=False)

    op.add_column("anomalies", sa.Column("anomaly_run_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_anomalies_anomaly_run_id_anomaly_runs"),
        "anomalies",
        "anomaly_runs",
        ["anomaly_run_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(op.f("ix_anomalies_anomaly_run_id"), "anomalies", ["anomaly_run_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_anomalies_anomaly_run_id"), table_name="anomalies")
    op.drop_constraint(op.f("fk_anomalies_anomaly_run_id_anomaly_runs"), "anomalies", type_="foreignkey")
    op.drop_column("anomalies", "anomaly_run_id")
    op.drop_index(op.f("ix_anomaly_runs_dataset_id"), table_name="anomaly_runs")
    op.drop_table("anomaly_runs")
