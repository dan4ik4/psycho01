"""Add verified deletion, detached session history and billing retention."""

import sqlalchemy as sa

from alembic import op

revision = "3c4d8e195b64"
down_revision = "e6c41f782b20"
branch_labels = None
depends_on = None

DETACHED_KEYS = (
    ("slots", "psychologist_id", "users", "CASCADE", False),
    ("billing_bookings", "assignment_id", "patient_assignments", "RESTRICT", True),
    ("billing_bookings", "patient_id", "users", "RESTRICT", False),
    ("billing_bookings", "psychologist_id", "users", "RESTRICT", False),
    ("billing_earnings", "psychologist_id", "users", "RESTRICT", False),
)
PRIVATE_KEYS = (
    ("billing_subscriptions", "user_id"),
    ("billing_subscription_purchases", "user_id"),
    ("billing_psychologists", "user_id"),
)


def replace_key(table, column, target, ondelete):
    name = f"{table}_{column}_fkey"
    op.drop_constraint(name, table, type_="foreignkey")
    op.create_foreign_key(name, table, target, [column], ["id"], ondelete=ondelete)


def upgrade():
    # Handled events only need their id, outcome and existing audit metadata.
    op.execute(
        "UPDATE billing_provider_events SET payload = '{}'::jsonb WHERE status = 'processed'"
    )
    for table, column, target, _, nullable in DETACHED_KEYS:
        if not nullable:
            op.alter_column(table, column, nullable=True)
        replace_key(table, column, target, "SET NULL")
    for table, column in PRIVATE_KEYS:
        replace_key(table, column, "users", "CASCADE")

    op.add_column(
        "slot_events",
        sa.Column(
            "patient_account_deleted",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    op.add_column(
        "billing_bookings",
        sa.Column("retention_started_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "billing_bookings", sa.Column("archived_payment_status", sa.String(30))
    )
    op.add_column(
        "billing_earnings", sa.Column("archived_transfer_minor", sa.BigInteger())
    )

    op.create_table(
        "account_deletion_challenges",
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_account_deletion_challenges_sent_at",
        "account_deletion_challenges",
        ["sent_at"],
    )

    op.create_table(
        "account_deletions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            unique=True,
        ),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("avatar_filename", sa.String(64)),
        sa.Column("revenuecat_user_id", sa.Uuid()),
        sa.Column("stripe_account_id", sa.String(100)),
    )
    op.create_index("ix_account_deletions_retry_at", "account_deletions", ["retry_at"])
    op.create_table(
        "account_deletion_notices",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_account_deletion_notices_user_id", "account_deletion_notices", ["user_id"]
    )
    op.create_index(
        "ix_account_deletion_notices_retry_at", "account_deletion_notices", ["retry_at"]
    )


def downgrade():
    # Downgrading code cannot restore erased identities or private records.
    connection = op.get_bind()
    for table, column, _, _, nullable in DETACHED_KEYS:
        if (
            not nullable
            and connection.execute(
                sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {column} IS NULL)")
            ).scalar_one()
        ):
            raise RuntimeError(
                "Cannot downgrade account deletion with detached history"
            )

    op.drop_table("account_deletion_notices")
    op.drop_table("account_deletions")
    op.drop_table("account_deletion_challenges")
    op.drop_column("billing_earnings", "archived_transfer_minor")
    op.drop_column("billing_bookings", "archived_payment_status")
    op.drop_column("billing_bookings", "retention_started_at")
    op.drop_column("slot_events", "patient_account_deleted")

    for table, column in PRIVATE_KEYS:
        replace_key(table, column, "users", "RESTRICT")
    for table, column, target, old_action, nullable in DETACHED_KEYS:
        replace_key(table, column, target, old_action)
        if not nullable:
            op.alter_column(table, column, nullable=False)
