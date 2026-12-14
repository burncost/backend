"""Naira-denominated per-action charges enforced on the backend.

Admins publish what an action costs in Naira (Admin -> Pricing -> Service
charges); this module turns that price into tokens at the configured token value
(`token_value_ngn`, default ₦500) and debits the wallet through
:class:`app.services.token_service.TokenService`.

Why Naira first: an SMS costs ₦8 whether a token happens to be worth ₦500 or
₦250, so the price list must not drift when the token value changes. Only the
token conversion changes.

Chargeable actions and their billable unit:

===========================  ==============  =========================
action                       unit            default price
===========================  ==============  =========================
``boq_generate_manual``      action          ₦500  -> 1.0 token
``boq_generate_drawing``     page            ₦500  -> 1.0 token/page
``boq_verify``               page            ₦100  -> 0.2 token/page
``export_pdf``               action          ₦500  -> 1.0 token
``export_excel``             action          ₦250  -> 0.5 token
``export_docx``              action          ₦250  -> 0.5 token
``export_csv``               action          ₦250  -> 0.5 token
``sms``                      page (160 ch)   ₦8    -> 0.016 token/page
===========================  ==============  =========================

Page counting never trusts a client-supplied number: it is read from the
document itself (PDF pages, workbook sheets, Word tables/page breaks). A file
that cannot be inspected is billed as one page, which is the cheapest outcome
for the caller and keeps a malformed upload from being free.

SMS is chargeable through :func:`charge_sms`, and
:mod:`app.services.sms_service` is the single caller: it prices the message,
debits the sender, sends via :meth:`NotificationService.send_sms` and refunds a
charge whose message the provider rejected. The three flows that reach it are
demand-alert vendor notifications, order/payment updates and the buyer's manual
"SMS vendors" action (``POST /demand-alerts/{id}/sms-vendors``).
"""
from __future__ import annotations

import io
import logging
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from math import ceil
from typing import Any, BinaryIO, Dict, Iterator, Optional, Tuple, Union

from app.services import runtime_settings

logger = logging.getLogger(__name__)

#: Token amounts are stored with 4 decimal places (see the wallet migration).
TOKEN_QUANT = Decimal("0.0001")
#: Naira prices are whole kobo at most.
NGN_QUANT = Decimal("0.01")
#: A standard single SMS page, the unit admins price.
SMS_CHARS_PER_PAGE = 160
DEFAULT_TOKEN_VALUE_NGN = Decimal("500")

DocumentSource = Union[bytes, bytearray, BinaryIO]

#: Human labels used by the admin UI and the 402 message.
ACTION_LABELS: Dict[str, str] = {
    "boq_generate_manual": "Manual BOQ generation",
    "boq_generate_drawing": "BOQ generation from drawing",
    "boq_verify": "Uploaded BOQ verification",
    "export_pdf": "PDF export",
    "export_excel": "Excel export",
    "export_docx": "Word export",
    "export_csv": "CSV export",
    "sms": "SMS",
}

#: Actions charged once per call, regardless of any page count.
_FLAT_ACTIONS: Dict[str, str] = {
    "boq_generate_manual": "boq_generation_manual_price_ngn",
    "export_pdf": "export_pdf_price_ngn",
    "export_excel": "export_excel_price_ngn",
    "export_docx": "export_docx_price_ngn",
    "export_csv": "export_csv_price_ngn",
}

#: Actions charged per page (160-character message page for SMS).
_PER_PAGE_ACTIONS: Dict[str, str] = {
    "boq_generate_drawing": "boq_generation_drawing_price_per_page_ngn",
    "boq_verify": "boq_verification_price_per_page_ngn",
    "sms": "sms_price_per_page_ngn",
}

#: Runtime defaults fall back to `app.config.settings` via runtime_settings.
_RATE_DEFAULTS: Dict[str, Decimal] = {
    "token_value_ngn": DEFAULT_TOKEN_VALUE_NGN,
    "sms_price_per_page_ngn": Decimal("8"),
    "boq_generation_manual_price_ngn": Decimal("500"),
    "boq_generation_drawing_price_per_page_ngn": Decimal("500"),
    "boq_verification_price_per_page_ngn": Decimal("100"),
    "export_pdf_price_ngn": Decimal("500"),
    "export_excel_price_ngn": Decimal("250"),
    "export_docx_price_ngn": Decimal("250"),
    "export_csv_price_ngn": Decimal("250"),
    "free_tier_monthly_credit_ngn": Decimal("1000"),
}


# ── Rates ────────────────────────────────────────────────────────────────────

def _money(value: Any, fallback: Decimal = Decimal("0")) -> Decimal:
    """Coerce a Naira amount to a non-negative 2dp Decimal."""
    try:
        amount = Decimal(str(value)).quantize(NGN_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return fallback
    return amount if amount > 0 else Decimal("0.00")


def load_rates() -> Dict[str, Decimal]:
    """Current effective Naira price list (DB override -> config default).

    `token_value_ngn` is forced above zero: a zero token value would make every
    charge an infinite number of tokens. Everything else is clamped at zero so a
    negative admin value can never *credit* a caller.
    """
    rates: Dict[str, Decimal] = {}
    for key, default in _RATE_DEFAULTS.items():
        rates[key] = _money(runtime_settings.get_decimal(key, default), default)
    if rates["token_value_ngn"] <= 0:
        rates["token_value_ngn"] = DEFAULT_TOKEN_VALUE_NGN.quantize(NGN_QUANT)
    return rates


def tokens_for_ngn(amount_ngn: Any, token_value_ngn: Any = None) -> Decimal:
    """Convert a Naira amount to tokens, rounded half-up to 4 decimal places."""
    try:
        amount = Decimal(str(amount_ngn if amount_ngn is not None else 0))
    except (InvalidOperation, ValueError, TypeError):
        amount = Decimal("0")
    if amount <= 0:
        return Decimal("0.0000")

    value = token_value_ngn
    if value is None:
        value = load_rates()["token_value_ngn"]
    try:
        value_dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        value_dec = DEFAULT_TOKEN_VALUE_NGN
    if value_dec <= 0:
        value_dec = DEFAULT_TOKEN_VALUE_NGN
    return (amount / value_dec).quantize(TOKEN_QUANT, rounding=ROUND_HALF_UP)


def free_tier_monthly_tokens() -> Decimal:
    """The monthly free allowance expressed in tokens (0 when disabled).

    Held in tokens so it is spent exactly like the wallet. A mid-month change to
    the token value therefore re-prices whatever credit remains (the published
    allowance is still the configured Naira amount at the new value).
    """
    if not runtime_settings.get_bool("free_tier_enabled", True):
        return Decimal("0.0000")
    rates = load_rates()
    value = rates["token_value_ngn"]
    credit = rates["free_tier_monthly_credit_ngn"]
    if value <= 0 or credit <= 0:
        return Decimal("0.0000")
    return (credit / value).quantize(TOKEN_QUANT, rounding=ROUND_HALF_UP)


# ── Quotes ───────────────────────────────────────────────────────────────────

def sms_pages(message: Optional[str]) -> int:
    """Billable SMS pages: one per 160 characters, minimum one."""
    return max(1, ceil(len(message or "") / SMS_CHARS_PER_PAGE))


def quote(
    action: str,
    pages: int = 1,
    export_format: Optional[str] = None,
) -> Dict[str, Any]:
    """Price one action. ``export_format`` is a convenience for ``export_*``.

    Raises :class:`ValueError` for an action that is not chargeable, so a typo
    can never silently charge nothing.
    """
    key = (action or "").strip().lower()
    if export_format and not key.startswith("export_"):
        key = f"export_{str(export_format).strip().lower()}"
    if key not in _FLAT_ACTIONS and key not in _PER_PAGE_ACTIONS:
        raise ValueError(f"Unknown chargeable action: {action}")

    rates = load_rates()
    token_value = rates["token_value_ngn"]
    if key in _FLAT_ACTIONS:
        billable_pages = 1
        unit = rates[_FLAT_ACTIONS[key]]
        amount = _money(unit)
    else:
        billable_pages = max(1, int(pages or 1))
        unit = rates[_PER_PAGE_ACTIONS[key]]
        amount = _money(unit * billable_pages)

    tokens = tokens_for_ngn(amount, token_value)
    return {
        "action": key,
        "label": ACTION_LABELS.get(key, key),
        "pages": billable_pages,
        "unit_price_ngn": float(unit),
        "price_ngn": float(amount),
        "tokens": float(tokens),
        "token_value_ngn": float(token_value),
    }


def insufficient_detail(quote_result: Dict[str, Any]) -> str:
    """402 message that names the exact Naira and token price."""
    return (
        f"Insufficient tokens: {quote_result['label']} costs "
        f"₦{quote_result['price_ngn']:,.2f} ({quote_result['tokens']:g} tokens). "
        "Purchase tokens to continue."
    )


def describe_rates() -> Dict[str, Any]:
    """Public shape of the price list for `/tokens/pricing` and the admin UI."""
    rates = load_rates()
    token_value = rates["token_value_ngn"]
    actions: Dict[str, Dict[str, Any]] = {}
    for key in list(_FLAT_ACTIONS) + list(_PER_PAGE_ACTIONS):
        setting_key = _FLAT_ACTIONS.get(key) or _PER_PAGE_ACTIONS[key]
        unit = rates[setting_key]
        actions[key] = {
            "label": ACTION_LABELS.get(key, key),
            "price_ngn": float(unit),
            "per": "action" if key in _FLAT_ACTIONS else "page",
            "tokens": float(tokens_for_ngn(unit, token_value)),
        }
    return {
        "token_value_ngn": float(token_value),
        "free_tier_enabled": runtime_settings.get_bool("free_tier_enabled", True),
        "free_tier_monthly_credit_ngn": float(rates["free_tier_monthly_credit_ngn"]),
        "free_tier_monthly_tokens": float(free_tier_monthly_tokens()),
        "actions": actions,
    }


# ── Page counting ────────────────────────────────────────────────────────────

def _extension(filename: Optional[str]) -> str:
    name = (filename or "").strip().lower()
    return ("." + name.rsplit(".", 1)[-1]) if "." in name else ""


@contextmanager
def _readable(source: DocumentSource) -> Iterator[Any]:
    """Yield a stream for a bytes blob or an already-open seekable file."""
    if isinstance(source, (bytes, bytearray)):
        yield io.BytesIO(bytes(source))
    else:
        yield source


def count_document_pages(source: DocumentSource, filename: Optional[str]) -> int:
    """Billable pages in an uploaded/generated document.

    PDF -> page count, Excel (.xlsx/.xlsm/.xls) -> sheet count, Word -> tables
    plus explicit page breaks, CSV/anything else -> 1. The stream's position is
    restored to the start so the caller can hand the same object to a parser.
    A file that cannot be inspected is billed as one page.
    """
    extension = _extension(filename)
    owned_stream = not isinstance(source, (bytes, bytearray))
    if owned_stream:
        try:
            source.seek(0)
        except (AttributeError, OSError, ValueError):
            return 1
    try:
        if extension == ".pdf":
            import pdfplumber

            with _readable(source) as stream, pdfplumber.open(stream) as pdf:
                return max(1, len(pdf.pages))

        if extension in (".xlsx", ".xlsm"):
            import openpyxl

            with _readable(source) as stream:
                workbook = openpyxl.load_workbook(stream, read_only=True, data_only=True)
                try:
                    return max(1, len(workbook.worksheets))
                finally:
                    workbook.close()

        if extension == ".xls":
            import xlrd

            with _readable(source) as stream:
                workbook = xlrd.open_workbook(file_contents=stream.read())
                return max(1, workbook.nsheets)

        if extension == ".docx":
            from docx import Document

            with _readable(source) as stream:
                document = Document(stream)
                # One table = one billable block; explicit page breaks add more.
                breaks = document.element.body.xml.count('w:type="page"')
                return max(1, len(document.tables) + breaks)
    except Exception as exc:  # noqa: BLE001 - a bad upload must not break the request
        logger.warning("Could not count pages in %r: %s", filename, exc)
        return 1
    finally:
        if owned_stream:
            try:
                source.seek(0)
            except (AttributeError, OSError, ValueError):
                pass
    return 1


# ── Enforcement ──────────────────────────────────────────────────────────────

async def charge(
    db: Any,
    user_id: str,
    action: str,
    *,
    pages: int = 1,
    export_format: Optional[str] = None,
    boq_id: Optional[str] = None,
    description: Optional[str] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Debit the caller's wallet for one action.

    Returns ``(charged, quote)``. ``charged`` is False only when the paid
    remainder (after the monthly free credit) exceeds the wallet balance; the
    caller answers with a 402 built from :func:`insufficient_detail`.
    """
    await runtime_settings.refresh(db)
    quote_result = quote(action, pages=pages, export_format=export_format)
    if quote_result["tokens"] <= 0:
        return True, quote_result

    # Imported lazily: TokenService asks this module for the free-tier allowance,
    # so a module-level import would be circular.
    from app.services.token_service import TokenService

    note = description or (
        f"{quote_result['label']} — ₦{quote_result['price_ngn']:,.2f} "
        f"({quote_result['tokens']:g} tokens)"
    )
    ok = await TokenService(db).deduct_amount(
        user_id=user_id,
        tokens=quote_result["tokens"],
        action_type=quote_result["action"],
        boq_id=boq_id,
        description=note,
    )
    return ok, quote_result


async def charge_sms(
    db: Any,
    user_id: str,
    message: str,
    *,
    to: Optional[str] = None,
    boq_id: Optional[str] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Charge one SMS send at the per-160-character-page price.

    Called only by :func:`app.services.sms_service.send`, which pairs the debit
    with the Termii call and refunds it when delivery is rejected.
    """
    pages = sms_pages(message)
    note = f"SMS to {to}" if to else "SMS send"
    return await charge(
        db,
        user_id,
        "sms",
        pages=pages,
        boq_id=boq_id,
        description=f"{note} ({pages} page{'s' if pages != 1 else ''})",
    )


