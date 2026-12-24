"""Request dependencies: DB session, login, and role checks."""
from collections.abc import Iterator
from datetime import timedelta

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from frontdesk.db.base import new_session
from frontdesk.db.models import Company, User, UserSession, aware, utcnow
from frontdesk.security import tokens


def get_session() -> Iterator[Session]:
    """One session per request. Handlers that change data call s.commit() themselves."""
    s = new_session()
    try:
        yield s
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def current_user(request: Request, s: Session = Depends(get_session)) -> User:
    token = request.cookies.get(tokens.COOKIE)
    data = tokens.read(token) if token else None
    u = s.get(User, int(data["sub"])) if data else None
    if u is None or not u.active or u.token_version != data["tv"] or (u.company and not u.company.active):
        raise HTTPException(401, "Please log in.")
    sess = s.get(UserSession, data.get("sid", ""))
    if sess is None or sess.user_id != u.id or sess.revoked:
        raise HTTPException(401, "Please log in.")
    request.state.company_id, request.state.user, request.state.session_id = u.company_id, u, sess.id
    if utcnow() - aware(sess.last_seen) > timedelta(minutes=1):
        sess.last_seen = utcnow()
        s.commit()
    if u.company and (u.company.last_seen is None or utcnow() - aware(u.company.last_seen) > timedelta(minutes=1)):
        u.company.last_seen = utcnow()
        s.commit()
    return u


def owner_only(u: User = Depends(current_user)) -> User:
    if u.role != "owner":
        raise HTTPException(403, "Owner access only.")
    return u


def company_user(u: User = Depends(current_user)) -> User:
    if u.company_id is None:
        raise HTTPException(403, "Owner accounts cannot open company data.")     # the owner sees health only
    return u


def company_admin(u: User = Depends(company_user)) -> User:
    if u.role != "admin":
        raise HTTPException(403, "Company admin access only.")
    return u


def current_company(u: User = Depends(company_user)) -> Company:
    return u.company
