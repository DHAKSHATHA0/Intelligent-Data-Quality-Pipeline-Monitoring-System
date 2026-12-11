"""reports table

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-11-27 19:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "b2c3d4e5f6a7"
down_revision: Union[str, None] = "a1b2c3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    report_type_enum = postgresql.ENUM(
        "dataset_profiling",
        "data_quality",
        "data_cleaning",
        "business_analytics",
        "anomaly_detection",
        "pipeline_execution",
        "comprehensive_dataset",
        name="report_type",
        create_type=False,
    )
    report_status_enum = postgresql.ENUM(
        "generating",
        "ready",
        "failed",
        "expired",
        name="report_status",
        create_type=False,
    )
    report_format_enum = postgresql.ENUM(
        "pdf",
        "csv",
        name="report_format",
        create_type=False,
    )
    storage_backend_enum = postgresql.ENUM(
        "local",
        "s3",
        name="storage_backend",
        create_type=False,
    )

    bind = op.get_bind()
    report_type_enum.create(bind, checkfirst=True)
    report_status_enum.create(bind, checkfirst=True)
    report_format_enum.create(bind, checkfirst=True)

    op.create_table(
        "reports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=True),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("report_type", report_type_enum, nullable=False),
        sa.Column("status", report_status_enum, nullable=False),
        sa.Column("export_format", report_format_enum, nullable=False),
        sa.Column("storage_backend", storage_backend_enum, nullable=False),
        sa.Column("storage_key", sa.String(length=512), nullable=False),
        sa.Column(
            "source_refs_json",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("summary_json", postgresql.JSONB(), nullable=True),
        sa.Column("file_size_bytes", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("file_size_bytes >= 0", name=op.f("ck_reports_report_file_size_nonnegative")),
        sa.ForeignKeyConstraint(
            ["dataset_id"], ["datasets.id"], name=op.f("fk_reports_dataset_id_datasets"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name=op.f("fk_reports_owner_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reports")),
    )
    op.create_index(op.f("ix_reports_owner_id"), "reports", ["owner_id"], unique=False)
    op.create_index(op.f("ix_reports_dataset_id"), "reports", ["dataset_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_reports_dataset_id"), table_name="reports")
    op.drop_index(op.f("ix_reports_owner_id"), table_name="reports")
    op.drop_table("reports")

    bind = op.get_bind()
    postgresql.ENUM(name="report_format").drop(bind, checkfirst=True)
    postgresql.ENUM(name="report_status").drop(bind, checkfirst=True)
    postgresql.ENUM(name="report_type").drop(bind, checkfirst=True)
