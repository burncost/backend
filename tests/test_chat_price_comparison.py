"""Two-sided chat price comparisons: verified Burncost price vs market benchmark.

The contract this file locks down:

  1. A price Burncost itself holds (material_rates or the vendor catalogue) is
     quoted as verified and never triggers a paid market search on its own.
  2. A market benchmark is fetched only when we have nothing of our own or the
     shopper explicitly asked to compare - it is always labelled indicative,
     never verified, and cached per query so a follow-up question is free.
  3. The card and action buttons carry both sides, plus a marketplace CTA
     pre-filtered to what was priced (or a quote request when nothing was).
  4. A signed-in shopper at the monthly limit is offered tokens, not signup.
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

import app.api.v1.endpoints.chat as chat_ep
from app.services import procurement_intelligence_service as pis
from app.services.chat_service import ChatService
from app.services.price_service import PriceEngine, PriceService

CITY = "Abuja"
PRODUCT_ID = "11111111-1111-1111-1111-111111111111"


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clear_benchmark_cache():
    # The benchmark cache is module-level (process-wide); every test starts and
    # ends with it empty so call counts are about this test only.
    pis._MARKET_BENCHMARK_CACHE.clear()
    yield
    pis._MARKET_BENCHMARK_CACHE.clear()


def _catalogue_rate(rate: float = 11_500.0) -> dict:
    """A verified product-catalogue hit, as PriceService.get_catalogue_rate returns."""
    return {
        "rate": rate,
        "unit": "bag",
        "product_name": "Dangote Cement 50kg",
        "product_code": "CEM-001",
        "price_source": "product_discount",
        "price_basis": "Discounted vendor price",
        "product_id": PRODUCT_ID,
        "supplier_id": "33333333-3333-3333-3333-333333333333",
        "city": CITY,
        "confidence": 1.0,
        "in_stock": 40,
    }


def _online_rate(rate: float = 13_250.0) -> dict:
    """Live online market payload (indicative, never verified)."""
    return {
        "rate": rate,
        "unit": "bag",
        "product_name": "Cement 50kg bag (online)",
        "price_source": "online_market",
        "source": "online_market",
        "confidence": 0.7,
        "city": CITY,
        "price_basis": "Online market price",
        "source_name": "prices.example",
        "source_url": "https://prices.example/list",
    }


def _estimate_rate(rate: float = 14_500.0) -> dict:
    return {
        "rate": rate,
        "unit": "bag",
        "product_name": "Cement 50kg bag (estimate)",
        "price_source": "ai_estimate",
        "source": "ai_estimate",
        "confidence": 0.3,
        "city": CITY,
    }


def _service() -> pis.ProcurementIntelligenceService:
    # No pg_db: the material_rates tiers are empty, so the catalogue tier and the
    # market benchmark paths are what these tests exercise.
    return pis.ProcurementIntelligenceService()


# ── Verified side: no market fetch unless asked ─────────────────────────────


def test_catalogue_price_answers_as_verified_without_touching_the_market():
    market = AsyncMock(side_effect=AssertionError("market must not be searched for a catalogue price"))
    with patch.object(PriceService, "get_catalogue_rate", AsyncMock(return_value=_catalogue_rate())), patch.object(
        PriceService, "get_online_market_rate", new=market
    ), patch.object(
        PriceEngine, "get_online_average_rate", side_effect=AssertionError("no offline average either")
    ):
        result = _run(_service().compare_prices("Dangote Cement 50kg", 1, CITY, unit="bag"))

    assert result["verified"] is True
    assert result["source"] == "product_discount"
    assert not result.get("insufficient_data")  # a catalogue price is not an estimate
    assert result["offers"][0]["product_id"] == PRODUCT_ID
    assert result["offers"][0]["rate"] == 11_500.0
    assert result["unit"] == "bag"
    assert "market_benchmark" not in result
    assert market.await_count == 0


def test_explicit_compare_fetches_the_benchmark_once_with_the_derived_unit():
    market = AsyncMock(return_value=_online_rate())
    with patch.object(PriceService, "get_catalogue_rate", AsyncMock(return_value=_catalogue_rate())), patch.object(
        PriceService, "get_online_market_rate", new=market
    ):
        result = _run(
            _service().compare_prices("Dangote Cement 50kg", 1, CITY, unit=None, include_market=True)
        )

    # The unit was derived from the catalogue hit, so the search is unit-safe.
    market.assert_awaited_once_with("Dangote Cement 50kg", CITY, "bag")

    benchmark = result["market_benchmark"]
    assert benchmark["rate"] == 13_250.0
    assert benchmark["verified"] is False
    assert benchmark["label"] == "Nigerian market (indicative)"
    assert benchmark["source_name"] == "prices.example"
    assert benchmark["source_url"] == "https://prices.example/list"

    # Market (13,250) - Burncost (11,500) = 1,750 saved, 13.2% of the market price.
    assert result["savings_vs_market"] == 1750.0
    assert result["savings_pct"] == 13.2
    # Both sides stay distinguishable: our offers only in burncost_offers.
    assert result["burncost_offers"][0]["rate"] == 11_500.0
    assert "not a Burncost price" in result["explanation"]


def test_the_benchmark_is_cached_for_a_second_question():
    market = AsyncMock(return_value=_online_rate())
    with patch.object(PriceService, "get_catalogue_rate", AsyncMock(return_value=_catalogue_rate())), patch.object(
        PriceService, "get_online_market_rate", new=market
    ):
        first = _run(_service().compare_prices("Dangote Cement 50kg", 1, CITY, unit="bag", include_market=True))
        second = _run(_service().compare_prices("Dangote Cement 50kg", 1, CITY, unit="bag", include_market=True))

    assert market.await_count == 1  # the second question was served from cache
    assert first["market_benchmark"]["rate"] == second["market_benchmark"]["rate"] == 13_250.0



# ── Nothing found: benchmark or flagged estimate only ───────────────────────


def test_nothing_found_returns_a_flagged_estimate_only():
    with patch.object(PriceService, "get_catalogue_rate", AsyncMock(return_value=None)), patch.object(
        PriceService, "get_online_market_rate", new=AsyncMock(return_value=None)
    ), patch.object(
        PriceEngine, "get_online_average_rate", return_value=None
    ), patch.object(
        PriceEngine, "get_market_rate_estimate", new=AsyncMock(return_value=_estimate_rate())
    ):
        result = _run(_service().compare_prices("Unobtainium panel 9mm", 1, CITY, unit="m2"))

    assert result["source"] == "ai_estimate"
    assert result["insufficient_data"] is True
    assert result["burncost_offers"] == []
    assert result["market_available"] is False
    assert "market_benchmark" not in result
    assert not result.get("verified")


# ── Chat card carries both sides ────────────────────────────────────────────


def test_card_carries_both_sides_of_the_comparison():
    with patch.object(PriceService, "get_catalogue_rate", AsyncMock(return_value=_catalogue_rate())), patch.object(
        PriceService, "get_online_market_rate", new=AsyncMock(return_value=_online_rate())
    ):
        result = _run(_service().compare_prices("Dangote Cement 50kg", 2, CITY, unit="bag", include_market=True))

    cards = ChatService._build_cards(
        ChatService.__new__(ChatService),
        [{"tool": "compare_prices", "result": result}],
    )
    card = next(c for c in cards if c.type == "price_comparison")
    data = card.data

    assert data["verified"] is True
    assert data["unit"] == "bag"
    assert data["quantity"] == 2
    assert data["burncost_offers"][0]["product_id"] == PRODUCT_ID
    assert data["market_benchmark"]["rate"] == 13_250.0
    assert data["market_benchmark"]["verified"] is False
    assert data["savings_vs_market"] == 1750.0
    assert data["savings_pct"] == 13.2
    assert data["market_available"] is True


# ── Actions: pre-filtered marketplace CTA, or a quote request ───────────────


def _actions_for(result: dict, user_message: str = "what does Dangote cement cost?"):
    service = ChatService.__new__(ChatService)
    service.is_authenticated = True
    return service._build_actions(
        "Here is what Burncost has for Dangote Cement 50kg.",
        [{"tool": "compare_prices", "result": result}],
        user_message,
    ) or []


def test_found_price_offers_a_prefiltered_marketplace_cta():
    with patch.object(PriceService, "get_catalogue_rate", AsyncMock(return_value=_catalogue_rate())), patch.object(
        PriceService, "get_online_market_rate", new=AsyncMock(return_value=_online_rate())
    ):
        result = _run(_service().compare_prices("Dangote Cement 50kg", 1, CITY, unit="bag", include_market=True))

    actions = _actions_for(result)
    cta = next(a for a in actions if a.type == "view_product")
    assert cta.data["search"] == "Dangote Cement 50kg"
    assert cta.label == "See 1 Dangote Cement 50kg listing on Burncost"
    assert not any(a.type == "request_quote" for a in actions)


def test_nothing_found_offers_a_quote_request_instead_of_a_dead_end():
    with patch.object(PriceService, "get_catalogue_rate", AsyncMock(return_value=None)), patch.object(
        PriceService, "get_online_market_rate", new=AsyncMock(return_value=None)
    ), patch.object(
        PriceEngine, "get_online_average_rate", return_value=None
    ), patch.object(
        PriceEngine, "get_market_rate_estimate", new=AsyncMock(return_value=None)
    ):
        result = _run(_service().compare_prices("Unobtainium panel 9mm", 1, CITY, unit="m2"))

    actions = _actions_for(result, "price of unobtainium panel 9mm please")
    quote = next(a for a in actions if a.type == "request_quote")
    assert quote.label == "Request a Quote"
    assert not any(a.type == "view_product" for a in actions)


# ── Signed-in monthly limit: tokens, not signup ─────────────────────────────


class _FakeTokens:
    """TokenService double: the shopper has no chat messages left this month."""

    def __init__(self, db=None):
        self.db = db

    async def chat_messages_remaining(self, user_id):
        return 0


def test_signed_in_limit_points_to_tokens_not_signup():
    from starlette.requests import Request

    from app.schemas.chat import ChatRequest

    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/v1/chat",
        "headers": [],
        "client": ("127.0.0.1", 12345),
    })

    with patch.object(chat_ep, "_resolve_user", AsyncMock(return_value=(True, "user-1", "Lagos"))), patch.object(
        chat_ep, "rate_limit", AsyncMock(return_value=True)
    ), patch("app.services.token_service.TokenService", _FakeTokens):
        response = _run(chat_ep.chat_endpoint(ChatRequest(message="price of cement?"), request, db=None))

    assert response.action is None  # never "signup_required" for a signed-in user
    assert len(response.actions) == 1
    assert response.actions[0].type == "buy_tokens"
    assert response.actions[0].label == "Buy Tokens"
    assert response.actions[0].data["path"] == "/dashboard/tokens"
    assert "Create a free account" not in response.reply

