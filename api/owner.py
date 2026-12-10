"""Owner console: health, versions, errors and usage COUNTS per company. Never any company content."""
import re
import time
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from frontdesk import __version__, accounts, plans, usage
from frontdesk.api.deps import get_session, owner_only
from frontdesk.db.models import AuditLog, Company, Document, ErrorEvent, Handoff, Message, User, aware, utcnow
from frontdesk.security import audit

router = APIRouter(prefix="/api/owner", tags=["owner"], dependencies=[Depends(owner_only)])
STARTED = time.time()


class NewCompany(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    country: str = Field(default="India", max_length=100)
    admin_email: str = Field(max_length=254)
    admin_password: str = Field(max_length=200)


class PlanIn(BaseModel):
    plan: str | None = Field(default=None, min_length=1, max_length=30)
    enforcement: Literal["warn", "pause"] | None = None
    grace_days: int | None = Field(default=None, ge=0, le=60)
    active_until: datetime | None = None
    monthly_message_limit: int | None = Field(default=None, ge=0)


class Toggle(BaseModel):
    active: bool


def _count(s: Session, model, since):
    return dict(s.execute(select(model.company_id, func.count()).where(model.created_at >= since).group_by(model.company_id)).all())


@router.get("/health")
def health(s: Session = Depends(get_session)):
    try:
        s.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    since = utcnow() - timedelta(hours=24)
    msgs, hos, errs = _count(s, Message, since), _count(s, Handoff, since), _count(s, ErrorEvent, since)
    docs = dict(s.execute(select(Document.company_id, func.count()).group_by(Document.company_id)).all())
    users = dict(s.execute(select(User.company_id, func.count()).group_by(User.company_id)).all())
    rows = [{"id": c.id, "name": c.name, "active": c.active, "users": users.get(c.id, 0), "documents": docs.get(c.id, 0),
             "messages_24h": msgs.get(c.id, 0), "handoffs_24h": hos.get(c.id, 0), "errors_24h": errs.get(c.id, 0),
             "last_seen": c.last_seen.isoformat() if c.last_seen else None} for c in s.scalars(select(Company).order_by(Company.id))]
    recent = [{"when": e.created_at.isoformat(), "company_id": e.company_id, "route": e.route, "error_type": e.error_type}
              for e in s.scalars(select(ErrorEvent).order_by(ErrorEvent.id.desc()).limit(25))]
    return {"status": "ok" if db_ok else "degraded", "version": __version__, "database": "ok" if db_ok else "down",
            "uptime_seconds": int(time.time() - STARTED), "companies": rows, "recent_errors": recent,
            "note": "Counts only. Owners cannot see company documents, chats, leads or reports."}


@router.post("/companies")
def create_company(b: NewCompany, request: Request, owner: User = Depends(owner_only), s: Session = Depends(get_session)):
    try:
        c = accounts.create_company(s, b.name, b.country)
        accounts.create_user(s, b.admin_email, b.admin_password, "admin", c.id)
    except ValueError as e:
        s.rollback()
        raise HTTPException(400, str(e)) from e
    audit.record(s, "company.create", request=request, user=owner, target=c.name)
    s.commit()
    return {"id": c.id, "name": c.name, "public_key": c.public_key}


@router.patch("/companies/{company_id}")
def set_active(company_id: int, b: Toggle, request: Request, owner: User = Depends(owner_only), s: Session = Depends(get_session)):
    c = s.get(Company, company_id)
    if c is None:
        raise HTTPException(404, "Company not found")
    c.active = b.active
    audit.record(s, "company.activate" if b.active else "company.deactivate", request=request, user=owner, target=c.name)
    s.commit()
    return {"id": c.id, "active": c.active}


class ResetAdmin(BaseModel):
    email: str | None = Field(default=None, max_length=254)


@router.post("/companies/{company_id}/reset-admin")
def reset_admin(company_id: int, b: ResetAdmin, request: Request, owner: User = Depends(owner_only), s: Session = Depends(get_session)):
    """Lets the owner recover a company that lost its admin login. Resets credentials only; the owner still cannot see company data."""
    q = select(User).where(User.company_id == company_id, User.role == "admin").order_by(User.id)
    if b.email:
        q = q.where(User.email == b.email.strip().lower())
    admin = s.scalars(q).first()
    if admin is None:
        raise HTTPException(404, "Admin not found")
    temp = accounts.reset_password(s, admin)
    audit.record(s, "admin.reset_password", request=request, user=owner, target=f"company {company_id}: {admin.email}")
    s.commit()
    return {"email": admin.email, "temporary_password": temp, "note": "Shown once. The admin must change it at next login."}


@router.get("/audit")
def owner_audit(s: Session = Depends(get_session)):
    rows = s.scalars(select(AuditLog).where(AuditLog.company_id.is_(None)).order_by(AuditLog.id.desc()).limit(100))
    return [{"when": r.created_at.isoformat(), "actor": r.actor, "action": r.action, "target": r.target, "outcome": r.outcome, "ip": r.ip} for r in rows]


@router.get("/usage")
def usage_report(month: str | None = None, s: Session = Depends(get_session)):
    """Monthly usage per company (for billing). Counts only."""
    if month and not re.fullmatch(r"\d{4}-\d{2}", month):
        raise HTTPException(400, "month must look like 2026-11")
    month = month or usage.month_key()
    allu, now = usage.for_all(s, month), utcnow()
    rows = []
    for c in s.scalars(select(Company).order_by(Company.id)):
        u = allu.get(c.id, {m: 0 for m in usage.METRICS})
        rows.append({"id": c.id, "name": c.name, "plan": c.plan, "active_until": c.active_until.isoformat() if c.active_until else None,
                     "monthly_message_limit": c.monthly_message_limit, "usage": u,
                     "over_limit": c.monthly_message_limit is not None and u["messages"] > c.monthly_message_limit,
                     "expired": bool(c.active_until and aware(c.active_until) < now), "enforcement": c.enforcement, "grace_days": c.grace_days,
                     "state": plans.evaluate(s, c, u["messages"], now)})
    return {"month": month, "companies": rows, "note": "Plan fields are stored for billing later. Nothing is blocked automatically yet."}


@router.patch("/companies/{company_id}/plan")
def set_plan(company_id: int, b: PlanIn, request: Request, owner: User = Depends(owner_only), s: Session = Depends(get_session)):
    c = s.get(Company, company_id)
    if c is None:
        raise HTTPException(404, "Company not found")
    for field in b.model_fields_set:
        value = getattr(b, field)
        if value is None and field in ("plan", "enforcement", "grace_days"):
            raise HTTPException(422, f"{field} cannot be empty")
        setattr(c, field, value)
    audit.record(s, "company.plan", request=request, user=owner, target=f"{c.name}: {sorted(b.model_fields_set)}")
    s.commit()
    return {"id": c.id, "plan": c.plan, "active_until": c.active_until.isoformat() if c.active_until else None, "monthly_message_limit": c.monthly_message_limit,
            "enforcement": c.enforcement, "grace_days": c.grace_days}
