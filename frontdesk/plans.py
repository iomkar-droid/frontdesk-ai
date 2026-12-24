"""Plan limits: warn at 80%, and (if the owner chose "pause") pause VISITOR chat after a grace period.

The dashboard, export, delete-my-data and support access are never blocked. Nothing is deleted.
"""
from datetime import timedelta

from sqlalchemy.orm import Session

from frontdesk import usage
from frontdesk.db.models import aware, utcnow

WARN_AT = 80          # percent


def _day(d) -> str:
    return aware(d).strftime("%d %b %Y")


def evaluate(s: Session, company, used: int | None = None, now=None) -> dict:
    """Read-only. Level is one of: ok, warning, over, expired, paused."""
    now = now or utcnow()
    used = usage.for_company(s, company.id)["messages"] if used is None else used
    limit, until = company.monthly_message_limit, company.active_until
    pct = None if limit is None else (100 if limit == 0 else round(100 * used / limit))
    over = limit is not None and used > limit
    expired = bool(until and aware(until) < now)
    warning = limit is not None and not over and pct is not None and pct >= WARN_AT
    grace = timedelta(days=company.grace_days or 0)
    starts, reasons = [], {}
    if company.enforcement == "pause":
        if over:
            starts.append(aware(company.limit_exceeded_at or now) + grace)
            reasons[starts[-1]] = f"this month's message limit was passed ({used} of {limit})"
        if expired:
            starts.append(aware(until) + grace)
            reasons[starts[-1]] = f"the plan ended on {_day(until)}"
    pause_starts = min(starts) if starts else None
    paused = bool(pause_starts and pause_starts <= now)
    level = "paused" if paused else "expired" if expired else "over" if over else "warning" if warning else "ok"
    tail = f" Visitor chat will pause on {_day(pause_starts)} unless you upgrade." if pause_starts and not paused else " Chat keeps working."
    message = {
        "ok": "",
        "warning": f"You have used {pct}% of this month's messages ({used} of {limit}).",
        "over": f"You are over this month's limit ({used} of {limit}). Please upgrade." + tail,
        "expired": f"Your plan ended on {_day(until) if until else ''}. Please renew." + tail,
        "paused": f"Visitor chat is paused because {reasons.get(pause_starts, 'the plan limit was reached')}. "
                  "Your dashboard, export and settings still work. Please upgrade to resume.",
    }[level]
    return {"level": level, "message": message, "used": used, "limit": limit, "percent": pct, "enforcement": company.enforcement,
            "grace_days": company.grace_days, "over": over, "expired": expired, "paused": paused,
            "pause_starts": pause_starts.isoformat() if pause_starts else None}


def gate(s: Session, company) -> dict:
    """Used for each VISITOR message. Remembers when the limit was first passed (so the grace period counts from then)
    and forgets it again when the company is back under the limit (new month, higher limit)."""
    st = evaluate(s, company)
    if st["over"] and company.limit_exceeded_at is None:
        company.limit_exceeded_at = utcnow()
        s.flush()
        st = evaluate(s, company)
    elif not st["over"] and company.limit_exceeded_at is not None:
        company.limit_exceeded_at = None
        s.flush()
        st = evaluate(s, company)
    return st
