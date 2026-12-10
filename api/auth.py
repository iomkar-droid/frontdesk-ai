import secrets

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from frontdesk import __version__, accounts
from frontdesk.api.deps import current_user, get_session
from frontdesk.db.models import User, UserSession
from frontdesk.security import audit, tokens, totp
from frontdesk.security.passwords import check_strength, hash_password, verify_password
from frontdesk.settings import get_settings

router = APIRouter(prefix="/api/auth", tags=["auth"])


class Login(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)
    code: str | None = Field(default=None, max_length=32)


class ChangePassword(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)


def _cookie(resp: Response, user: User, sid: str) -> None:
    st = get_settings()
    resp.set_cookie(tokens.COOKIE, tokens.issue(user.id, user.token_version, sid), httponly=True, samesite="strict",
                    secure=st.cookie_secure, max_age=st.session_minutes * 60, path="/")


def _me(u: User) -> dict:
    c = u.company
    return {"email": u.email, "role": u.role, "version": __version__, "must_change_password": u.must_change_password, "two_step": u.totp_enabled,
            "company": {"id": c.id, "name": c.name, "country": c.country, "public_key": c.public_key} if c else None}


@router.post("/login")
def login(b: Login, request: Request, response: Response, s: Session = Depends(get_session)):
    user, why = accounts.authenticate(s, b.email, b.password, b.code)
    if user is None:
        known = s.scalar(select(User).where(User.email == b.email.strip().lower()))      # so the company's admin can see failed logins
        if why != "two_step_required":
            audit.record(s, "login", request=request, actor=b.email[:254], company_id=known.company_id if known else None,
                         outcome="locked" if why == "locked" else "failed")
        s.commit()                                              # keep the failure counters and the audit row
        status, msg = {"locked": (429, "Too many attempts. Try again later."), "two_step_required": (401, "two_step_required"),
                       "bad_code": (401, "Wrong code.")}.get(why, (401, "Wrong email or password."))
        raise HTTPException(status, msg)
    sid = secrets.token_hex(16)
    s.add(UserSession(id=sid, user_id=user.id, ip=audit.client_ip(request), device=request.headers.get("user-agent", "")[:120]))
    audit.record(s, "login", request=request, user=user)
    s.commit()
    _cookie(response, user, sid)
    return _me(user)


@router.post("/logout")
def logout(request: Request, response: Response, u: User = Depends(current_user), s: Session = Depends(get_session)):
    sess = s.get(UserSession, request.state.session_id)
    if sess:
        sess.revoked = True
    audit.record(s, "logout", request=request, user=u)
    s.commit()
    response.delete_cookie(tokens.COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(u: User = Depends(current_user)):
    return _me(u)


@router.post("/password")
def change_password(b: ChangePassword, request: Request, response: Response, u: User = Depends(current_user), s: Session = Depends(get_session)):
    if not verify_password(u.password_hash, b.current):
        audit.record(s, "password.change", request=request, user=u, outcome="failed")
        s.commit()
        raise HTTPException(400, "Current password is wrong.")
    try:
        check_strength(b.new)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    u.password_hash, u.token_version, u.must_change_password = hash_password(b.new), u.token_version + 1, False
    accounts.revoke_sessions(s, u.id, keep=request.state.session_id)                 # logs out every other session
    audit.record(s, "password.change", request=request, user=u)
    s.commit()
    _cookie(response, u, request.state.session_id)
    return {"ok": True}


@router.get("/sessions")
def sessions(request: Request, u: User = Depends(current_user), s: Session = Depends(get_session)):
    rows = s.scalars(select(UserSession).where(UserSession.user_id == u.id, UserSession.revoked.is_(False)).order_by(UserSession.created_at.desc()))
    return [{"id": x.id, "created_at": x.created_at.isoformat(), "last_seen": x.last_seen.isoformat(), "ip": x.ip, "device": x.device,
             "current": x.id == request.state.session_id} for x in rows]


@router.delete("/sessions/{sid}")
def end_session(sid: str, request: Request, u: User = Depends(current_user), s: Session = Depends(get_session)):
    x = s.scalar(select(UserSession).where(UserSession.id == sid, UserSession.user_id == u.id))
    if x is None:
        raise HTTPException(404, "Session not found")
    x.revoked = True
    audit.record(s, "session.end", request=request, user=u)
    s.commit()
    return {"ok": True}


@router.post("/sessions/revoke-others")
def end_other_sessions(request: Request, u: User = Depends(current_user), s: Session = Depends(get_session)):
    accounts.revoke_sessions(s, u.id, keep=request.state.session_id)
    audit.record(s, "session.end_others", request=request, user=u)
    s.commit()
    return {"ok": True}


class CodeIn(BaseModel):
    code: str = Field(max_length=32)


class DisableIn(BaseModel):
    password: str = Field(max_length=200)
    code: str = Field(max_length=32)


@router.post("/2fa/setup")
def two_step_setup(u: User = Depends(current_user), s: Session = Depends(get_session)):
    if u.totp_enabled:
        raise HTTPException(400, "Two-step login is already on.")
    secret = totp.new_secret()
    u.totp_secret, u.totp_last_step = totp.wrap(secret), None
    s.commit()
    setup_uri = totp.uri(secret, u.email)
    return {"secret": secret, "otpauth_uri": setup_uri, "qr_svg": totp.qr_svg(setup_uri),
            "note": "Scan the QR code with your authenticator app (or type the key), then confirm with a code."}


@router.post("/2fa/enable")
def two_step_enable(b: CodeIn, request: Request, u: User = Depends(current_user), s: Session = Depends(get_session)):
    step = totp.verify_step(totp.unwrap(u.totp_secret), b.code.strip(), None) if u.totp_secret and not u.totp_enabled else None
    if step is None:
        raise HTTPException(400, "That code is not right. Check the time on your phone and try the next code.")
    codes, hashes = totp.new_recovery_codes()
    u.totp_enabled, u.totp_last_step, u.recovery_hashes = True, step, hashes
    audit.record(s, "2fa.enable", request=request, user=u)
    s.commit()
    return {"recovery_codes": codes, "note": "Save these now. Each works once if you lose your phone. They are not shown again."}


@router.post("/2fa/disable")
def two_step_disable(b: DisableIn, request: Request, u: User = Depends(current_user), s: Session = Depends(get_session)):
    if not u.totp_enabled or not verify_password(u.password_hash, b.password) or not totp.check_code(u, b.code):
        s.commit()
        raise HTTPException(400, "Password or code is wrong.")
    u.totp_enabled, u.totp_secret, u.recovery_hashes, u.totp_last_step = False, None, None, None
    audit.record(s, "2fa.disable", request=request, user=u)
    s.commit()
    return {"ok": True}
