"""Flow Improvement Advisor and visitor segments, built from this company's own conversation logs."""
import re
from collections import Counter

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from frontdesk import agent
from frontdesk.db.models import Message, Suggestion
from frontdesk.security.vault import get_vault
from frontdesk.text import STOP

TOPICS = {"pricing": "price pricing cost costs fee fees charge charges rate rates plan plans", "opening hours": "open hours timing timings closed closing",
          "booking": "book booking appointment schedule", "location": "where address located location directions",
          "cancellation/refund": "cancel cancellation refund return", "contact": "contact phone email call"}
LEX = {w: t for t, ws in TOPICS.items() for w in ws.split()}
SEGMENT_NAMES = {"pricing": "Price checkers", "opening hours": "Hours checkers", "booking": "Booking seekers",
                 "location": "Location seekers", "cancellation/refund": "Cancellation and refund askers", "contact": "People wanting to reach a person"}


def topic_of(question: str) -> str:
    ws = [w for w in re.findall(r"[a-z]+", question.lower()) if w not in STOP and len(w) > 2]
    return next((LEX[w] for w in ws if w in LEX), ws[0] if ws else "other")


def qa_pairs(s: Session, company_id: int) -> list[tuple[str, str]]:
    v, last, out = get_vault(), {}, []
    for m in s.scalars(select(Message).where(Message.company_id == company_id).order_by(Message.id)):
        if m.role == "user":
            last[m.conversation_id] = v.dec_text(company_id, m.text_enc)
        elif m.conversation_id in last and m.outcome != "paused":     # paused-plan messages are not part of the analysis
            out.append((last[m.conversation_id], m.outcome or ""))
    return out


def analyze(s: Session, company, min_topic: int = 3, min_repeat: int = 2) -> list[dict]:
    pairs, sug = qa_pairs(s, company.id), []
    s.execute(delete(Suggestion).where(Suggestion.company_id == company.id))
    if pairs:
        total, handoffs = len(pairs), [q for q, o in pairs if o == "handoff"]
        for t, n in Counter(topic_of(q) for q, _ in pairs).most_common(5):
            if n >= min_topic:
                sug.append(("popular_topic", f"'{t}' is your most asked topic: {n} of {total} questions ({round(100 * n / total)}%). "
                            "Make sure it is easy to find in your FAQ and website.", {"topic": t, "count": n, "total": total}, None))
        for t, n in Counter(topic_of(q) for q in handoffs).most_common():
            if n >= min_repeat:
                ex = next(q for q in handoffs if topic_of(q) == t)
                sug.append(("missing_faq", f"{n} questions about '{t}' needed a human. Add an FAQ answer. Example: \"{ex}\"",
                            {"topic": t, "handoffs": n, "example": ex}, {"type": "add_faq", "question": ex}))
        vague = [q for q in handoffs if len(q.split()) <= 2]
        if len(vague) >= min_repeat:
            sug.append(("unclear_questions", f"{len(vague)} very short or unclear questions caused handoffs (e.g. \"{vague[0]}\"). "
                        "Add quick-reply buttons or a greeting that lists what the agent can help with.", {"count": len(vague)}, None))
        if handoffs:
            rate = round(100 * len(handoffs) / total)
            sug.append(("handoff_rate", f"{rate}% of questions ({len(handoffs)} of {total}) were handed to a human. "
                        "Answering the repeated ones in your documents will lower this.", {"rate": rate}, None))
    v = get_vault()
    for kind, text, ev, act in sug:
        s.add(Suggestion(company_id=company.id, kind=kind, payload_enc=v.enc_json(company.id, {"text": text, "evidence": ev, "action": act})))
    s.flush()
    return get(s, company)


def get(s: Session, company) -> list[dict]:
    v = get_vault()
    return [{"id": x.id, "company_id": x.company_id, "kind": x.kind, **v.dec_json(company.id, x.payload_enc, {})}
            for x in s.scalars(select(Suggestion).where(Suggestion.company_id == company.id).order_by(Suggestion.id))]


def add_faq(s: Session, company, question: str, answer: str) -> int:
    return agent.add_document(s, company, "FAQ: " + question[:50], f"Q: {question}\nA: {answer}", source="faq")


def visitor_segments(s: Session, company, min_count: int = 2) -> list[dict]:
    """Groups visitors by what they ask about. Uses only this company's logs."""
    pairs = qa_pairs(s, company.id)
    groups: dict[str, list] = {}
    for q, o in pairs:
        if o in ("greeting", "smalltalk"):
            continue
        groups.setdefault(topic_of(q), []).append((q, o))
    total = sum(len(g) for g in groups.values()) or 1
    out = []
    for topic, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        if len(items) < min_count:
            continue
        n = len(items)
        out.append({"segment": SEGMENT_NAMES.get(topic, f"Interested in '{topic}'"), "topic": topic, "count": n, "share_pct": round(100 * n / total),
                    "answered_pct": round(100 * sum(o == "answered" for _, o in items) / n),
                    "handoff_pct": round(100 * sum(o == "handoff" for _, o in items) / n), "examples": [q for q, _ in items[:3]]})
    return out
