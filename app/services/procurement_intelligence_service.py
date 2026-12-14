"""Procurement Intelligence Service - DB-verified comparison, history, range,
quotation analysis, savings, and procurement score.

All prices trace to the DB (material_rates / material_rate_history / products).
No Gemini-invented prices. When DB data is insufficient, quality-based flags
("insufficient_data") are returned instead of invented numbers.
"""
import logging
import asyncio
import re
import time
from typing import Dict, List, Optional, Any
from decimal import Decimal
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from app.services.price_service import LIVE_SOURCE, PROMOTED_SOURCE, normalize_state
from app.services.online_average_prices import normalize_unit

logger = logging.getLogger(__name__)

# Phase 10: tiny in-process TTL cache for verified offers. Keyed by
# (description, city) so repeated price lookups skip the DB for a short window.
_VERIFIED_OFFERS_CACHE: Dict[tuple, tuple] = {}
_VERIFIED_OFFERS_TTL = 60
_VERIFIED_OFFERS_LOCK = asyncio.Lock()

# Market benchmark (the Nigerian-market side of a comparison): a live online
# price search is an external call, so a benchmark is cached per query for a few
# minutes and reused by follow-up questions instead of paying twice.
_MARKET_BENCHMARK_CACHE: Dict[tuple, tuple] = {}
_MARKET_BENCHMARK_TTL = 600
_MARKET_BENCHMARK_LOCK = asyncio.Lock()


# Generic words that carry no material identity: they must not be the only reason
# a rate matches (otherwise "sheet" would match a PVC Ceiling Sheet for a
# stone-coated roofing query, and the price range would be misleading).
_RATE_STOPWORDS = {
    "sheet", "sheets", "bag", "bags", "roll", "rolls", "piece", "pieces",
    "per", "the", "and", "for", "of", "with", "type", "grade", "size",
}

# Dimension/measurement tokens express size, not material identity. They must
# never be the only reason a rate matches - otherwise "12mm plywood" answers a
# "12mm iron rods" query - but they still pin down the size.
_DIMENSION_TOKEN = re.compile(r"^\d+(\.\d+)?(mm|cm|m|kg|g|l|ml|ft|inch|in)?$|^\d+x\d+$")


def _rate_matches(rates, description: str):
    """Match material_rates rows against a description.

    Strict pass: every token must appear (highest precision). Loose fallback:
    every dimension token plus at least one material token must appear, so
    colloquial queries ("12mm iron rods" -> "12mm Reinforcement Rod") resolve
    without dragging in unrelated materials that merely share a size.
    """
    tokens = [t for t in re.split(r"[\s,/\-]+", (description or "").lower()) if len(t) > 3]
    if not tokens:
        return []
    dimensions = [t for t in tokens if _DIMENSION_TOKEN.match(t)]
    distinctive = [t for t in tokens if t not in dimensions and t not in _RATE_STOPWORDS]

    def _has(name: str, token: str) -> bool:
        # Whole-word match: a raw substring test matches "cement" inside
        # "reinfor-cement" (reinforcement rod), so boundaries are required.
        return re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", name) is not None

    def _hit(name: str, token: str) -> bool:
        """Token match tolerating a trailing plural ("rods" -> "rod")."""
        return _has(name, token) or (token.endswith("s") and _has(name, token[:-1]))

    strict = [r for r in rates if all(_hit(r.material_name.lower(), t) for t in tokens)]
    if strict:
        return strict

    def _loose_ok(name: str) -> bool:
        if not all(_hit(name, t) for t in dimensions):
            return False
        if distinctive:
            return any(_hit(name, t) for t in distinctive)
        return True

    return [r for r in rates if _loose_ok(r.material_name.lower())]


class ProcurementIntelligenceService:
    """DB-verified procurement intelligence operations."""

    def __init__(self, pg_db: Optional[AsyncSession] = None):
        self.pg_db = pg_db

    # ── Comparison ─────────────────────────────────────────────────────────

    async def compare_prices(
        self,
        description: str,
        quantity: float = 1.0,
        city: str = "Abuja",
        unit: Optional[str] = None,
        include_market: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Compare Burncost prices against the current Nigerian market.

        Burncost side, always preferred and tried in this order:
          1. verified material_rates offers for the requested location,
          2. the same material's verified rates in other states (labelled),
          3. the cheapest sellable product catalogue listing (verified).
        Market side - a benchmark, never a Burncost price:
          4. current best price found online (live search, budgeted),
          5. observed online average reference (offline, deterministic).
        A flagged AI estimate is returned only when nothing above priced the
        item, and it is marked insufficient_data so no surface calls it real.

        The live market search is an external call, so it only runs when
        Burncost has no price yet or the caller asks for it (`include_market` -
        the shopper asked to compare against market prices).
        """
        from app.services.price_service import PriceService

        price_service = PriceService(pg_db=self.pg_db)
        resolved_unit = unit or None
        offers: List[Dict[str, Any]] = []
        burncost_source: Optional[str] = None
        requested_city: Optional[str] = None

        # 1-2. material_rates: local first, then other states (clearly labelled).
        verified = await self._verified_offers(description, city)
        if verified:
            offers = self._enrich_offers(verified, quantity)
            burncost_source = "database"
        else:
            elsewhere = await self._verified_offers_other_states(description, city)
            if elsewhere:
                offers = self._enrich_offers(elsewhere, quantity)
                burncost_source = "database_other_location"
                requested_city = city

        # 3. A product catalogue listing is a verified Burncost price too, and it
        #    carries the product id the chat links to.
        if not offers:
            catalogue = await price_service.get_catalogue_rate(description, city, resolved_unit)
            if catalogue:
                resolved_unit = resolved_unit or catalogue.get("unit") or None
                offers = self._enrich_offers([await self._catalogue_offer(catalogue)], quantity)
                burncost_source = catalogue.get("price_source") or "product_catalogue"

        resolved_unit = resolved_unit or (offers[0].get("unit") if offers else None)

        # 4-5. Market benchmark: only when nothing of ours can be quoted, or the
        #      shopper explicitly asked to compare with the market.
        market = await self._market_benchmark(description, city, resolved_unit) if (
            include_market or not offers
        ) else None

        if offers:
            result: Dict[str, Any] = {
                "source": burncost_source or "database",
                "verified": True,
                "description": description,
                "city": city,
                "quantity": quantity,
                "unit": resolved_unit,
                "offers": offers,
                "burncost_offers": offers,
                "best_price": min(float(o.get("total_procurement_cost") or 0) for o in offers),
            }
            if burncost_source == "database_other_location":
                states = sorted({str(o.get("city")) for o in offers if o.get("city")})
                result["other_location"] = True
                result["requested_city"] = requested_city or city
                explanation = (
                    f"No verified price for '{description}' in {requested_city or city}. Verified "
                    f"rate(s) available in {', '.join(states)} - always name that location when "
                    "quoting the price."
                )
            elif burncost_source not in ("database", "database_other_location"):
                first = offers[0]
                result["price_basis"] = first.get("price_basis") or "Vendor catalogue price"
                explanation = (
                    f"'{description}' is listed on Burncost at "
                    f"\u20a6{float(first.get('rate') or 0):,.0f} per {first.get('unit') or 'unit'} "
                    "- a verified vendor catalogue price, not an estimate."
                )
            else:
                explanation = (
                    f"{len(offers)} verified Burncost offer(s) for '{description}' in {city}. "
                    "Total procurement cost includes shipping."
                )
            result["explanation"] = explanation + self._market_note(market)
            return self._with_market(result, offers, market)

        # Nothing of ours priced it. A market figure (indicative, not ours) still
        # answers the question honestly; only then a clearly-flagged estimate.
        if market:
            total = round(quantity * float(market["rate"]), 2)
            source_name = (
                market.get("source_name") or market.get("price_basis") or "the Nigerian market"
            )
            return {
                "source": market.get("source") or "online_market",
                "description": description,
                "city": city,
                "quantity": quantity,
                "unit": market.get("unit") or resolved_unit,
                "offers": [{
                    "rate": market["rate"],
                    "unit": market.get("unit") or resolved_unit,
                    "product_name": market.get("product_name") or description,
                    "price_source": market.get("source") or "online_market",
                    "total_procurement_cost": total,
                    "market": True,
                }],
                "burncost_offers": [],
                "market_benchmark": market,
                "market_available": True,
                "source_name": source_name,
                "best_price": total,
                "insufficient_data": False,
                "explanation": (
                    f"Burncost has no verified price for '{description}' in {city} yet. The figure "
                    f"shown is the current Nigerian market price from {source_name} - indicative, "
                    "not a Burncost listing - so a total can still be computed. A demand alert "
                    "will be raised for suppliers to provide real prices."
                ),
            }

        estimate = await price_service.engine.get_market_rate_estimate(description, city)
        if estimate:
            rate = float(estimate["rate"])
            return {
                "source": "ai_estimate",
                "confidence": estimate.get("confidence", 0.3),
                "description": description,
                "city": city,
                "quantity": quantity,
                "unit": estimate.get("unit", ""),
                "offers": [{
                    "rate": rate,
                    "unit": estimate.get("unit", ""),
                    "product_name": estimate.get("product_name", description),
                    "price_source": "ai_estimate",
                    "total_procurement_cost": round(quantity * rate, 2),
                }],
                "burncost_offers": [],
                "market_available": False,
                "best_price": round(quantity * rate, 2),
                "insufficient_data": True,
                "explanation": (
                    f"BurnCost does not currently have a verified price for '{description}' in "
                    f"{city}. The figure shown is an AI estimate so a total can still be computed. "
                    "A demand alert will be raised for suppliers to provide real prices."
                ),
            }

        return {
            "source": "unavailable",
            "description": description,
            "city": city,
            "offers": [],
            "burncost_offers": [],
            "market_available": False,
            "insufficient_data": True,
            "explanation": (
                f"No verified DB price or estimate available for '{description}' in {city}."
            ),
        }

    async def _verified_offers(self, description: str, city: str) -> List[Dict[str, Any]]:
        """Return verified material_rates offers for a description in a city.

        Enriches each offer with real procurement cost fields from the `products`
        table (shipping_fee, minimum_order_quantity, estimated_delivery_days)
        where a matching product exists. Falls back to zero/defaults when no
        product mapping is found. Results are cached in-process for _VERIFIED_OFFERS_TTL.
        """
        if self.pg_db is None:
            return []
        key = (description.lower(), city.lower())
        now = time.monotonic()

        # Fast path: serve from cache when fresh.
        cached = _VERIFIED_OFFERS_CACHE.get(key)
        if cached is not None and now - cached[0] < _VERIFIED_OFFERS_TTL:
            return list(cached[1])

        # Prevent thundering herd: one fetch at a time per key.
        async with _VERIFIED_OFFERS_LOCK:
            cached = _VERIFIED_OFFERS_CACHE.get(key)
            if cached is not None and now - cached[0] < _VERIFIED_OFFERS_TTL:
                return list(cached[1])

            offers = await self._fetch_verified_offers(description, city)
            _VERIFIED_OFFERS_CACHE[key] = (time.monotonic(), offers)
            return offers

    @staticmethod
    def _enrich_offers(offers: List[Dict[str, Any]], quantity: float) -> List[Dict[str, Any]]:
        """Add subtotal, shipping and total procurement cost to each verified offer.

        Respects the supplier's minimum order quantity: bill the MOQ when the
        requested quantity is below it.
        """
        enriched = []
        for offer in offers:
            shipping = float(offer.get("shipping_fee") or 0)
            unit = float(offer["rate"])
            moq = float(offer.get("minimum_order_quantity") or 1)
            billable_qty = max(quantity, moq)
            enriched.append({
                **offer,
                "quantity": quantity,
                "billable_quantity": billable_qty,
                "subtotal": round(billable_qty * unit, 2),
                "shipping_fee": shipping,
                "total_procurement_cost": round(billable_qty * unit + shipping, 2),
            })
        return enriched

    async def _fetch_verified_offers(self, description: str, city: str) -> List[Dict[str, Any]]:
        """Query DB and build verified offers for the city's state (uncached)."""
        if self.pg_db is None:
            return []
        return await self._fetch_offers_for_state(description, normalize_state(city))

    async def _verified_offers_other_states(self, description: str, city: str) -> List[Dict[str, Any]]:
        """Verified offers for the same material in states other than the requested one.

        Used when the user's location has no rate of its own: a verified rate
        elsewhere is far more useful than "no verified price", provided it stays
        clearly labelled with its own location.
        """
        if self.pg_db is None:
            return []
        requested = (normalize_state(city) or "").lower()
        offers = await self._fetch_offers_for_state(description, None)
        return [o for o in offers if (o.get("city") or "").lower() != requested]

    async def _fetch_offers_for_state(self, description: str, state: Optional[str]) -> List[Dict[str, Any]]:
        """Build verified offers, optionally scoped to a single material_rates.state."""
        from app.models.material_rate import MaterialRate
        from app.models.product import Product
        try:
            stmt = select(MaterialRate).order_by(MaterialRate.material_name)
            if state:
                stmt = stmt.where(MaterialRate.state == state)
            result = await self.pg_db.execute(stmt)
            rates = result.scalars().all()
            matches = _rate_matches(rates, description)
            offers = []
            for r in matches:
                # Enrich with product logistics fields (shipping, MOQ, lead time).
                product = await self._match_product(r.material_name)
                shipping_fee = float(product.shipping_fee or 0) if product else 0.0
                moq = float(product.minimum_order_quantity or 1) if product else 1.0
                lead_days = int(product.estimated_delivery_days or 0) if product else 0
                offers.append({
                    "rate": float(r.current_price),
                    "unit": r.unit,
                    "product_name": r.material_name,
                    "product_id": str(product.id) if product else None,
                    "supplier_id": str(r.supplier_id) if r.supplier_id else None,
                    "city": r.state or state,
                    "last_verified_at": str(r.updated_at or r.verified_at or ""),
                    "price_source": "database",
                    "verified": True,
                    "shipping_fee": shipping_fee,
                    "minimum_order_quantity": moq,
                    "estimated_delivery_days": lead_days,
                })
            return offers
        except Exception as e:
            logger.warning(f"_verified_offers failed: {e}")
            return []

    async def _match_product(self, material_name: str):
        """Find the first product whose name matches the material (for logistics)."""
        try:
            from app.models.product import Product
            result = await self.pg_db.execute(
                select(Product).where(Product.name.ilike(f"%{material_name}%")).limit(1)
            )
            return result.scalar_one_or_none()
        except Exception:
            return None

    async def _product_by_id(self, product_id: Any):
        """Load a product row by id (for shipping/MOQ/lead time), or None."""
        if not product_id or self.pg_db is None:
            return None
        try:
            from uuid import UUID
            from app.models.product import Product
            result = await self.pg_db.execute(
                select(Product).where(Product.id == UUID(str(product_id))).limit(1)
            )
            return result.scalar_one_or_none()
        except Exception:
            return None

    async def _catalogue_offer(self, catalogue: Dict[str, Any]) -> Dict[str, Any]:
        """Turn a PriceService product-catalogue hit into a verified offer row.

        The catalogue price is a real vendor listing on Burncost (not an
        estimate), and it carries the product id the chat links to.
        """
        product = await self._product_by_id(catalogue.get("product_id"))
        if product is None:
            product = await self._match_product(catalogue.get("product_name") or "")
        return {
            "rate": float(catalogue.get("rate") or 0),
            "unit": catalogue.get("unit") or "",
            "product_name": catalogue.get("product_name") or "",
            "product_id": catalogue.get("product_id") or None,
            "supplier_id": catalogue.get("supplier_id"),
            "city": catalogue.get("city") or "",
            "price_source": catalogue.get("price_source") or "product_catalogue",
            "price_basis": catalogue.get("price_basis"),
            "verified": True,
            "confidence": catalogue.get("confidence", 1.0),
            "in_stock": catalogue.get("in_stock"),
            "last_verified_at": catalogue.get("last_verified_at"),
            "shipping_fee": float(product.shipping_fee or 0) if product else 0.0,
            "minimum_order_quantity": float(product.minimum_order_quantity or 1) if product else 1.0,
            "estimated_delivery_days": int(product.estimated_delivery_days or 0) if product else 0,
        }

    async def _market_benchmark(
        self, description: str, city: str, unit: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """Current Nigerian-market benchmark for a material, or None.

        Live online search first (budgeted, external call), then the offline
        observed online average. Cached per query for _MARKET_BENCHMARK_TTL so a
        follow-up question never pays for the same search twice - misses are
        cached too, so an unknown material cannot hammer the search provider.
        """
        key = ((description or "").lower(), (city or "").lower(), (unit or "").lower())
        cached = _MARKET_BENCHMARK_CACHE.get(key)
        if cached is not None and time.monotonic() - cached[0] < _MARKET_BENCHMARK_TTL:
            return dict(cached[1]) if cached[1] else None

        async with _MARKET_BENCHMARK_LOCK:
            cached = _MARKET_BENCHMARK_CACHE.get(key)
            if cached is not None and time.monotonic() - cached[0] < _MARKET_BENCHMARK_TTL:
                return dict(cached[1]) if cached[1] else None

            from app.services.price_service import PriceService

            service = PriceService(pg_db=self.pg_db)
            found: Optional[Dict[str, Any]] = None
            try:
                live_info = await service.get_online_market_rate(description, city, unit)
                if live_info:
                    found = self._market_payload(live_info, city, unit, live=True)
                else:
                    offline_info = service.engine.get_online_average_rate(description, city, unit)
                    if offline_info:
                        found = self._market_payload(offline_info, city, unit, live=False)
            except Exception as e:
                logger.warning(f"Market benchmark lookup failed for '{description}': {e}")
                found = None
            _MARKET_BENCHMARK_CACHE[key] = (time.monotonic(), found)
            return dict(found) if found else None

    @staticmethod
    def _market_payload(
        rate_info: Dict[str, Any], city: str, unit: Optional[str], live: bool
    ) -> Optional[Dict[str, Any]]:
        """Normalise a market-price payload into the chat's benchmark shape."""
        try:
            rate = float(rate_info.get("rate") or 0)
        except (TypeError, ValueError):
            return None
        if rate <= 0:
            return None
        source = LIVE_SOURCE if live else PROMOTED_SOURCE
        info_source = str(rate_info.get("price_source") or rate_info.get("source") or "")
        if info_source in (LIVE_SOURCE, PROMOTED_SOURCE):
            source = info_source
        source_name = (
            rate_info.get("source_name")
            or rate_info.get("price_basis")
            or ("Online market price" if live else "Online average price")
        )
        return {
            "rate": round(rate, 2),
            "unit": normalize_unit(rate_info.get("unit")) or (rate_info.get("unit") or unit or ""),
            "product_name": rate_info.get("product_name") or "",
            "source": source,
            "source_name": source_name,
            "source_url": rate_info.get("source_url") or "",
            "price_basis": rate_info.get("price_basis") or source_name,
            "confidence": rate_info.get("confidence"),
            "city": rate_info.get("city") or city,
            "verified": False,
            "label": "Nigerian market (indicative)",
            "fetched_at": rate_info.get("fetched_at") or "",
        }

    @staticmethod
    def _market_savings(offers: List[Dict[str, Any]], market: Optional[Dict[str, Any]]) -> tuple:
        """Gap between our best unit rate and the market benchmark (same unit only)."""
        if not market or not market.get("rate"):
            return None, None
        market_unit = normalize_unit(market.get("unit"))
        if not market_unit:
            return None, None
        comparable = [
            float(o.get("rate") or 0)
            for o in offers
            if float(o.get("rate") or 0) > 0 and normalize_unit(o.get("unit")) == market_unit
        ]
        if not comparable:
            return None, None
        gap = round(float(market["rate"]) - min(comparable), 2)
        return gap, round(gap / float(market["rate"]) * 100, 1)

    @staticmethod
    def _market_note(market: Optional[Dict[str, Any]]) -> str:
        """One-line benchmark note appended to a Burncost answer, or ''."""
        if not market or not market.get("rate"):
            return ""
        name = market.get("source_name") or "Nigerian market"
        return (
            f" Current Nigerian market benchmark: \u20a6{float(market['rate']):,.0f} per "
            f"{market.get('unit') or 'unit'} ({name}, indicative - not a Burncost price)."
        )

    @classmethod
    def _with_market(
        cls, result: Dict[str, Any], offers: List[Dict[str, Any]], market: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Attach the market benchmark and the saving it implies to a Burncost result."""
        if not market:
            return result
        result["market_benchmark"] = market
        result["market_available"] = True
        result["source_name"] = market.get("source_name") or result.get("source")
        gap, pct = cls._market_savings(offers, market)
        if gap is not None:
            result["savings_vs_market"] = gap
            result["savings_pct"] = pct
        return result

    # ── Price range (verified, from material_rates) ────────────────────────

    async def get_price_range(self, description: str, city: str = "Abuja") -> Dict[str, Any]:
        offers = await self._verified_offers(description, city)
        other_location = False
        if not offers:
            # Fall back to the same material's verified rates in other states -
            # labelled so it is never presented as a local price.
            offers = await self._verified_offers_other_states(description, city)
            other_location = bool(offers)
        if not offers:
            return {
                "description": description,
                "city": city,
                "range": None,
                "insufficient_data": True,
                "explanation": "No verified DB price found for this item in this location.",
            }
        prices = [o["rate"] for o in offers]
        explanation = (
            f"Verified range based on {len(prices)} DB offer(s). "
            + ("" if len(prices) >= 3 else "Consider more data for higher confidence.")
        )
        result = {
            "description": description,
            "city": city,
            "range": {"min": min(prices), "max": max(prices), "count": len(prices)},
            "sufficient_data": len(prices) >= 3,
            "explanation": explanation,
        }
        if other_location:
            states = sorted({str(o.get("city")) for o in offers if o.get("city")})
            result["other_location"] = True
            result["requested_city"] = city
            result["explanation"] = (
                f"No verified price for '{description}' in {city}. Range based on "
                f"{len(prices)} verified offer(s) in {', '.join(states)} - always name "
                "that location when quoting the price."
            )
        return result

    # ── Price history (from material_rate_history) ─────────────────────────

    async def get_price_history(self, description: str, city: str = "Abuja", limit: int = 12) -> Dict[str, Any]:
        if self.pg_db is None:
            return {"description": description, "history": [], "insufficient_history": True}
        from app.models.material_rate import MaterialRate, MaterialRateHistory
        try:
            result = await self.pg_db.execute(
                select(MaterialRate, MaterialRateHistory)
                .join(MaterialRateHistory, MaterialRateHistory.rate_id == MaterialRate.id)
                .where(MaterialRate.state == normalize_state(city))
                .order_by(MaterialRateHistory.recorded_at.desc())
                .limit(limit)
            )
            rows = result.all()
            desc_lower = description.lower()
            history = []
            for rate, hist in rows:
                if desc_lower in rate.material_name.lower():
                    history.append({
                        "price": float(hist.price),
                        "recorded_at": str(hist.recorded_at),
                        "source": hist.source or "database",
                    })
            if not history:
                return {
                    "description": description,
                    "city": city,
                    "history": [],
                    "insufficient_history": True,
                    "explanation": "Insufficient price history for this item. Show data will improve as rates are updated.",
                }
            prices = [h["price"] for h in history]
            trend = (
                "down" if prices and len(prices) > 1 and prices[-1] < prices[0]
                else "up" if prices and len(prices) > 1 and prices[-1] > prices[0]
                else "stable"
            )
            return {
                "description": description,
                "city": city,
                "history": history,
                "insufficient_history": False,
                "trend": trend,
                "min": min(prices),
                "max": max(prices),
                "latest": prices[0] if prices else None,
            }
        except Exception as e:
            logger.warning(f"get_price_history failed: {e}")
            return {"description": description, "history": [], "insufficient_history": True, "error": str(e)}

    # ── Quotation analysis (DB-verified inflation flags) ───────────────────

    async def analyse_quotation(
        self,
        quoted_items: List[Dict[str, Any]],
        supplier_name: Optional[str] = None,
        user_id: Optional[str] = None,
        city: str = "Abuja",
    ) -> Dict[str, Any]:
        """
        Compare quoted line items against verified DB rates.
        Flag "potentially inflated" ONLY when there is sufficient DB-verified
        comparison data. Never invents market rates or accuses fraud.
        """
        inflated = 0
        fair = 0
        sufficient = 0
        items = []
        total_quoted = 0.0
        total_market = 0.0
        estimated_items = []

        for line in quoted_items:
            description = line.get("description", "")
            quantity = float(line.get("quantity", 0))
            quoted_rate = float(line.get("quoted_rate", 0))
            total_quoted += quantity * quoted_rate

            # DB-verified rate only - never an estimate, so inflation flags
            # are never based on invented prices.
            verified = await self._verified_offer_rate(description, city)
            if verified:
                market_rate = verified["rate"]
                total_market += quantity * market_rate
                deviation = abs(quoted_rate - market_rate) / market_rate * 100 if market_rate > 0 else 0
                sufficient += 1
                if deviation > 25:
                    status = "potentially_inflated"
                    inflated += 1
                else:
                    status = "fair"
                    fair += 1
                items.append({
                    "description": description,
                    "quantity": quantity,
                    "quoted_rate": quoted_rate,
                    "market_rate": market_rate,
                    "deviation_pct": round(deviation, 1),
                    "status": status,
                    "price_source": "database",
                    "verified": True,
                })
            else:
                items.append({
                    "description": description,
                    "quantity": quantity,
                    "quoted_rate": quoted_rate,
                    "market_rate": None,
                    "status": "unverified",
                    "price_source": "unavailable",
                })
                estimated_items.append({
                    "description": description,
                    "quantity": quantity,
                    "unit": line.get("unit", ""),
                })

        # Raise demand alerts for lines with no comparable DB price.
        demand_alerts = 0
        if estimated_items and self.pg_db is not None:
            from app.services.price_service import PriceService
            ps = PriceService(pg_db=self.pg_db)
            demand_alerts = await ps.notify_vendors(
                estimated_items,
                project_title="Quotation analysis",
                user_id=user_id or "",
            )

        # Persist potentially-inflated items to price_anomalies so the Price
        # Integrity review workflow (admin) can act on them.
        persisted_flags = await self._persist_price_anomalies(
            inflated_items=[i for i in items if i.get("status") == "potentially_inflated"],
            supplier_name=supplier_name,
        )

        overall_status = (
            "flagged" if inflated > 0 and sufficient >= 1
            else "fair" if fair > 0 and inflated == 0
            else "unverified"
        )
        return {
            "supplier_name": supplier_name,
            "overall_status": overall_status,
            "total_quoted": round(total_quoted, 2),
            "total_market": round(total_market, 2),
            "total_overcharge": round(max(total_quoted - total_market, 0), 2),
            "inflated_count": inflated,
            "fair_count": fair,
            "unverified_count": len(items) - inflated - fair,
            "sufficient_data_items": sufficient,
            "items": items,
            "demand_alerts_created": demand_alerts,
            "price_anomalies_persisted": persisted_flags,
            "explanation": (
                "Flags are based on verified DB prices only. "
                "Lines without a comparable DB price are reported as "
                "unmeasured rather than inflated."
            ),
        }

    async def _persist_price_anomalies(
        self,
        inflated_items: List[Dict[str, Any]],
        supplier_name: Optional[str] = None,
    ) -> int:
        """Insert each potentially-inflated item as a PriceAnomaly row. Returns count persisted."""
        if not inflated_items or self.pg_db is None:
            return 0
        from app.models.price_boq import PriceAnomaly
        import uuid
        count = 0
        for item in inflated_items:
            try:
                self.pg_db.add(PriceAnomaly(
                    id=uuid.uuid4(),
                    anomaly_number=f"ANOM-{uuid.uuid4().hex[:12].upper()}",
                    item_name=item.get("description", "")[:500],
                    supplier_name=supplier_name,
                    market_price=float(item.get("market_rate") or 0),
                    quoted_price=float(item.get("quoted_rate") or 0),
                    variance_pct=float(item.get("deviation_pct") or 0),
                    status="flagged",
                    detected_at=datetime.utcnow(),
                ))
                count += 1
            except Exception as e:
                logger.warning(f"Failed to persist price anomaly for '{item.get('description')}': {e}")
        try:
            await self.pg_db.commit()
        except Exception as e:
            logger.warning(f"Price anomaly commit failed: {e}")
            try:
                await self.pg_db.rollback()
            except Exception:
                pass
        return count

    async def _verified_offer_rate(self, description: str, city: str) -> Optional[Dict[str, Any]]:
        offers = await self._verified_offers(description, city)
        if not offers:
            return None
        return offers[0]

    # ── Savings engine (DB-based) ──────────────────────────────────────────

    async def calculate_savings(
        self,
        items: List[Dict[str, Any]],
        supplier_a: Dict[str, Any],
        supplier_b: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Compare two suppliers' quoted baskets against a DB-verified baseline.

        Baseline preference:
          1. `boq_analysis_items.potential_saving` (per-item persisted savings
             from a prior BOQ analysis) when the item description matches a DB row.
          2. Otherwise the verified DB market rate (material_rates).
        Never AI-invented - every figure traces to the DB.
        """
        baseline = 0.0
        total_a = 0.0
        total_b = 0.0
        line_savings = []
        baseline_source_items = {"boq_analysis": 0, "market_rate": 0}

        for line in items:
            description = line.get("description", "")
            quantity = float(line.get("quantity", 0))

            # 1. Prefer persisted BOQ-analysis potential_saving as the baseline.
            potential_saving = await self._boq_potential_saving(description)
            if potential_saving is not None:
                baseline += float(potential_saving)
                baseline_source_items["boq_analysis"] += 1
                line_market = None
            else:
                # 2. Fall back to verified DB market rate.
                verified = await self._verified_offer_rate(description, "Abuja")
                market = float(verified["rate"]) if verified else 0.0
                baseline += quantity * market
                baseline_source_items["market_rate"] += 1
                line_market = market

            rate_a = float(supplier_a.get(description, 0) or 0)
            rate_b = float(supplier_b.get(description, 0) or 0)
            total_a += quantity * rate_a
            total_b += quantity * rate_b

            line_savings.append({
                "description": description,
                "quantity": quantity,
                "market_rate": line_market,
                "baseline_potential_saving": potential_saving,
                "supplier_a_rate": rate_a,
                "supplier_b_rate": rate_b,
            })

        return {
            "baseline_market_total": round(baseline, 2),
            "supplier_a_total": round(total_a, 2),
            "supplier_b_total": round(total_b, 2),
            "savings_vs_market_a": round(baseline - total_a, 2),
            "savings_vs_market_b": round(baseline - total_b, 2),
            "recommended_supplier": "a" if total_a <= total_b else "b",
            "line_items": line_savings,
            "baseline_source": baseline_source_items,
            "note": (
                "Baseline uses persisted BOQ-analysis potential savings where available; "
                "otherwise verified DB market rates. All figures trace to the database."
            ),
        }

    async def _boq_potential_saving(self, description: str) -> Optional[float]:
        """Return the latest persisted BOQ-analysis potential_saving for an item description, if any."""
        if self.pg_db is None:
            return None
        try:
            from app.models.price_boq import BOQAnalysisItem
            result = await self.pg_db.execute(
                select(BOQAnalysisItem.potential_saving)
                .where(BOQAnalysisItem.item_name.ilike(f"%{description}%"))
                .order_by(BOQAnalysisItem.id.desc())
                .limit(1)
            )
            row = result.scalar_one_or_none()
            return float(row) if row is not None else None
        except Exception as e:
            logger.warning(f"_boq_potential_saving failed: {e}")
            return None

    # ── Procurement score (explainable, DB-based) ──────────────────────────

    async def get_procurement_score(
        self,
        items: List[Dict[str, Any]],
        city: str = "Abuja",
        boq_id: Optional[str] = None,
        created_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Explainable 0-100 procurement score derived from DB-verified data.
        Factors: price competitiveness, data sufficiency, and quantity confidence.
        When a `boq_id` is provided, the score is persisted into `boq_analyses`
        so it feeds the BOQ Analysis admin workflow.
        """
        verified_share = 0
        price_below_market = 0
        total_items = len(items) or 1

        for line in items:
            description = line.get("description", "")
            quoted = float(line.get("quoted_rate", 0))
            verified = await self._verified_offer_rate(description, city)
            if verified:
                verified_share += 1
                if 0 < quoted <= verified["rate"]:
                    price_below_market += 1

        verified_pct = verified_share / total_items
        competitive_pct = price_below_market / total_items

        # Weighted, explainable score.
        price_score = competitive_pct * 60.0
        sufficiency_score = verified_pct * 30.0
        quantity_score = 10.0 if total_items >= 1 else 0.0
        total_score = min(100, round(price_score + sufficiency_score + quantity_score, 1))
        grade = "A" if total_score >= 85 else "B" if total_score >= 70 else "C" if total_score >= 50 else "D"

        result = {
            "score": total_score,
            "grade": grade,
            "breakdown": {
                "price_competitiveness": round(competitive_pct * 100, 1),
                "data_sufficiency": round(verified_pct * 100, 1),
                "quantity_completeness": round(total_items, 1),
            },
            "weights": {"price": 60, "sufficiency": 30, "quantity": 10},
            "explanation": (
                f"Score based on {verified_share}/{total_items} items with verified DB prices "
                f"and {price_below_market} competitive against market."
            ),
        }

        # Persist score into boq_analyses when linked to a BOQ / project.
        if boq_id:
            persisted = await self._persist_boq_analysis(
                boq_id=boq_id,
                total_score=total_score,
                total_items=total_items,
                verified_share=verified_share,
                created_by=created_by,
            )
            result["boq_analysis_persisted"] = persisted

        return result

    async def _persist_boq_analysis(
        self,
        boq_id: str,
        total_score: float,
        total_items: int,
        verified_share: int,
        created_by: Optional[str] = None,
    ) -> bool:
        """Upsert a BOQAnalysis row carrying the procurement score."""
        if self.pg_db is None:
            return False
        try:
            from app.models.price_boq import BOQAnalysis
            from sqlalchemy import text
            import uuid
            # Use a stable boq_number derived from the source BOQ id.
            boq_number = f"SCORE-{str(boq_id).replace('-', '')[:20].upper()}"
            # Upsert on boq_number.
            await self.pg_db.execute(
                text("""
                    INSERT INTO boq_analyses
                        (id, boq_number, title, status, created_by, version,
                         confidence, total_items, flagged_items, total_value,
                         quoted_value, potential_savings, avg_variance, created_at)
                    VALUES
                        (:id, :boq_number, :title, 'completed', :created_by, 1,
                         :confidence, :total_items, 0, 0, 0, 0, 0, now())
                    ON CONFLICT (boq_number) DO UPDATE SET
                        confidence = EXCLUDED.confidence,
                        total_items = EXCLUDED.total_items,
                        created_by = EXCLUDED.created_by,
                        status = 'completed'
                """),
                {
                    "id": uuid.uuid4(),
                    "boq_number": boq_number,
                    "title": f"Procurement score for {boq_id}",
                    "created_by": created_by or "",
                    "confidence": float(total_score),
                    "total_items": int(total_items),
                },
            )
            await self.pg_db.commit()
            return True
        except Exception as e:
            logger.warning(f"_persist_boq_analysis failed: {e}")
            try:
                await self.pg_db.rollback()
            except Exception:
                pass
            return False
