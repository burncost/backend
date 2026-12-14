from sqlalchemy import Column, String, Enum as SQLEnum, DateTime, Numeric, Integer, Boolean, ForeignKey, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship
from datetime import datetime
import uuid
import enum

from app.core.database import Base


class ProductStatus(str, enum.Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    OUT_OF_STOCK = "out_of_stock"
    DISCONTINUED = "discontinued"
    PENDING_APPROVAL = "pending_approval"


class Product(Base):
    __tablename__ = "products"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    vendor_id = Column(UUID(as_uuid=True), ForeignKey("vendors.id", ondelete="CASCADE"), nullable=False)
    category_id = Column(UUID(as_uuid=True), ForeignKey("categories.id"), nullable=False)
    brand_id = Column(UUID(as_uuid=True), ForeignKey("brands.id"), nullable=True)
    name = Column(String(500), nullable=False, index=True)
    slug = Column(String(500), unique=True, nullable=False, index=True)
    sku = Column(String(100), unique=True, nullable=False, index=True)
    description = Column(Text)
    short_description = Column(Text)
    status = Column(
        SQLEnum(ProductStatus, native_enum=False, length=20,
                values_callable=lambda e: [m.value for m in e]),
        default=ProductStatus.DRAFT,
        index=True
    )
    base_price = Column(Numeric(15, 2), nullable=False)
    discount_price = Column(Numeric(15, 2))
    discount_percentage = Column(Numeric(5, 2))
    # Required vendor-funded discount, in Naira PER UNIT. The buyer pays
    # `vendor price + final margin - vendor_discount` and the vendor's payout is
    # reduced by the same amount. Validated server-side against the category's
    # final margin (raised to the cap by pricing_service, never above it).
    vendor_discount = Column(Numeric(15, 2), nullable=False, default=0, server_default="0")
    cost_price = Column(Numeric(15, 2))
    quantity = Column(Integer, default=0)
    low_stock_threshold = Column(Integer, default=10)
    allow_backorder = Column(Boolean, default=False)
    weight = Column(Numeric(10, 2))
    length = Column(Numeric(10, 2))
    width = Column(Numeric(10, 2))
    height = Column(Numeric(10, 2))
    unit_of_measure = Column(String(50), default="piece")
    # Optional, free-form build quality tier (e.g. "Standard", "Premium").
    # Nullable + additive so existing rows simply read back NULL.
    quality = Column(String(50), nullable=True)
    minimum_order_quantity = Column(Integer, default=1)
    shipping_fee = Column(Numeric(15, 2), default=0.00)
    estimated_delivery_days = Column(Integer, default=5)
    free_shipping_threshold = Column(Integer, default=0)
    meta_title = Column(String(255))
    meta_description = Column(Text)
    meta_keywords = Column(Text)
    view_count = Column(Integer, default=0)
    sales_count = Column(Integer, default=0)
    rating = Column(Numeric(3, 2), default=0.00)
    review_count = Column(Integer, default=0)
    is_featured = Column(Boolean, default=False)
    is_verified = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    published_at = Column(DateTime)

    vendor = relationship("Vendor", back_populates="products")
    category = relationship("Category", backref="products")
    brand = relationship("Brand", backref="products")
    images = relationship("ProductImage", back_populates="product", cascade="all, delete-orphan")
    specifications = relationship("ProductSpecification", back_populates="product", cascade="all, delete-orphan")
    reviews = relationship("Review", back_populates="product", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Product {self.name}>"


class ProductImage(Base):
    __tablename__ = "product_images"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    image_url = Column(Text, nullable=False)
    alt_text = Column(String(255))
    display_order = Column(Integer, default=0)
    is_primary = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    product = relationship("Product", back_populates="images")


class ProductSpecification(Base):
    __tablename__ = "product_specifications"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    spec_name = Column(String(255), nullable=False)
    spec_value = Column(Text, nullable=False)
    display_order = Column(Integer, default=0)

    product = relationship("Product", back_populates="specifications")


class ProductVariant(Base):
    __tablename__ = "product_variants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    sku = Column(String(100), unique=True, nullable=False)
    variant_name = Column(String(255), nullable=False)
    price_adjustment = Column(Numeric(15, 2), default=0.00)
    quantity = Column(Integer, default=0)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Review(Base):
    __tablename__ = "product_reviews"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id"), nullable=True)
    reviewer_name = Column(String(100), nullable=True)
    rating = Column(Integer, nullable=False)
    title = Column(String(255), nullable=True)
    comment = Column(Text)
    is_verified_purchase = Column(Boolean, default=False)
    is_approved = Column(Boolean, default=False)
    approved_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    helpful_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    product = relationship("Product", back_populates="reviews")
    user = relationship("User", back_populates="reviews", foreign_keys=[user_id])
