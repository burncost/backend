"""Phase 1 admin endpoints - dashboard charts, activity feed, notifications,
order detail, risk entities/trends, analytics overview. Uses existing models only.
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload
from datetime import datetime, timedelta
from uuid import UUID

from app.core.database import get_db
from app.api.deps import require_roles
from app.models.user import User, UserProfile, UserRole
from app.models.vendor import Vendor
from app.models.order import Order, OrderItem
from app.models.product import Product
from app.models.category import Category
from app.models.audit_log import AuditLog
from app.models.notification import Notification
from app.services.risk_service import risk_from_vendor

router = APIRouter()
admin_guard = require_roles("manager", "support", "marketing")


async def _month_bucket(db, day_span, role=None, model_cls=None):
    """Return monthly counts for the last 6 months."""
    result = []
    now = datetime.utcnow()
    for i in range(5, -1, -1):
        start = (now - timedelta(days=i * 31)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (now - timedelta(days=(i - 1) * 31)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        q = select(func.count(model_cls.id)).where(model_cls.created_at >= start, model_cls.created_at < end)
        if role and hasattr(model_cls, "role"):
            q = q.where(model_cls.role == role)
        count = (await db.execute(q)).scalar() or 0
        result.append({"label": start.strftime("%b"), "count": count})
    return result


@router.get("/stats/charts")
async def admin_stats_charts(current_user: dict = Depends(admin_guard), db: AsyncSession = Depends(get_db)):
    """Dashboard charts: marketplace growth, transaction volume, material demand."""
    now = datetime.utcnow()

    # Marketplace growth (builders + suppliers counts per month)
    growth = []
    for i in range(5, -1, -1):
        start = (now - timedelta(days=i * 31)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (now - timedelta(days=(i - 1) * 31)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        builders = (await db.execute(select(func.count(User.id)).where(User.role == "customer", User.created_at >= start, User.created_at < end))).scalar() or 0
        suppliers = (await db.execute(select(func.count(Vendor.id)).where(Vendor.created_at >= start, Vendor.created_at < end))).scalar() or 0
        growth.append({"month": start.strftime("%b"), "builders": builders, "suppliers": suppliers})

    # Daily transaction volume (last 7 days, ₦m)
    days_volume = []
    for i in range(6, -1, -1):
        day_start = (now - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        amount = (await db.execute(select(func.coalesce(func.sum(Order.total_amount), 0)).where(Order.created_at >= day_start, Order.created_at < day_end))).scalar() or 0
        days_volume.append({"day": day_start.strftime("%a"), "amount": round(float(amount) / 1_000_000, 1)})

    # Material demand by category
    rows = (await db.execute(select(Category.name, func.count(OrderItem.id)).select_from(OrderItem)
                             .join(Product, OrderItem.product_id == Product.id)
                             .join(Category, Product.category_id == Category.id)
                             .group_by(Category.name).order_by(func.count(OrderItem.id).desc()).limit(6))).all()
    material_demand = [{"category": r[0], "orders": r[1]} for r in rows]

    return {"marketplace_growth": growth, "transaction_volume": days_volume, "material_demand": material_demand}


def _activity_meta(entry):
    action = (entry.action or "").lower()
    if any(k in action for k in ("vendor", "supplier", "verify", "approve")):
        return "supplier", "Supplier Updated", "#F5881F"
    if any(k in action for k in ("payment", "escrow", "release", "refund")):
        return "escrow", "Payment Activity", "#F5881F"
    if "order" in action:
        return "order", "Order Activity", "#1A3C6B"
    if any(k in action for k in ("boq", "analysis")):
        return "boq", "BOQ Analysis", "#1E7E34"
    if any(k in action for k in ("fraud", "risk", "alert")):
        return "alert", "Fraud / Risk Alert", "#D32F2F"
    return "system", "System Activity", "#555555"


def _relative(ts, now):
    if not ts:
        return ""
    delta = now - ts if now >= ts else ts - now
    s = int(delta.total_seconds())
    if s < 60:
        return f"{max(1, s)} second{'s' if s != 1 else ''} ago"
    m = s // 60
    if m < 60:
        return f"{m} minute{'s' if m != 1 else ''} ago"
    h = m // 60
    if h < 24:
        return f"{h} hour{'s' if h != 1 else ''} ago"
    d = h // 24
    return f"{d} day{'s' if d != 1 else ''} ago"


@router.get("/stats/recent-activity")
async def admin_stats_recent_activity(limit: int = Query(8, ge=1, le=50),
                                      current_user: dict = Depends(admin_guard),
                                      db: AsyncSession = Depends(get_db)):
    """Recent platform activity (audit logs) for the dashboard feed."""
    result = await db.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit))
    entries = result.scalars().all()
    now = datetime.utcnow()
    return {"activities": [
        {"id": str(e.id), "type": _activity_meta(e)[0], "title": _activity_meta(e)[1],
         "description": f"{_activity_meta(e)[1]} - {e.resource_type or 'system'} ({e.resource_id or e.action})",
         "time": _relative(e.created_at, now), "color": _activity_meta(e)[2]}
        for e in entries
    ]}


@router.get("/orders/{order_id}/detail")
async def admin_order_detail(order_id: UUID, current_user: dict = Depends(admin_guard),
                             db: AsyncSession = Depends(get_db)):
    """Full order detail (buyer, supplier, items) for Escrow view."""
    order = (await db.execute(select(Order)
              .options(selectinload(Order.user).selectinload(User.profile),
                       selectinload(Order.items).selectinload(OrderItem.vendor).selectinload(Vendor.user).selectinload(User.profile),
                       selectinload(Order.shipping_address))
              .where(Order.id == order_id))).scalar_one_or_none()
    if not order:
        raise HTTPException(404, "Order not found")

    buyer_name = None
    if order.user and order.user.profile:
        buyer_name = f"{order.user.profile.first_name} {order.user.profile.last_name}".strip()
    first_vendor = order.items[0].vendor if order.items else None
    supplier = {}
    if first_vendor:
        supplier = {"business_name": first_vendor.business_name,
                    "contact": (f"{first_vendor.user.profile.first_name} {first_vendor.user.profile.last_name}".strip()
                                if first_vendor.user and first_vendor.user.profile else None)}

    # ── Fee / tax / commission breakdown ───────────────────────────────────
    # `orders` only persists the buyer-side totals, so the per-product platform
    # fee, the supplier's deduction and the driver split are restated here from
    # Product -> Category and the live (DB-overridable) pricing config.
    from decimal import Decimal, ROUND_HALF_UP
    from app.api.v1.endpoints.deliveries import _driver_commission_rate
    from app.models.delivery import DeliveryJob
    from app.models.driver import DriverProfile
    from app.models.driver_earnings import DriverEarnings
    from app.services import pricing_service as _pricing
    from app.services import runtime_settings as _runtime_settings
    from app.services import settlement_service as _settlement_service

    await _runtime_settings.refresh(db)
    pricing = await _pricing.order_pricing_breakdown(db, order)
    breakdown = list(pricing.breakdown)

    # Amounts actually charged at checkout (authoritative) vs the restatement.
    charged_subtotal = float(order.subtotal or 0)
    charged_shipping = float(order.shipping_fee or 0)
    charged_vat = float(order.tax_amount or 0)
    charged_discount = float(order.discount_amount or 0)
    charged_promo = float(order.promo_discount or 0)
    charged_total = float(order.total_amount or 0)
    # New orders snapshot the buyer fee; historical orders fall back to the
    # residual of the checkout formula (adding the promo back so the fee is not
    # understated by the promo taken off).
    snapshot_fee_total = sum(
        float(i.platform_fee) for i in order.items if getattr(i, "platform_fee", None) is not None
    )
    has_fee_snapshots = any(getattr(i, "platform_fee", None) is not None for i in order.items)
    charged_platform_fee = (
        round(snapshot_fee_total, 2)
        if has_fee_snapshots
        else max(
            0.0,
            charged_total - charged_subtotal - charged_shipping - charged_vat
            + charged_discount + charged_promo,
        )
    )

    # Per-line split (aligned 1:1 with `order.items`, same order as the pricing
    # basket) so the card can show gross -> supplier deduction -> net transfer.
    # Snapshots are what was charged; the live line is shown alongside them.
    items_out = []
    for index, i in enumerate(order.items):
        line = breakdown[index] if index < len(breakdown) else {}
        gross = float(i.total_price or 0)
        current_vendor_fee = float(line.get("vendor_fee") or 0)
        charged_vendor_fee = (
            float(i.vendor_discount)
            if getattr(i, "vendor_discount", None) is not None
            else current_vendor_fee
        )
        charged_line_fee = (
            float(i.platform_fee)
            if getattr(i, "platform_fee", None) is not None
            else float(line.get("client_fee") or 0)
        )
        items_out.append({
            "id": str(i.id), "product_name": i.product_name, "sku": i.sku, "quantity": i.quantity,
            "unit_price": float(i.unit_price), "total_price": gross,
            "vendor_status": i.vendor_status.value if hasattr(i.vendor_status, "value") else str(i.vendor_status),
            "fee_model": line.get("fee_model"), "margin_pct": line.get("margin_pct"),
            "fee_fixed": line.get("fee_fixed"), "margin": line.get("margin"),
            "client_fee": charged_line_fee, "vendor_fee": charged_vendor_fee,
            "current_client_fee": line.get("client_fee"),
            "current_vendor_fee": current_vendor_fee,
            # Checkout snapshots (None on pre-snapshot historical lines).
            "platform_fee": charged_line_fee,
            "vendor_discount": None if getattr(i, "vendor_discount", None) is None else charged_vendor_fee,
            "net_transfer": round(max(0.0, gross - charged_vendor_fee), 2),
        })
    charged_vendor_fee_total = round(sum(item["vendor_fee"] for item in items_out), 2)

    # ── Driver leg (delivery fee -> driver payout) ─────────────────────────
    job = (await db.execute(
        select(DeliveryJob).where(DeliveryJob.order_id == order.id)
        .order_by(DeliveryJob.created_at.desc())
    )).scalars().first()

    driver_profile = None
    if job and job.driver_profile_id:
        driver_profile = (await db.execute(
            select(DriverProfile).where(DriverProfile.id == job.driver_profile_id)
        )).scalar_one_or_none()

    earnings = None
    if job:
        earnings = (await db.execute(
            select(DriverEarnings).where(DriverEarnings.delivery_job_id == job.id)
        )).scalar_one_or_none()

    delivery_fee = float(job.delivery_fee or 0) if job else 0.0
    if earnings:
        driver_commission = float(earnings.commission_amount or 0)
        driver_net = float(earnings.net_amount or 0)
        earnings_status = earnings.status
    else:
        # No ledger row yet: the delivery has not been completed, or the driver is
        # on a vendor's fleet (paid by that vendor, so never credited here).
        # Project the same split the ledger would write.
        gross_dec = Decimal(str(delivery_fee)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        commission_rate = _driver_commission_rate()
        commission = (gross_dec * commission_rate).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        driver_commission = float(commission)
        driver_net = float(gross_dec - commission)
        earnings_status = None

    driver = {
        "assigned": bool(job and job.driver_profile_id),
        "job_number": job.job_number if job else None,
        "job_status": job.status if job else None,
        "driver_name": (job.driver_name if job else None) or getattr(order, "driver_name", None),
        "driver_phone": (job.driver_phone if job else None) or getattr(order, "driver_phone", None),
        "is_fleet": bool(driver_profile and driver_profile.vendor_id),
        "delivery_fee": round(delivery_fee, 2),
        "commission_rate": float(commission_rate if not earnings else _driver_commission_rate()),
        "commission_amount": round(driver_commission, 2),
        "net_amount": round(driver_net, 2),
        "earnings_status": earnings_status,
    }

    # ── Final split: who ends up with what ─────────────────────────────────
    # Use the checkout snapshots (falling back to live pricing for historical
    # lines) so this matches the money actually moved at escrow release.
    platform_fee = charged_platform_fee
    vendor_fee_total = charged_vendor_fee_total
    distribution = {
        "subtotal": round(charged_subtotal, 2),
        # What the supplier is transferred: line totals less their vendor discount.
        "supplier_net": round(charged_subtotal - vendor_fee_total, 2),
        "supplier_deduction": round(vendor_fee_total, 2),
        "platform_fee_from_buyer": round(platform_fee, 2),
        "platform_fee_from_supplier": round(vendor_fee_total, 2),
        "platform_driver_commission": round(driver_commission, 2),
        "platform_total": round(platform_fee + vendor_fee_total + driver_commission, 2),
        "driver_net": round(driver_net, 2),
        "tax": round(charged_vat, 2),
        "buyer_charged_total": round(charged_total, 2),
        # Proof the rows above reconcile to the buyer's invoice (ex-VAT, ex-coupons).
        "reconciles_to": round(charged_total - charged_vat + charged_discount + charged_promo, 2),
        "settlement_commission_rate": float(_settlement_service.commission_rate()),
        "settlement_enabled": _settlement_service.is_enabled(),
    }

    return {
        "id": str(order.id),
        "order_number": order.order_number,
        "status": order.status.value if hasattr(order.status, "value") else str(order.status),
        "payment_status": order.payment_status.value if hasattr(order.payment_status, "value") else str(order.payment_status),
        "payment_method": order.payment_method.value if hasattr(order.payment_method, "value") else None,
        "subtotal": float(order.subtotal or 0), "shipping_fee": float(order.shipping_fee or 0),
        "tax_amount": float(order.tax_amount or 0), "discount_amount": float(order.discount_amount or 0),
        "promo_discount": float(order.promo_discount or 0),
        "total_amount": float(order.total_amount),
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "estimated_delivery_date": order.estimated_delivery_date.isoformat() if order.estimated_delivery_date else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "shipping_address": {"address_line1": order.shipping_address.address_line1 if order.shipping_address else None,
                             "city": order.shipping_address.city if order.shipping_address else None,
                             "state": order.shipping_address.state if order.shipping_address else None},
        "buyer": {"name": buyer_name, "email": order.user.email if order.user else None,
                  "phone": order.user.phone_number if order.user else None},
        "supplier": supplier,
        "items": items_out,
        "charged": {
            "subtotal": round(charged_subtotal, 2),
            "platform_fee": round(charged_platform_fee, 2),
            "shipping_fee": round(charged_shipping, 2),
            "vat_amount": round(charged_vat, 2),
            "discount_amount": round(charged_discount, 2),
            "promo_discount": round(charged_promo, 2),
            "total_amount": round(charged_total, 2),
        },
        # Live-config restatement (see `order_pricing_breakdown`). `breakdown` is the
        # per-product fee model/pct; charged per-line snapshots are in `items`.
        "pricing": {
            **pricing.as_dict(),
            # False when the admin changed fee/VAT config after this order was placed.
            "matches_current_config": (
                abs(charged_platform_fee - float(pricing.platform_fee)) < 0.01
                and abs(charged_vat - float(pricing.vat_amount)) < 0.01
                and abs(charged_vendor_fee_total - float(pricing.vendor_fee)) < 0.01
            ),
        },
        "tax": {
            "vat_enabled": pricing.vat_enabled,
            "vat_rate": float(pricing.vat_rate),
            "vat_base": pricing.vat_base,
            "vat_base_amount": float(pricing.vat_base_amount),
            "vat_amount_charged": round(charged_vat, 2),
            "vat_amount_current": float(pricing.vat_amount),
        },
        "driver": driver,
        "distribution": distribution,
    }


# Roles that use the admin console (require_roles also always allows admin/super_admin).
ADMIN_INBOX_ROLES = ("admin", "super_admin", "manager", "support", "marketing")


def _admin_notification_scope():
    """Only notifications addressed to console/staff users belong in the admin inbox.

    Keeps the unread badge and `read-all` meaningful: buyer/vendor notifications
    never get flipped by an admin action.
    """
    return Notification.user_id.in_(select(User.id).where(User.role.in_(ADMIN_INBOX_ROLES)))


@router.get("/notifications")
async def admin_list_notifications(limit: int = Query(50, ge=1, le=200),
                                   current_user: dict = Depends(admin_guard),
                                   db: AsyncSession = Depends(get_db)):
    """Admin-facing notifications stream (only notifications addressed to staff)."""
    from app.services import alert_settings

    query = select(Notification).where(_admin_notification_scope())
    # Admin → Settings → Notifications: a kind whose toggle is OFF is hidden here.
    hidden = alert_settings.hidden_types()
    if hidden:
        query = query.where(~Notification.type.in_(hidden))
    result = await db.execute(
        query.order_by(Notification.created_at.desc()).limit(limit)
    )
    notifications = result.scalars().all()
    unread = sum(1 for n in notifications if not n.read)
    high_priority = sum(1 for n in notifications if n.type == "alert")
    return {
        "notifications": [{"id": str(n.id), "type": n.type or "system", "title": n.title,
                           "message": n.message, "read": n.read, "link": n.link,
                           "created_at": n.created_at.isoformat() if n.created_at else None}
                          for n in notifications],
        "unread_count": unread, "high_priority_count": high_priority, "total": len(notifications),
    }


@router.put("/notifications/read-all")
async def admin_mark_all_notifications_read(current_user: dict = Depends(admin_guard),
                                            db: AsyncSession = Depends(get_db)):
    """Mark every admin-addressed notification as read.

    Declared BEFORE /notifications/{notification_id}/read so the static path
    cannot ever be shadowed by the parameterised one.
    """
    from app.services import alert_settings

    stmt = Notification.__table__.update().where(_admin_notification_scope())
    hidden = alert_settings.hidden_types()
    if hidden:
        # Never flip rows the inbox is currently hiding.
        stmt = stmt.where(~Notification.type.in_(hidden))
    await db.execute(stmt.values(read=True))
    await db.commit()
    return {"message": "All notifications marked as read"}


@router.put("/notifications/{notification_id}/read")
async def admin_mark_notification_read(notification_id: UUID,
                                       current_user: dict = Depends(admin_guard),
                                       db: AsyncSession = Depends(get_db)):
    """Mark a single admin-addressed notification as read."""
    notification = (await db.execute(
        select(Notification).where(Notification.id == notification_id,
                                   _admin_notification_scope())
    )).scalar_one_or_none()
    if not notification:
        raise HTTPException(404, "Notification not found")
    notification.read = True
    await db.commit()
    return {"message": "Notification marked as read"}


@router.get("/risk/entities")
async def admin_risk_entities(current_user: dict = Depends(admin_guard),
                              db: AsyncSession = Depends(get_db)):
    """Risk entities across suppliers, users, and transactions."""
    entities = []
    vendors_all = (await db.execute(select(Vendor))).scalars().all()
    for v in vendors_all:
        score = risk_from_vendor(v)
        if score < 40:
            continue
        factors = []
        if v.verification_status != "verified":
            factors.append("Incomplete documentation")
        if v.total_reviews and v.total_reviews < 3:
            factors.append("Limited review history")
        if score > 60:
            factors.append("High risk score")
        entities.append({"id": str(v.id), "entity": v.business_name, "type": "Supplier",
                         "risk_score": score,
                         "category": "High Risk" if score > 60 else "Medium Risk",
                         "factors": factors[:3] or ["Reviewed by risk engine"],
                         "last_assessment": "Recently assessed"})
    suspended = (await db.execute(select(User).options(selectinload(User.profile)).where(User.status == "suspended"))).scalars().all()
    for u in suspended[:20]:
        name = f"{u.profile.first_name} {u.profile.last_name}".strip() if u.profile else u.email
        entities.append({"id": str(u.id), "entity": name, "type": "User", "risk_score": 65,
                         "category": "High Risk", "factors": ["Account suspended"],
                         "last_assessment": "Suspended"})
    refunded = (await db.execute(select(Order).where(Order.payment_status == "refunded").limit(20))).scalars().all()
    for o in refunded:
        entities.append({"id": str(o.id), "entity": f"Transaction #{o.order_number}",
                         "type": "Transaction", "risk_score": 60, "category": "Medium Risk",
                         "factors": ["Refunded transaction"], "last_assessment": "Refunded"})
    return {"entities": entities,
            "high_risk_count": sum(1 for e in entities if e["risk_score"] > 60),
            "medium_risk_count": sum(1 for e in entities if 40 <= e["risk_score"] <= 60),
            "low_risk_count": sum(1 for e in entities if e["risk_score"] < 40),
            "avg_risk_score": round(sum(e["risk_score"] for e in entities) / len(entities), 1) if entities else 0}


@router.get("/risk/trends")
async def admin_risk_trends(current_user: dict = Depends(admin_guard),
                            db: AsyncSession = Depends(get_db)):
    """Risk trend analysis (last 7 days) from audit logs referencing risk/vendor actions."""
    now = datetime.utcnow()
    trend = []
    for i in range(6, -1, -1):
        start = (now - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        events = (await db.execute(select(func.count(AuditLog.id)).where(
            AuditLog.created_at >= start, AuditLog.created_at < end,
            (AuditLog.action.ilike("%vendor%")) | (AuditLog.action.ilike("%verify%"))
            | (AuditLog.action.ilike("%risk%")) | (AuditLog.action.ilike("%approve%"))))).scalar() or 0
        trend.append({"date": start.strftime("%b %d"),
                      "highRisk": int(events * 0.4),
                      "mediumRisk": int(events * 0.35),
                      "lowRisk": max(0, events - int(events * 0.4) - int(events * 0.35))})
    return {"trend": trend}


@router.get("/analytics/overview")
async def admin_analytics_overview(current_user: dict = Depends(admin_guard),
                                   db: AsyncSession = Depends(get_db)):
    """Analytics overview: revenue, users, orders, category breakdown, growth."""
    now = datetime.utcnow()
    total_revenue = float((await db.execute(select(func.coalesce(func.sum(Order.total_amount), 0)))).scalar() or 0)
    active_users = (await db.execute(select(func.count(User.id)).where(User.status.in_(["active", "pending_verification"])))).scalar() or 0
    total_orders = (await db.execute(select(func.count(Order.id)))).scalar() or 0
    monthly_rev = []
    for i in range(5, -1, -1):
        start = (now - timedelta(days=i * 31)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (now - timedelta(days=(i - 1) * 31)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        rev = float((await db.execute(select(func.coalesce(func.sum(Order.total_amount), 0)).where(Order.created_at >= start, Order.created_at < end))).scalar() or 0)
        monthly_rev.append({"month": start.strftime("%b"), "value": round(rev / 1_000_000, 1)})
    cat_rows = (await db.execute(select(Category.name, func.coalesce(func.sum(OrderItem.total_price), 0))
                .select_from(OrderItem).join(Product, OrderItem.product_id == Product.id)
                .join(Category, Product.category_id == Category.id).group_by(Category.name)
                .order_by(func.sum(OrderItem.total_price).desc()).limit(5))).all()
    total_cat_rev = sum(float(r[1] or 0) for r in cat_rows) or 1
    top_categories = [{"name": r[0], "revenue": f"₦{round(float(r[1] or 0) / 1_000_000, 1)}M",
                       "percentage": round((float(r[1] or 0) / total_cat_rev) * 100)} for r in cat_rows]
    role_counts = {}
    for role in UserRole:
        count = (await db.execute(select(func.count(User.id)).where(User.role == role))).scalar() or 0
        if count > 0:
            role_counts[role.value] = count
    total_roles = sum(role_counts.values()) or 1
    user_activity = [{"role": r.capitalize(), "count": c,
                      "percentage": round((c / total_roles) * 100)} for r, c in role_counts.items()]
    return {"total_revenue": total_revenue, "active_users": active_users, "total_orders": total_orders,
            "monthly_revenue": monthly_rev, "top_categories": top_categories, "user_activity": user_activity}
