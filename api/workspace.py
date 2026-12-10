"""Company workspace API. Every route works on the LOGGED-IN user's own company; there is no company id in the URL."""
import re

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from frontdesk import accounts, advisor, agent, leads, personas, plans, reports, store, uploads, usage
from frontdesk.api.deps import company_admin, current_company, get_session
from frontdesk.company import get_company_settings, public_settings, save_company_settings
from frontdesk.db.models import (
    AuditLog,
    Callback,
    Company,
    Conversation,
    Document,
    Handoff,
    Message,
    PendingQuestion,
    Report,
    Suppression,
    User,
)
from frontdesk.security import audit
from frontdesk.security.vault import get_vault
from frontdesk.settings import get_settings

router = APIRouter(prefix="/api", tags=["workspace"])
ORIGIN = re.compile(r"https?://[a-z0-9.-]+(:\d{1,5})?", re.I)
Co, Sess = Depends(current_company), Depends(get_session)


class TextDoc(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    text: str = Field(min_length=1, max_length=500_000)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: int | None = None


class AnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=5000)


class FeedbackIn(BaseModel):
    feedback: str = Field(pattern="^(good|bad|contacted|exclude)$")


class NameIn(BaseModel):
    name: str = Field(min_length=1, max_length=300)


class FaqIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    answer: str = Field(min_length=1, max_length=5000)


class NewUser(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)
    role: str = Field(default="staff", pattern="^(admin|staff)$")


# ---------- Company + settings ----------
@router.get("/company")
def company_info(c: Company = Co):
    return {"id": c.id, "name": c.name, "country": c.country, "public_key": c.public_key, "settings": public_settings(c)}


@router.put("/company/settings")
def update_settings(body: dict, request: Request, admin: User = Depends(company_admin), s: Session = Sess):
    c = admin.company
    sm = body.get("smtp")
    if isinstance(sm, dict) and sm.get("password") == "********":          # the browser echoes the mask back: keep the saved password
        sm["password"] = get_company_settings(c).get("smtp", {}).get("password", "")
    if "allowed_origins" in body:
        o = body["allowed_origins"]
        if not isinstance(o, list) or len(o) > 10 or not all(isinstance(x, str) and ORIGIN.fullmatch(x.strip()) for x in o):
            raise HTTPException(400, "Website addresses must look like https://www.example.com (no path, no wildcard, max 10).")
        body["allowed_origins"] = sorted({x.strip().lower() for x in o})
    save_company_settings(c, body)
    audit.record(s, "settings.update", request=request, user=admin, target=",".join(sorted(body)))
    s.commit()
    return public_settings(c)


@router.post("/company/email-test")
def email_test(request: Request, admin: User = Depends(company_admin), s: Session = Sess):
    st = get_company_settings(admin.company)
    if not st.get("smtp", {}).get("host"):
        raise HTTPException(400, "Save SMTP details first.")
    try:
        reports.send_email(st["smtp"], st.get("report_email") or admin.email, "FrontDesk test email", "<p>Email sending works.</p>")
    except Exception as e:                                                  # show the reason (wrong password, blocked port, ...) but never the password
        audit.record(s, "email.test", request=request, user=admin, outcome="failed")
        s.commit()
        raise HTTPException(400, f"Could not send: {type(e).__name__}: {str(e)[:200]}") from e
    audit.record(s, "email.test", request=request, user=admin)
    s.commit()
    return {"ok": True}


# ---------- Documents ----------
@router.get("/documents")
def list_documents(c: Company = Co, s: Session = Sess):
    return [{"id": d.id, "title": d.title, "source": d.source, "created_at": d.created_at.isoformat()}
            for d in s.scalars(select(Document).where(Document.company_id == c.id).order_by(Document.id.desc()))]


@router.post("/documents")
async def upload(request: Request, file: UploadFile = File(...), c: Company = Co, s: Session = Sess):
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"File is larger than {get_settings().max_upload_mb} MB.")
    name = (file.filename or "upload.txt").replace("\\", "/").split("/")[-1]       # never trust a path from the client
    try:
        doc_id = agent.add_document(s, c, name, agent.extract_text(name, data))
    except store.IndexMismatch as e:
        raise HTTPException(409, "The search index needs rebuilding. Ask the owner to run: frontdesk reindex") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    audit.record(s, "document.upload", request=request, company_id=c.id, target=name)
    s.commit()
    return {"doc_id": doc_id}


@router.post("/documents/bulk")
async def upload_many(request: Request, files: list[UploadFile] = File(...), c: Company = Co, s: Session = Sess):
    """Several files at once, or zips of files. Returns one result per file."""
    st = get_settings()
    if len(files) > st.max_bulk_files:
        raise HTTPException(400, f"Please send at most {st.max_bulk_files} files at a time (or put them in a zip).")
    results = []
    for f in files:
        name = f.filename or "upload"
        limit = (st.max_zip_mb if name.lower().endswith(".zip") else st.max_upload_mb) * 1024 * 1024
        data = await f.read(limit + 1)
        if len(data) > limit:
            results.append({"name": name, "status": "error", "detail": "File is too large."})
            continue
        try:
            results += uploads.ingest(s, c, name, data)
        except store.IndexMismatch as e:
            raise HTTPException(409, "The search index needs rebuilding. Ask the owner to run: frontdesk reindex") from e
    added = sum(r["status"] == "added" for r in results)
    audit.record(s, "document.upload_bulk", request=request, company_id=c.id, target=f"{added} added of {len(results)}")
    s.commit()
    return {"added": added, "results": results}


@router.post("/documents/text")
def add_text(b: TextDoc, request: Request, c: Company = Co, s: Session = Sess):
    doc_id = agent.add_document(s, c, b.title, b.text, source="pasted")
    audit.record(s, "document.add_text", request=request, company_id=c.id, target=b.title)
    s.commit()
    return {"doc_id": doc_id}


@router.delete("/documents/{doc_id}")
def delete_document(doc_id: int, request: Request, admin: User = Depends(company_admin), s: Session = Sess):
    d = s.scalar(select(Document).where(Document.id == doc_id, Document.company_id == admin.company_id))
    if d is None:
        raise HTTPException(404, "Document not found")
    s.execute(delete(Document).where(Document.id == d.id, Document.company_id == admin.company_id))
    admin.company.profile_stale = True
    audit.record(s, "document.delete", request=request, user=admin, target=d.title)
    s.commit()
    return {"ok": True}


# ---------- Chat test, logs, learning loop ----------
@router.post("/chat")
def chat(b: ChatIn, c: Company = Co, s: Session = Sess):
    r = agent.chat(s, c, b.message, b.conversation_id)
    s.commit()
    return {**{k: r[k] for k in ("conversation_id", "outcome", "reply")}, "need_callback": bool(r.get("handoff", {}).get("need_callback"))}


@router.post("/callback")
def callback(body: dict, c: Company = Co, s: Session = Sess):
    try:
        agent.save_callback(s, c, int(body.get("conversation_id", 0)), str(body.get("name", ""))[:100], str(body.get("contact", ""))[:100])
    except KeyError:
        raise HTTPException(404, "Conversation not found") from None
    s.commit()
    return {"ok": True}


@router.get("/logs")
def logs(c: Company = Co, s: Session = Sess):
    v, cid = get_vault(), c.id
    q = lambda m, n: s.scalars(select(m).where(m.company_id == cid).order_by(m.id.desc()).limit(n))  # noqa: E731
    return {"messages": [{"conversation_id": m.conversation_id, "role": m.role, "text": v.dec_text(cid, m.text_enc), "outcome": m.outcome} for m in q(Message, 100)],
            "handoffs": [{"conversation_id": h.conversation_id, "attempt": h.attempt, "number": v.dec_text(cid, h.number_enc), "status": h.status,
                          "summary": v.dec_text(cid, h.summary_enc)} for h in q(Handoff, 60)],
            "callbacks": [{"conversation_id": x.conversation_id, **v.dec_json(cid, x.payload_enc, {})} for x in q(Callback, 50)],
            "pending": [{"id": p.id, "question": v.dec_text(cid, p.question_enc), "status": p.status, "answer": v.dec_text(cid, p.answer_enc)} for p in q(PendingQuestion, 50)],
            "conversations": [{"id": x.id, "status": x.status} for x in q(Conversation, 50)]}


@router.post("/pending/{pid}/answer")
def answer_pending(pid: int, b: AnswerIn, request: Request, c: Company = Co, s: Session = Sess):
    try:
        agent.answer_pending(s, c, pid, b.answer)
    except KeyError:
        raise HTTPException(404, "Not found") from None
    audit.record(s, "pending.answer", request=request, company_id=c.id, target=str(pid))
    s.commit()
    return {"ok": True}


# ---------- Profile, leads, personas, segments ----------
@router.get("/profile")
def get_profile(refresh: bool = False, c: Company = Co, s: Session = Sess):
    p = leads.get_profile(s, c, force=refresh)
    s.commit()
    return p


@router.put("/profile")
def edit_profile(body: dict, request: Request, c: Company = Co, s: Session = Sess):
    p = leads.save_profile_edit(s, c, body)
    audit.record(s, "profile.edit", request=request, company_id=c.id)
    s.commit()
    return p


@router.get("/stale")
def stale(c: Company = Co):
    return {"stale": c.profile_stale}


@router.post("/leads/run")
def run_leads(request: Request, c: Company = Co, s: Session = Sess):
    r = leads.run_leads(s, c)
    audit.record(s, "leads.run", request=request, company_id=c.id, target=f"{r['prospects']}p/{r['competitors']}c")
    s.commit()
    return r


@router.get("/leads")
def get_leads(kind: str | None = None, c: Company = Co, s: Session = Sess):
    return leads.get_leads(s, c, kind)


@router.post("/leads/{lead_id}/feedback")
def feedback(lead_id: int, b: FeedbackIn, request: Request, c: Company = Co, s: Session = Sess):
    try:
        leads.set_feedback(s, c, lead_id, b.feedback)
    except KeyError:
        raise HTTPException(404, "Lead not found") from None
    audit.record(s, "lead.feedback", request=request, company_id=c.id, target=f"{lead_id}:{b.feedback}")
    s.commit()
    return {"ok": True}


@router.get("/personas")
def get_personas(c: Company = Co, s: Session = Sess):
    return {"prospect_personas": personas.prospect_personas(s, c), "visitor_segments": advisor.visitor_segments(s, c)}


# ---------- Reports and suggestions ----------
@router.post("/reports/run")
def run_report(request: Request, c: Company = Co, s: Session = Sess):
    try:
        r = reports.run_now(s, c)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    audit.record(s, "report.run", request=request, company_id=c.id, target=r["mode"])
    s.commit()
    return r


@router.get("/reports")
def list_reports(c: Company = Co, s: Session = Sess):
    return [{"id": r.id, "sent_to": r.sent_to, "mode": r.mode, "created_at": r.created_at.isoformat()}
            for r in s.scalars(select(Report).where(Report.company_id == c.id).order_by(Report.id.desc()))]


@router.get("/reports/{rid}/html", response_class=HTMLResponse)
def report_html(rid: int, c: Company = Co, s: Session = Sess):
    r = s.scalar(select(Report).where(Report.id == rid, Report.company_id == c.id))
    if r is None:
        raise HTTPException(404, "Report not found")
    return HTMLResponse(get_vault().dec_text(c.id, r.html_enc), headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})


@router.get("/suggestions")
def suggestions(c: Company = Co, s: Session = Sess):
    out = advisor.analyze(s, c)
    s.commit()
    return out


@router.post("/suggestions/add_faq")
def add_faq(b: FaqIn, request: Request, c: Company = Co, s: Session = Sess):
    doc_id = advisor.add_faq(s, c, b.question, b.answer)
    audit.record(s, "faq.add", request=request, company_id=c.id)
    s.commit()
    return {"doc_id": doc_id}


# ---------- Suppression ----------
@router.get("/suppression")
def sup_list(c: Company = Co, s: Session = Sess):
    return [{"id": x.id, "name": x.name} for x in s.scalars(select(Suppression).where(Suppression.company_id == c.id))]


@router.post("/suppression")
def sup_add(b: NameIn, request: Request, c: Company = Co, s: Session = Sess):
    leads.add_suppression(s, c.id, b.name)
    audit.record(s, "suppression.add", request=request, company_id=c.id, target=b.name)
    s.commit()
    return {"ok": True}


@router.delete("/suppression/{sid}")
def sup_del(sid: int, c: Company = Co, s: Session = Sess):
    s.execute(delete(Suppression).where(Suppression.id == sid, Suppression.company_id == c.id))
    s.commit()
    return {"ok": True}


# ---------- Users and audit (company admin) ----------
@router.get("/users")
def list_users(admin: User = Depends(company_admin), s: Session = Sess):
    return [{"id": u.id, "email": u.email, "role": u.role, "active": u.active} for u in s.scalars(select(User).where(User.company_id == admin.company_id))]


@router.post("/users")
def create_user(b: NewUser, request: Request, admin: User = Depends(company_admin), s: Session = Sess):
    try:
        u = accounts.create_user(s, b.email, b.password, b.role, admin.company_id)
    except ValueError as e:
        s.rollback()
        raise HTTPException(400, str(e)) from e
    audit.record(s, "user.create", request=request, user=admin, target=f"{u.email}:{u.role}")
    s.commit()
    return {"id": u.id, "email": u.email, "role": u.role}


@router.delete("/users/{uid}")
def deactivate_user(uid: int, request: Request, admin: User = Depends(company_admin), s: Session = Sess):
    u = s.scalar(select(User).where(User.id == uid, User.company_id == admin.company_id))
    if u is None or u.id == admin.id:
        raise HTTPException(404, "User not found")
    u.active, u.token_version = False, u.token_version + 1
    audit.record(s, "user.deactivate", request=request, user=admin, target=u.email)
    s.commit()
    return {"ok": True}


@router.post("/users/{uid}/reset-password")
def reset_user_password(uid: int, request: Request, admin: User = Depends(company_admin), s: Session = Sess):
    u = s.scalar(select(User).where(User.id == uid, User.company_id == admin.company_id))
    if u is None or u.id == admin.id:
        raise HTTPException(404, "User not found")                       # use "Change password" for your own account
    temp = accounts.reset_password(s, u)
    audit.record(s, "user.reset_password", request=request, user=admin, target=u.email)
    s.commit()
    return {"email": u.email, "temporary_password": temp, "note": "Shown once. The user must change it at next login."}


@router.get("/usage")
def my_usage(admin: User = Depends(company_admin), s: Session = Sess):
    c = admin.company
    return {"month": usage.month_key(), "usage": usage.for_company(s, c.id), "plan": c.plan, "monthly_message_limit": c.monthly_message_limit,
            "plan_status": plans.evaluate(s, c),
            "active_until": c.active_until.isoformat() if c.active_until else None}


@router.get("/audit")
def company_audit(admin: User = Depends(company_admin), s: Session = Sess):
    rows = s.scalars(select(AuditLog).where(AuditLog.company_id == admin.company_id).order_by(AuditLog.id.desc()).limit(200))
    return [{"when": r.created_at.isoformat(), "actor": r.actor, "action": r.action, "target": r.target, "outcome": r.outcome, "ip": r.ip} for r in rows]
