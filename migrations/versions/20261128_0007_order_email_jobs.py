"""Create a transactional outbox for new order email deliveries."""

from alembic import op
import sqlalchemy as sa

revision = "20261128_0007"
down_revision = "20260930_0006"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "order_email_jobs",
        sa.Column("id", sa.Integer(), sa.ForeignKey("orders.internal_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease", sa.String(64), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.CheckConstraint("state IN ('pending','preparing','sending','accepted','failed','review')",
                           name="ck_order_email_jobs_state"),
    )
    op.create_index("ix_order_email_jobs_state_available", "order_email_jobs", ["state", "available_at"])


def downgrade():
    op.drop_table("order_email_jobs")
