"""Company data export and full data deletion (data-protection tools for the company admin)."""
from datetime import timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from frontdesk import store
from frontdesk.company import get_company_settings, load_profile
from frontdesk.db.models import (
    Callback,
    Chunk,
    Conversation,
    Document,
    Handoff,
    Lead,
    LeadRun,
    Message,
    PendingQuestion,
    Report,
    Suggestion,
    Suppression,
    utcnow,
)
from frontdesk.security.vault import get_vault

WIPE_ORDER = [("messages", Message), ("handoffs", Handoff), ("callbacks", Callback), ("pending_questions", PendingQuestion), ("conversations", Conversation),
              ("document_chunks", Chunk), ("documents", Document), ("leads", Lead), ("lead_runs", LeadRun), ("reports", Report),
              ("suggestions", Suggestion), ("suppression_list", Suppression)]


def confirmation_phrase(company) -> str:
    return f"DELETE {company.name}"


def export_company(s: Session, company) -> dict:
    v, cid = get_vault(), company.id
    rows = lambda m: s.scalars(select(m).where(m.company_id == cid).order_by(m.id))  # noqa: E731
    iso = lambda d: d.astimezone(timezone.utc).isoformat() if d.tzinfo else d.replace(tzinfo=timezone.utc).isoformat()  # noqa: E731
    st = get_company_settings(company)
    if st.get("smtp"):
        st["smtp"] = {**st["smtp"], "password": "(not exported)"}
    chunks: dict[int, list[str]] = {}
    for c in rows(Chunk):
        chunks.setdefault(c.document_id, []).append(v.dec_text(cid, c.text_enc))
    msgs: dict[int, list] = {}
    for m in rows(Message):
        msgs.setdefault(m.conversation_id, []).append({"role": m.role, "text": v.dec_text(cid, m.text_enc), "outcome": m.outcome, "at": iso(m.created_at)})
    return {
        "exported_at": iso(utcnow()), "company": {"name": company.name, "country": company.country}, "settings": st, "profile": load_profile(company),
        "documents": [{"title": d.title, "source": d.source, "created_at": iso(d.created_at), "text_chunks": chunks.get(d.id, [])} for d in rows(Document)],
        "conversations": [{"id": c.id, "status": c.status, "created_at": iso(c.created_at), "messages": msgs.get(c.id, [])} for c in rows(Conversation)],
        "handoffs": [{"conversation_id": h.conversation_id, "attempt": h.attempt, "number": v.dec_text(cid, h.number_enc), "status": h.status} for h in rows(Handoff)],
        "callbacks": [{"conversation_id": c.conversation_id, **v.dec_json(cid, c.payload_enc, {})} for c in rows(Callback)],
        "pending_questions": [{"question": v.dec_text(cid, p.question_enc), "answer": v.dec_text(cid, p.answer_enc), "status": p.status} for p in rows(PendingQuestion)],
        "leads": [{"kind": x.kind, "name": x.name, "website": x.website, "industry": x.industry, "city": x.city, "score": x.score, "feedback": x.feedback,
                   "source": x.source, **v.dec_json(cid, x.data_enc, {})} for x in rows(Lead)],
        "reports": [{"sent_to": r.sent_to, "mode": r.mode, "created_at": iso(r.created_at)} for r in rows(Report)],
        "suggestions": [{"kind": x.kind, **v.dec_json(cid, x.payload_enc, {})} for x in rows(Suggestion)],
        "suppression_list": [x.name for x in rows(Suppression)],
    }


def wipe_company(s: Session, company) -> dict:
    """Deletes every document, chat, lead, report and setting of this company. Keeps the company account, its users and the audit log."""
    deleted = {name: s.execute(delete(model).where(model.company_id == company.id)).rowcount for name, model in WIPE_ORDER}
    company.settings_enc = company.profile_enc = None
    company.profile_stale = True
    store.clear_cache(company.id)
    s.flush()
    return {"company": company.name, "deleted_at": utcnow().isoformat(), "deleted_rows": deleted,
            "kept": ["company account", "user logins", "audit log (actions only, no content)"],
            "note": "All content of this company was removed from the live database. Older database backups may still contain it until they expire or are deleted."}
