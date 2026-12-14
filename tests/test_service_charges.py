"""Naira-denominated service charges + the fractional wallet that enforces them.

Locks the pricing promises admins configure (Admin -> Pricing -> Service
charges):

1. Prices are set in Naira and converted to tokens at the token value, so ₦8
   SMS is 0.016 tokens at ₦500/token and 0.008 at ₦1,000 - the Naira price
   never moves when the token value does.
2. Page counting comes from the document (PDF pages, workbook sheets, Word
   tables), never from the caller.
3. The monthly free allowance is a Naira credit applied before the wallet; a
   charge larger than the remaining credit is not silently free.
"""
import asyncio
from decimal import Decimal
from tempfile import SpooledTemporaryFile

import pytest

from app.models.token_usage import TokenUsage
from app.services import runtime_settings
from app.services import service_charge_service as charges
from app.services.token_service import TokenService
from datetime import datetime


@pytest.fixture(autouse=True)
def clear_runtime_cache():
    """No system_settings rows are loaded here; start from config defaults."""
    runtime_settings._cache.clear()
    runtime_settings.invalidate()
    yield
    runtime_settings._cache.clear()
    runtime_settings.invalidate()


def _usage(balance="0.0000", used="0.0000", user_id="user-1") -> TokenUsage:
    return TokenUsage(
        user_id=user_id,
        balance=Decimal(balance),
        lifetime_purchased=0,
        lifetime_consumed=Decimal("0.0000"),
        free_tier_used_this_month=Decimal(used),
        free_tier_month=datetime.utcnow().strftime("%Y-%m"),
    )


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeSession:
    """Minimal AsyncSession: returns the usage row and records writes."""

    def __init__(self, usage):
        self.usage = usage
        self.added = []
        self.commits = 0

    async def execute(self, _statement):
        return _Result(self.usage)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def refresh(self, _obj):
        pass


# ── Price list ───────────────────────────────────────────────────────────────

def test_defaults_preserve_the_previous_token_economics():
    assert charges.quote("boq_generate_manual")["tokens"] == pytest.approx(1.0)
    assert charges.quote("boq_generate_drawing", pages=2)["tokens"] == pytest.approx(2.0)
    assert charges.quote("boq_verify", pages=5)["tokens"] == pytest.approx(1.0)
    assert charges.quote("export_pdf")["tokens"] == pytest.approx(1.0)
    assert charges.quote("export_excel")["tokens"] == pytest.approx(0.5)
    assert charges.quote("export_docx")["tokens"] == pytest.approx(0.5)
    assert charges.quote("export_csv")["tokens"] == pytest.approx(0.5)


def test_sms_is_priced_per_160_character_page():
    assert charges.sms_pages("") == 1
    assert charges.sms_pages("x" * 160) == 1
    assert charges.sms_pages("x" * 161) == 2

    one_page = charges.quote("sms", pages=1)
    assert one_page["price_ngn"] == pytest.approx(8.0)
    assert one_page["tokens"] == pytest.approx(0.016)

    assert charges.quote("sms", pages=3)["tokens"] == pytest.approx(0.048)


def test_changing_the_token_value_reprices_tokens_not_naira():
    runtime_settings._cache["token_value_ngn"] = "1000"
    quote = charges.quote("sms", pages=1)
    assert quote["price_ngn"] == pytest.approx(8.0)
    assert quote["tokens"] == pytest.approx(0.008)
    assert quote["token_value_ngn"] == pytest.approx(1000.0)


def test_flat_actions_ignore_a_page_count():
    quote = charges.quote("export_pdf", pages=99)
    assert quote["pages"] == 1
    assert quote["tokens"] == pytest.approx(1.0)


def test_unknown_actions_are_rejected_instead_of_charged_as_zero():
    with pytest.raises(ValueError):
        charges.quote("not_a_real_action")


def test_free_tier_is_a_naira_credit():
    assert charges.free_tier_monthly_tokens() == Decimal("2.0000")

    runtime_settings._cache["free_tier_monthly_credit_ngn"] = "500"
    assert charges.free_tier_monthly_tokens() == Decimal("1.0000")

    runtime_settings._cache["free_tier_enabled"] = "false"
    assert charges.free_tier_monthly_tokens() == Decimal("0.0000")


def test_describe_rates_exposes_the_enforced_price_list():
    described = charges.describe_rates()
    assert described["token_value_ngn"] == pytest.approx(500.0)
    assert described["free_tier_monthly_tokens"] == pytest.approx(2.0)
    assert described["actions"]["sms"]["per"] == "page"
    assert described["actions"]["export_excel"]["price_ngn"] == pytest.approx(250.0)


# ── Page counting ────────────────────────────────────────────────────────────

def test_pdf_pages_are_counted_from_the_document():
    import fitz

    document = fitz.open()
    for _ in range(3):
        document.new_page()
    content = document.tobytes()

    assert charges.count_document_pages(content, "bill.pdf") == 3


def test_excel_sheets_are_billable_pages():
    import io

    import openpyxl

    workbook = openpyxl.Workbook()
    workbook.active.title = "SUMMARY"
    workbook.create_sheet("ELEMENT 1")
    buffer = io.BytesIO()
    workbook.save(buffer)

    assert charges.count_document_pages(buffer.getvalue(), "bill.xlsx") == 2


def test_word_tables_are_billable_pages():
    import io

    from docx import Document

    document = Document()
    for index in range(2):
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = f"ELEMENT {index + 1}"
        table.cell(0, 1).text = "100"
    buffer = io.BytesIO()
    document.save(buffer)

    assert charges.count_document_pages(buffer.getvalue(), "bill.docx") == 2


def test_csv_and_unknown_files_are_one_page():
    assert charges.count_document_pages(b"description,qty,rate\n", "bill.csv") == 1
    assert charges.count_document_pages(b"not really a pdf", "bill.pdf") == 1


def test_counting_a_stream_restores_its_position_for_the_parser():
    import fitz

    document = fitz.open()
    document.new_page()
    spool = SpooledTemporaryFile()
    spool.write(document.tobytes())
    spool.seek(0)

    assert charges.count_document_pages(spool, "bill.pdf") == 1
    assert spool.tell() == 0
    assert spool.read().startswith(b"%PDF")
    spool.close()


# ── Wallet enforcement ───────────────────────────────────────────────────────

def test_free_credit_covers_two_manual_generations_then_refuses():
    usage = _usage()
    session = _FakeSession(usage)
    service = TokenService(session)

    assert asyncio.run(service._deduct_locked("user-1", "boq_generate_manual", Decimal("1.0")))
    assert asyncio.run(service._deduct_locked("user-1", "boq_generate_manual", Decimal("1.0")))
    assert usage.free_tier_used_this_month == Decimal("2.0000")
    assert usage.balance == Decimal("0.0000")

    assert not asyncio.run(
        service._deduct_locked("user-1", "boq_generate_manual", Decimal("1.0"))
    )


def test_a_charge_larger_than_the_free_credit_only_debits_the_remainder():
    # 0.5 tokens of free credit left, 0.5 in the wallet: a 1.0 charge is payable.
    usage = _usage(balance="0.5", used="1.5")
    service = TokenService(_FakeSession(usage))

    assert asyncio.run(service._deduct_locked("user-1", "boq_generate_manual", Decimal("1.0")))
    assert usage.free_tier_used_this_month == Decimal("2.0000")
    assert usage.balance == Decimal("0.0000")
    assert usage.lifetime_consumed == Decimal("0.5000")


def test_insufficient_paid_remainder_is_refused_without_spending_the_credit():
    usage = _usage(balance="0.2", used="1.5")
    service = TokenService(_FakeSession(usage))

    assert not asyncio.run(
        service._deduct_locked("user-1", "boq_generate_manual", Decimal("1.0"))
    )
    # Nothing changed: a refused charge must not eat the free allowance.
    assert usage.free_tier_used_this_month == Decimal("1.5000")
    assert usage.balance == Decimal("0.2000")


def test_sms_fractional_charge_debits_the_wallet_exactly():
    usage = _usage(balance="1.0", used="2.0")
    session = _FakeSession(usage)
    service = TokenService(session)

    assert asyncio.run(service._deduct_locked("user-1", "sms", Decimal("0.016")))
    assert usage.balance == Decimal("0.9840")
    assert usage.lifetime_consumed == Decimal("0.0160")

    transaction = session.added[-1]
    assert transaction.amount == Decimal("-0.0160")
    assert transaction.balance_after == Decimal("0.9840")


def test_refund_restores_a_failed_job_charge():
    usage = _usage(balance="0.9", used="2.0", user_id="refund-user")
    session = _FakeSession(usage)
    service = TokenService(session)

    assert asyncio.run(service.refund_tokens("refund-user", 0.1, action_type="boq_verify_refund"))
    assert usage.balance == Decimal("1.0000")
    assert session.added[-1].amount == Decimal("0.1000")


def test_refund_lock_survives_a_fresh_event_loop():
    """Celery runs each task on a new loop; a cached lock must not break it."""
    usage = _usage(balance="0.9000", used="2.0", user_id="celery-user")
    service = TokenService(_FakeSession(usage))

    assert asyncio.run(service.refund_tokens("celery-user", 0.05))
    assert asyncio.run(service.refund_tokens("celery-user", 0.05))
    assert usage.balance == Decimal("1.0000")

