import pytest
from conftest import FixedDialer
from sqlalchemy import select

from frontdesk import agent, store
from frontdesk.db.models import Callback, Company, Conversation, Message


def co(db, world, key):
    return db.get(Company, world[key]["id"])


def test_isolation_retrieval(db, world):
    a, b = world["dental"]["id"], world["logistics"]["id"]
    assert all("freight" not in h["text"].lower() for h in store.search(db, a, "road freight warehousing pallet", 10))
    assert all("whitening" not in h["text"].lower() for h in store.search(db, b, "teeth whitening", 10))


def test_chat_cannot_leak_other_company(db, world):
    r = agent.chat(db, co(db, world, "dental"), "How much does cold chain transport cost per km?", dialer=FixedDialer([True]))
    assert r["outcome"] == "handoff" and "Rs 28" not in r["reply"]


def test_answers_from_own_documents(db, world):
    assert "6000" in agent.chat(db, co(db, world, "dental"), "How much is teeth whitening?")["reply"]


def test_handoff_order_and_stops_at_first_pickup(db, world):
    d = FixedDialer([False, True, True])
    agent.chat(db, co(db, world, "dental"), "do you do liposuction", dialer=d)
    assert d.called == ["+910000000001", "+910000000002"]


def test_all_three_fail_then_callback_saved_encrypted(db, world):
    c = co(db, world, "dental")
    d = FixedDialer([False, False, False])
    r = agent.chat(db, c, "do you sell used cars", dialer=d)
    assert len(d.called) == 3 and r["handoff"]["need_callback"]
    agent.save_callback(db, c, r["conversation_id"], "Asha", "9999999999")
    raw = db.scalars(select(Callback).where(Callback.company_id == c.id)).all()[-1].payload_enc
    assert b"Asha" not in raw and b"9999999999" not in raw


def test_no_bluff_when_unknown(db, world):
    assert agent.chat(db, co(db, world, "software"), "What is the CEO's favourite colour?", dialer=FixedDialer([True]))["outcome"] == "handoff"


def test_learning_loop_stays_in_company(db, world):
    a, b = co(db, world, "dental"), co(db, world, "software")
    agent.chat(db, a, "Do you offer zirconia crowns?", dialer=FixedDialer([True]))
    from frontdesk.db.models import PendingQuestion
    pid = db.scalars(select(PendingQuestion).where(PendingQuestion.company_id == a.id).order_by(PendingQuestion.id.desc())).first().id
    agent.answer_pending(db, a, pid, "Yes, zirconia crowns cost Rs 12000.")
    assert "12000" in agent.chat(db, a, "Do you offer zirconia crowns?")["reply"]
    assert agent.chat(db, b, "Do you offer zirconia crowns?", dialer=FixedDialer([True]))["outcome"] == "handoff"


def test_pending_of_other_company_cannot_be_answered(db, world):
    from frontdesk.db.models import PendingQuestion
    a, b = co(db, world, "dental"), co(db, world, "software")
    agent.chat(db, a, "Do you offer sky diving lessons?", dialer=FixedDialer([True]))
    pid = db.scalars(select(PendingQuestion).where(PendingQuestion.company_id == a.id).order_by(PendingQuestion.id.desc())).first().id
    with pytest.raises(KeyError):
        agent.answer_pending(db, b, pid, "x")


def test_greetings_and_thanks_do_not_trigger_handoff(db, world):
    c = co(db, world, "dental")
    for m, o in [("hello", "greeting"), ("Hi!", "greeting"), ("thanks", "smalltalk")]:
        r = agent.chat(db, c, m, dialer=FixedDialer([]))
        assert r["outcome"] == o and "handoff" not in r


def test_overview_question_answered_from_own_docs(db, world):
    r = agent.chat(db, co(db, world, "dental"), "tell me more about your company", dialer=FixedDialer([]))
    assert r["outcome"] == "answered" and "dental" in r["reply"].lower()
    r2 = agent.chat(db, co(db, world, "logistics"), "what do you do?", dialer=FixedDialer([]))
    assert r2["outcome"] == "answered" and "whitening" not in r2["reply"].lower()


def test_visitor_cannot_continue_another_companys_conversation(db, world):
    a, b = co(db, world, "dental"), co(db, world, "software")
    conv = agent.chat(db, a, "hello")["conversation_id"]
    before = len(db.scalars(select(Message).where(Message.conversation_id == conv)).all())
    r = agent.chat(db, b, "hello", conv_id=conv)
    assert r["conversation_id"] != conv
    assert len(db.scalars(select(Message).where(Message.conversation_id == conv)).all()) == before
    assert db.get(Conversation, r["conversation_id"]).company_id == b.id
    with pytest.raises(KeyError):
        agent.save_callback(db, b, conv, "x", "123456")


def test_llm_failure_hands_off_instead_of_crashing(db, world):
    from frontdesk import ai

    class Broken:
        name = "ollama"
        def answer(self, q, c): raise RuntimeError("model missing")
    old = ai.get_llm()
    ai.set_llm(Broken())
    try:
        assert agent.chat(db, co(db, world, "dental"), "How much is teeth whitening?", dialer=FixedDialer([True]))["outcome"] == "handoff"
    finally:
        ai.set_llm(old)


def test_question_with_no_content_words_is_too_vague_even_if_search_score_is_high():
    from frontdesk import agent as a
    hits = [{"text": "CloudDesk is a helpdesk software company.", "score": 0.99}]
    for q in ("tell me about it", "ok?", "what is that", "do you"):
        assert a.confident(q, hits)[0] is False
    assert a.confident("How much is a puncture repair?", [{"text": "Puncture repair costs Rs 80.", "score": 0.99}])[0] is True
