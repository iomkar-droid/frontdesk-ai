"""Monthly usage counters per company (for billing later). Atomic upsert, works on Postgres and SQLite."""
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from frontdesk.db.models import UsageCounter, utcnow

METRICS = ("messages", "answers", "handoffs", "documents", "lead_runs", "reports")


def month_key(dt=None) -> str:
    return (dt or utcnow()).strftime("%Y-%m")


def bump(s: Session, company_id: int, metric: str, n: int = 1) -> None:
    insert = postgresql.insert if s.get_bind().dialect.name == "postgresql" else sqlite.insert
    stmt = insert(UsageCounter).values(company_id=company_id, month=month_key(), metric=metric, value=n)
    s.execute(stmt.on_conflict_do_update(index_elements=["company_id", "month", "metric"], set_={"value": UsageCounter.value + n}))


def for_company(s: Session, company_id: int, month: str | None = None) -> dict:
    rows = s.execute(select(UsageCounter.metric, UsageCounter.value).where(UsageCounter.company_id == company_id, UsageCounter.month == (month or month_key())))
    got = dict(rows.all())
    return {m: got.get(m, 0) for m in METRICS}


def for_all(s: Session, month: str | None = None) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for cid, metric, value in s.execute(select(UsageCounter.company_id, UsageCounter.metric, UsageCounter.value).where(UsageCounter.month == (month or month_key()))):
        out.setdefault(cid, {m: 0 for m in METRICS})[metric] = value
    return out
