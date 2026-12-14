"""order line pricing snapshots + single platform margin

The platform now earns ONE margin (category margin x admin multiplier). The
buyer pays that margin minus the listing's vendor-funded discount, and the same
discount is deducted from the supplier payout. Checkout snapshots both figures
on `order_items` so refunds/payouts/admin reporting never drift when a category
margin or listing changes later.

Historical rows keep NULL snapshots and the services fall back to recomputing
them from Product -> Category, which is the previous behaviour.

Revision ID: 20261213_single_platform_margin
Revises: 20261211_product_vendor_discount
Create Date: 2026-12-13
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "20261213_single_platform_margin"
down_revision = "20261211_product_vendor_discount"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable on purpose: historical order lines predate these snapshots.
    op.add_column(
        "order_items",
        sa.Column("platform_fee", sa.Numeric(15, 2), nullable=True),
    )
    op.add_column(
        "order_items",
        sa.Column("vendor_discount", sa.Numeric(15, 2), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("order_items", "vendor_discount")
    op.drop_column("order_items", "platform_fee")
