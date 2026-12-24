"""Public chat link for a company's visitors. Scoped by the company's public key; rate limited."""
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from frontdesk import agent, plans
from frontdesk.api.deps import get_session
from frontdesk.company import get_company_settings
from frontdesk.db.models import Company
from frontdesk.security.ratelimit import RateLimiter
from frontdesk.settings import ROOT, get_settings

router = APIRouter(tags=["public"])
_limiter: RateLimiter | None = None


def limiter() -> RateLimiter:
    global _limiter
    if _limiter is None:
        _limiter = RateLimiter(get_settings().public_rate_per_min)
    return _limiter


class VisitorMessage(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: int | None = None


class VisitorCallback(BaseModel):
    conversation_id: int
    name: str = Field(min_length=1, max_length=100)
    contact: str = Field(min_length=3, max_length=100)


def _company(s: Session, key: str, request: Request) -> Company:
    c = s.scalar(select(Company).where(Company.public_key == key, Company.active.is_(True)))
    if c is None:
        raise HTTPException(404, "Not found")
    if not limiter().allow(f"{request.client.host if request.client else '?'}:{key}"):
        raise HTTPException(429, "Too many messages. Please slow down.")
    return c


@router.post("/api/public/{key}/chat")
def chat(key: str, b: VisitorMessage, request: Request, s: Session = Depends(get_session)):
    c = _company(s, key, request)
    if plans.gate(s, c)["paused"]:                         # plan limit reached and pause is on: visitors only get the callback form
        r = agent.paused_reply(s, c, b.message, b.conversation_id)
        r["handoff"] = {"need_callback": True}
    else:
        r = agent.chat(s, c, b.message, b.conversation_id)
    s.commit()
    r.pop("handoff", None) if not r.get("handoff", {}).get("need_callback") else None
    return {k: r[k] for k in ("conversation_id", "outcome", "reply") if k in r} | {"need_callback": bool(r.get("handoff", {}).get("need_callback"))}


@router.post("/api/public/{key}/callback")
def callback(key: str, b: VisitorCallback, request: Request, s: Session = Depends(get_session)):
    try:
        agent.save_callback(s, _company(s, key, request), b.conversation_id, b.name, b.contact)
    except KeyError:
        raise HTTPException(404, "Conversation not found") from None
    s.commit()
    return {"ok": True}


@router.get("/api/public/{key}/info")
def info(key: str, request: Request, s: Session = Depends(get_session)):
    return {"name": _company(s, key, request).name}


@router.get("/chat/{key}", include_in_schema=False)
def widget(key: str, s: Session = Depends(get_session)):
    """The chat page. It may be shown inside the company's own website(s) only, never inside other sites."""
    c = s.scalar(select(Company).where(Company.public_key == key, Company.active.is_(True)))
    origins = get_company_settings(c).get("allowed_origins", []) if c else []
    return FileResponse(Path(ROOT) / "static" / "widget.html", headers={"Content-Security-Policy": "frame-ancestors 'self' " + " ".join(origins)})
