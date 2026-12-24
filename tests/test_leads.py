import http.server
import threading

import httpx
from conftest import PW, FixedDialer  # noqa: F401

from frontdesk import advisor, agent, leads, personas, reports, samples  # noqa: F401
from frontdesk.db.models import Company, Report
from frontdesk.websource import WebSource, scrub


def co(db, world, key):
    return db.get(Company, world[key]["id"])


def test_isolation_leads_suggestions_profile(db, world):
    a, b = co(db, world, "dental"), co(db, world, "logistics")
    leads.run_leads(db, a)
    leads.run_leads(db, b)
    la, lb = leads.get_leads(db, a), leads.get_leads(db, b)
    assert la and lb and not ({x["id"] for x in la} & {x["id"] for x in lb})
    advisor.analyze(db, a)
    assert all(x["company_id"] == a.id for x in advisor.get(db, a))
    assert leads.get_profile(db, a)["industry"] != leads.get_profile(db, b)["industry"]


def test_privacy_queries_are_generic(db, world):
    c = co(db, world, "dental")
    agent.add_document(db, c, "secret.txt", "Our secret merger with ZebraCorp Project Nightingale price Rs 4455667")
    src = leads.RecordingSource()
    leads.run_leads(db, c, source=src)
    joined = " ".join(src.seen).lower()
    assert src.seen and all(len(q.split()) <= 8 for q in src.seen)
    assert not any(w in joined for w in ["zebracorp", "nightingale", "4455667", "merger"])


def test_no_hallucinated_leads_and_unverified_marked(db, world):
    seen = []
    for key in ("dental", "software", "logistics"):
        c = co(db, world, key)
        leads.run_leads(db, c)
        for x in leads.get_leads(db, c):
            assert x["source"].startswith(("sample:", "http"))
            for g in x["data"]["gaps"]:
                seen.append(g["status"])
                if g["status"] == "verified":
                    assert g["gap"].split()[0].lower() in g["evidence"].lower()
    assert {"verified", "unverified"} <= set(seen)


def test_industry_adaptation_three_industries(db, world):
    got = {k: leads.get_profile(db, co(db, world, k), force=True)["industry"] for k in ("dental", "software", "logistics")}
    assert got == {"dental": "Dental & Healthcare Clinics", "software": "Software & SaaS", "logistics": "Logistics & Freight"}


def test_unseen_industry_still_gets_profile(db):
    c = samples.accounts.create_company(db, "Ravi Restaurant Supplies")
    agent.add_document(db, c, "a.txt", "We supply restaurants with kitchen equipment, frozen food ingredients and dairy. We deliver every morning.")
    p = leads.get_profile(db, c)
    assert p["industry"] and p["keywords"]


def test_suppression_keeps_company_out_of_leads_and_report(db, world):
    c = co(db, world, "software")
    leads.run_leads(db, c)
    victim = leads.get_leads(db, c, "prospect")[0]["name"]
    leads.add_suppression(db, c.id, victim)
    leads.run_leads(db, c)
    assert victim.lower() not in {x["name"].lower() for x in leads.get_leads(db, c)}
    assert victim not in reports.build_html(db, c)


def test_report_has_all_sections_and_is_stored_encrypted(db, world):
    c = co(db, world, "logistics")
    r = reports.run_now(db, c)
    row = db.get(Report, r["report_id"])
    assert b"SwiftHaul" not in row.html_enc
    from frontdesk.security.vault import get_vault
    html = get_vault().dec_text(c.id, row.html_enc)
    for s in ["Summary", "Competitors", "Top Prospects", "Prospect personas", "Visitor segments", "Improvement Suggestions", "suppression list", "DPDP"]:
        assert s in html


def test_advisor_flags_repeated_topic(db):
    c = samples.accounts.create_company(db, "Advisor Test Co")
    agent.add_document(db, c, "a.txt", "We repair bicycles.")
    for _ in range(10):
        agent.chat(db, c, "What is the price of a tyre change?", dialer=FixedDialer([True]))
    s = advisor.analyze(db, c)
    assert {"popular_topic", "missing_faq", "handoff_rate"} <= {x["kind"] for x in s}
    assert next(x for x in s if x["kind"] == "popular_topic")["evidence"]["count"] == 10
    seg = advisor.visitor_segments(db, c)
    assert seg[0]["segment"] == "Price checkers" and seg[0]["count"] == 10 and seg[0]["handoff_pct"] == 100


def test_feedback_reranks_only_that_company(db, world):
    a, b = co(db, world, "dental"), co(db, world, "software")
    leads.run_leads(db, a)
    leads.run_leads(db, b)
    pa, before_b = leads.get_leads(db, a, "prospect"), {x["name"]: x["score"] for x in leads.get_leads(db, b)}
    target = pa[0]
    same = {x["id"]: x["score"] for x in pa if x["industry"] == target["industry"] and x["id"] != target["id"]}
    leads.set_feedback(db, a, target["id"], "bad")
    after = {x["id"]: x["score"] for x in leads.get_leads(db, a)}
    assert after[target["id"]] < target["score"] and all(after[i] < sc for i, sc in same.items())
    assert {x["name"]: x["score"] for x in leads.get_leads(db, b)} == before_b


def test_new_document_marks_profile_stale(db, world):
    c = co(db, world, "software")
    leads.get_profile(db, c, force=True)
    assert c.profile_stale is False
    agent.add_document(db, c, "n.txt", "We also launched a WhatsApp integration.")
    assert c.profile_stale is True


def test_personas_group_prospects(db, world):
    c = co(db, world, "logistics")
    leads.run_leads(db, c)
    p = personas.prospect_personas(db, c)
    assert p and all(x["count"] >= 1 and x["needs"] and c.name in x["summary"] for x in p)


# ---------------- Live web source (tested against a local fake website) ----------------
class _Site(http.server.BaseHTTPRequestHandler):
    seen_agents: list[str] = []

    def log_message(self, *a): pass

    def do_GET(self):
        _Site.seen_agents.append(self.headers.get("User-Agent", ""))
        if self.path == "/robots.txt":
            body, ctype = b"User-agent: *\nDisallow: /private", "text/plain"
        elif self.path.startswith("/private"):
            body, ctype = b"<html><title>Secret</title></html>", "text/html"
        else:
            body, ctype = (b"<html><head><title>Good Dental Clinic</title><meta name='description' content='Family dental clinic. Call +91 98765 43210 or mail info@gooddental.example'></head></html>"), "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)


def _site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_scrub_removes_emails_and_phones():
    assert scrub("Call +91 98765 43210 or mail a@b.com now") == "Call or mail now"


def test_web_source_obeys_robots_scrubs_and_identifies_itself():
    srv, base = _site()
    sleeps = []
    try:
        src = WebSource(search=lambda q, n: [{"href": base + "/private/x", "title": "t", "body": "b"}, {"href": base + "/clinic", "title": "t", "body": "b"}],
                        http=httpx.Client(headers={"User-Agent": "FrontDeskBot/test"}), sleep=sleeps.append)
        out = src.fetch(["dental clinics India"], "India")
    finally:
        srv.shutdown()
    assert [r["website"] for r in out] == [base + "/clinic"]                      # /private blocked by robots.txt
    d = out[0]["description"]
    assert "98765" not in d and "@" not in d and "Family dental clinic" in d       # personal data removed
    assert all(a == "FrontDeskBot/test" for a in _Site.seen_agents)
    assert sleeps                                                                  # it waits between requests


def test_web_source_skips_sites_it_cannot_check_and_caps_pages():
    src = WebSource(search=lambda q, n: [{"href": "http://127.0.0.1:1/x", "title": "t", "body": "b"}], sleep=lambda s: None)
    assert src.fetch(["q"], "India") == []                                          # unreachable robots.txt = stay away
    srv, base = _site()
    try:
        src = WebSource(search=lambda q, n: [{"href": f"{base}/p{i}", "title": "t", "body": "b"} for i in range(9)], sleep=lambda s: None)
        src.max_pages = 3
        assert len(src.fetch(["q"], "India")) == 3
    finally:
        srv.shutdown()


def test_run_leads_with_web_source_keeps_source_url_and_generic_queries(db, world):
    srv, base = _site()
    seen = []
    try:
        def fake(q, n):
            seen.append(q)
            return [{"href": base + "/clinic", "title": "t", "body": "b"}]
        c = co(db, world, "dental")
        agent.add_document(db, c, "secret2.txt", "Confidential acquisition of OrionHealth for Rs 998877")
        r = leads.run_leads(db, c, source=WebSource(search=fake, sleep=lambda s: None))
    finally:
        srv.shutdown()
    assert r["competitors"] >= 1 and all("998877" not in q and "orionhealth" not in q.lower() for q in seen)
    assert any(x["source"].startswith(base) for x in leads.get_leads(db, c, "competitor"))
