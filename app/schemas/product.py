from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime
from uuid import UUID
from decimal import Decimal


class ProductBase(BaseModel):
    name: str = Field(..., min_length=3, max_length=500)
    description: Optional[str] = None
    short_description: Optional[str] = Field(None, max_length=255)
    category_id: Optional[UUID] = None
    brand_id: Optional[UUID] = None
    brand_name: Optional[str] = Field(None, max_length=255)
    sku: str = Field(..., min_length=3, max_length=100)
    base_price: Decimal = Field(..., gt=0)
    discount_price: Optional[Decimal] = Field(None, gt=0)
    quantity: int = Field(default=0, ge=0)
    unit_of_measure: str = Field(default="piece", max_length=50)
    quality: Optional[str] = Field(None, max_length=50)
    minimum_order_quantity: int = Field(default=1, ge=1)
    shipping_fee: Optional[Decimal] = Field(default=0.00)
    estimated_delivery_days: Optional[int] = Field(default=5)
    free_shipping_threshold: Optional[int] = Field(default=0)
    # Vendor-funded discount in Naira per unit. Required by the vendor write path
    # (products.py) and capped server-side at the category's final margin.
    vendor_discount: Optional[Decimal] = Field(default=None, ge=0)
    status: Optional[str] = None
    is_featured: Optional[bool] = False 
    weight: Optional[Decimal] = None
    length: Optional[Decimal] = None
    width: Optional[Decimal] = None
    height: Optional[Decimal] = None


# ── Image / specification sub-schemas ──────────────────────────────────────

class ProductImageOut(BaseModel):
    id: UUID
    image_url: str
    alt_text: Optional[str] = None
    display_order: int
    is_primary: bool

    class Config:
        from_attributes = True


class ProductSpecIn(BaseModel):
    spec_name: str = Field(..., min_length=1, max_length=255)
    spec_value: str = Field(..., min_length=1)
    display_order: int = 0


class ProductSpecOut(ProductSpecIn):
    id: UUID

    class Config:
        from_attributes = True


class ProductCreate(ProductBase):
    specifications: Optional[List[ProductSpecIn]] = None
    # Catalog image for the picked SKU. Not a Product column: the service stores
    # it as the product's primary ProductImage row (slide 1 of the gallery).
    image_url: Optional[str] = None


class ProductUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=3, max_length=500)
    description: Optional[str] = None
    short_description: Optional[str] = None
    category_id: Optional[UUID] = None
    brand_id: Optional[UUID] = None
    # Write-only convenience: Product has no brand_name column, the endpoint
    # resolves this to brand_id so an edit can change a product's brand.
    brand_name: Optional[str] = Field(None, max_length=255)
    # Editable identity/stock fields. Lengths mirror the columns; minimum_order_quantity
    # matches ProductBase. No min_length on sku so a legacy short SKU submitted
    # unchanged by the edit form is not rejected.
    sku: Optional[str] = Field(None, max_length=100)
    unit_of_measure: Optional[str] = Field(None, max_length=50)
    minimum_order_quantity: Optional[int] = Field(None, ge=1)
    base_price: Optional[Decimal] = None
    discount_price: Optional[Decimal] = None
    # Editable vendor discount (Naira per unit); re-validated against the cap.
    vendor_discount: Optional[Decimal] = Field(None, ge=0)
    quantity: Optional[int] = None
    quality: Optional[str] = Field(None, max_length=50)
    status: Optional[str] = None
    is_featured: Optional[bool] = None
    specifications: Optional[List[ProductSpecIn]] = None
    # Replaces the product's primary image when set (catalog image for the SKU).
    image_url: Optional[str] = None


class ProductResponse(ProductBase):
    id: UUID
    vendor_id: UUID
    slug: str
    status: str
    category: Optional[str]
    category_division: Optional[str] = None
    category_material_type: Optional[str] = None
    brand_name: Optional[str] = None
    vendor_name: Optional[str] = None
    vendor_email: Optional[str] = None
    vendor_location: Optional[str] = None
    # Vendor opt-in: surfaced to buyers so they know negotiation is allowed.
    vendor_open_to_negotiate: Optional[bool] = None
    # ── Builder pricing (single server-side source of truth) ────────────────
    # `final_margin` is the per-unit Naira margin after the 1.5x multiplier (the
    # cap for `vendor_discount`); `final_margin_percent` is the same figure as a
    # percentage of `vendor_price`. `builder_price` is what the buyer pays:
    # vendor_price + final_margin - vendor_discount.
    margin_type: Optional[str] = None
    final_margin: Optional[Decimal] = None
    final_margin_percent: Optional[Decimal] = None
    vendor_price: Optional[Decimal] = None
    builder_price: Optional[Decimal] = None
    builder_regular_price: Optional[Decimal] = None
    rating: Decimal
    view_count: int
    sales_count: int
    is_featured: bool
    is_verified: bool
    created_at: datetime
    updated_at: datetime
    images: List[ProductImageOut] = []
    specifications: List[ProductSpecOut] = []

    class Config:
        from_attributes = True


class ProductListResponse(BaseModel):
    products: List[ProductResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


class CategoryRequest(BaseModel):
    category_name: str


class ProductFilter(BaseModel):
    category_id: Optional[UUID] = None
    category: Optional[str] = None
    vendor_id: Optional[UUID] = None
    brand_id: Optional[UUID] = None
    search: Optional[str] = None
    min_price: Optional[Decimal] = None
    max_price: Optional[Decimal] = None
    is_featured: Optional[bool] = None
    division: Optional[str] = None
    material_type: Optional[str] = None
    # Marketplace "In Stock Only" toggle (was client-side over a single page).
    in_stock: Optional[bool] = None
    sort_by: str = "created_at"
    sort_order: str = "desc"
