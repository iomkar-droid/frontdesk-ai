"""Database tables. Columns ending in _enc hold per-company encrypted bytes (see security/vault.py)."""
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import expression

from .base import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime) -> datetime:
    """SQLite returns naive datetimes; treat them as UTC so comparisons work on every database."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Company(Base):
    __tablename__ = "companies"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    country: Mapped[str] = mapped_column(String(100), default="India")
    public_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)     # used by the public chat link
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    wrapped_key: Mapped[bytes] = mapped_column(LargeBinary)                          # company data key, wrapped by master key
    settings_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    profile_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    profile_stale: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan: Mapped[str] = mapped_column(String(30), default="trial", server_default="trial")
    active_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    monthly_message_limit: Mapped[int | None] = mapped_column(Integer)
    enforcement: Mapped[str] = mapped_column(String(10), default="warn", server_default="warn")     # warn | pause
    grace_days: Mapped[int] = mapped_column(Integer, default=3, server_default="3")
    limit_exceeded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    index_embedder: Mapped[str | None] = mapped_column(String(120))     # which search model built this company's index


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)  # NULL = platform owner
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20))                      # owner | admin | staff
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    totp_secret: Mapped[bytes | None] = mapped_column(LargeBinary)       # wrapped by the master key
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=expression.false())
    totp_last_step: Mapped[int | None] = mapped_column(Integer)
    recovery_hashes: Mapped[str | None] = mapped_column(Text)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default=expression.false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    company: Mapped["Company | None"] = relationship()


class UserSession(Base):
    """One row per login. Lets users see and end their own sessions."""
    __tablename__ = "user_sessions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ip: Mapped[str] = mapped_column(String(64), default="")
    device: Mapped[str] = mapped_column(String(120), default="")
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class _Tenant:
    """Every company-owned table has company_id and is always queried with it."""
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)


class UsageCounter(_Tenant, Base):
    """Monthly counters kept for billing. Not deleted when a company deletes its data."""
    __tablename__ = "usage_counters"
    __table_args__ = (UniqueConstraint("company_id", "month", "metric"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    month: Mapped[str] = mapped_column(String(7))
    metric: Mapped[str] = mapped_column(String(30))
    value: Mapped[int] = mapped_column(Integer, default=0)


class SupportGrant(_Tenant, Base):
    """A company admin lets the owner view the company's data for a limited time."""
    __tablename__ = "support_grants"
    id: Mapped[int] = mapped_column(primary_key=True)
    granted_by: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class Document(_Tenant, Base):
    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(300))
    source: Mapped[str] = mapped_column(String(30), default="upload")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Chunk(_Tenant, Base):
    __tablename__ = "chunks"
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    text_enc: Mapped[bytes] = mapped_column(LargeBinary)
    emb_enc: Mapped[bytes] = mapped_column(LargeBinary)


class Conversation(_Tenant, Base):
    __tablename__ = "conversations"
    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(String(30), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Message(_Tenant, Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(10))
    text_enc: Mapped[bytes] = mapped_column(LargeBinary)
    outcome: Mapped[str | None] = mapped_column(String(20))
    best_score: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Handoff(_Tenant, Base):
    __tablename__ = "handoffs"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    number_enc: Mapped[bytes] = mapped_column(LargeBinary)
    status: Mapped[str] = mapped_column(String(20))
    summary_enc: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Callback(_Tenant, Base):
    __tablename__ = "callbacks"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    payload_enc: Mapped[bytes] = mapped_column(LargeBinary)       # {name, contact, summary}
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PendingQuestion(_Tenant, Base):
    __tablename__ = "pending_questions"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    question_enc: Mapped[bytes] = mapped_column(LargeBinary)
    answer_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    status: Mapped[str] = mapped_column(String(20), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LeadRun(_Tenant, Base):
    __tablename__ = "lead_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    queries: Mapped[list] = mapped_column(JSON)                   # generic keywords only (tested)
    n_leads: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Lead(_Tenant, Base):
    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("lead_runs.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(12))                 # competitor | prospect
    name: Mapped[str] = mapped_column(String(300))
    website: Mapped[str | None] = mapped_column(String(500))
    industry: Mapped[str | None] = mapped_column(String(120))
    city: Mapped[str | None] = mapped_column(String(120))
    country: Mapped[str | None] = mapped_column(String(100))
    score: Mapped[float] = mapped_column(Float, default=0.0)
    data_enc: Mapped[bytes] = mapped_column(LargeBinary)          # why, gaps+evidence, pitch, base_score
    feedback: Mapped[str | None] = mapped_column(String(12))
    source: Mapped[str] = mapped_column(String(500))              # real source record or URL (required)


class Report(_Tenant, Base):
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    sent_to: Mapped[str] = mapped_column(String(254))
    mode: Mapped[str] = mapped_column(String(10))
    html_enc: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Suggestion(_Tenant, Base):
    __tablename__ = "suggestions"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(30))
    payload_enc: Mapped[bytes] = mapped_column(LargeBinary)       # {text, evidence, action}
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Suppression(_Tenant, Base):
    __tablename__ = "suppression_list"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300))


class AuditLog(Base):
    """Who did what, and when. Actions only, never content."""
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    company_id: Mapped[int | None] = mapped_column(Integer, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer)
    actor: Mapped[str] = mapped_column(String(254), default="")
    action: Mapped[str] = mapped_column(String(60))
    target: Mapped[str] = mapped_column(String(200), default="")
    outcome: Mapped[str] = mapped_column(String(10), default="ok")
    ip: Mapped[str] = mapped_column(String(64), default="")


class ErrorEvent(Base):
    """Unhandled errors for the owner health page. Route and exception type only, no content."""
    __tablename__ = "error_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    company_id: Mapped[int | None] = mapped_column(Integer, index=True)
    route: Mapped[str] = mapped_column(String(200))
    error_type: Mapped[str] = mapped_column(String(120))


Index("ix_messages_company_created", Message.company_id, Message.created_at)
