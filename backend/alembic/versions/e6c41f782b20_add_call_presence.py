"""Store reported RTC presence separately from token issuance."""

import sqlalchemy as sa
from alembic import op

revision = "e6c41f782b20"
down_revision = "d17b40a269ce"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "call_presence",
        sa.Column("booking_event_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("disconnected_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("booking_event_id", "user_id", "connection_id"),
        sa.ForeignKeyConstraint(["booking_event_id"], ["slot_events.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
    )


def downgrade():
    op.drop_table("call_presence")
