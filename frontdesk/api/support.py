"""Support access: a company admin lets the owner view its data for a limited time. Every view is written to the company's audit log."""
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from frontdesk.api import workspace
from frontdesk.api.deps import company_admin, get_session, owner_only
from frontdesk.company import load_profile
from frontdesk.db.models import Company, SupportGrant, User, aware, utcnow
from frontdesk.security import audit

company_router = APIRouter(prefix="/api/support", tags=["support"])
owner_router = APIRouter(prefix="/api/owner/support", tags=["support"], dependencies=[Depends(owner_only)])


class GrantIn(BaseModel):
    hours: int = Field(ge=1, le=72)


def active_grant(s: Session, company_id: int) -> SupportGrant | None:
    g = s.scalars(select(SupportGrant).where(SupportGrant.company_id == company_id, SupportGrant.revoked.is_(False))
                  .order_by(SupportGrant.id.desc())).first()
    return g if g and aware(g.expires_at) > utcnow() else None


def _iso(d):
    return aware(d).isoformat()


@company_router.get("")
def status(admin: User = Depends(company_admin), s: Session = Depends(get_session)):
    g = active_grant(s, admin.company_id)
    hist = s.scalars(select(SupportGrant).where(SupportGrant.company_id == admin.company_id).order_by(SupportGrant.id.desc()).limit(10))
    return {"active": g is not None, "expires_at": _iso(g.expires_at) if g else None,
            "history": [{"created_at": _iso(x.created_at), "expires_at": _iso(x.expires_at), "revoked": x.revoked} for x in hist]}


@company_router.post("/grant")
def grant(b: GrantIn, request: Request, admin: User = Depends(company_admin), s: Session = Depends(get_session)):
    s.execute(update(SupportGrant).where(SupportGrant.company_id == admin.company_id).values(revoked=True))
    g = SupportGrant(company_id=admin.company_id, granted_by=admin.id, expires_at=utcnow() + timedelta(hours=b.hours))
    s.add(g)
    audit.record(s, "support.grant", request=request, user=admin, target=f"{b.hours} hours")
    s.commit()
    return {"active": True, "expires_at": _iso(g.expires_at)}


@company_router.delete("")
def revoke(request: Request, admin: User = Depends(company_admin), s: Session = Depends(get_session)):
    s.execute(update(SupportGrant).where(SupportGrant.company_id == admin.company_id).values(revoked=True))
    audit.record(s, "support.revoke", request=request, user=admin)
    s.commit()
    return {"active": False}


@owner_router.get("")
def granted_companies(s: Session = Depends(get_session)):
    out = []
    for c in s.scalars(select(Company).order_by(Company.id)):
        g = active_grant(s, c.id)
        if g:
            out.append({"company_id": c.id, "name": c.name, "expires_at": _iso(g.expires_at)})
    return out


@owner_router.get("/{company_id}/{what}")
def view(company_id: int, what: Literal["documents", "logs", "profile"], request: Request, owner: User = Depends(owner_only), s: Session = Depends(get_session)):
    c = s.get(Company, company_id)
    if c is None or active_grant(s, company_id) is None:
        raise HTTPException(403, "No active support access for this company. Ask the company admin to grant it in Settings.")
    audit.record(s, "support.view", request=request, user=owner, company_id=company_id, target=what)      # lands in the COMPANY's audit log
    s.commit()
    if what == "documents":
        return workspace.list_documents(c=c, s=s)
    if what == "logs":
        return workspace.logs(c=c, s=s)
    return load_profile(c)
