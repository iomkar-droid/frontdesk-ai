import json

from conftest import PW, make_client
from sqlalchemy import func, select

from frontdesk.db.models import Chunk, Conversation, Document, Message, UserSession

TABLES = (Document, Chunk, Conversation, Message)


def _new_company(app, name, email):
    owner = make_client(app, "owner@platform.example")
    assert owner.post("/api/owner/companies", json={"name": name, "country": "India", "admin_email": email, "admin_password": PW}).status_code == 200
    return make_client(app, email)


def _count(db, model, cid):
    db.rollback()
    return db.scalar(select(func.count()).select_from(model).where(model.company_id == cid))


# ---------------- export ----------------
def test_export_contains_own_data_only_and_hides_smtp_password(app, world):
    a = make_client(app, world["software"]["admin"])
    a.post("/api/documents/text", json={"title": "Export doc", "text": "Our refund window is 45 days."})
    a.post("/api/chat", json={"message": "Export test question about refund"})
    a.put("/api/company/settings", json={"smtp": {"host": "smtp.example.com", "port": 587, "password": "TopSecretPw1"}})
    r = a.get("/api/company/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    d = r.json()
    text = json.dumps(d)
    assert "45 days" in text and "Export test question" in text and "TopSecretPw1" not in text
    assert "whitening" not in text and "freight" not in text.lower()          # nothing from other companies
    assert {"documents", "conversations", "leads", "callbacks"} <= set(d)
    assert any(x["action"] == "company.export" for x in a.get("/api/audit").json())
    assert make_client(app, world["software"]["staff"]).get("/api/company/export").status_code == 403
    assert make_client(app).get("/api/company/export").status_code == 401
    assert make_client(app, "owner@platform.example").get("/api/company/export").status_code == 403


# ---------------- delete all data ----------------
def test_delete_all_data_needs_exact_phrase_and_only_hits_own_company(app, world, db):
    c = _new_company(app, "Wipe Test Co", "boss@wipe.example")
    c.post("/api/documents/text", json={"title": "Temp", "text": "We sell widgets for Rs 10."})
    c.post("/api/chat", json={"message": "How much is a widget?"})
    c.post("/api/leads/run")
    c.post("/api/reports/run")
    cid = c.get("/api/company").json()["id"]
    other = world["dental"]["id"]
    before_other = {m.__name__: _count(db, m, other) for m in TABLES}
    assert _count(db, Document, cid) == 1 and _count(db, Message, cid) >= 2
    assert c.post("/api/company/delete-data", json={"confirm": "delete"}).status_code == 400
    assert c.post("/api/company/delete-data", json={"confirm": "DELETE Some Other Co"}).status_code == 400
    assert _count(db, Document, cid) == 1                                       # nothing happened yet
    assert make_client(app, world["software"]["staff"]).post("/api/company/delete-data", json={"confirm": "x"}).status_code == 403
    phrase = c.get("/api/company/delete-data/phrase").json()["phrase"]
    r = c.post("/api/company/delete-data", json={"confirm": phrase})
    assert r.status_code == 200 and r.json()["deleted_rows"]["documents"] == 1 and "backups" in r.json()["note"]
    assert all(_count(db, m, cid) == 0 for m in TABLES)
    assert {m.__name__: _count(db, m, other) for m in TABLES} == before_other   # other company untouched
    assert c.get("/api/documents").json() == [] and c.get("/api/reports").json() == []
    assert c.get("/api/company").status_code == 200                              # account and login survive
    assert any(x["action"] == "company.data_deleted" for x in c.get("/api/audit").json())
    c.post("/api/documents/text", json={"title": "New", "text": "We sell gadgets for Rs 20."})   # company can start again
    assert "Rs 20" in c.post("/api/chat", json={"message": "How much is a gadget?"}).json()["reply"]


# ---------------- password reset ----------------
def test_admin_resets_staff_password(app, world, db):
    admin = make_client(app, world["dental"]["admin"])
    admin.post("/api/users", json={"email": "forgot@dental.example", "password": PW, "role": "staff"})
    old = make_client(app, "forgot@dental.example")
    uid = next(u["id"] for u in admin.get("/api/users").json() if u["email"] == "forgot@dental.example")
    r = admin.post(f"/api/users/{uid}/reset-password")
    temp = r.json()["temporary_password"]
    assert r.status_code == 200 and len(temp) >= 10
    assert old.get("/api/company").status_code == 401                            # old session ended
    assert make_client(app).post("/api/auth/login", json={"email": "forgot@dental.example", "password": PW}).status_code == 401
    new = make_client(app)
    me = new.post("/api/auth/login", json={"email": "forgot@dental.example", "password": temp}).json()
    assert me["must_change_password"] is True
    assert new.post("/api/auth/password", json={"current": temp, "new": "Brand-New-Pass-9"}).status_code == 200
    assert new.get("/api/auth/me").json()["must_change_password"] is False
    assert any(x["action"] == "user.reset_password" for x in admin.get("/api/audit").json())
    assert temp not in json.dumps(admin.get("/api/audit").json())                # password never written to the audit log


def test_password_reset_permissions(app, world, db):
    admin_a, admin_b = make_client(app, world["dental"]["admin"]), make_client(app, world["software"]["admin"])
    staff = make_client(app, world["dental"]["staff"])
    uid_b = admin_b.get("/api/users").json()[0]["id"]
    uid_a = admin_a.get("/api/users").json()[0]["id"]
    assert admin_a.post(f"/api/users/{uid_b}/reset-password").status_code == 404     # other company
    me_a = next(u["id"] for u in admin_a.get("/api/users").json() if u["email"] == world["dental"]["admin"])
    assert admin_a.post(f"/api/users/{me_a}/reset-password").status_code == 404      # not yourself
    assert staff.post(f"/api/users/{uid_a}/reset-password").status_code == 403
    assert make_client(app).post(f"/api/users/{uid_a}/reset-password").status_code == 401


def test_owner_can_reset_a_lost_admin_login_but_still_sees_no_data(app, world):
    c = _new_company(app, "Lost Admin Co", "lost@admin.example")
    cid = c.get("/api/company").json()["id"]
    c.post("/api/documents/text", json={"title": "x", "text": "Secret company text 12345."})
    owner = make_client(app, "owner@platform.example")
    r = owner.post(f"/api/owner/companies/{cid}/reset-admin", json={})
    assert r.status_code == 200 and r.json()["email"] == "lost@admin.example" and "Secret company text" not in r.text
    assert c.get("/api/company").status_code == 401                                   # old session ended
    assert make_client(app).post("/api/auth/login", json={"email": "lost@admin.example", "password": r.json()["temporary_password"]}).status_code == 200
    assert owner.post("/api/owner/companies/999999/reset-admin", json={}).status_code == 404
    assert make_client(app, world["dental"]["admin"]).post(f"/api/owner/companies/{cid}/reset-admin", json={}).status_code == 403
    assert any(a["action"] == "admin.reset_password" for a in owner.get("/api/owner/audit").json())


# ---------------- sessions ----------------
def test_sessions_list_and_end_one_device(app, world):
    email = world["logistics"]["admin"]
    laptop, phone = make_client(app, email), make_client(app, email)
    rows = laptop.get("/api/auth/sessions").json()
    assert len(rows) >= 2 and sum(r["current"] for r in rows) == 1
    other = next(r for r in rows if not r["current"])
    assert laptop.delete(f"/api/auth/sessions/{other['id']}").status_code == 200
    assert sorted([laptop.get("/api/auth/me").status_code, phone.get("/api/auth/me").status_code]) == [200, 401]     # exactly one device was ended
    assert len(laptop.get("/api/auth/sessions").json()) == len(rows) - 1


def test_end_all_other_sessions_keeps_current(app, world):
    email = world["logistics"]["staff"]
    a, b, c = (make_client(app, email) for _ in range(3))
    assert a.post("/api/auth/sessions/revoke-others").status_code == 200
    assert b.get("/api/auth/me").status_code == 401 and c.get("/api/auth/me").status_code == 401
    assert a.get("/api/auth/me").status_code == 200 and len(a.get("/api/auth/sessions").json()) == 1


def test_cannot_end_another_users_session_and_logout_ends_session(app, world, db):
    mine = make_client(app, world["dental"]["staff"])
    theirs = make_client(app, world["software"]["staff"])
    sid = theirs.get("/api/auth/sessions").json()[0]["id"]
    assert mine.delete(f"/api/auth/sessions/{sid}").status_code == 404
    assert theirs.get("/api/auth/me").status_code == 200
    my_sid = mine.get("/api/auth/sessions").json()[0]["id"]
    mine.post("/api/auth/logout")
    db.rollback()
    assert db.get(UserSession, my_sid).revoked is True
    assert mine.get("/api/auth/me").status_code == 401


def test_stolen_token_dies_when_session_is_revoked(app, world, db):
    from frontdesk.security import tokens
    c = make_client(app, world["dental"]["staff"])
    token = c.cookies.get(tokens.COOKIE)
    thief = make_client(app)
    thief.cookies.set(tokens.COOKIE, token)
    assert thief.get("/api/auth/me").status_code == 200                              # a copied cookie works... until the session is ended
    c.post("/api/auth/logout")
    assert thief.get("/api/auth/me").status_code == 401


def test_password_change_ends_other_sessions_only(app, world):
    email = world["software"]["staff"]
    one, two = make_client(app, email), make_client(app, email)
    assert one.post("/api/auth/password", json={"current": PW, "new": "Changed-Pass-77"}).status_code == 200
    assert one.get("/api/auth/me").status_code == 200 and two.get("/api/auth/me").status_code == 401
    one.post("/api/auth/password", json={"current": "Changed-Pass-77", "new": PW})
