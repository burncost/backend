"""User-facing product favourites (saved products).

Guests keep favourites in localStorage and replay them here on sign-in
(mirrors the guest-cart merge flow); these endpoints only ever serve
authenticated users.
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete
from typing import List
from uuid import UUID

from app.core.database import get_db
from app.api.deps import get_current_user
from app.models.user import User
from app.models.vendor import Vendor
from app.models.product import Product, ProductImage
from app.models.product_favorite import ProductFavorite
from app.services import pricing_service

router = APIRouter()


def _fav_product_dict(
    product: Product,
    vendor: Vendor,
    image_urls: List[str],
    prices: dict,
) -> dict:
    """Compact product summary the favourites UI needs.

    `price` is the server-computed builder price the buyer will actually pay;
    `base_price` is the pre-discount builder price used for the struck-through
    comparison. Never re-derive this on the client.
    """
    return {
        "id": str(product.id),
        "name": product.name,
        "price": prices["builder_price"],
        "base_price": prices["builder_regular_price"],
        "vendor_price": prices["vendor_price"],
        "vendor_discount": prices["vendor_discount"],
        "final_margin": prices["final_margin"],
        "unit": product.unit_of_measure or "piece",
        "image_url": image_urls[0] if image_urls else "",
        "image_urls": image_urls,
        "vendor_id": str(product.vendor_id) if product.vendor_id else None,
        "vendor_name": vendor.business_name if vendor else None,
        "vendor_image": vendor.business_image if vendor else None,
        "status": product.status.value if hasattr(product.status, "value") else product.status,
    }


@router.get("/")
async def list_favorites(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List the current user's saved products (newest first)."""
    rows = (await db.execute(
        select(ProductFavorite, Product, Vendor)
        .join(Product, ProductFavorite.product_id == Product.id)
        .outerjoin(Vendor, Product.vendor_id == Vendor.id)
        .where(ProductFavorite.user_id == current_user.id)
        .order_by(ProductFavorite.created_at.desc())
    )).all()

    fees = await pricing_service.load_category_fees(
        db, [product.category_id for _fav, product, _vendor in rows]
    )

    favorites = []
    for fav, product, vendor in rows:
        image_urls = [
            row[0]
            for row in (await db.execute(
                select(ProductImage.image_url)
                .where(ProductImage.product_id == product.id)
                .order_by(ProductImage.is_primary.desc(), ProductImage.display_order.asc())
            )).all()
        ]
        fee = pricing_service.fee_for(str(product.category_id), fees)
        prices = pricing_service.builder_pricing_fields(
            product.discount_price if product.discount_price is not None else product.base_price,
            fee,
            product.vendor_discount,
        )
        item = _fav_product_dict(product, vendor, image_urls, prices)
        item["favorite_id"] = str(fav.id)
        item["favorited_at"] = fav.created_at.isoformat() if fav.created_at else None
        favorites.append(item)
    return {"favorites": favorites}


@router.post("/{product_id}", status_code=201)
async def add_favorite(
    product_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Idempotently save a product (used by the guest->account merge too)."""
    product = (await db.execute(select(Product).where(Product.id == product_id))).scalar_one_or_none()
    if not product:
        raise HTTPException(404, "Product not found")
    existing = (await db.execute(
        select(ProductFavorite).where(
            ProductFavorite.user_id == current_user.id,
            ProductFavorite.product_id == product_id,
        )
    )).scalar_one_or_none()
    if existing:
        return {"success": True, "favorited": True, "already": True}
    db.add(ProductFavorite(user_id=current_user.id, product_id=product_id))
    await db.commit()
    return {"success": True, "favorited": True, "already": False}


@router.delete("/{product_id}")
async def remove_favorite(
    product_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Idempotently remove a saved product."""
    await db.execute(
        delete(ProductFavorite).where(
            ProductFavorite.user_id == current_user.id,
            ProductFavorite.product_id == product_id,
        )
    )
    await db.commit()
    return {"success": True, "favorited": False}
