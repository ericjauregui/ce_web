"""Deduplicate queued page response counters."""

from alembic import op
import sqlalchemy as sa


revision = "20261202_0008"
down_revision = "20261128_0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "site_request_status_receipts",
        sa.Column("event_id", sa.String(36), primary_key=True),
        sa.Column("event_date", sa.Date(), nullable=False),
    )
    op.create_index("ix_site_request_status_receipts_event_date", "site_request_status_receipts", ["event_date"])


def downgrade():
    op.drop_table("site_request_status_receipts")
