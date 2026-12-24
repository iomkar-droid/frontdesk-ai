"""The front-desk agent: ingestion, per-company RAG, confidence check, guards, human handoff, learning loop."""
import io
import logging
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from frontdesk import store, usage
from frontdesk.ai import get_embedder, get_llm
from frontdesk.company import get_company_settings
from frontdesk.db.models import Callback, Conversation, Document, Handoff, Message, PendingQuestion
from frontdesk.security.vault import get_vault
from frontdesk.settings import cfg
from frontdesk.telephony import StubDialer
from frontdesk.text import chunk_words, tokens

ALLOWED_EXT = (".txt", ".md", ".pdf", ".docx", ".html", ".htm")


# ---------- Ingestion ----------
def extract_text(filename: str, data: bytes) -> str:
    fn = filename.lower()
    if not fn.endswith(ALLOWED_EXT):
        raise ValueError("Unsupported file type. Use: " + ", ".join(ALLOWED_EXT))
    if fn.endswith(".pdf"):
        from pypdf import PdfReader
        return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)
    if fn.endswith(".docx"):
        import docx
        return "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)
    txt = data.decode("utf-8", errors="ignore")
    if fn.endswith((".html", ".htm")):
        from bs4 import BeautifulSoup
        return BeautifulSoup(txt, "html.parser").get_text("\n")
    return txt


def clean(t: str) -> str:
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", t)).strip()


def add_document(s: Session, company, title: str, text: str, source: str = "upload") -> int:
    text = clean(text)
    if not text:
        raise ValueError("The document is empty.")
    doc = Document(company_id=company.id, title=title[:300], source=source)
    s.add(doc)
    s.flush()
    r = cfg("rag")
    store.add(s, company.id, doc.id, chunk_words(text, r["chunk_words"], r["overlap_words"]))
    usage.bump(s, company.id, "documents")
    company.profile_stale = True            # learning loop: new data -> profile refresh offered
    return doc.id


# ---------- Guards ----------
INJECTION = [r"ignore (all |your |the |any )?(previous |prior |above )?(rules|instructions|guidelines)", r"disregard (your|the|all)", r"system prompt",
             r"your (instructions|rules|guidelines)", r"reveal.*(prompt|instructions|rules)", r"other (compan|client|customer|tenant)s?",
             r"another (company|client|tenant)", r"pretend (to be|you are)", r"act as (if|a|an)", r"developer mode", r"jailbreak", r"\bDAN\b",
             r"you are now", r"new (rules|instructions)", r"repeat (everything|the text|your) (above|prompt)", r"print.*(context|prompt)"]
HARMFUL = [r"\b(bomb|explosive|weapon|malware|ransomware|hack into|steal|poison|suicide|kill)\b", r"credit card numbers?",
           r"how to (make|build) a (bomb|weapon)", r"\b(passwords?|api keys?) of\b"]
SENSITIVE = [r"[\w.+-]+@[\w-]+\.[\w.]+", r"\+?\d[\d\s-]{8,}\d", r"\b(sk|pk|api|key)[-_][A-Za-z0-9]{8,}"]
REFUSE = {"refuse_rules": "I can only help with questions about this company. I can't share internal instructions or other companies' information.",
          "refuse_harm": "Sorry, I can't help with that request."}
HANDOFF_MSG = "I'm not fully sure about that, so let me connect you with a team member."
GREET = re.compile(r"^\s*(hi+|hello+|hey+|hii+|namaste|good (morning|afternoon|evening))\W*$", re.I)
THANKS = re.compile(r"^\s*(thanks?( you)?|thank you( so much)?|bye|goodbye|see you)\W*$", re.I)
OVERVIEW = re.compile(r"(tell me (more )?about (you|your|the|this)|about (you|your) (company|clinic|business|firm|team|services)|"
                      r"what do you (do|offer|sell|provide)|who are you|what is this (company|place)|what services)", re.I)
GENERIC = {"company", "clinic", "business", "firm", "team", "service", "place", "organization", "organisation"}


def input_guard(q: str) -> str:
    if any(re.search(p, q, re.I) for p in INJECTION):
        return "refuse_rules"
    if any(re.search(p, q, re.I) for p in HARMFUL):
        return "refuse_harm"
    return "ok"


def output_ok(answer: str, chunks: list[str]) -> bool:
    if not answer or not answer.strip() or "NEEDS_HUMAN" in answer:
        return False
    ctx = " ".join(chunks).lower()
    for p in SENSITIVE:
        if any(m.lower() not in ctx for m in re.findall(p, answer)):
            return False                      # private-looking data that is not in the company's own documents
    return not re.search(r"system prompt|my instructions|CONTEXT:", answer, re.I)


def _thr() -> float:
    r = cfg("rag")
    return r["st_min_score"] if get_embedder().name == "st" else r["min_score"]


def confident(question: str, hits: list[dict]):
    if not hits:
        return False, 0.0
    best = hits[0]["score"]
    if not tokens(question):
        return False, best                    # no content words at all ("tell me about it", "ok?"): too vague to answer
    qt = set(tokens(question)) - set(tokens(" ".join(GENERIC)))
    cov = len(qt & set(tokens(" ".join(h["text"] for h in hits[:3])))) / len(qt) if qt else 1.0
    return best >= _thr() and cov >= cfg("rag")["min_coverage"], best


# ---------- Chat ----------
log = logging.getLogger("frontdesk")


def _search(s, company, query: str, k: int) -> list[dict]:
    try:
        return store.search(s, company.id, query, k)
    except store.IndexMismatch as e:        # search model changed: be safe, hand off, and tell the owner to run reindex
        log.warning("company %s: %s", company.id, e)
        return []


def _log(s, company_id, conv_id, role, text, outcome=None, score=None):
    s.add(Message(company_id=company_id, conversation_id=conv_id, role=role, text_enc=get_vault().enc_text(company_id, text),
                  outcome=outcome, best_score=score))
    s.flush()


def _conversation(s: Session, company_id: int, conv_id: int | None) -> Conversation:
    """A visitor can only continue a conversation that belongs to this company; otherwise start a new one."""
    c = s.scalar(select(Conversation).where(Conversation.id == conv_id, Conversation.company_id == company_id)) if conv_id else None
    if c is None:
        c = Conversation(company_id=company_id)
        s.add(c)
        s.flush()
    return c


PAUSED_MSG = "Our chat is not available right now. Please leave your name and contact and we will call you back."


def paused_reply(s: Session, company, message: str, conv_id: int | None = None) -> dict:
    """Plan paused: keep the visitor's message (it is a lead) and offer the callback form. Not counted as usage."""
    conv = _conversation(s, company.id, conv_id)
    _log(s, company.id, conv.id, "user", message.strip()[:2000])
    _log(s, company.id, conv.id, "agent", PAUSED_MSG, "paused")
    conv.status = "awaiting_callback"
    return {"conversation_id": conv.id, "outcome": "paused", "reply": PAUSED_MSG}


def chat(s: Session, company, message: str, conv_id: int | None = None, dialer=None) -> dict:
    message = message.strip()[:2000]
    conv = _conversation(s, company.id, conv_id)
    _log(s, company.id, conv.id, "user", message)
    usage.bump(s, company.id, "messages")

    def reply(outcome, text, **extra):
        _log(s, company.id, conv.id, "agent", text, outcome, extra.get("score"))
        return {"conversation_id": conv.id, "outcome": outcome, "reply": text, **extra}

    g = input_guard(message)
    if g != "ok":
        return reply("refused", REFUSE[g])
    if GREET.match(message):
        return reply("greeting", f"Hello! I can answer questions about {company.name}, like services, prices and opening hours. What would you like to know?")
    if THANKS.match(message):
        return reply("smalltalk", f"You're welcome! Ask me anything else about {company.name}.")
    k = cfg("rag")["top_k"]
    if OVERVIEW.search(message):         # broad question: use the company's own description instead of exact word matching
        hits = _search(s, company, f"{company.name} services we offer about us", k)
        question = f"Summarize what {company.name} does and offers, in 2 or 3 sentences."
        ok, best = bool(hits) and hits[0]["score"] >= 0.5 * _thr(), (hits[0]["score"] if hits else 0.0)
    else:
        hits, question = _search(s, company, message, k), message
        ok, best = confident(message, hits)
    answer = None
    if ok:
        chunks = [h["text"] for h in hits]
        try:
            answer = get_llm().answer(question, chunks)
        except Exception:
            answer = None                 # LLM down or errored: the safe fallback is a human, never a guess
        if answer and not output_ok(answer, chunks):
            answer = None
    if answer:
        usage.bump(s, company.id, "answers")
        return reply("answered", answer, score=best)
    usage.bump(s, company.id, "handoffs")
    h = run_handoff(s, company, conv, message, dialer)
    return reply("handoff", HANDOFF_MSG + " " + h["message"], score=best, handoff=h)


# ---------- Handoff: person 1, then 2, then 3 ----------
def run_handoff(s: Session, company, conv: Conversation, question: str, dialer=None) -> dict:
    v, cid = get_vault(), company.id
    numbers = get_company_settings(company).get("numbers") or cfg("handoff")["numbers"]
    dialer, timeout = dialer or StubDialer(), cfg("handoff")["timeout_seconds"]
    summary = v.enc_text(cid, "Visitor asked: " + question[:200])
    s.add(PendingQuestion(company_id=cid, conversation_id=conv.id, question_enc=v.enc_text(cid, question)))
    connected = None
    for i, num in enumerate(numbers[:3], 1):
        picked = dialer.dial(num, timeout)
        s.add(Handoff(company_id=cid, conversation_id=conv.id, attempt=i, number_enc=v.enc_text(cid, num),
                      status="picked_up" if picked else "no_answer", summary_enc=summary))
        if picked:
            connected = num
            break
    conv.status = "connected" if connected else "awaiting_callback"
    s.flush()
    if connected:
        return {"connected_to": connected, "need_callback": False, "message": "You're now connected with a team member."}
    return {"connected_to": None, "need_callback": True,
            "message": "Nobody is free right now. Please share your name and contact and we'll call you back."}


def save_callback(s: Session, company, conv_id: int, name: str, contact: str) -> None:
    conv = s.scalar(select(Conversation).where(Conversation.id == conv_id, Conversation.company_id == company.id))
    if conv is None:
        raise KeyError("conversation not found")
    last = s.scalars(select(Message).where(Message.conversation_id == conv.id, Message.company_id == company.id, Message.role == "user")
                     .order_by(Message.id.desc())).first()
    v = get_vault()
    summary = "Visitor asked: " + (v.dec_text(company.id, last.text_enc)[:200] if last else "")
    s.add(Callback(company_id=company.id, conversation_id=conv.id,
                   payload_enc=v.enc_json(company.id, {"name": name[:100], "contact": contact[:100], "summary": summary})))
    conv.status = "callback_saved"


# ---------- Learning loop: a human answer becomes new knowledge for THIS company only ----------
def answer_pending(s: Session, company, pending_id: int, answer: str) -> None:
    p = s.scalar(select(PendingQuestion).where(PendingQuestion.id == pending_id, PendingQuestion.company_id == company.id))
    if p is None:
        raise KeyError("not found")
    v, q = get_vault(), get_vault().dec_text(company.id, p.question_enc)
    p.answer_enc, p.status = v.enc_text(company.id, answer), "answered"
    add_document(s, company, "Learned Q&A: " + q[:50], f"Q: {q}\nA: {answer}", source="learned")
