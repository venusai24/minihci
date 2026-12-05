"""Reverse replication and planned failback: replicas.dest_site, dr_failbacks (D-041..D-043)

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("replicas", sa.Column("dest_site", sa.String, nullable=False, server_default="dr"))
    op.create_check_constraint("ck_replicas_dest_site", "replicas", "dest_site in ('dr','primary')")
    op.create_index("ix_replicas_vm_dest_status_time", "replicas", ["vm_id", "dest_site", "status", "snapshot_time"])
    op.create_table(
        "dr_failbacks",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("task_id", sa.Integer, sa.ForeignKey("tasks.id"), nullable=False),
        sa.Column("vm_id", sa.Integer, sa.ForeignKey("vms.id"), nullable=False),
        sa.Column("replica_id", sa.BigInteger, sa.ForeignKey("replicas.id")),
        sa.Column("from_host_id", sa.Integer, sa.ForeignKey("hosts.id"), nullable=False),
        sa.Column("to_host_id", sa.Integer, sa.ForeignKey("hosts.id"), nullable=False),
        sa.Column("from_disk_path", sa.String, nullable=False),
        sa.Column("disk_path", sa.String, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("paused_at", sa.DateTime(timezone=True)),
        sa.Column("running_at", sa.DateTime(timezone=True)),
        sa.Column("failback_ms", sa.Integer),
        sa.Column("final_sync_bytes", sa.BigInteger),
        sa.Column("data_loss_s", sa.REAL),
        sa.UniqueConstraint("task_id", name="uq_dr_failbacks_task_id"),
    )


def downgrade() -> None:
    op.drop_table("dr_failbacks")
    op.drop_index("ix_replicas_vm_dest_status_time", table_name="replicas")
    op.drop_constraint("ck_replicas_dest_site", "replicas", type_="check")
    op.drop_column("replicas", "dest_site")
