from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from typing import List, Optional

from app.core.database import get_db
from app.models.category import Category
from app.schemas.category import CategoryResponse, CategoryTreeResponse
from app.services import pricing_service
from decimal import Decimal
import logging

logger = logging.getLogger(__name__)

router = APIRouter()


def _fee_fields(cat: Category) -> dict:
    """Fee model + the FINAL margin (after the platform multiplier).

    The vendor Add/Edit Product forms need both the model (percent vs Naira) and
    the final figure, because that figure is the cap on the vendor's discount.
    For a ``fixed`` category the final figure is Naira per unit; for a
    percentage/service category it is the percent charged.
    """
    raw_margin = Decimal(str(cat.platform_margin)) if cat.platform_margin is not None else Decimal("0")
    model = (cat.fee_model or "percentage").strip().lower()
    multiplier = pricing_service.margin_multiplier()
    if model == "fixed":
        final_margin = pricing_service.q2(Decimal(str(cat.fee_fixed or 0)) * multiplier)
    else:
        final_margin = pricing_service.q2(raw_margin * multiplier)
    return {
        "platform_margin": float(raw_margin),
        "fee_model": model,
        "fee_fixed": float(cat.fee_fixed) if cat.fee_fixed else None,
        "final_margin": float(final_margin),
    }


@router.get("/")
async def list_categories(
    parent_only: bool = Query(False, description="Return only parent categories"),
    active_only: bool = Query(True),
    db: AsyncSession = Depends(get_db),
):
    """List all categories. If parent_only=True, returns only top-level categories."""
    query = select(Category)

    if active_only:
        query = query.where(Category.is_active == True)

    if parent_only:
        query = query.where(Category.parent_id.is_(None))
    else:
        # Eager load children
        query = query.options(selectinload(Category.children))

    query = query.order_by(Category.display_order, Category.name)
    result = await db.execute(query)
    categories = result.scalars().unique().all()

    cats_out = []
    for cat in categories:
        d = {
            "id": str(cat.id),
            "name": cat.name,
            "slug": cat.slug,
            "parent_id": str(cat.parent_id) if cat.parent_id else None,
            "division": cat.division,
            "default_unit": cat.default_unit,
            **_fee_fields(cat),
            "description": cat.description,
            "display_order": cat.display_order or 0,
            "is_active": cat.is_active,
            "children": [],
        }
        if not parent_only and hasattr(cat, "children"):
            for child in cat.children:
                d["children"].append({
                    "id": str(child.id),
                    "name": child.name,
                    "slug": child.slug,
                    "parent_id": str(child.parent_id) if child.parent_id else None,
                    "division": child.division,
                    "default_unit": child.default_unit,
                    **_fee_fields(child),
                    "description": child.description,
                    "display_order": child.display_order or 0,
                    "is_active": child.is_active,
                })
        cats_out.append(d)

    return cats_out


@router.get("/{category_id}")
async def get_category(
    category_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Get a single category by ID."""
    from uuid import UUID
    try:
        uid = UUID(category_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid category ID")

    result = await db.execute(
        select(Category)
        .options(selectinload(Category.children))
        .where(Category.id == uid)
    )
    cat = result.scalar_one_or_none()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")

    return {
        "id": str(cat.id),
        "name": cat.name,
        "slug": cat.slug,
        "parent_id": str(cat.parent_id) if cat.parent_id else None,
        "division": cat.division,
        "default_unit": cat.default_unit,
        **_fee_fields(cat),
        "description": cat.description,
        "display_order": cat.display_order or 0,
        "is_active": cat.is_active,
        "children": [
            {
                "id": str(c.id),
                "name": c.name,
                "slug": c.slug,
                "parent_id": str(c.parent_id) if c.parent_id else None,
                "division": c.division,
                "default_unit": c.default_unit,
                **_fee_fields(c),
            }
            for c in cat.children
        ],
    }