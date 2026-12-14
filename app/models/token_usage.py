"""
TokenUsage model - tracks user token balance and consumption.
"""
from sqlalchemy import Column, String, Integer, Float, DateTime, Numeric, Enum as SAEnum, ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func
import uuid
import enum

from app.core.database import Base


class TransactionType(str, enum.Enum):
    PURCHASE = "purchase"
    CONSUMPTION = "consumption"
    REFUND = "refund"
    FREE_TIER = "free_tier"
    EXPIRY = "expiry"


class TokenUsage(Base):
    __tablename__ = "token_usage"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)

    # Balance tracking. Numeric, not Integer: charges are set in Naira and
    # converted at the admin token value, which yields fractional tokens
    # (₦8 SMS / ₦500 per token = 0.016). Tokens are still *bought* in whole
    # units, so `lifetime_purchased` remains an integer.
    balance = Column(Numeric(14, 4), default=0, nullable=False)
    lifetime_purchased = Column(Integer, default=0, nullable=False)
    lifetime_consumed = Column(Numeric(14, 4), default=0, nullable=False)

    # Monthly free tier tracking (a token amount, not an action count).
    free_tier_used_this_month = Column(Numeric(14, 4), default=0, nullable=False)
    free_tier_month = Column(String(7), nullable=True)  # "2026-07"

    # Server-side chat message limits (mirrors free_tier_* pattern)
    chat_messages_used_this_month = Column(Integer, default=0, nullable=False)
    chat_messages_month = Column(String(7), nullable=True)  # "2026-07"

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class TokenTransaction(Base):
    __tablename__ = "token_transactions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)

    transaction_type = Column(SAEnum(TransactionType, values_callable=lambda x: [e.value for e in x]), nullable=False)
    # Numeric so a fractional charge (e.g. 0.016 tokens for one SMS) is exact.
    amount = Column(Numeric(14, 4), nullable=False)  # positive for purchase, negative for consumption
    balance_after = Column(Numeric(14, 4), nullable=False)

    # Context
    action_type = Column(String(50), nullable=True)  # "boq_generate_manual", "export_pdf", etc.
    boq_id = Column(String(50), nullable=True)
    reference = Column(String(100), nullable=True)  # payment reference for purchases

    description = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
