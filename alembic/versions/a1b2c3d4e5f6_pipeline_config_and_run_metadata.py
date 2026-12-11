"""pipeline config and run metadata

Revision ID: a1b2c3d4e5f6
Revises: 9c4e2b1d8f30
Create Date: 2026-11-27 10:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, None] = "9c4e2b1d8f30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("pipelines", sa.Column("dataset_id", sa.Uuid(), nullable=True))
    op.add_column("pipelines", sa.Column("owner_id", sa.Uuid(), nullable=True))
    op.add_column(
        "pipelines",
        sa.Column("config_json", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
    )
    op.add_column(
        "pipelines",
        sa.Column("is_paused", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.create_foreign_key(
        op.f("fk_pipelines_dataset_id_datasets"),
        "pipelines",
        "datasets",
        ["dataset_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        op.f("fk_pipelines_owner_id_users"),
        "pipelines",
        "users",
        ["owner_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(op.f("ix_pipelines_dataset_id"), "pipelines", ["dataset_id"], unique=False)

    op.add_column("pipeline_runs", sa.Column("version_id", sa.Uuid(), nullable=True))
    op.add_column(
        "pipeline_runs",
        sa.Column("config_json", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
    )
    op.add_column("pipeline_runs", sa.Column("summary_json", postgresql.JSONB(), nullable=True))
    op.create_foreign_key(
        op.f("fk_pipeline_runs_version_id_dataset_versions"),
        "pipeline_runs",
        "dataset_versions",
        ["version_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("fk_pipeline_runs_version_id_dataset_versions"), "pipeline_runs", type_="foreignkey")
    op.drop_column("pipeline_runs", "summary_json")
    op.drop_column("pipeline_runs", "config_json")
    op.drop_column("pipeline_runs", "version_id")

    op.drop_index(op.f("ix_pipelines_dataset_id"), table_name="pipelines")
    op.drop_constraint(op.f("fk_pipelines_owner_id_users"), "pipelines", type_="foreignkey")
    op.drop_constraint(op.f("fk_pipelines_dataset_id_datasets"), "pipelines", type_="foreignkey")
    op.drop_column("pipelines", "is_paused")
    op.drop_column("pipelines", "config_json")
    op.drop_column("pipelines", "owner_id")
    op.drop_column("pipelines", "dataset_id")

