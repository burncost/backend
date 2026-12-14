"""fractional token wallet for Naira-denominated service charges

Per-action charges are configured in Naira (e.g. SMS at ₦8/page) and converted
to tokens at an admin-set token value (default ₦500/token). That produces
fractional token costs (₦8 / ₦500 = 0.016 tokens), so the wallet and its ledger
move from ``Integer`` to ``Numeric(14, 4)``.

``lifetime_purchased`` stays an integer: tokens are still *bought* in whole
units. ``free_tier_used_this_month`` changes meaning from "actions used" to
"tokens used", so it is reset for the current month rather than reinterpreted
as a token amount.

Revision ID: 20261214_fractional_token_charges
Revises: 20261213_single_platform_margin
Create Date: 2026-12-14
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "20261214_fractional_token_charges"
down_revision = "20261213_single_platform_margin"
branch_labels = None
depends_on = None


_TOKEN_COLUMNS = (
    ("token_usage", "balance"),
    ("token_usage", "lifetime_consumed"),
    ("token_usage", "free_tier_used_this_month"),
    ("token_transactions", "amount"),
    ("token_transactions", "balance_after"),
)


def upgrade() -> None:
    for table, column in _TOKEN_COLUMNS:
        op.alter_column(
            table,
            column,
            existing_type=sa.Integer(),
            type_=sa.Numeric(14, 4),
            existing_nullable=False,
            postgresql_using=f"{column}::numeric(14,4)",
        )

    # Old rows counted *actions* (0..2); the column now counts tokens. Starting
    # the month's allowance fresh is fairer than reading "2" as 2 spent tokens.
    op.execute("UPDATE token_usage SET free_tier_used_this_month = 0")


def downgrade() -> None:
    for table, column in _TOKEN_COLUMNS:
        op.alter_column(
            table,
            column,
            existing_type=sa.Numeric(14, 4),
            type_=sa.Integer(),
            existing_nullable=False,
            postgresql_using=f"ROUND({column})::integer",
        )
