"""product.vendor_discount (required, server-capped vendor discount)

Every listing now carries a vendor-funded discount in Naira per unit. The buyer
pays ``vendor price + final margin - vendor_discount`` and the vendor payout is
reduced by the same figure, so the platform always keeps the full final margin.

Revision ID: 20261211_product_vendor_discount
Revises: 20261113_delivery_bidding
Create Date: 2026-12-11
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "20261211_product_vendor_discount"
down_revision = "20261113_delivery_bidding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Default 0 so existing listings stay sellable: they simply grant no
    # discount until a vendor saves one from the Add/Edit Product form.
    op.add_column(
        "products",
        sa.Column(
            "vendor_discount",
            sa.Numeric(15, 2),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("products", "vendor_discount")
