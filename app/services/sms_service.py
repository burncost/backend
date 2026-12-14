"""Billable SMS delivery - the one place an SMS is charged *and* sent.

Admin -> Pricing -> Service charges sets the Naira price of one 160-character
SMS page (default ₦8). Every SMS the product sends goes through :func:`send`,
which:

1. normalises the recipient (a vendor's or buyer's saved phone number),
2. debits the sender's wallet - the monthly free credit is applied first,
3. hands the message to Termii via :class:`NotificationService`,
4. refunds exactly the charged amount when the provider rejects the message.

Nobody is charged without asking: an account opts in by switching on Settings ->
Notifications -> "SMS notifications" (:data:`MASTER_PREF_KEY`), and a vendor who
switched it off is never texted either. The only platform-wide switch is an admin
setting (`sms_notifications_enabled`), never an .env decision.

Callers that must never fail (a captured payment, a BOQ demand broadcast) use
:func:`send` / :func:`send_bulk` and ignore the result. An explicit user action
(``POST /demand-alerts/{id}/sms-vendors``) inspects ``reason ==
"insufficient_tokens"`` instead and answers 402 so the buyer can top up.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, Iterable, Optional

logger = logging.getLogger(__name__)

#: One broadcast can never text more recipients than this: a 300-line bill must
#: not fan out into hundreds of paid messages (and hundreds of Termii calls).
MAX_BROADCAST_RECIPIENTS = 8

#: Messages are clipped to a single billable page (160 GSM characters).
MAX_MESSAGE_CHARS = 160

#: Per-account master switch (Settings -> Notifications -> SMS notifications).
#: Opt-in: an account is only texted - and only ever charged - once the owner
#: switched this on, so missing/unreadable preferences mean "off".
MASTER_PREF_KEY = "sms_notifications"

#: Message kinds mapped to the granular toggle the settings screens expose, so
#: switching "Order Updates" (SMS) off really stops those texts.
KIND_PREF_KEYS: Dict[str, str] = {
    "order": "sms_orders",
    "payment": "sms_payments",
}

_NON_DIGITS = re.compile(r"\D")


def enabled() -> bool:
    """Platform-wide switch (Admin -> Settings), never an .env decision.

    The account holder decides whether *their* messages go out - see
    :func:`user_enabled`. This only lets an operator stop all paid SMS at once.
    """
    from app.services import runtime_settings

    return runtime_settings.get_bool("sms_notifications_enabled", True)


async def prefs_for(db: Any, user_id: Any) -> Dict[str, Any]:
    """Stored notification toggles for one account (empty when unknown).

    A failed lookup reads as "opted out": an unreadable preference must never
    cause a charge or an unrequested text.
    """
    from sqlalchemy import select

    from app.models.user import UserProfile

    try:
        profile = (await db.execute(
            select(UserProfile).where(UserProfile.user_id == user_id)
        )).scalar_one_or_none()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("SMS preference lookup failed for %s: %s", user_id, exc)
        return {}
    try:
        return dict(profile.notification_preferences or {}) if profile else {}
    except AttributeError:  # pragma: no cover - defensive
        return {}


def preference_allows(prefs: Optional[Dict[str, Any]], kind: Optional[str] = None) -> bool:
    """Opt-in master switch first, then the kind-specific toggle when it exists."""
    if not bool((prefs or {}).get(MASTER_PREF_KEY)):
        return False
    granular = KIND_PREF_KEYS.get(kind or "")
    if granular and (prefs or {}).get(granular) is False:
        return False
    return True


async def user_enabled(db: Any, user_id: Any, kind: Optional[str] = None) -> bool:
    """May this account be texted / charged for an SMS of `kind` right now?"""
    return preference_allows(await prefs_for(db, user_id), kind)


def normalise_phone(value: Any) -> Optional[str]:
    """Best-effort recipient number: keeps a leading '+', strips separators.

    Returns None for anything too short to be a phone number, so a profile with
    no saved number is skipped instead of being sent to Termii.
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    digits = _NON_DIGITS.sub("", raw)
    if len(digits) < 10:
        return None
    return f"+{digits}" if raw.startswith("+") else digits


def clip_message(message: Any, limit: int = MAX_MESSAGE_CHARS) -> str:
    """Trim a message to one billable page (whitespace collapsed)."""
    text = " ".join(str(message or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


async def send(
    db: Any,
    *,
    user_id: Any,
    to: Any,
    message: Any,
    boq_id: Optional[str] = None,
    kind: Optional[str] = None,
) -> Dict[str, Any]:
    """Charge the sender, send one SMS, refund when the provider rejects it.

    `kind` picks the granular settings toggle for what is being sent
    (``"order"`` / ``"payment"``; ``None`` = the master switch only).

    Returns ``{"sent": bool, "reason": str|None, "quote": dict|None}``. Never
    raises: a missing balance, a missing phone number, an account that switched
    SMS off or a provider outage is reported through ``reason`` so the caller can
    keep its own promise (the payment was already captured, the demand alert
    already exists, ...).
    """
    if not enabled():
        return {"sent": False, "reason": "disabled"}

    if not await user_enabled(db, user_id, kind):
        return {"sent": False, "reason": "user_disabled"}

    phone = normalise_phone(to)
    body = clip_message(message)
    if phone is None or not body:
        return {"sent": False, "reason": "no_recipient"}

    # Imported lazily: only a message that is really sent needs the price list
    # and the wallet.
    from app.services import service_charge_service as charges

    charged, quote_result = await charges.charge_sms(
        db, str(user_id), body, to=phone, boq_id=boq_id
    )
    if not charged:
        return {"sent": False, "reason": "insufficient_tokens", "quote": quote_result}

    from app.services.notification_service import NotificationService

    try:
        sent = await NotificationService().send_sms(phone, body)
    except Exception as exc:  # a provider bug must never break the caller
        logger.warning("SMS to %s failed: %s", phone, exc)
        sent = False

    if not sent:
        await refund_charge(db, user_id=str(user_id), quote=quote_result, boq_id=boq_id)
        return {"sent": False, "reason": "provider_error", "quote": quote_result}
    return {"sent": True, "reason": None, "quote": quote_result}



async def send_bulk(
    db: Any,
    *,
    user_id: Any,
    recipients: Iterable[Any],
    message: Any,
    boq_id: Optional[str] = None,
    limit: int = MAX_BROADCAST_RECIPIENTS,
    kind: Optional[str] = None,
) -> Dict[str, Any]:
    """Send one message to up to ``limit`` distinct recipients, charging each.

    Stops as soon as the sender cannot afford the next message (or switched SMS
    off), so a broadcast never leaves the wallet in debit; in-app notifications
    already written are untouched. Returns what was actually sent and what it
    cost.
    """
    result: Dict[str, Any] = {
        "sent": 0,
        "failed": 0,
        "skipped": 0,
        "pages": 0,
        "price_ngn": 0.0,
        "tokens": 0.0,
        "reason": None,
    }
    budget = max(0, int(limit or 0))
    # Consent is checked once per broadcast (the wallet price is per message, so
    # `send` still re-checks each recipient as the authoritative gate).
    if not enabled():
        result["reason"] = "disabled"
        return result
    if not await user_enabled(db, user_id, kind):
        result["reason"] = "user_disabled"
        return result
    seen = set()
    for raw in recipients:
        phone = normalise_phone(raw)
        if phone is None or phone in seen:
            continue
        if result["sent"] >= budget:
            break
        seen.add(phone)

        outcome = await send(
            db, user_id=user_id, to=phone, message=message, boq_id=boq_id, kind=kind
        )
        if outcome.get("sent"):
            quote_result = outcome.get("quote") or {}
            result["sent"] += 1
            result["pages"] += int(quote_result.get("pages") or 1)
            result["price_ngn"] = round(
                result["price_ngn"] + float(quote_result.get("price_ngn") or 0), 2
            )
            result["tokens"] = round(
                result["tokens"] + float(quote_result.get("tokens") or 0), 4
            )
            continue

        reason = outcome.get("reason")
        result["reason"] = reason
        if reason in ("insufficient_tokens", "disabled", "user_disabled"):
            break
        if reason == "no_recipient":
            result["skipped"] += 1
            continue
        result["failed"] += 1
    return result


async def refund_charge(
    db: Any,
    *,
    user_id: str,
    quote: Dict[str, Any],
    boq_id: Optional[str] = None,
) -> bool:
    """Credit back a charge whose message the provider rejected."""
    from app.services.token_service import TokenService

    try:
        return await TokenService(db).refund_tokens(
            user_id,
            quote.get("tokens") or 0,
            action_type="sms_refund",
            boq_id=boq_id,
            description=f"Refund: {quote.get('label', 'SMS')} not delivered",
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("SMS refund failed for %s: %s", user_id, exc)
        return False
