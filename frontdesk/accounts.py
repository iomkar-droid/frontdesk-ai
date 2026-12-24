"""Companies and users: creation, login with lockout."""
import re
import secrets
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from frontdesk.db.models import Company, User, UserSession, aware, utcnow
from frontdesk.security import totp
from frontdesk.security.passwords import check_strength, hash_password, verify_password
from frontdesk.security.vault import get_vault

MAX_FAILS, LOCK_MINUTES = 5, 15
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DUMMY_HASH = hash_password("dummy-password-for-timing")


def create_company(s: Session, name: str, country: str = "India") -> Company:
    if not name.strip():
        raise ValueError("Company name is required.")
    c = Company(name=name.strip()[:200], country=country.strip() or "India", public_key="pk_" + secrets.token_urlsafe(18),
                wrapped_key=get_vault().new_wrapped_key())
    s.add(c)
    s.flush()
    get_vault().prime(c.id, c.wrapped_key)
    return c


def create_user(s: Session, email: str, password: str, role: str, company_id: int | None = None) -> User:
    email = email.strip().lower()
    if not EMAIL.match(email):
        raise ValueError("Invalid email address.")
    if role not in ("owner", "admin", "staff") or (role == "owner") != (company_id is None):
        raise ValueError("Owners have no company; admins and staff must belong to one.")
    check_strength(password)
    if s.scalar(select(User).where(User.email == email)):
        raise ValueError("That email is already registered.")
    u = User(email=email, password_hash=hash_password(password), role=role, company_id=company_id)
    s.add(u)
    s.flush()
    return u


def _fail(u: User) -> None:
    u.failed_attempts += 1
    if u.failed_attempts >= MAX_FAILS:
        u.locked_until, u.failed_attempts = utcnow() + timedelta(minutes=LOCK_MINUTES), 0


def authenticate(s: Session, email: str, password: str, code: str | None = None) -> tuple[User | None, str]:
    """Returns (user, reason): 'ok', 'bad_credentials', 'locked', 'two_step_required' or 'bad_code'.
    Unknown email and wrong password give the same answer. Wrong two-step codes count toward the lockout."""
    u = s.scalar(select(User).where(User.email == email.strip().lower()))
    if u is None:
        verify_password(_DUMMY_HASH, password)           # keep timing similar
        return None, "bad_credentials"
    if u.locked_until and aware(u.locked_until) > utcnow():
        return None, "locked"
    if not u.active or (u.company and not u.company.active) or not verify_password(u.password_hash, password):
        _fail(u)
        return None, "bad_credentials"
    if u.totp_enabled:
        if not code:
            return None, "two_step_required"
        if not totp.check_code(u, code):
            _fail(u)
            return None, "bad_code"
    u.failed_attempts, u.locked_until, u.last_login = 0, None, utcnow()
    return u, "ok"


def revoke_sessions(s: Session, user_id: int, keep: str | None = None) -> None:
    q = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked.is_(False))
    s.execute((q.where(UserSession.id != keep) if keep else q).values(revoked=True))


def reset_password(s: Session, user: User) -> str:
    """Admin-assisted reset: sets a one-time temporary password, ends all of the user's sessions and forces a change at next login."""
    temp = "Temp-" + secrets.token_urlsafe(9) + "9"
    user.password_hash, user.must_change_password = hash_password(temp), True
    user.token_version, user.failed_attempts, user.locked_until = user.token_version + 1, 0, None
    user.totp_enabled, user.totp_secret, user.recovery_hashes, user.totp_last_step = False, None, None, None     # lost phone? the reset also turns off two-step login
    revoke_sessions(s, user.id)
    s.flush()
    return temp
