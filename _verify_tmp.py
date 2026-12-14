"""TEMPORARY verification harness (pymongo import is unusably slow here).

Stubs pymongo/motor so the pure-pricing module can be imported, then replays the
expectations from tests/test_pricing_margin.py. Delete after use.
"""
import sys
import types
import traceback
from decimal import Decimal

LOG = open("_verify.log", "w", encoding="utf-8")


def say(msg):
    LOG.write(str(msg) + "\n")
    LOG.flush()


say("start")

for _name in ("pymongo", "pymongo.errors", "motor", "motor.motor_asyncio"):
    sys.modules[_name] = types.ModuleType(_name)


class _Stub:
    pass


_ma = sys.modules["motor.motor_asyncio"]
_ma.AsyncIOMotorClient = _Stub
_ma.AsyncIOMotorDatabase = _Stub
_ma.AsyncIOMotorCollection = _Stub

try:
    from app.services import pricing_service as p

    say("imports ok")

    percent = p.CategoryFee("c-pct", "percentage", Decimal("5.00"), Decimal("0"))
    fixed = p.CategoryFee("c-fixed", "fixed", Decimal("1.50"), Decimal("200"))
    three = p.CategoryFee("c-3pct", "percentage", Decimal("3.00"), Decimal("0"))

    assert p.unit_final_margin(Decimal("10000"), fixed) == Decimal("300.00")
    assert p.compute_item_margin(Decimal("10000"), 10, fixed) == Decimal("3000.00")
    assert p.compute_item_margin(Decimal("9000"), 20, percent) == Decimal("13500.00")
    assert p.final_margin_percent(Decimal("100000"), three) == Decimal("4.50")
    assert p.unit_final_margin(Decimal("100000"), three) == Decimal("4500.00")
    service = p.CategoryFee("s", "service", Decimal("6.50"), Decimal("0"))
    assert p.compute_item_margin(Decimal("100000"), 1, service) == Decimal("9750.00")
    say("fee_model ok")

    prices = p.builder_pricing(Decimal("100000"), three, Decimal("1000"))
    assert prices["final_margin"] == Decimal("4500.00"), prices
    assert prices["builder_price"] == Decimal("103500.00"), prices
    assert prices["builder_regular_price"] == Decimal("104500.00"), prices
    fp = p.builder_pricing(Decimal("10000"), fixed, Decimal("100"))
    assert fp["final_margin"] == Decimal("300.00"), fp
    assert fp["builder_price"] == Decimal("10200.00"), fp
    assert p.capped_vendor_discount(Decimal("100000"), three, Decimal("9000")) == Decimal("4500.00")
    assert p.builder_pricing(Decimal("100000"), three, Decimal("9000"))["builder_price"] == Decimal("100000.00")
    assert p.compute_item_discount(Decimal("1000"), 3, percent, None) == Decimal("0.00")
    np_ = p.builder_pricing(Decimal("1000"), percent, None)
    assert np_["builder_price"] == np_["builder_regular_price"] == Decimal("1075.00"), np_
    say("builder pricing ok")

    def item(cat, price, qty, discount=None):
        row = {
            "product_id": "p-" + cat,
            "category_id": cat,
            "product_name": "Item",
            "quantity": qty,
            "unit_price": Decimal(str(price)),
            "total_price": Decimal(str(price)) * qty,
        }
        if discount is not None:
            row["vendor_discount"] = discount
        return row

    r = p.compute_order_pricing([item("c-pct", "1000", 10, Decimal("50"))], {"c-pct": percent})
    assert (r.platform_margin_total, r.platform_fee, r.vendor_fee) == (
        Decimal("750.00"),
        Decimal("250.00"),
        Decimal("500.00"),
    ), (r.platform_margin_total, r.platform_fee, r.vendor_fee)
    say("split ok")

    r2 = p.compute_order_pricing([item("c-pct", "1000", 10)], {"c-pct": percent})
    assert (r2.platform_margin_total, r2.platform_fee, r2.vendor_fee) == (
        Decimal("750.00"),
        Decimal("750.00"),
        Decimal("0.00"),
    ), (r2.platform_margin_total, r2.platform_fee, r2.vendor_fee)
    r3 = p.compute_order_pricing([item("c-fixed", "10000", 10)], {"c-fixed": fixed})
    assert (r3.platform_margin_total, r3.platform_fee, r3.vendor_fee) == (
        Decimal("3000.00"),
        Decimal("3000.00"),
        Decimal("0.00"),
    ), (r3.platform_margin_total, r3.platform_fee, r3.vendor_fee)
    r4 = p.compute_order_pricing([item("missing", "1000", 1)], {})
    assert r4.platform_margin_total == Decimal("75.00"), r4.platform_margin_total
    say("no-discount / fixed / fallback ok")

    r5 = p.compute_order_pricing(
        [item("c-pct", "1000", 10), item("c-fixed", "10000", 2)],
        {"c-pct": percent, "c-fixed": fixed},
    )
    say(f"mixed total={r5.platform_margin_total} vat_base={r5.vat_base_amount} vat={r5.vat_amount}")
    assert r5.platform_margin_total == Decimal("1350.00"), r5.platform_margin_total
    assert r5.vat_base_amount == Decimal("10750.00"), r5.vat_base_amount
    assert r5.vat_amount == Decimal("806.25"), r5.vat_amount
    say("mixed basket + VAT ok")

    import app.services.runtime_settings as rs

    rs._cache["vat_percent"] = "10"
    try:
        r6 = p.compute_order_pricing(
            [item("c-pct", "1000", 10), item("c-fixed", "10000", 2)],
            {"c-pct": percent, "c-fixed": fixed},
        )
        assert r6.vat_amount == Decimal("1075.00"), r6.vat_amount
        say("vat 10% ok")
    finally:
        rs._cache.pop("vat_percent", None)

    say("ALL PRICING ASSERTIONS PASS")
except Exception:
    say("FAILURE\n" + traceback.format_exc())
