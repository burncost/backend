"""Vendor/buyer SMS are billable, and only billable when they actually send.

Contract pinned here (admin price list = Admin -> Pricing -> Service charges):
  1. the message is priced per 160-character page and the sender is charged
     *before* the provider is called,
  2. a sender whose free credit + wallet cannot cover the next message gets
     ``insufficient_tokens`` (the API turns that into a 402) and nothing is sent,
  3. a provider rejection refunds exactly the charged amount,
  4. one broadcast never exceeds the recipient cap or the wallet.
"""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services import demand_broadcast_service as demand
from app.services import service_charge_service as charges
from app.services import sms_service
from app.services.notification_service import NotificationService


class _FakeSession:
    """Stands in for AsyncSession - every DB touch point is patched out."""

    async def commit(self):
        pass

    async def rollback(self):
        pass

    def add(self, _obj):
        pass

    async def execute(self, *_args, **_kwargs):  # pragma: no cover - defensive
        raise AssertionError("unexpected db access")


class _FakeResult:
    def __init__(self, values):
        self._values = list(values)

    def scalars(self):
        return self

    def all(self):
        return list(self._values)


class _ScriptedSession:
    """Each execute() pops the next scripted result."""

    def __init__(self, results):
        self._results = list(results)

    async def execute(self, _statement):
        return _FakeResult(self._results.pop(0))


@pytest.fixture(autouse=True)
def clear_runtime_cache():
    """Prices come from config defaults, not from system_settings rows."""
    from app.services import runtime_settings

    runtime_settings._cache.clear()
    runtime_settings.invalidate()
    yield
    runtime_settings._cache.clear()
    runtime_settings.invalidate()


@pytest.fixture(autouse=True)
def sms_switch_on():
    """Paid SMS is on at platform level (an admin setting, not .env); the billing
    contract is what is under test here, so force it on without touching env."""
    import time

    from app.services import runtime_settings

    runtime_settings._cache["sms_notifications_enabled"] = "true"
    runtime_settings._loaded_at = time.time()


@pytest.fixture(autouse=True)
def opted_in(monkeypatch):
    """The acting account has SMS switched on (Settings -> Notifications).

    `user_enabled` is the single consent gate, so patching it keeps every caller
    (send, send_bulk, the endpoint) honest about asking before charging. Opt-out
    tests override this fixture.
    """
    async def allows(db, user_id, kind=None):
        return True

    monkeypatch.setattr(sms_service, "user_enabled", allows)


def _quote(message: str = "x") -> dict:
    return charges.quote("sms", pages=charges.sms_pages(message))


# ── Pricing primitives ───────────────────────────────────────────────────────

def test_phone_normalisation_skips_unusable_numbers():
    assert sms_service.normalise_phone("+234 803 123 4567") == "+2348031234567"
    assert sms_service.normalise_phone("0803-123-4567") == "08031234567"
    assert sms_service.normalise_phone("") is None
    assert sms_service.normalise_phone(None) is None
    assert sms_service.normalise_phone("12345") is None


# ── Charging ─────────────────────────────────────────────────────────────────

def test_the_platform_switch_blocks_sending_and_charging(monkeypatch):
    async def provider_must_not_run(self, phone, message):  # pragma: no cover
        raise AssertionError("provider must not be called when SMS is switched off")

    monkeypatch.setattr(sms_service, "enabled", lambda: False)
    monkeypatch.setattr(NotificationService, "send_sms", provider_must_not_run)

    outcome = asyncio.run(sms_service.send(
        _FakeSession(), user_id="buyer-1", to="08031234567", message="Hi",
    ))

    assert outcome == {"sent": False, "reason": "disabled"}


def test_the_platform_switch_is_an_admin_setting_not_an_env_flag(monkeypatch):
    """Enabling SMS is the account holder's call; an operator can only stop it."""
    from app.config import settings
    from app.services import runtime_settings

    monkeypatch.setattr(settings, "ENABLE_SMS_NOTIFICATIONS", False, raising=False)
    assert sms_service.enabled() is True  # nothing configured -> on

    runtime_settings._cache["sms_notifications_enabled"] = "false"
    assert sms_service.enabled() is False


# ── Per-account consent (Settings -> Notifications) ──────────────────────────

def test_master_switch_and_kind_toggle_both_have_to_allow_it():
    on = {sms_service.MASTER_PREF_KEY: True}
    assert sms_service.preference_allows(on) is True
    assert sms_service.preference_allows(on, "payment") is True  # no kind toggle stored
    assert sms_service.preference_allows({**on, "sms_payments": False}, "payment") is False
    assert sms_service.preference_allows({**on, "sms_payments": False}, "order") is True
    assert sms_service.preference_allows({}, "payment") is False
    assert sms_service.preference_allows(None) is False


def test_prefs_for_maps_the_stored_profile_toggles():
    class _ProfileSession:
        def __init__(self, profile):
            self._profile = profile

        async def execute(self, _statement):
            return _FakeOneResult(self._profile)

    stored = {sms_service.MASTER_PREF_KEY: True, "sms_orders": False}
    profile = SimpleNamespace(notification_preferences=stored)

    assert asyncio.run(sms_service.prefs_for(_ProfileSession(profile), uuid4())) == stored
    assert asyncio.run(sms_service.prefs_for(_ProfileSession(None), uuid4())) == {}


def test_an_account_that_switched_sms_off_is_never_charged(monkeypatch):
    async def refuses(db, user_id, kind=None):
        return False

    async def charge_must_not_run(*args, **kwargs):  # pragma: no cover
        raise AssertionError("an opted-out account must not be charged")

    async def provider_must_not_run(self, phone, message):  # pragma: no cover
        raise AssertionError("an opted-out account must not be texted")

    monkeypatch.setattr(sms_service, "user_enabled", refuses)
    monkeypatch.setattr(charges, "charge_sms", charge_must_not_run)
    monkeypatch.setattr(NotificationService, "send_sms", provider_must_not_run)

    outcome = asyncio.run(sms_service.send(
        _FakeSession(), user_id="buyer-1", to="08031234567", message="Hi",
    ))

    assert outcome == {"sent": False, "reason": "user_disabled"}


def test_a_broadcast_is_not_sent_when_the_sender_opted_out(monkeypatch):
    async def refuses(db, user_id, kind=None):
        return False

    async def provider_must_not_run(self, phone, message):  # pragma: no cover
        raise AssertionError("an opted-out account must not be texted")

    monkeypatch.setattr(sms_service, "user_enabled", refuses)
    monkeypatch.setattr(NotificationService, "send_sms", provider_must_not_run)

    result = asyncio.run(sms_service.send_bulk(
        _FakeSession(), user_id="buyer-1",
        recipients=["08031234567", "08039876543"], message="Cement needed",
    ))

    assert result["sent"] == 0
    assert result["reason"] == "user_disabled"


def test_send_charges_the_sender_before_the_message_goes_out(monkeypatch):
    calls = {}
    sent = {}

    async def fake_charge(db, user_id, message, *, to=None, boq_id=None):
        calls.update(user_id=user_id, message=message, to=to)
        return True, _quote(message)

    async def fake_send_sms(self, phone, message):
        sent.update(phone=phone, message=message)
        return True

    monkeypatch.setattr(charges, "charge_sms", fake_charge)
    monkeypatch.setattr(NotificationService, "send_sms", fake_send_sms)

    outcome = asyncio.run(sms_service.send(
        _FakeSession(),
        user_id="buyer-1",
        to="0803 123 4567",
        message="Burncost demand: 10 bag cement in Abuja.",
    ))

    assert outcome["sent"] is True
    assert calls["user_id"] == "buyer-1"
    assert calls["to"] == "08031234567"  # normalised before it is charged
    assert sent["phone"] == "08031234567"
    assert outcome["quote"]["price_ngn"] == pytest.approx(8.0)


def test_an_unaffordable_message_is_never_sent(monkeypatch):
    async def fake_charge(db, user_id, message, *, to=None, boq_id=None):
        return False, _quote(message)

    async def provider_must_not_run(self, phone, message):  # pragma: no cover
        raise AssertionError("provider must not be called without a charge")

    monkeypatch.setattr(charges, "charge_sms", fake_charge)
    monkeypatch.setattr(NotificationService, "send_sms", provider_must_not_run)

    outcome = asyncio.run(sms_service.send(
        _FakeSession(), user_id="broke", to="08031234567", message="Hi",
    ))

    assert outcome["sent"] is False
    assert outcome["reason"] == "insufficient_tokens"
    assert "Insufficient tokens" in charges.insufficient_detail(outcome["quote"])


def test_a_rejected_message_refunds_the_charge(monkeypatch):
    refunded = {}

    async def fake_charge(db, user_id, message, *, to=None, boq_id=None):
        return True, _quote(message)

    async def provider_fails(self, phone, message):
        return False

    async def fake_refund(db, *, user_id, quote, boq_id=None):
        refunded.update(user_id=user_id, tokens=quote["tokens"])
        return True

    monkeypatch.setattr(charges, "charge_sms", fake_charge)
    monkeypatch.setattr(NotificationService, "send_sms", provider_fails)
    monkeypatch.setattr(sms_service, "refund_charge", fake_refund)

    outcome = asyncio.run(sms_service.send(
        _FakeSession(), user_id="buyer-1", to="08031234567", message="Hi",
    ))

    assert outcome["sent"] is False
    assert outcome["reason"] == "provider_error"
    assert refunded == {"user_id": "buyer-1", "tokens": pytest.approx(0.016)}


# ── Broadcasts ──────────────────────────────────────────────────────────────

def test_a_broadcast_stops_at_the_recipient_cap_and_totals_the_spend(monkeypatch):
    async def fake_charge(db, user_id, message, *, to=None, boq_id=None):
        return True, _quote(message)

    async def provider_ok(self, phone, message):
        return True

    monkeypatch.setattr(charges, "charge_sms", fake_charge)
    monkeypatch.setattr(NotificationService, "send_sms", provider_ok)

    phones = [f"0803000{i:04d}" for i in range(20)]
    result = asyncio.run(sms_service.send_bulk(
        _FakeSession(), user_id="buyer-1", recipients=phones,
        message="Cement needed in Abuja", limit=3,
    ))

    assert result["sent"] == 3
    assert result["price_ngn"] == pytest.approx(24.0)
    assert result["tokens"] == pytest.approx(0.048)


def test_a_broadcast_stops_when_the_wallet_runs_out(monkeypatch):
    attempts = {"n": 0}

    async def fake_charge(db, user_id, message, *, to=None, boq_id=None):
        attempts["n"] += 1
        return attempts["n"] <= 2, _quote(message)

    async def provider_ok(self, phone, message):
        return True

    monkeypatch.setattr(charges, "charge_sms", fake_charge)
    monkeypatch.setattr(NotificationService, "send_sms", provider_ok)

    result = asyncio.run(sms_service.send_bulk(
        _FakeSession(), user_id="buyer-1",
        recipients=["08030000001", "08030000002", "08030000003"],
        message="Cement needed",
    ))

    assert result["sent"] == 2
    assert result["reason"] == "insufficient_tokens"
    assert attempts["n"] == 3  # the third attempt is refused, then it stops


def test_duplicate_recipients_are_never_charged_twice(monkeypatch):
    charges_made = []

    async def fake_charge(db, user_id, message, *, to=None, boq_id=None):
        charges_made.append(to)
        return True, _quote(message)

    async def provider_ok(self, phone, message):
        return True

    monkeypatch.setattr(charges, "charge_sms", fake_charge)
    monkeypatch.setattr(NotificationService, "send_sms", provider_ok)

    result = asyncio.run(sms_service.send_bulk(
        _FakeSession(), user_id="buyer-1",
        recipients=["08031234567", "+2348031234567", "08031234567"],
        message="Cement needed",
    ))

    assert result["sent"] == 2
    assert charges_made == ["08031234567", "+2348031234567"]


def test_a_long_message_is_clipped_to_one_billable_page():
    body = sms_service.clip_message("x" * 400)
    assert len(body) == sms_service.MAX_MESSAGE_CHARS
    assert charges.sms_pages(body) == 1


def test_demand_sms_names_the_item_city_and_fits_one_page():
    body = demand.sms_text_for_demand(
        {"description": "Cement 50kg", "quantity": 10, "unit": "bag"}, "Abuja"
    )
    assert "Cement 50kg" in body
    assert "10 bag" in body
    assert "Abuja" in body
    assert charges.sms_pages(body) == 1


def test_vendor_phones_come_from_the_owner_profile():
    vendor = SimpleNamespace(user_id=uuid4())
    opted_in = {sms_service.MASTER_PREF_KEY: True}
    db = _ScriptedSession([
        [vendor],
        [
            (vendor.user_id, "08031234567", opted_in),
            (uuid4(), None, opted_in),
            (uuid4(), "  ", None),
        ],
    ])

    phones = asyncio.run(demand.vendor_contact_numbers(db, "Cement 50kg"))

    assert phones == ["08031234567"]


def test_a_vendor_who_switched_sms_off_is_never_texted():
    """The recipient's own Settings toggle decides - not the requester's."""
    in_ids = [uuid4(), uuid4()]
    db = _ScriptedSession([
        [SimpleNamespace(user_id=uid) for uid in in_ids],
        [
            (in_ids[0], "08031234567", {sms_service.MASTER_PREF_KEY: True}),
            (in_ids[1], "08039876543", {sms_service.MASTER_PREF_KEY: False}),
            (uuid4(), "08030000000", None),  # never opted in
        ],
    ])

    phones = asyncio.run(demand.vendor_contact_numbers(db, "Cement 50kg"))

    assert phones == ["08031234567"]


# ── POST /demand-alerts/{id}/sms-vendors ─────────────────────────────────────

class _FakeOneResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _AlertSession:
    """Only the alert lookup runs; vendor/phone lookups are patched out."""

    def __init__(self, alert):
        self._alert = alert

    async def execute(self, _statement):
        return _FakeOneResult(self._alert)

    async def commit(self):
        pass


def _alert(**overrides):
    fields = dict(
        id=uuid4(),
        requested_by=uuid4(),
        status="open",
        item_description="Cement 50kg",
        quantity_needed=10,
        unit="bag",
        city="Abuja",
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _viewer(alert, role="buyer"):
    return SimpleNamespace(id=alert.requested_by, role=role)


def _call_sms_vendors(alert, viewer, db):
    from app.api.v1.endpoints import demand_alerts as endpoints

    return asyncio.run(endpoints.sms_vendors_about_demand(alert.id, viewer, db))




def test_sms_vendors_404s_for_an_unknown_alert():
    from fastapi import HTTPException

    alert = _alert()
    with pytest.raises(HTTPException) as err:
        _call_sms_vendors(alert, _viewer(alert), _AlertSession(None))
    assert err.value.status_code == 404


def test_sms_vendors_is_owner_only():
    from fastapi import HTTPException

    alert = _alert()
    stranger = SimpleNamespace(id=uuid4(), role="buyer")
    with pytest.raises(HTTPException) as err:
        _call_sms_vendors(alert, stranger, _AlertSession(alert))
    assert err.value.status_code == 403


def test_sms_vendors_refuses_a_closed_demand():
    from fastapi import HTTPException

    alert = _alert(status="agreed")
    with pytest.raises(HTTPException) as err:
        _call_sms_vendors(alert, _viewer(alert), _AlertSession(alert))
    assert err.value.status_code == 400


def test_sms_vendors_asks_the_buyer_to_turn_sms_on_first(monkeypatch):
    from fastapi import HTTPException

    async def refused(db, user_id, kind=None):
        return False

    monkeypatch.setattr(sms_service, "user_enabled", refused)

    alert = _alert()
    with pytest.raises(HTTPException) as err:
        _call_sms_vendors(alert, _viewer(alert), _AlertSession(alert))

    assert err.value.status_code == 400
    assert "Settings" in err.value.detail


def test_sms_vendors_reports_an_account_that_switched_sms_off(monkeypatch):
    from fastapi import HTTPException

    async def one_phone(db, description, limit=None):
        return ["08031234567"]

    async def refuses(*args, **kwargs):
        return {"sent": 0, "failed": 0, "skipped": 0, "pages": 0,
                "price_ngn": 0.0, "tokens": 0.0, "reason": "user_disabled"}

    monkeypatch.setattr(demand, "vendor_contact_numbers", one_phone)
    monkeypatch.setattr(sms_service, "send_bulk", refuses)

    alert = _alert()
    with pytest.raises(HTTPException) as err:
        _call_sms_vendors(alert, _viewer(alert), _AlertSession(alert))

    assert err.value.status_code == 400


def test_sms_vendors_reports_a_platform_wide_shutdown(monkeypatch):
    """Admin switched SMS off: report it, never charge, and never raise."""
    async def one_phone(db, description, limit=None):
        return ["08031234567"]

    async def shutdown(*args, **kwargs):
        return {"sent": 0, "failed": 0, "skipped": 0, "pages": 0,
                "price_ngn": 0.0, "tokens": 0.0, "reason": "disabled"}

    monkeypatch.setattr(demand, "vendor_contact_numbers", one_phone)
    monkeypatch.setattr(sms_service, "send_bulk", shutdown)

    alert = _alert()
    result = _call_sms_vendors(alert, _viewer(alert), _AlertSession(alert))

    assert result["sent"] == 0
    assert result["recipients"] == 1
    assert "administrator" in result["message"]


def test_sms_vendors_with_no_matching_vendor_costs_nothing(monkeypatch):
    async def no_phones(db, description, limit=None):
        return []

    monkeypatch.setattr(demand, "vendor_contact_numbers", no_phones)

    alert = _alert()
    result = _call_sms_vendors(alert, _viewer(alert), _AlertSession(alert))

    assert result["recipients"] == 0
    assert result["sent"] == 0
    assert result["price_ngn"] == 0.0
    assert result["reason"] == "no_recipient"


def test_sms_vendors_returns_402_when_the_wallet_cannot_cover_it(monkeypatch):
    from fastapi import HTTPException

    async def one_phone(db, description, limit=None):
        return ["08031234567"]

    async def refuses(*args, **kwargs):
        return {"sent": 0, "failed": 0, "skipped": 1, "pages": 1,
                "price_ngn": 0.0, "tokens": 0.0,
                "reason": "insufficient_tokens"}

    monkeypatch.setattr(demand, "vendor_contact_numbers", one_phone)
    monkeypatch.setattr(sms_service, "send_bulk", refuses)

    alert = _alert()
    with pytest.raises(HTTPException) as err:
        _call_sms_vendors(alert, _viewer(alert), _AlertSession(alert))

    assert err.value.status_code == 402
    assert "Insufficient tokens" in err.value.detail


def test_sms_vendors_reports_what_was_sent_and_what_it_cost(monkeypatch):
    async def two_phones(db, description, limit=None):
        return ["08031234567", "08039876543"]

    async def sends(*args, **kwargs):
        return {"sent": 2, "failed": 0, "skipped": 0, "pages": 2,
                "price_ngn": 16.0, "tokens": 0.032, "reason": None}

    monkeypatch.setattr(demand, "vendor_contact_numbers", two_phones)
    monkeypatch.setattr(sms_service, "send_bulk", sends)

    alert = _alert()
    result = _call_sms_vendors(alert, _viewer(alert), _AlertSession(alert))

    assert result["recipients"] == 2
    assert result["sent"] == 2
    assert result["price_ngn"] == pytest.approx(16.0)
