"""Hosted GitHub App: installations, repositories, job queue, deliveries, package watch.

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "app_installation",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("account_login", sa.String(255), nullable=False, server_default=""),
        sa.Column("account_type", sa.String(32), nullable=False, server_default=""),
        sa.Column("suspended", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("removed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("monthly_budget_usd", sa.Float(), nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "app_repo",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "installation_id",
            sa.Integer(),
            sa.ForeignKey("app_installation.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("full_name", sa.String(255), nullable=False),
        sa.Column("providers", sa.Text(), nullable=False, server_default=""),
        sa.Column("packages", sa.Text(), nullable=False, server_default=""),
        sa.Column("last_run_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("full_name", name="uq_app_repo_full_name"),
    )
    op.create_table(
        "job",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("installation_id", sa.Integer(), nullable=False, index=True),
        sa.Column("repo_full_name", sa.String(255), nullable=False),
        sa.Column("trigger", sa.String(32), nullable=False, server_default=""),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("dedupe_key", sa.String(255), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("run_after", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("worker_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("prs_opened", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", _TS, nullable=True),
        sa.Column("finished_at", _TS, nullable=True),
    )
    op.create_index("ix_job_status_run_after", "job", ["status", "run_after"])
    op.create_index("ix_job_dedupe_key", "job", ["dedupe_key"])
    op.create_table(
        "webhook_delivery",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("received_at", _TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "package_watch",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("ecosystem", sa.String(32), nullable=False),
        sa.Column("package", sa.String(255), nullable=False),
        sa.Column("latest_version", sa.String(64), nullable=False, server_default=""),
        sa.Column("checked_at", _TS, nullable=True),
        sa.UniqueConstraint("ecosystem", "package", name="uq_package_watch"),
    )


def downgrade() -> None:
    op.drop_table("package_watch")
    op.drop_table("webhook_delivery")
    op.drop_index("ix_job_dedupe_key", table_name="job")
    op.drop_index("ix_job_status_run_after", table_name="job")
    op.drop_table("job")
    op.drop_table("app_repo")
    op.drop_table("app_installation")
