"""Power fencing: hosts.power_uri/power_id, host_fences, ha_restarts.fenced_at (D-038..D-040)

Revision ID: 0013
Revises: 0012
"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("hosts", sa.Column("power_uri", sa.String))
    op.add_column("hosts", sa.Column("power_id", sa.String))
    op.create_check_constraint("ck_hosts_power_both", "hosts", "(power_uri IS NULL) = (power_id IS NULL)")
    op.create_index(
        "uq_hosts_power",
        "hosts",
        ["power_uri", "power_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'removed' AND power_uri IS NOT NULL"),
    )

    op.create_table(
        "host_fences",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("task_id", sa.Integer, sa.ForeignKey("tasks.id"), nullable=False),
        sa.Column("host_id", sa.Integer, sa.ForeignKey("hosts.id"), nullable=False),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("method", sa.String, nullable=False),
        sa.Column("status", sa.String, nullable=False, server_default="running"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("fenced_at", sa.DateTime(timezone=True)),
        sa.Column("fence_ms", sa.Integer),
        sa.Column("error", sa.Text),
        sa.UniqueConstraint("task_id", name="uq_host_fences_task_id"),
        sa.CheckConstraint("method in ('power','manual')", name="ck_host_fences_method"),
        sa.CheckConstraint("status in ('running','succeeded','failed')", name="ck_host_fences_status"),
    )
    op.create_index(
        "uq_host_fences_success",
        "host_fences",
        ["host_id", "failed_at"],
        unique=True,
        postgresql_where=sa.text("status = 'succeeded'"),
    )

    op.add_column("ha_restarts", sa.Column("fenced_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("ha_restarts", "fenced_at")
    op.drop_index("uq_host_fences_success", table_name="host_fences")
    op.drop_table("host_fences")
    op.drop_index("uq_hosts_power", table_name="hosts")
    op.drop_constraint("ck_hosts_power_both", "hosts", type_="check")
    op.drop_column("hosts", "power_id")
    op.drop_column("hosts", "power_uri")
