from fastapi import APIRouter, Depends, HTTPException, status, Query, Request, BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload
from typing import Optional, List
from uuid import UUID
from datetime import datetime, timedelta
import os

from app.core.database import get_db
from app.models.order import Order, OrderItem, PaymentMethod, PaymentStatus
from app.models.product import Product
from app.models.vendor import Vendor
from app.models.notification import Notification
from app.config import settings
from app.api.deps import get_current_user, get_current_admin, get_current_vendor
from app.services.payment_service import PaymentService
from app.services.notification_service import NotificationService
from app.services.payment_fraud_guard import (
    verify_order_payment,
    verify_webhook_signature,
    audit_payment_event,
    payment_attempt_limit,
    record_fraud_flag,
)

import logging

logger = logging.getLogger(__name__)

router = APIRouter()
payment_service = PaymentService()

# Phase 5 settlement capture hook (flag-gated; no-op unless SETTLEMENT_ENABLED).
from app.services.settlement_service import is_enabled as _settlement_enabled
from app.services.settlement_ops import record_capture as _settlement_record_capture
from app.models.user import User

_SETTLEMENT_GATEWAYS = {"flutterwave", "paystack", "monnify"}


async def _maybe_record_capture(db, *, order_id, gateway, amount, provider_reference=None, gateway_fee=0.0):
    """Persist a gateway capture record when settlement is enabled. No-op otherwise."""
    try:
        from app.services import runtime_settings
        await runtime_settings.refresh(db)
    except Exception:  # never break the payment flow for a settings read
        pass
    if not _settlement_enabled() or gateway not in _SETTLEMENT_GATEWAYS:
        return
    try:
        await _settlement_record_capture(
            db, order_id=order_id, gateway=gateway, amount=amount,
            provider_reference=provider_reference, gateway_fee=gateway_fee,
        )
    except Exception as exc:  # never break the payment flow for a ledger write
        logger.warning("settlement capture skipped for order %s: %s", order_id, exc)


def _order_number_from_reference(reference: Optional[str]) -> Optional[str]:
    """Extract the order number embedded in a Burncost gateway reference.

    References are built as ``BURNCOST-{order_number}-{YYYYMMDDHHMMSS}`` but the
    order number itself contains hyphens (e.g. ``BC-20261014-JCEX8G``), so we
    strip the fixed prefix and the trailing 14-digit timestamp instead of
    splitting on "-" (which yields just "BC" and never matches an order).
    """
    if not reference or not reference.startswith("BURNCOST-"):
        return None
    body = reference[len("BURNCOST-"):]
    prefix, sep, stamp = body.rpartition("-")
    if sep and len(stamp) == 14 and stamp.isdigit():
        body = prefix
    return body or None


def _order_number_from_metadata(data) -> Optional[str]:
    """Fallback order lookup for webhooks carrying our initialize metadata."""
    if not isinstance(data, dict):
        return None
    for key in ("metadata", "meta", "metaData"):
        meta = data.get(key)
        if isinstance(meta, dict) and meta.get("order_number"):
            return str(meta["order_number"])
    return None


def _payment_method_from_channel(channel: Optional[str]) -> PaymentMethod:
    """Map a gateway channel onto our PaymentMethod enum (default: card)."""
    aliases = {"bank": "bank_transfer", "bank_transfer": "bank_transfer",
               "ussd": "ussd", "card": "card", "wallet": "wallet"}
    value = aliases.get(str(channel or "").strip().lower(), "card")
    try:
        return PaymentMethod(value)
    except ValueError:
        return PaymentMethod.CARD


def _gateway_amount(value) -> Optional[float]:
    """Coerce a gateway-reported amount to float (None when absent/unparseable).

    Gateways report major units (Naira) on verification, so this is compared
    directly against ``order.total_amount`` (also Naira) - never divided.
    """
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _amounts_disagree(gateway_amount: Optional[float], order_amount: float) -> bool:
    """True when the gateway-confirmed amount is not the order total.

    Gateways report Naira on verification, so both sides are compared in the
    major unit. A one-kobo tolerance absorbs float noise.
    """
    return gateway_amount is not None and abs(gateway_amount - order_amount) > 0.01


async def _cancel_duplicate_drafts(db, order, items) -> int:
    """Cancel the buyer's other unpaid drafts for this exact basket.

    A double-clicked checkout (or a retry that raced the first request) can
    leave a second PENDING_PAYMENT order for the same items. Once one twin is
    paid the other can never legitimately be paid, so keeping it would show a
    phantom "pending payment" order on the dashboard forever.
    """
    # Imported lazily: orders.py is the owner of the draft lifecycle helpers and
    # importing it at module level would tie the two routers together.
    from app.api.v1.endpoints.orders import _DRAFT_STATUSES, _cancel_draft

    fingerprint = tuple(sorted((str(i.product_id), int(i.quantity)) for i in items))
    if not fingerprint:
        return 0

    rows = await db.execute(
        select(Order)
        .options(selectinload(Order.items))
        .where(
            Order.user_id == order.user_id,
            Order.id != order.id,
            Order.status.in_([s.value for s in _DRAFT_STATUSES]),
        )
    )
    cancelled = 0
    for other in rows.scalars().all():
        if other.id == order.id:
            continue
        other_fp = tuple(sorted((str(i.product_id), int(i.quantity)) for i in other.items))
        if other_fp != fingerprint:
            continue
        await _cancel_draft(
            db, other, f"Duplicate checkout superseded by paid order {order.order_number}"
        )
        cancelled += 1
    return cancelled


async def _apply_payment_side_effects(db, order) -> None:
    """Apply the stock/vendor effects of a confirmed payment.

    Shared by ``/process`` (mock or immediate success), ``/verify`` and every
    gateway webhook so a redirected payment settles exactly like an inline one.
    Items are queried explicitly (never via ``order.items``) because the webhook
    handlers load the order without eager-loading its items. Callers must invoke
    this inside their "not already COMPLETED" guard so a retried webhook or a
    webhook/verify race cannot deduct stock twice.
    """
    items = (await db.execute(
        select(OrderItem).where(OrderItem.order_id == order.id)
    )).scalars().all()

    # Deduct stock for each item in the order
    for item in items:
        product = (await db.execute(
            select(Product).where(Product.id == item.product_id)
        )).scalar_one_or_none()
        if product:
            product.quantity -= item.quantity
            product.sales_count = (product.sales_count or 0) + item.quantity
            if product.quantity <= 0:
                product.status = "out_of_stock"

    # Phase 13: grow each vendor's transaction volume and re-check tier.
    from app.api.v1.endpoints.tiers import assign_tier_by_volume
    for item in items:
        vend = (await db.execute(select(Vendor).where(Vendor.id == item.vendor_id))).scalar_one_or_none()
        if vend:
            vend.transaction_volume = (vend.transaction_volume or 0) + item.total_price
            await assign_tier_by_volume(db, vend)

    # Admin → Settings → Notifications → "Escrow Payment Updates". The alert is
    # created here because every confirmation path (verify + each webhook) funnels
    # through this helper; the money is now held in escrow until release.
    from app.services import alert_settings
    await alert_settings.notify_admins(
        db,
        kind="escrow",
        type_name="escrow",
        title="Escrow funds held",
        message=(f"Order {order.order_number} is paid (₦{float(order.total_amount or 0):,.2f}) "
                 f"and its funds are held in escrow."),
        link="/escrow",
    )

    # Any unpaid twin for the same basket can no longer be paid - retire it so
    # the dashboard shows this paid order only.
    await _cancel_duplicate_drafts(db, order, items)

    # Delivery is arranged after confirmation: open one bid job per vendor group
    # so vendors can quote and drivers can bid. Idempotent and non-fatal - a
    # failure here must never roll back an already-captured payment.
    from app.services import bid_dispatch_service
    try:
        await bid_dispatch_service.create_bid_jobs_for_order(db, order)
    except Exception:  # pragma: no cover - defensive (money already captured)
        logger.exception("Could not open delivery bidding for %s", order.order_number)

    # Billable order/payment update SMS to the buyer. Best-effort: the money is
    # already captured, so a missing wallet balance or a Termii outage only skips
    # the text - it never fails the confirmation.
    try:
        from app.services import sms_service

        phone = (await db.execute(
            select(User.phone_number).where(User.id == order.user_id)
        )).scalar_one_or_none()
        if phone:
            await sms_service.send(
                db,
                user_id=str(order.user_id),
                to=phone,
                message=(f"Burncost: payment of NGN {float(order.total_amount or 0):,.0f} "
                         f"received for order {order.order_number}. "
                         "We'll text you when it ships."),
                kind="payment",
            )
    except Exception:
        logger.warning(
            "Payment confirmation SMS skipped for %s",
            getattr(order, "order_number", "?"),
        )


### List payments for the current user
@router.get("/")
async def list_payments(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    user_id = current_user.id
    query = select(Order).where(
        Order.user_id == user_id,
        Order.payment_status.isnot(None)
    ).order_by(Order.created_at.desc())

    # Count total
    count_query = select(func.count(Order.id)).where(
        Order.user_id == user_id,
        Order.payment_status.isnot(None)
    )
    count_result = await db.execute(count_query)
    total = count_result.scalar() or 0

    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    orders = result.scalars().all()

    return {
        "payments": [
            {
                "id": str(o.id),
                "order_number": o.order_number,
                "amount": float(o.total_amount),
                "payment_status": o.payment_status.value if o.payment_status else "pending",
                "payment_method": o.payment_method.value if o.payment_method else None,
                "created_at": o.created_at.isoformat() if o.created_at else None,
            }
            for o in orders
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


# Payout window: a vendor's money becomes due at most this long after delivery is
# confirmed (`Order.delivered_at` is set by BOTH the buyer confirm-delivery flow and
# the driver mark-delivered flow).
#
# DISPLAY / DERIVED ONLY - this does not schedule, delay or release any transfer.
# Escrow release still runs in the existing capture/release flow.
PAYOUT_WINDOW_HOURS = 48


def payout_due_at(order: Order) -> Optional[datetime]:
    """When this order's payout becomes due, or None until delivery is confirmed."""
    if not order.delivered_at:
        return None
    return order.delivered_at + timedelta(hours=PAYOUT_WINDOW_HOURS)


### List payments for vendor's orders
@router.get("/vendor")
async def list_vendor_payments(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_vendor: dict = Depends(get_current_vendor),
    db: AsyncSession = Depends(get_db)
):
    vendor_id = UUID(current_vendor["id"])

    # Orders that contain this vendor's products.
    order_ids_subq = (
        select(OrderItem.order_id)
        .where(OrderItem.vendor_id == vendor_id)
        .distinct()
        .subquery()
    )
    base_filter = (
        Order.id.in_(select(order_ids_subq.c.order_id)),
        Order.payment_status.isnot(None),
    )

    total = (await db.execute(select(func.count(Order.id)).where(*base_filter))).scalar() or 0

    orders = (await db.execute(
        select(Order)
        .where(*base_filter)
        .order_by(Order.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).scalars().all()

    # Per-order vendor share. An order can contain items from several vendors, so a
    # row's amount must be THIS vendor's slice - not the whole order total (using the
    # order total made rows contradict the summary and showed other vendors' money).
    share_by_order: dict = {}
    if orders:
        share_rows = (await db.execute(
            select(OrderItem.order_id, func.sum(OrderItem.total_price))
            .where(OrderItem.vendor_id == vendor_id, OrderItem.order_id.in_([o.id for o in orders]))
            .group_by(OrderItem.order_id)
        )).all()
        share_by_order = {row[0]: float(row[1] or 0) for row in share_rows}

    # Summary across ALL of this vendor's orders - one aggregate query.
    summary_rows = (await db.execute(
        select(Order.payment_status, func.sum(OrderItem.total_price))
        .select_from(OrderItem)
        .join(Order, Order.id == OrderItem.order_id)
        .where(OrderItem.vendor_id == vendor_id, Order.payment_status.isnot(None))
        .group_by(Order.payment_status)
    )).all()

    total_earned = 0.0        # captured
    pending_balance = 0.0     # not captured yet (undelivered / unpaid)
    failed_amount = 0.0
    refunded_amount = 0.0
    for pay_status, amount in summary_rows:
        value = float(amount or 0)
        key = pay_status.value if hasattr(pay_status, "value") else str(pay_status or "")
        if key == "completed":
            total_earned += value
        elif key == "pending":
            pending_balance += value
        elif key == "failed":
            failed_amount += value
        else:  # refunded / partially_refunded
            refunded_amount += value

    # Awaiting payout: delivered + captured orders with no recorded payout yet, plus the
    # earliest due date among them. The settlement ledger is inert today (nothing writes
    # 'paid' rows), so this honestly reports "no payout recorded yet".
    from app.models.settlement_ledger import VendorSettlementLedger
    paid_order_ids = set((await db.execute(
        select(VendorSettlementLedger.order_id).where(
            VendorSettlementLedger.vendor_id == vendor_id,
            VendorSettlementLedger.status == "paid",
        )
    )).scalars().all())

    delivered_orders = (await db.execute(
        select(Order)
        .where(
            Order.id.in_(select(order_ids_subq.c.order_id)),
            Order.delivered_at.isnot(None),
            Order.payment_status == PaymentStatus.COMPLETED,
        )
        .order_by(Order.delivered_at)
    )).scalars().all()

    delivered_shares: dict = {}
    if delivered_orders:
        rows = (await db.execute(
            select(OrderItem.order_id, func.sum(OrderItem.total_price))
            .where(OrderItem.vendor_id == vendor_id, OrderItem.order_id.in_([o.id for o in delivered_orders]))
            .group_by(OrderItem.order_id)
        )).all()
        delivered_shares = {row[0]: float(row[1] or 0) for row in rows}

    awaiting_payout = 0.0
    due_dates = []
    for order in delivered_orders:
        if order.id in paid_order_ids:
            continue
        awaiting_payout += delivered_shares.get(order.id, 0.0)
        due = payout_due_at(order)
        if due:
            due_dates.append(due)

    return {
        "payments": [
            {
                "id": str(o.id),
                "reference": o.order_number,
                "description": f"Order {o.order_number}",
                # This vendor's share of the order (not the whole order total).
                "amount": round(share_by_order.get(o.id, 0.0), 2),
                "order_total": float(o.total_amount or 0),
                "payment_status": o.payment_status.value if o.payment_status else "pending",
                "payment_method": o.payment_method.value if o.payment_method else None,
                "created_at": o.created_at.isoformat() if o.created_at else None,
                "delivered_at": o.delivered_at.isoformat() if o.delivered_at else None,
                "payout_due_at": due.isoformat() if (due := payout_due_at(o)) else None,
            }
            for o in orders
        ],
        "summary": {
            "total_earned": round(total_earned, 2),
            # Delivered + captured, with no payout recorded yet.
            "awaiting_payout": round(awaiting_payout, 2),
            # Not yet delivered/captured (this is NOT escrow).
            "pending_balance": round(pending_balance, 2),
            "failed_amount": round(failed_amount, 2),
            "refunded_amount": round(refunded_amount, 2),
            # Earliest payout due date (delivered_at + 48h); None when nothing is due.
            "next_payout_date": min(due_dates).strftime("%Y-%m-%d") if due_dates else None,
            "payout_window_hours": PAYOUT_WINDOW_HOURS,
        },
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }



### Process a payment for an order
@router.post("/process")
async def process_payment(
    payment_data: dict,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Process payment for an order.
    Expected payment_data:
    {
        "order_id": "uuid",
        "payment_method": "card" | "bank_transfer" | "ussd",
        "card_number": "xxxx" (optional, for card payments),
        "card_expiry": "MM/YY" (optional),
        "card_cvv": "xxx" (optional),
        "bank_code": "xxx" (optional, for bank transfer),
        "amount": 1000.00
    }
    """
    order_id = payment_data.get("order_id")
    payment_method = payment_data.get("payment_method", "card")
    # Optional client-chosen gateway (server remains the amount authority).
    provider = str(payment_data.get("provider", "") or "").strip().lower()
    if provider and provider not in {"flutterwave", "paystack", "monnify"}:
        raise HTTPException(status_code=400, detail="Unsupported payment provider")

    if not order_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="order_id is required"
        )

    # Phase 11: rate-limit payment attempts per user/IP to blunt skimming/brute force.
    client_ip = request.client.host if request.client else "unknown"
    if not await payment_attempt_limit(10, 60, str(current_user.id), client_ip):
        raise HTTPException(status_code=429, detail="Too many payment attempts. Please try again shortly.")

    # Verify order exists and belongs to user
    try:
        uid = UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid order ID")

    result = await db.execute(
        select(Order).options(selectinload(Order.items)).where(Order.id == uid)
    )
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    if str(order.user_id) != str(current_user.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Order does not belong to current user"
        )

    # Phase 13: final order placement requires a verified email (soft gate).
    if not current_user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email to complete this order. Check your inbox for the verification link.",
        )

    if order.payment_status == PaymentStatus.COMPLETED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order has already been paid"
        )

    # Phase 11: NEVER trust a client-supplied amount - the server total is
    # the single source of truth (payment manipulation protection).
    # A client-supplied amount that disagrees with the DB total is a fraud
    # signal and is flagged, not honoured.
    client_amount = payment_data.get("amount")
    server_amount = float(order.total_amount)
    if client_amount is not None and abs(float(client_amount) - server_amount) > 0.01:
        await record_fraud_flag(
            db,
            alert_type="Payment Manipulation",
            description=f"Client supplied amount ₦{client_amount} differs from order total ₦{server_amount} for order {order.order_number}.",
            amount=server_amount,
            user_id=str(current_user.id),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Amount does not match the order total."
        )

    # Initialize payment via Flutterwave (or Paystack fallback, or mock)
    reference = f"BURNCOST-{order.order_number}-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}"
    user_email = current_user.email

    # Phase 11: audit every payment initialization.
    await audit_payment_event(
        db,
        user_id=str(current_user.id),
        action="initialize",
        reference=reference,
        ip=client_ip,
        amount=server_amount,
    )

    payment_result = await payment_service.initialize_payment(
        amount=float(order.total_amount),
        email=user_email,
        reference=reference,
        payment_type=payment_method,
        provider=provider or None,
        metadata={
            "order_id": str(order.id),
            "order_number": order.order_number,
            "user_id": str(current_user.id),
            "payment_method": payment_method,
            "provider": provider,
        }
    )

    if not payment_result.get("success"):
        order.payment_status = PaymentStatus.FAILED
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Payment initialization failed. Please try again."
        )

    provider = payment_result.get("provider", "unknown")

    # If mock mode or Flutterwave returns immediate success, mark as completed
    if provider == "mock" or payment_result.get("status") == "success":
        order.payment_status = PaymentStatus.COMPLETED
        order.payment_method = payment_method
        order.status = "confirmed"

        # Deduct stock + grow vendor volume (shared with /verify and the webhooks
        # so an inline success settles exactly like a redirected payment).
        await _apply_payment_side_effects(db, order)

        # Create payment notification
        notification = Notification(
            user_id=current_user.id,
            type="payment",
            title="Payment Received",
            message=f"Payment of ₦{float(order.total_amount):,.2f} for order {order.order_number} was successful.",
            link="/dashboard/orders",
        )
        db.add(notification)
        await db.commit()

        logger.info(f"Payment processed for order {order_id}: method={payment_method}, amount={server_amount}")

        # Send order confirmation + payment receipt emails in background
        email_items = [
            {"name": item.product_name, "quantity": item.quantity, "price": float(item.total_price)}
            for item in order.items
        ]
        background_tasks.add_task(
            NotificationService().send_order_confirmation,
            email=current_user.email,
            order_number=order.order_number,
            items=email_items,
            total=float(order.total_amount),
        )
        background_tasks.add_task(
            NotificationService().send_payment_receipt,
            email=current_user.email,
            amount=float(order.total_amount),
            reference=reference,
        )

        return {
            "success": True,
            "message": "Payment processed successfully",
            "transaction_id": str(order.id),
            "reference": reference,
            "provider": provider,
            "status": "completed",
        }

    # For redirect-based payments (Flutterwave standard), return authorization URL
    await db.commit()
    return {
        "success": True,
        "message": "Redirect to payment gateway",
        "authorization_url": payment_result.get("authorization_url"),
        "reference": reference,
        "provider": provider,
        "status": "pending",
    }


### Get payment status for an order
@router.get("/status/{order_id}")
async def get_payment_status(
    order_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    if str(order.user_id) != str(current_user.id) and current_user.role not in ["admin", "super_admin"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to view this payment"
        )

    return {
        "order_id": str(order.id),
        "order_number": order.order_number,
        "payment_status": order.payment_status.value if order.payment_status else "pending",
        "payment_method": order.payment_method.value if order.payment_method else None,
        "total_amount": float(order.total_amount),
        "status": order.status.value if order.status else "pending",
    }


### Verify payment by reference (called after redirect from payment gateway)
@router.get("/verify/{reference}")
async def verify_payment(
    reference: str,
    provider: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Verify a payment transaction by reference.
    Called after the user is redirected back from Paystack/Monnify/Flutterwave.
    `provider` selects the gateway that took the payment; when omitted we keep
    the legacy Flutterwave-then-Paystack default.
    """
    gateway = (provider or "flutterwave").strip().lower()
    result = await payment_service.verify_payment(reference, provider=gateway)

    # Delivery-fee payments (SHP-...) settle a ShippingInvoice, never an order.
    if reference.startswith("SHP-") and result.get("success"):
        from app.api.v1.endpoints.delivery_bidding import _SETTLEMENT_MESSAGES
        from app.services import shipping_payment_service
        is_mock_provider = str(result.get("provider") or "").lower() == "mock"
        settlement = await shipping_payment_service.confirm_reference(
            db,
            reference,
            provider=str(result.get("provider") or gateway),
            paid_amount=None if is_mock_provider else _gateway_amount(result.get("amount")),
            provider_reference=str(result.get("id") or reference),
            user_id=str(current_user.id),
        )
        settlement_status = settlement.get("status")
        return {
            **result,
            "applied": settlement_status in ("settled", "already_settled"),
            "shipping": settlement,
            # Same copy as `/delivery/shipping/verify` so both return paths read alike.
            "message": _SETTLEMENT_MESSAGES.get(settlement_status, "Delivery payment recorded."),
        }

    if result.get("success"):
        # Update order status if found. `order` stays None when the reference
        # cannot be mapped, so the response below reports the truth instead of
        # echoing the gateway's "paid" for an order we never settled.
        order = None
        amount_mismatch = False
        if reference.startswith("BURNCOST-"):
            order_number = _order_number_from_reference(reference)
            if order_number:
                order_result = await db.execute(
                    select(Order).options(selectinload(Order.items)).where(Order.order_number == order_number)
                )
                order = order_result.scalar_one_or_none()
                if order and order.payment_status != PaymentStatus.COMPLETED:
                    # Reconcile the gateway amount before settling. The webhooks
                    # already do this; the client-return path must too, otherwise
                    # a checkout initialised with the wrong unit (or a tampered
                    # request) would confirm an order it never paid for.
                    gateway_amount = _gateway_amount(result.get("amount"))
                    # Mock mode reports a fixed ₦100,000 regardless of the order;
                    # never let that placeholder block a local checkout.
                    is_mock_provider = str(result.get("provider") or "").lower() == "mock"
                    amount_mismatch = (
                        not is_mock_provider
                        and _amounts_disagree(gateway_amount, float(order.total_amount))
                    )
                    if amount_mismatch:
                        await record_fraud_flag(
                            db,
                            alert_type="Payment Manipulation",
                            description=f"Verified amount ₦{gateway_amount} differs from order total ₦{float(order.total_amount)} for {order.order_number}.",
                            amount=float(order.total_amount),
                            user_id=str(order.user_id),
                        )
                        logger.warning(
                            "Verify amount mismatch for %s: gateway=%s order=%s",
                            order.order_number, gateway_amount, float(order.total_amount),
                        )
                if order and order.payment_status != PaymentStatus.COMPLETED and not amount_mismatch:
                    order.payment_status = PaymentStatus.COMPLETED
                    order.status = "confirmed"
                    if not order.payment_method:
                        order.payment_method = _payment_method_from_channel(result.get("channel"))
                    # Phase 13: grow vendor volume + deduct stock. Shared with the
                    # webhooks so a redirect settles exactly like an inline payment.
                    await _apply_payment_side_effects(db, order)
                    notification = Notification(
                        user_id=order.user_id,
                        type="payment",
                        title="Payment Received",
                        message=f"Payment of ₦{float(order.total_amount):,.2f} for order {order.order_number} was successful.",
                        link="/dashboard/orders",
                    )
                    db.add(notification)
                    await db.commit()
                    await _maybe_record_capture(
                        db, order_id=order.id,
                        gateway=str(result.get("provider") or ""),
                        amount=float(order.total_amount),
                        provider_reference=str(result.get("id") or reference),
                    )
                    # Audit the client-return verification (mirrors the webhook's
                    # `webhook_verify`) so a "gateway paid but order stuck" case
                    # leaves a trail instead of failing silently.
                    await audit_payment_event(
                        db, user_id=str(order.user_id), action="verify",
                        reference=reference, amount=float(order.total_amount),
                    )

        # Surface the order's real state so the client can tell a settled payment
        # apart from "the gateway was paid but nothing was applied to an order".
        return {
            **result,
            "applied": bool(order and order.payment_status == PaymentStatus.COMPLETED),
            "order_number": order.order_number if order else None,
            "order_status": order.status.value if order is not None and order.status else None,
            "payment_status": order.payment_status.value if order is not None and order.payment_status else None,
        }

    return result


### Flutterwave webhook (for payment callbacks)
@router.post("/webhook/flutterwave")
async def flutterwave_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Handle Flutterwave v3 webhook events.
    Flutterwave sends POST requests to this endpoint for payment status updates.
    """
    import hashlib
    import json

    # Phase 11: fail-closed signature verification - reject when the secret is
    # unset or the signature is absent/invalid (never process an unverified webhook).
    payload_bytes = await request.body()
    signature = request.headers.get("verif-hash", "")
    secret_hash = settings.FLUTTERWAVE_SECRET_HASH
    if not verify_webhook_signature("flutterwave", payload_bytes, signature, secret_hash):
        logger.warning("Invalid/missing Flutterwave webhook signature")
        raise HTTPException(status_code=401, detail="Invalid signature")

    payload = json.loads(payload_bytes)
    event = payload.get("event", "")
    data = payload.get("data", {})

    logger.info(f"Flutterwave webhook received: event={event}")

    if event == "charge.completed" and data.get("status") == "successful":
        tx_ref = data.get("tx_ref", "")

        # Token purchases are quoted in token_purchases; credit the stored quote
        # (never a client-supplied quantity). Idempotent by reference.
        if tx_ref.startswith("TKN-"):
            from app.services.token_service import TokenService
            outcome = await TokenService(db).credit_pending_purchase(
                tx_ref,
                provider="flutterwave",
                paid_amount=float(data.get("amount") or 0) or None,
                provider_reference=str(data.get("id") or ""),
            )
            logger.info(f"Flutterwave webhook: token purchase {tx_ref} -> {outcome.get('status')}")
            return {"status": "ok", "token_purchase": outcome.get("status")}

        # Delivery-fee payments settle a ShippingInvoice (separate from checkout).
        if tx_ref.startswith("SHP-"):
            from app.services import shipping_payment_service
            outcome = await shipping_payment_service.confirm_reference(
                db, tx_ref, provider="flutterwave",
                paid_amount=float(data.get("amount") or 0) or None,
                provider_reference=str(data.get("id") or tx_ref),
            )
            logger.info(f"Flutterwave webhook: shipping payment {tx_ref} -> {outcome.get('status')}")
            return {"status": "ok", "shipping": outcome.get("status")}

        # Extract order reference from tx_ref
        # (format: BURNCOST-{order_number}-{timestamp}; the order number itself
        # contains hyphens, so it must never be recovered by splitting on "-").
        if tx_ref.startswith("BURNCOST-"):
            order_number = _order_number_from_reference(tx_ref) or _order_number_from_metadata(data)
            if order_number:
                # Find order by order_number
                result = await db.execute(
                    select(Order).where(Order.order_number == order_number)
                )
                order = result.scalar_one_or_none()
                if not order:
                    return {"status": "ok"}

                # Phase 11: reconcile gateway amount vs DB order total - never
                # confirm a mismatched amount (payment manipulation protection).
                gateway_amount = float(data.get("amount") or 0)
                order_amount = float(order.total_amount)
                if abs(gateway_amount - order_amount) > 0.01:
                    await record_fraud_flag(
                        db,
                        alert_type="Payment Manipulation",
                        description=f"Webhook amount ₦{gateway_amount} differs from order total ₦{order_amount} for {order.order_number}.",
                        amount=order_amount,
                        user_id=str(order.user_id),
                    )
                    return {"status": "ok", "flagged": True}

                if order.payment_status != PaymentStatus.COMPLETED:
                    order.payment_status = PaymentStatus.COMPLETED
                    order.status = "confirmed"
                    if not order.payment_method:
                        order.payment_method = _payment_method_from_channel(
                            data.get("payment_type") or data.get("channel")
                        )
                    # Deduct stock + grow vendor volume (shared settlement path).
                    await _apply_payment_side_effects(db, order)
                    # Create notification
                    notification = Notification(
                        user_id=order.user_id,
                        type="payment",
                        title="Payment Received",
                        message=f"Payment of ₦{order_amount:,.2f} for order {order.order_number} was successful.",
                        link="/dashboard/orders",
                    )
                    db.add(notification)
                    await db.commit()
                    # Audit the webhook-confirmed payment.
                    await audit_payment_event(db, user_id=str(order.user_id), action="webhook_verify",
                                              reference=tx_ref, amount=order_amount)
                    logger.info(f"Webhook: Payment confirmed for order {order_number}")
                    await _maybe_record_capture(
                        db, order_id=order.id, gateway="flutterwave", amount=gateway_amount,
                        provider_reference=str(data.get("id") or tx_ref),
                        gateway_fee=float(data.get("app_fee") or 0),
                    )

    # A failed delivery-fee charge must release the pending invoice: the buyer's
    # next "Pay delivery fee" would otherwise be superseded into a stale row while
    # the UI kept offering a link that can never settle.
    if event == "charge.completed" and data.get("status") != "successful":
        failed_ref = str(data.get("tx_ref") or "")
        if failed_ref.startswith("SHP-"):
            from app.services import shipping_payment_service
            await shipping_payment_service.mark_failed(db, failed_ref)
            await db.commit()
            logger.info("Flutterwave webhook: shipping payment %s failed", failed_ref)
            return {"status": "ok", "shipping": "failed"}

    return {"status": "ok"}


def _verify_monnify_signature(payload_bytes: bytes, header_sig: str) -> bool:
    """Monnify signs webhooks with SHA-512(secret_key + rawBody) hex in the header."""
    import hashlib
    import hmac
    secret = settings.MONNIFY_SECRET_KEY
    if not secret:
        return False  # fail closed when not configured
    raw = (secret + payload_bytes.decode("utf-8")).encode("utf-8")
    expected = hashlib.sha512(raw).hexdigest()
    # Some setups prefix the signature; strip a possible 'sha512=' / 'Bearer '.
    cleaned = header_sig.strip().replace("Bearer ", "").replace("sha512=", "")
    return hmac.compare_digest(expected, cleaned)


### Monnify webhook (Phase 5) - plug-and-play; verify with test keys on staging.
@router.post("/webhook/monnify")
async def monnify_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Handle Monnify webhook events (payment/debit success).

    Signature is verified fail-closed against MONNIFY_SECRET_KEY. On a successful
    payment for a BURNCOST-<order_number> reference we mark the order completed and
    record the gateway capture (flag-gated). Exact event/field names must be
    confirmed against Monnify's test webhook payloads on staging.
    """
    import hashlib
    import json
    import hmac

    payload_bytes = await request.body()
    signature = request.headers.get("monnify-signature", "") or request.headers.get("authorization", "")
    if not settings.MONNIFY_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Monnify webhook secret is not configured")
    if not _verify_monnify_signature(payload_bytes, signature):
        logger.warning("Invalid/missing Monnify webhook signature")
        raise HTTPException(status_code=401, detail="Invalid signature")

    payload = json.loads(payload_bytes)
    event = (payload.get("eventType") or payload.get("event") or "").upper()
    data = payload.get("data") or payload

    is_success = ("SUCCESS" in event) or (str(data.get("paymentStatus", "")).lower() == "paid") \
        or (str(data.get("transactionStatus", "")).lower() in ("successful", "paid"))

    if is_success:
        tx_ref = (data.get("paymentReference") or data.get("transactionReference")
                  or data.get("tx_ref") or data.get("paymentReference") or "")
        if str(tx_ref).startswith("SHP-"):
            from app.services import shipping_payment_service
            outcome = await shipping_payment_service.confirm_reference(
                db, str(tx_ref), provider="monnify",
                paid_amount=float(data.get("amount") or data.get("amountPaid") or 0) or None,
                provider_reference=str(data.get("transactionReference") or tx_ref),
            )
            logger.info(f"Monnify webhook: shipping payment {tx_ref} -> {outcome.get('status')}")
            return {"status": "ok", "shipping": outcome.get("status")}
        if str(tx_ref).startswith("BURNCOST-"):
            order_number = _order_number_from_reference(str(tx_ref)) or _order_number_from_metadata(data)
            if order_number:
                order = (await db.execute(
                    select(Order).where(Order.order_number == order_number)
                )).scalar_one_or_none()
                if order:
                    gateway_amount = float(data.get("amount") or data.get("amountPaid") or 0)
                    order_amount = float(order.total_amount)
                    if gateway_amount and abs(gateway_amount - order_amount) > 0.01:
                        logger.warning("Monnify amount mismatch for %s", order.order_number)
                        return {"status": "ok", "flagged": True}
                    if order.payment_status != PaymentStatus.COMPLETED:
                        order.payment_status = PaymentStatus.COMPLETED
                        order.status = "confirmed"
                        if not order.payment_method:
                            order.payment_method = _payment_method_from_channel(
                                data.get("paymentMethod") or data.get("channel")
                            )
                        # Deduct stock + grow vendor volume (shared settlement path).
                        await _apply_payment_side_effects(db, order)
                        db.add(Notification(
                            user_id=order.user_id, type="payment",
                            title="Payment Received",
                            message=f"Payment of ₦{order_amount:,.2f} for order {order.order_number} was successful.",
                            link="/dashboard/orders",
                        ))
                        await db.commit()
                        await audit_payment_event(db, user_id=str(order.user_id), action="webhook_verify",
                                                  reference=str(tx_ref), amount=order_amount)
                        await _maybe_record_capture(
                            db, order_id=order.id, gateway="monnify", amount=order_amount,
                            provider_reference=str(data.get("transactionReference") or tx_ref),
                            gateway_fee=float(data.get("fee") or data.get("totalFees") or 0),
                        )
                        logger.info("Monnify: Payment confirmed for order %s", order.order_number)

    # Failed delivery-fee charge: free the pending invoice so the buyer can retry.
    if not is_success:
        failed_ref = str(data.get("paymentReference") or data.get("transactionReference")
                         or data.get("tx_ref") or "")
        if failed_ref.startswith("SHP-"):
            from app.services import shipping_payment_service
            await shipping_payment_service.mark_failed(db, failed_ref)
            await db.commit()
            logger.info("Monnify webhook: shipping payment %s failed", failed_ref)
            return {"status": "ok", "shipping": "failed"}

    return {"status": "ok"}


### Paystack webhook (for payment callbacks)
@router.post("/webhook/paystack")
async def paystack_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Handle Paystack webhook events.
    """
    import hashlib
    import json

    # Phase 11: fail-closed signature verification - never process an unverified webhook.
    payload_bytes = await request.body()
    signature = request.headers.get("x-paystack-signature", "")
    secret = settings.PAYSTACK_SECRET_KEY
    if not verify_webhook_signature("paystack", payload_bytes, signature, secret):
        logger.warning("Invalid/missing Paystack webhook signature")
        raise HTTPException(status_code=401, detail="Invalid signature")

    payload = json.loads(payload_bytes)
    event = payload.get("event", "")

    logger.info(f"Paystack webhook received: event={event}")

    if event == "charge.success":
        data = payload.get("data", {})
        reference = data.get("reference", "")

        # Token purchases: credit the stored quote (idempotent by reference).
        if reference.startswith("TKN-"):
            from app.services.token_service import TokenService
            outcome = await TokenService(db).credit_pending_purchase(
                reference,
                provider="paystack",
                paid_amount=float(data.get("amount") or 0) / 100.0 or None,  # kobo -> naira
                provider_reference=str(data.get("id") or ""),
            )
            logger.info(f"Paystack webhook: token purchase {reference} -> {outcome.get('status')}")
            return {"status": "ok", "token_purchase": outcome.get("status")}

        # Delivery-fee payments settle a ShippingInvoice (separate from checkout).
        if reference.startswith("SHP-"):
            from app.services import shipping_payment_service
            outcome = await shipping_payment_service.confirm_reference(
                db, reference, provider="paystack",
                paid_amount=float(data.get("amount") or 0) / 100.0 or None,  # kobo -> naira
                provider_reference=str(data.get("id") or reference),
            )
            logger.info(f"Paystack webhook: shipping payment {reference} -> {outcome.get('status')}")
            return {"status": "ok", "shipping": outcome.get("status")}

        if reference.startswith("BURNCOST-"):
            order_number = _order_number_from_reference(reference) or _order_number_from_metadata(data)
            if order_number:
                result = await db.execute(
                    select(Order).where(Order.order_number == order_number)
                )
                order = result.scalar_one_or_none()
                if not order:
                    return {"status": "ok"}

                # Phase 11: reconcile gateway amount vs DB order total - never
                # confirm a mismatched amount (payment manipulation protection).
                gateway_amount = float(data.get("amount") or 0) / 100.0  # Paystack returns kobo
                order_amount = float(order.total_amount)
                if abs(gateway_amount - order_amount) > 0.01:
                    await record_fraud_flag(
                        db,
                        alert_type="Payment Manipulation",
                        description=f"Paystack webhook amount ₦{gateway_amount} differs from order total ₦{order_amount} for {order.order_number}.",
                        amount=order_amount,
                        user_id=str(order.user_id),
                    )
                    return {"status": "ok", "flagged": True}

                if order.payment_status != PaymentStatus.COMPLETED:
                    order.payment_status = PaymentStatus.COMPLETED
                    order.status = "confirmed"
                    if not order.payment_method:
                        order.payment_method = _payment_method_from_channel(data.get("channel"))
                    # Deduct stock + grow vendor volume (shared settlement path).
                    await _apply_payment_side_effects(db, order)
                    notification = Notification(
                        user_id=order.user_id,
                        type="payment",
                        title="Payment Received",
                        message=f"Payment of ₦{order_amount:,.2f} for order {order.order_number} was successful.",
                        link="/dashboard/orders",
                    )
                    db.add(notification)
                    await db.commit()
                    await audit_payment_event(db, user_id=str(order.user_id), action="webhook_verify",
                                              reference=reference, amount=order_amount)
                    # Phase 5: record the capture so settlement pays out on the
                    # gateway that actually captured the funds (flag-gated).
                    await _maybe_record_capture(
                        db, order_id=order.id, gateway="paystack", amount=gateway_amount,
                        provider_reference=str(data.get("id") or reference),
                        gateway_fee=float(data.get("fees") or 0) / 100.0,  # kobo -> naira
                    )
                    logger.info(f"Webhook: Payment confirmed for order {order_number}")

    # Failed delivery-fee charge: free the pending invoice so the buyer can retry.
    if event == "charge.failed":
        failed_ref = str(payload.get("data", {}).get("reference") or "")
        if failed_ref.startswith("SHP-"):
            from app.services import shipping_payment_service
            await shipping_payment_service.mark_failed(db, failed_ref)
            await db.commit()
            logger.info("Paystack webhook: shipping payment %s failed", failed_ref)
            return {"status": "ok", "shipping": "failed"}

    return {"status": "ok"}


### Initiate a refund (admin only)
@router.post("/refund/{order_id}")
async def initiate_refund(
    order_id: UUID,
    reason: Optional[str] = Query(None),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    if order.payment_status != PaymentStatus.COMPLETED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order has not been paid yet"
        )

    order.payment_status = PaymentStatus.REFUNDED
    order.status = "refunded"
    order.admin_notes = f"Refund initiated. Reason: {reason or 'No reason provided'}"
    await db.commit()

    logger.info(f"Refund initiated for order {order_id} by admin {current_admin.id}")

    return {
        "success": True,
        "message": "Refund initiated successfully",
        "order_id": str(order.id),
        "payment_status": "refunded",
    }
