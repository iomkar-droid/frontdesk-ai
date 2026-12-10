"""Audit log: who did what, and when. Records actions, never content."""
from fastapi import Request
from sqlalchemy.orm import Session

from frontdesk.db.models import AuditLog, User


def client_ip(request: Request | None) -> str:
    return request.client.host if request and request.client else ""


def record(s: Session, action: str, *, request: Request | None = None, user: User | None = None,
           company_id: int | None = None, actor: str = "", target: str = "", outcome: str = "ok") -> None:
    if user is None and request is not None:
        user = getattr(request.state, "user", None)       # set by the login dependency
    s.add(AuditLog(action=action, target=str(target)[:200], outcome=outcome, ip=client_ip(request),
                   company_id=company_id if company_id is not None else (user.company_id if user else None),
                   user_id=user.id if user else None, actor=(user.email if user else actor)[:254]))
    s.flush()
