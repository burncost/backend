"""Central pricing engine (Phase 2) - platform-margin infusion, VAT and the
single platform margin (no client/vendor revenue split).

Design decisions (approved):

* **Basis = Option B - the vendor's EFFECTIVE selling price.** Margin is charged
  on the price the vendor actually offers (`discount_price` when one exists, else
  `base_price`), never on the struck-through market price.
* **`fee_model` is honoured per category.**
    - ``percentage`` -> ``total_price x platform_margin%``
      (``platform_margin`` is stored as a PERCENT, e.g. ``5.00`` = 5%)
    - ``fixed``      -> ``fee_fixed x quantity``
      (``fee_fixed`` is stored in Naira, e.g. ``200`` = ₦200/bag)
    - ``service``    -> treated exactly like ``percentage`` (services are quoted as
      a margin on the service value).
  Unknown/blank models degrade to ``percentage`` so pricing can never fail closed.
* **Final margin = configured margin x 1.5.** The admin sets a base margin per
  category; the platform actually charges ``margin_multiplier()`` (1.5 by default,
  admin-overridable through `system_settings`) times that figure. ``percentage``
  categories store a PERCENT, so 3% -> 4.5%; ``fixed`` categories store Naira per
  unit, so ₦200 -> ₦300.
* **Vendor discount determines who bears what.** Every listing carries a required,
  server-validated `vendor_discount` (Naira per unit) that can never exceed the
  final margin. The buyer is charged ``margin - discount`` (the ``platform_fee``
  line) and the vendor's payout is reduced by ``discount`` (the ``vendor_fee``
  line), so ``platform_fee + vendor_fee == final margin`` on every line, always.
* **One builder price.** ``builder_price = vendor_price + final_margin - discount``
  is computed here and returned by the product/cart APIs, so every surface shows
  the same number and no client re-derives it.
* **VAT** is charged on ``subtotal + platform_fee`` by default (the buyer's
  platform-fee line), and is admin-switchable plus admin-scoped via `vat_base`
  (``subtotal_plus_margin`` | ``subtotal``).

Money is handled with :class:`decimal.Decimal` and rounded half-up to 2dp via
:func:`q2`, matching the ``Numeric(15, 2)`` columns.

Nothing here writes to the database; callers pass in already-loaded items.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.services import runtime_settings

CENT = Decimal("0.01")
HUNDRED = Decimal("100")
DEFAULT_MARGIN_PERCENT = Decimal("5.00")
#: Final margin = configured margin x this multiplier (admin-overridable setting).
DEFAULT_MARGIN_MULTIPLIER = Decimal("1.5")
VAT_BASES = ("subtotal_plus_margin", "subtotal")


def q2(value: Any) -> Decimal:
    """Round a money value to 2dp, half-up (matches Numeric(15, 2) storage)."""
    if isinstance(value, Decimal):
        dec = value
    else:
        dec = Decimal(str(value if value is not None else 0))
    return dec.quantize(CENT, rounding=ROUND_HALF_UP)


def f2(value: Any) -> float:
    """Decimal -> float for JSON responses (existing API shape stays float)."""
    return float(q2(value))


# ── Configuration ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PricingConfig:
    """Effective (admin-overridable) pricing configuration."""

    vat_enabled: bool
    vat_rate: Decimal          # percent
    vat_base: str              # subtotal_plus_margin | subtotal


def load_pricing_config() -> PricingConfig:
    """Read the effective pricing config (DB overrides already cached by now)."""
    vat_base = (runtime_settings.get_str("vat_base", "subtotal_plus_margin") or "").strip().lower()
    if vat_base not in VAT_BASES:
        vat_base = "subtotal_plus_margin"
    return PricingConfig(
        vat_enabled=runtime_settings.get_bool("vat_enabled", True),
        vat_rate=runtime_settings.get_decimal("vat_rate", Decimal("7.5")),
        vat_base=vat_base,
    )


def margin_multiplier() -> Decimal:
    """Multiplier applied to every configured margin (1.5 by default).

    Read from `system_settings` so an admin can change it without a deploy; a
    nonsense (<= 0) override falls back to the documented default so pricing can
    never silently become free.
    """
    value = runtime_settings.get_decimal("margin_multiplier", DEFAULT_MARGIN_MULTIPLIER)
    return value if value > 0 else DEFAULT_MARGIN_MULTIPLIER


# ── Category fee resolution ─────────────────────────────────────────────────

@dataclass(frozen=True)
class CategoryFee:
    category_id: Optional[str]
    fee_model: str
    platform_margin: Decimal   # percent
    fee_fixed: Decimal         # naira per unit


def _category_fee_from_row(row: Optional[Category]) -> CategoryFee:
    if row is None:
        return CategoryFee(None, "percentage", DEFAULT_MARGIN_PERCENT, Decimal("0"))
    model = (row.fee_model or "percentage").strip().lower()
    if model not in ("percentage", "fixed", "service"):
        model = "percentage"
    return CategoryFee(
        category_id=str(row.id),
        fee_model=model,
        platform_margin=Decimal(str(row.platform_margin)) if row.platform_margin is not None else DEFAULT_MARGIN_PERCENT,
        fee_fixed=Decimal(str(row.fee_fixed)) if row.fee_fixed is not None else Decimal("0"),
    )


async def load_category_fees(
    db: Optional[AsyncSession], category_ids: Iterable[Optional[str]]
) -> dict[str, CategoryFee]:
    """Bulk-load fee data for the categories referenced by a basket.

    Returns a mapping of ``str(category_id) -> CategoryFee``. Categories that are
    missing (or a ``None`` db for pure unit tests) fall back to the default fee.
    """
    wanted = {str(c) for c in category_ids if c}
    if db is None or not wanted:
        return {}
    rows = (await db.execute(select(Category).where(Category.id.in_(wanted)))).scalars().all()
    return {str(row.id): _category_fee_from_row(row) for row in rows}


def fee_from_category_row(row: Optional[Category]) -> CategoryFee:
    """Public wrapper: a loaded `Category` row (or None) -> :class:`CategoryFee`."""
    return _category_fee_from_row(row)


async def load_category_fee(db: AsyncSession, category_id: Any) -> CategoryFee:
    """Fee for a single category id, falling back to the default when unresolved."""
    if category_id is None:
        return _category_fee_from_row(None)
    fees = await load_category_fees(db, [category_id])
    return fee_for(str(category_id), fees)


def fee_for(category_id: Optional[str], fees: Mapping[str, CategoryFee]) -> CategoryFee:
    """Fee for one item, defaulting when the category is unknown."""
    if category_id is not None:
        found = fees.get(str(category_id))
        if found is not None:
            return found
    return CategoryFee(None, "percentage", DEFAULT_MARGIN_PERCENT, Decimal("0"))


# ── Margin maths ────────────────────────────────────────────────────────────

def unit_final_margin(unit_price: Any, fee: CategoryFee) -> Decimal:
    """Final margin for ONE unit of a line, after the platform multiplier.

    ``percentage`` / ``service`` -> ``unit_price x (platform_margin x M) %``
    ``fixed``                    -> ``fee_fixed x M`` (Naira per unit)

    This is also the cap a vendor's discount can never exceed.
    """
    multiplier = margin_multiplier()
    if fee.fee_model == "fixed" and fee.fee_fixed > 0:
        return q2(fee.fee_fixed * multiplier)
    return q2(Decimal(str(unit_price or 0)) * (fee.platform_margin * multiplier / HUNDRED))


def final_margin_percent(unit_price: Any, fee: CategoryFee) -> Decimal:
    """The final margin expressed as a PERCENT of the unit price (2dp).

    For ``fixed`` categories this is the equivalent percentage, so the UI can show
    one consistent number next to the Naira cap.
    """
    price = q2(unit_price)
    if price <= 0:
        return Decimal("0")
    return q2((unit_final_margin(price, fee) / price) * HUNDRED)


def compute_item_margin(unit_price: Any, quantity: int, fee: CategoryFee) -> Decimal:
    """Total final platform margin for one line, honouring the category's fee model."""
    qty = int(quantity or 0)
    if qty <= 0:
        return Decimal("0")
    return q2(unit_final_margin(unit_price, fee) * qty)


def capped_vendor_discount(
    unit_price: Any, fee: CategoryFee, vendor_discount: Any
) -> Decimal:
    """Vendor discount for ONE unit, clamped to ``[0, unit_final_margin]``.

    The discount is the vendor's own contribution to the deal: it is what the
    buyer pays less than ``vendor_price + final_margin`` and exactly what comes out
    of the vendor's payout. Clamping here (not only at write time) means a later
    margin/price change can never produce a negative platform fee.
    """
    if vendor_discount in (None, "", 0):
        return Decimal("0")
    discount = q2(vendor_discount)
    if discount <= 0:
        return Decimal("0")
    return min(discount, unit_final_margin(unit_price, fee))


def compute_item_discount(
    unit_price: Any, quantity: int, fee: CategoryFee, vendor_discount: Any
) -> Decimal:
    """Total vendor-borne discount for one line (``capped unit discount x qty``)."""
    qty = int(quantity or 0)
    if qty <= 0:
        return Decimal("0")
    return q2(capped_vendor_discount(unit_price, fee, vendor_discount) * qty)


def builder_pricing(
    unit_price: Any, fee: CategoryFee, vendor_discount: Any = 0
) -> dict:
    """Builder-facing unit prices for one listing (the single source of truth).

    ``builder_price = vendor_price + final_margin - vendor_discount``
    ``builder_regular_price = vendor_price + final_margin`` (before the discount)
    """
    vendor_price = q2(unit_price)
    margin = unit_final_margin(vendor_price, fee)
    discount = capped_vendor_discount(vendor_price, fee, vendor_discount)
    return {
        "margin_type": fee.fee_model,
        "vendor_price": vendor_price,
        "final_margin": margin,
        "final_margin_percent": final_margin_percent(vendor_price, fee),
        "vendor_discount": discount,
        "builder_price": q2(vendor_price + margin - discount),
        "builder_regular_price": q2(vendor_price + margin),
    }


def builder_pricing_fields(
    unit_price: Any, fee: CategoryFee, vendor_discount: Any = 0
) -> dict:
    """:func:`builder_pricing` as JSON-ready floats for API responses."""
    prices = builder_pricing(unit_price, fee, vendor_discount)
    return {
        key: (f2(value) if isinstance(value, Decimal) else value)
        for key, value in prices.items()
    }


# ── Result shapes ───────────────────────────────────────────────────────────

@dataclass
class PricingLine:
    product_id: Optional[str]
    product_name: str
    quantity: int
    unit_price: Decimal
    total_price: Decimal
    fee_model: str
    platform_margin: Decimal   # percent (0 for fixed-fee lines)
    fee_fixed: Decimal
    margin: Decimal            # total FINAL margin for the line (already x multiplier)
    vendor_discount: Decimal = Decimal("0")   # total vendor-borne discount (payout deduction)
    client_fee: Decimal = Decimal("0")        # margin - discount, charged to the buyer
    vendor_fee: Decimal = Decimal("0")        # == vendor_discount (vendor payout deduction)
    builder_price: Decimal = Decimal("0")     # per-unit price the buyer pays
    builder_regular_price: Decimal = Decimal("0")  # per-unit before the discount


@dataclass
class OrderPricing:
    subtotal: Decimal
    platform_fee: Decimal       # charged to the buyer (margin - vendor discount)
    vendor_fee: Decimal         # deducted from the vendor payout (== vendor discount)
    platform_margin_total: Decimal
    shipping_fee: Decimal
    vat_enabled: bool
    vat_rate: Decimal
    vat_base: str
    vat_base_amount: Decimal
    vat_amount: Decimal
    discount_amount: Decimal
    promo_discount: Decimal
    total_amount: Decimal
    vendor_discount_total: Decimal = Decimal("0")
    lines: list[PricingLine] = field(default_factory=list)
    breakdown: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        """JSON-friendly view (floats), matching the existing API conventions."""
        return {
            "subtotal": f2(self.subtotal),
            "platform_fee": f2(self.platform_fee),
            "vendor_fee": f2(self.vendor_fee),
            "vendor_discount_total": f2(self.vendor_discount_total),
            "platform_margin_total": f2(self.platform_margin_total),
            "shipping_fee": f2(self.shipping_fee),
            "vat_enabled": self.vat_enabled,
            "vat_rate": f2(self.vat_rate),
            "vat_base": self.vat_base,
            "vat_base_amount": f2(self.vat_base_amount),
            "vat_amount": f2(self.vat_amount),
            "discount_amount": f2(self.discount_amount),
            "promo_discount": f2(self.promo_discount),
            "total_amount": f2(self.total_amount),
            "breakdown": self.breakdown,
        }


def compute_order_pricing(
    items: Sequence[Mapping[str, Any]],
    fees: Mapping[str, CategoryFee],
    cfg: Optional[PricingConfig] = None,
    *,
    shipping_fee: Any = 0,
    discount_amount: Any = 0,
    promo_discount: Any = 0,
) -> OrderPricing:
    """Price a basket.

    ``items`` entries need: ``product_id``, ``category_id``, ``product_name``,
    ``quantity``, ``unit_price`` (the vendor's effective selling price) and
    ``total_price``. ``vendor_discount`` (Naira per unit) is optional and is
    clamped to the line's final margin, so it can never produce a negative fee.
    """
    cfg = cfg or load_pricing_config()
    shipping = q2(shipping_fee)
    discount = q2(discount_amount)
    promo = q2(promo_discount)

    lines: list[PricingLine] = []
    breakdown: list[dict] = []
    subtotal = Decimal("0")
    margin_total = Decimal("0")
    vendor_discount_total = Decimal("0")

    for item in items:
        qty = int(item.get("quantity") or 0)
        unit_price = q2(item.get("unit_price"))
        line_total = q2(item.get("total_price", unit_price * qty))
        fee = fee_for(item.get("category_id"), fees)
        margin = compute_item_margin(unit_price, qty, fee)
        line_discount = compute_item_discount(unit_price, qty, fee, item.get("vendor_discount"))
        # Buyer pays the margin net of the discount; the vendor's payout absorbs
        # exactly the discount, so the two always reconcile to the full margin.
        client_fee = q2(margin - line_discount)
        prices = builder_pricing(unit_price, fee, item.get("vendor_discount"))

        subtotal += line_total
        margin_total += margin
        vendor_discount_total += line_discount
        lines.append(PricingLine(
            product_id=str(item.get("product_id")) if item.get("product_id") else None,
            product_name=str(item.get("product_name") or ""),
            quantity=qty,
            unit_price=unit_price,
            total_price=line_total,
            fee_model=fee.fee_model,
            platform_margin=fee.platform_margin,
            fee_fixed=fee.fee_fixed,
            margin=margin,
            vendor_discount=line_discount,
            client_fee=client_fee,
            vendor_fee=line_discount,
            builder_price=prices["builder_price"],
            builder_regular_price=prices["builder_regular_price"],
        ))

    subtotal = q2(subtotal)
    margin_total = q2(margin_total)
    vendor_discount_total = q2(vendor_discount_total)
    client_fee = q2(margin_total - vendor_discount_total)
    vendor_fee = vendor_discount_total

    for line in lines:
        breakdown.append({
            "product_name": line.product_name,
            "fee_model": line.fee_model,
            "margin_pct": f2(line.platform_margin),
            "fee_fixed": f2(line.fee_fixed),
            "margin": f2(line.margin),
            "vendor_discount": f2(line.vendor_discount),
            "client_fee": f2(line.client_fee),
            "vendor_fee": f2(line.vendor_fee),
            "builder_price": f2(line.builder_price),
            "builder_regular_price": f2(line.builder_regular_price),
        })

    vat_base_amount = subtotal + client_fee if cfg.vat_base == "subtotal_plus_margin" else subtotal
    vat_amount = q2(vat_base_amount * (cfg.vat_rate / HUNDRED)) if cfg.vat_enabled else Decimal("0")

    total = q2(subtotal + client_fee + shipping + vat_amount - discount - promo)

    return OrderPricing(
        subtotal=subtotal,
        platform_fee=client_fee,
        vendor_fee=vendor_fee,
        platform_margin_total=margin_total,
        shipping_fee=shipping,
        vat_enabled=cfg.vat_enabled,
        vat_rate=cfg.vat_rate,
        vat_base=cfg.vat_base,
        vat_base_amount=q2(vat_base_amount),
        vat_amount=vat_amount,
        discount_amount=discount,
        promo_discount=promo,
        total_amount=total,
        vendor_discount_total=vendor_discount_total,
        lines=lines,
        breakdown=breakdown,
    )


def item_key(item: Any, index: int = 0) -> str:
    """Stable lookup key for one basket line.

    Per-line vendor deductions must be matched back to the exact line that
    produced them (the escrow release pays vendors line by line). Real OrderItems
    carry an `id`; the lightweight dicts used by the pricing tests may not, so
    the position in the basket is the fallback.
    """
    item_id = getattr(item, "id", None)
    if item_id is None and isinstance(item, Mapping):
        item_id = item.get("id")
    return str(item_id) if item_id is not None else f"idx:{index}"


async def item_platform_margins(db: AsyncSession, items: Sequence[Any]) -> list[Decimal]:
    """Total FINAL platform margin for each line, resolved from the category fee model.

    Shared primitive behind both the order-level settlement deduction and the
    per-line escrow deduction, so the two can never drift apart. Resolution is
    best-effort: an unknown product/category falls back to the default fee.
    """
    rows = await _product_fee_rows(db, items)
    line_items = list(items)
    fees = await load_category_fees(db, [cid for cid, _discount in rows.values()])

    return [
        compute_item_margin(
            getattr(item, "unit_price", 0),
            getattr(item, "quantity", 0),
            fee_for(rows.get(str(getattr(item, "product_id", "")), (None, None))[0], fees),
        )
        for item in line_items
    ]


async def _product_fee_rows(db: AsyncSession, items: Sequence[Any]) -> dict[str, tuple]:
    """``str(product_id) -> (category_id, vendor_discount)`` for a basket.

    One query for the whole basket; unresolvable products simply stay missing and
    fall back to the default category fee elsewhere.
    """
    from app.models.product import Product

    product_ids = [getattr(i, "product_id", None) for i in list(items)]
    product_ids = [pid for pid in product_ids if pid is not None]
    if not product_ids:
        return {}

    rows = (await db.execute(
        select(Product.id, Product.category_id, Product.vendor_discount)
        .where(Product.id.in_(product_ids))
    )).all()
    return {
        str(pid): ((str(cid) if cid else None), discount)
        for pid, cid, discount in rows
    }


async def vendor_margins_by_item(db: AsyncSession, items: Sequence[Any]) -> dict[str, Decimal]:
    """Vendor-borne deduction PER LINE, keyed by :func:`item_key`.

    New orders snapshot the vendor-funded discount on the order line, so the
    payout uses exactly the amount charged at checkout even if the listing or
    the category margin changes later. Legacy lines without a snapshot fall back
    to recomputing the listing's required discount (best effort).
    """
    line_items = list(items)
    result: dict[str, Decimal] = {}
    missing: list[tuple[int, Any]] = []

    for index, item in enumerate(line_items):
        snapshot = getattr(item, "vendor_discount", None)
        if snapshot is None:
            missing.append((index, item))
        else:
            result[item_key(item, index)] = q2(max(Decimal(str(snapshot)), Decimal("0")))

    if not missing:
        return result

    rows = await _product_fee_rows(db, [item for _index, item in missing])
    fees = await load_category_fees(db, [cid for cid, _discount in rows.values()])

    for index, item in missing:
        category_id, discount = rows.get(str(getattr(item, "product_id", "")), (None, None))
        result[item_key(item, index)] = compute_item_discount(
            getattr(item, "unit_price", 0),
            getattr(item, "quantity", 0),
            fee_for(category_id, fees),
            discount,
        )
    return result


async def vendor_discounts_by_item(db: AsyncSession, items: Sequence[Any]) -> dict[str, Decimal]:
    """Alias of :func:`vendor_margins_by_item` under its new, explicit name."""
    return await vendor_margins_by_item(db, items)


async def vendor_margin_for_items(db: AsyncSession, items: Sequence[Any]) -> Decimal:
    """Total vendor-borne deduction (sum of the order lines' vendor discounts).

    At checkout the buyer pays ``final margin - vendor discount`` on top of the
    vendor's selling price, and that same discount is deducted from the vendor's
    settlement payout. Snapshot values win; legacy lines are recomputed from
    Product -> Category + Product.vendor_discount.

    Best-effort: returns 0 when items cannot be resolved.
    """
    line_items = list(items)
    result = await vendor_margins_by_item(db, line_items)
    return q2(sum(result.values(), Decimal("0")))


async def order_pricing_breakdown(
    db: AsyncSession, order: Any
) -> OrderPricing:
    """Restate an order's full pricing from its own items.

    `orders` does not persist the per-product platform fee, so the buyer's fee,
    the vendor's deduction and VAT are recomputed here from Product -> Category
    and the *live* configuration. Callers must present the result as
    "current config", which is why the admin view shows it next to the amounts
    actually charged at checkout (and the per-line snapshots).
    """
    line_items = list(getattr(order, "items", None) or [])
    rows = await _product_fee_rows(db, line_items)

    items = [
        {
            "product_id": i.product_id,
            "category_id": rows.get(str(i.product_id), (None, None))[0],
            "product_name": i.product_name,
            "quantity": i.quantity,
            "unit_price": i.unit_price,
            "total_price": i.total_price,
            # The listing's own required discount (Naira per unit).
            "vendor_discount": rows.get(str(i.product_id), (None, None))[1],
        }
        for i in line_items
    ]

    fees = await load_category_fees(db, [i["category_id"] for i in items])
    return compute_order_pricing(
        items,
        fees,
        shipping_fee=getattr(order, "shipping_fee", 0) or 0,
        discount_amount=getattr(order, "discount_amount", 0) or 0,
        promo_discount=getattr(order, "promo_discount", 0) or 0,
    )

