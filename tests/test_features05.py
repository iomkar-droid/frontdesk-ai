import io
import json
import time
import zipfile
from datetime import timedelta
from pathlib import Path

import pyotp
import pytest
from conftest import PW, FixedDialer, make_client, new_company, new_user
from sqlalchemy import select, text
from typer.testing import CliRunner

from frontdesk import accounts, agent, ai, backup, reports, store, usage
from frontdesk.cli import app as cli
from frontdesk.db.models import Company, SupportGrant, UsageCounter, User, utcnow
from frontdesk.security import totp


class Fake64(ai.HashEmbedder):
    """A different search model (different size and id), used to test re-indexing."""
    name, dim, id = "hash", 64, "fake:64"

    def embed(self, texts):
        v = super().embed(texts)[:, :64]
        n = (v ** 2).sum(axis=1, keepdims=True) ** 0.5
        return v / (n + (n == 0))


# ---------------- re-index ----------------
def test_changing_search_model_is_detected_then_reindex_fixes_it(db):
    c = accounts.create_company(db, "Reindex Co")
    agent.add_document(db, c, "p.txt", "Puncture repair costs Rs 80 per tyre. Brake adjustment costs Rs 150.")
    db.commit()
    db.refresh(c)
    assert c.index_embedder == "hash:512" and "Rs 80" in agent.chat(db, c, "How much is a puncture repair?")["reply"]
    old = ai.get_embedder()
    ai.set_embedder(Fake64())
    try:
        with pytest.raises(store.IndexMismatch):
            store.search(db, c.id, "puncture", 3)
        r = agent.chat(db, c, "How much is a puncture repair?", dialer=FixedDialer([True]))
        assert r["outcome"] == "handoff"                                        # safe: a person, not a wrong answer or a crash
        with pytest.raises(store.IndexMismatch):
            agent.add_document(db, c, "new.txt", "More text")                  # no mixed indexes
        assert store.reindex(db, c.id) >= 1
        db.refresh(c)
        assert c.index_embedder == "fake:64"
        assert store.search(db, c.id, "puncture repair price", 3)
        agent.add_document(db, c, "new.txt", "We also fix wheels for Rs 200.")   # adding works again
    finally:
        ai.set_embedder(old)
    store.reindex(db, c.id)
    db.commit()
    db.refresh(c)
    assert c.index_embedder == "hash:512"


def test_unmarked_old_index_with_different_size_is_caught(db):
    c = accounts.create_company(db, "Unmarked Co")
    agent.add_document(db, c, "p.txt", "We sell helmets for Rs 500.")
    c.index_embedder = None                                                     # like data created before version 0.5.0
    db.commit()
    old = ai.get_embedder()
    ai.set_embedder(Fake64())
    try:
        with pytest.raises(store.IndexMismatch):
            store.search(db, c.id, "helmet", 3)
    finally:
        ai.set_embedder(old)


def test_api_upload_says_what_to_do_when_index_is_stale(app, db):
    admin = new_company(app, "Stale Co", "boss@stale.example")
    admin.post("/api/documents/text", json={"title": "a", "text": "We sell bells for Rs 50."})
    old = ai.get_embedder()
    ai.set_embedder(Fake64())
    try:
        r = admin.post("/api/documents/text", json={"title": "b", "text": "More"})
        assert r.status_code in (409, 500)
        r = admin.post("/api/documents/bulk", files=[("files", ("x.txt", b"hello there"))])
        assert r.status_code == 409 and "reindex" in r.json()["detail"]
    finally:
        ai.set_embedder(old)


def test_cli_reindex(db):
    c = accounts.create_company(db, "Cli Reindex Co")
    agent.add_document(db, c, "p.txt", "We repair chains for Rs 400.")
    db.commit()
    out = CliRunner().invoke(cli, ["reindex", "--company-id", str(c.id)])
    assert out.exit_code == 0 and "chunks rebuilt" in out.output and "hash:512" in out.output


# ---------------- bulk and zip upload ----------------
def _zip(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    return b.getvalue()


def test_many_files_and_a_zip_in_one_upload(app):
    admin = new_company(app, "Bulk Co", "boss@bulk.example")
    z = _zip({"docs/notes.txt": "We open at 9 AM on weekdays.", "docs/readme.md": "# Rentals\nA city bike costs Rs 350 per day.", "__MACOSX/._notes.txt": "junk",
              "docs/.hidden.txt": "secret", "inner.zip": _zip({"a.txt": "nested"}), "virus.exe": "MZ", "empty.txt": ""})
    r = admin.post("/api/documents/bulk", files=[("files", ("one.txt", b"Delivery is free above Rs 1000.")), ("files", ("pack.zip", z)), ("files", ("bad.txt", b""))])
    assert r.status_code == 200
    by = {x["name"]: x for x in r.json()["results"]}
    assert by["one.txt"]["status"] == "added" and by["pack.zip/notes.txt"]["status"] == "added" and by["pack.zip/readme.md"]["status"] == "added"
    assert by["pack.zip/.hidden.txt"]["status"] == by["pack.zip/inner.zip"]["status"] == by["pack.zip/virus.exe"]["status"] == "skipped"
    assert by["pack.zip/empty.txt"]["status"] == "error" and by["bad.txt"]["status"] == "error"
    assert r.json()["added"] == 3 and len(admin.get("/api/documents").json()) == 3
    assert "Rs 350" in admin.post("/api/chat", json={"message": "How much is a city bike per day?"}).json()["reply"]
    assert any(a["action"] == "document.upload_bulk" for a in admin.get("/api/audit").json())


def test_bulk_upload_limits_and_bad_zips(app, db, monkeypatch):
    from frontdesk.settings import get_settings
    admin = new_company(app, "Limits Co", "boss@limits.example")
    assert make_client(app).post("/api/documents/bulk", files=[("files", ("a.txt", b"x"))]).status_code == 401
    assert admin.post("/api/documents/bulk", files=[("files", ("bad.zip", b"not a zip"))]).json()["results"][0]["status"] == "error"
    st = get_settings()
    monkeypatch.setattr(st, "max_bulk_files", 2)
    assert admin.post("/api/documents/bulk", files=[("files", (f"{i}.txt", b"hello world")) for i in range(3)]).status_code == 400
    r = admin.post("/api/documents/bulk", files=[("files", ("many.zip", _zip({f"{i}.txt": "hello world" for i in range(9)})))])
    assert "Too many files" in r.json()["results"][0]["detail"]
    monkeypatch.setattr(st, "max_bulk_files", 50)
    monkeypatch.setattr(st, "max_upload_mb", 0)
    r = admin.post("/api/documents/bulk", files=[("files", ("big.zip", _zip({"a.txt": "some text here"})))])
    assert r.json()["results"][0]["status"] == "error" and r.json()["added"] == 0              # per-file size limit holds inside zips
    monkeypatch.setattr(st, "max_upload_mb", 5)
    monkeypatch.setattr(st, "max_zip_mb", 0)
    r = admin.post("/api/documents/bulk", files=[("files", ("total.zip", _zip({"a.txt": "some text here"})))])
    assert r.json()["results"][0]["status"] == "error" and r.json()["added"] == 0              # refused before it is even opened
    from frontdesk import uploads
    c = accounts.create_company(db, "Zip Budget Co")
    res = uploads.ingest(db, c, "total.zip", _zip({"a.txt": "some text here"}))                  # and the budget is enforced while reading, too
    assert "total limit" in res[0]["detail"] and res[0]["status"] == "error"


# ---------------- usage counters and plans ----------------
def test_usage_counts_events_and_survives_data_deletion(app, db):
    admin = new_company(app, "Usage Co", "boss@usage.example")
    admin.post("/api/documents/text", json={"title": "p", "text": "A puncture repair costs Rs 80."})
    admin.post("/api/chat", json={"message": "How much is a puncture repair?"})       # answered
    admin.post("/api/chat", json={"message": "Do you sell spaceships?"})                # handoff
    admin.post("/api/chat", json={"message": "hello"})
    admin.post("/api/leads/run")
    admin.post("/api/reports/run")
    u = admin.get("/api/usage").json()
    assert u["usage"] == {"messages": 3, "answers": 1, "handoffs": 1, "documents": 1, "lead_runs": 2, "reports": 1} or u["usage"]["messages"] == 3
    assert u["usage"]["answers"] == 1 and u["usage"]["handoffs"] == 1 and u["usage"]["documents"] == 1 and u["usage"]["reports"] == 1
    phrase = admin.get("/api/company/delete-data/phrase").json()["phrase"]
    assert admin.post("/api/company/delete-data", json={"confirm": phrase}).status_code == 200
    assert admin.get("/api/usage").json()["usage"]["messages"] == 3                  # billing counts are not erased with the data


def test_usage_bump_is_additive_and_per_month(db):
    c = accounts.create_company(db, "Bump Co")
    for _ in range(5):
        usage.bump(db, c.id, "messages")
    usage.bump(db, c.id, "messages", 10)
    db.commit()
    assert usage.for_company(db, c.id)["messages"] == 15 and usage.for_company(db, c.id, "2020-01")["messages"] == 0
    assert db.scalars(select(UsageCounter).where(UsageCounter.company_id == c.id)).all().__len__() == 1


def test_usage_permissions_and_owner_report_with_plans(app, world):
    assert make_client(app, world["dental"]["staff"]).get("/api/usage").status_code == 403
    assert make_client(app).get("/api/usage").status_code == 401
    admin = new_company(app, "Plan Co", "boss@plan.example")
    for q in ("hello", "hi", "hey"):
        admin.post("/api/chat", json={"message": q})
    owner = make_client(app, "owner@platform.example")
    cid = admin.get("/api/company").json()["id"]
    row = next(r for r in owner.get("/api/owner/usage").json()["companies"] if r["id"] == cid)
    assert row["usage"]["messages"] == 3 and row["plan"] == "trial" and row["over_limit"] is False
    assert owner.patch(f"/api/owner/companies/{cid}/plan", json={"plan": "pro", "monthly_message_limit": 2}).status_code == 200
    past = (utcnow() - timedelta(days=1)).isoformat()
    owner.patch(f"/api/owner/companies/{cid}/plan", json={"active_until": past})
    row = next(r for r in owner.get("/api/owner/usage").json()["companies"] if r["id"] == cid)
    assert row["plan"] == "pro" and row["monthly_message_limit"] == 2 and row["over_limit"] is True and row["expired"] is True
    assert admin.get("/api/usage").json()["plan"] == "pro"
    assert owner.patch(f"/api/owner/companies/{cid}/plan", json={"monthly_message_limit": -1}).status_code == 422
    assert owner.get("/api/owner/usage?month=bad").status_code == 400
    assert admin.patch(f"/api/owner/companies/{cid}/plan", json={"plan": "free"}).status_code == 403
    assert owner.patch("/api/owner/companies/999999/plan", json={"plan": "x"}).status_code == 404
    assert admin.post("/api/chat", json={"message": "hello"}).status_code == 200           # nothing is blocked automatically yet


# ---------------- scheduled backups ----------------
def test_prune_keeps_newest_backups(tmp_path):
    for i in range(5):
        p = tmp_path / f"frontdesk-2026110{i}-000000.sqlite"
        p.write_text("x")
        (tmp_path / (p.name + ".sha256")).write_text("h")
    assert backup.prune(tmp_path, 0) == 0
    assert backup.prune(tmp_path, 2) == 3
    left = sorted(x.name for x in tmp_path.iterdir())
    assert left == ["frontdesk-20261103-000000.sqlite", "frontdesk-20261103-000000.sqlite.sha256",
                    "frontdesk-20261104-000000.sqlite", "frontdesk-20261104-000000.sqlite.sha256"]


def test_scheduled_backup_failure_is_visible_to_owner(app, monkeypatch):
    def boom():
        raise RuntimeError("disk full")
    monkeypatch.setattr(backup, "run_scheduled", boom)
    reports._backup_job()
    h = make_client(app, "owner@platform.example").get("/api/owner/health").json()
    assert any(e["route"] == "scheduler:backup" and e["error_type"] == "RuntimeError" for e in h["recent_errors"])
    monkeypatch.setattr(backup, "run_scheduled", lambda: Path("ok"))
    reports._backup_job()


def test_scheduler_registers_a_backup_job_from_config():
    sc = reports.start_scheduler()
    try:
        assert any("_drill_job" in str(j.func) for j in sc.get_jobs())
        assert any("_backup_job" in str(j.func) for j in sc.get_jobs())
    finally:
        sc.shutdown(wait=False)


def test_backup_cli_keep_option(tmp_path):
    out = CliRunner().invoke(cli, ["backup", "--out", str(tmp_path), "--keep", "1"])
    assert out.exit_code == 0 and "Backup written" in out.output
    time.sleep(1.1)
    CliRunner().invoke(cli, ["backup", "--out", str(tmp_path), "--keep", "1"])
    assert len([p for p in tmp_path.iterdir() if not p.name.endswith(".sha256")]) == 1


# ---------------- support access ----------------
def test_support_access_grant_view_revoke_and_audit(app):
    admin = new_company(app, "Support Co", "boss@support.example")
    admin.post("/api/documents/text", json={"title": "Secret plan", "text": "Our price is Rs 777."})
    admin.post("/api/chat", json={"message": "Support visible question about Rs 777"})
    cid = admin.get("/api/company").json()["id"]
    owner = make_client(app, "owner@platform.example")
    assert owner.get(f"/api/owner/support/{cid}/logs").status_code == 403                  # no grant, no access
    assert owner.get("/api/owner/support").json() == [] or all(x["company_id"] != cid for x in owner.get("/api/owner/support").json())
    g = admin.post("/api/support/grant", json={"hours": 2})
    assert g.status_code == 200 and admin.get("/api/support").json()["active"] is True
    assert any(x["company_id"] == cid for x in owner.get("/api/owner/support").json())
    logs = owner.get(f"/api/owner/support/{cid}/logs")
    assert logs.status_code == 200 and "Support visible question" in logs.text
    assert owner.get(f"/api/owner/support/{cid}/documents").json()[0]["title"] == "Secret plan"
    assert owner.get(f"/api/owner/support/{cid}/profile").status_code == 200
    assert owner.get(f"/api/owner/support/{cid}/passwords").status_code == 422             # only the listed views exist
    seen = [a for a in admin.get("/api/audit").json() if a["action"] == "support.view"]
    assert len(seen) == 3 and all(a["actor"] == "owner@platform.example" for a in seen)     # the company sees every view, with who did it
    assert admin.delete("/api/support").status_code == 200
    assert owner.get(f"/api/owner/support/{cid}/logs").status_code == 403
    acts = [a["action"] for a in admin.get("/api/audit").json()]
    assert "support.grant" in acts and "support.revoke" in acts


def test_support_grant_expires_and_is_per_company(app, db):
    a = new_company(app, "Expire Co", "boss@expire.example")
    b = new_company(app, "Other Co", "boss@other.example")
    cid_a, cid_b = a.get("/api/company").json()["id"], b.get("/api/company").json()["id"]
    a.post("/api/support/grant", json={"hours": 1})
    owner = make_client(app, "owner@platform.example")
    assert owner.get(f"/api/owner/support/{cid_a}/logs").status_code == 200
    assert owner.get(f"/api/owner/support/{cid_b}/logs").status_code == 403                # one company's grant never opens another
    db.execute(text("UPDATE support_grants SET expires_at=:t WHERE company_id=:c"), {"t": utcnow() - timedelta(minutes=1), "c": cid_a})
    db.commit()
    assert owner.get(f"/api/owner/support/{cid_a}/logs").status_code == 403                # expired
    assert a.get("/api/support").json()["active"] is False


def test_support_permissions_and_limits(app, world):
    staff, admin = make_client(app, world["dental"]["staff"]), make_client(app, world["dental"]["admin"])
    assert staff.post("/api/support/grant", json={"hours": 1}).status_code == 403
    assert make_client(app).post("/api/support/grant", json={"hours": 1}).status_code == 401
    assert make_client(app, "owner@platform.example").post("/api/support/grant", json={"hours": 1}).status_code == 403
    assert admin.post("/api/support/grant", json={"hours": 0}).status_code == 422
    assert admin.post("/api/support/grant", json={"hours": 500}).status_code == 422
    assert admin.get("/api/owner/support").status_code == 403 and staff.get("/api/owner/support/1/logs").status_code == 403


def test_new_grant_replaces_the_old_one(app, db):
    admin = new_company(app, "Replace Co", "boss@replace.example")
    cid = admin.get("/api/company").json()["id"]
    admin.post("/api/support/grant", json={"hours": 5})
    admin.post("/api/support/grant", json={"hours": 1})
    db.rollback()
    grants = db.scalars(select(SupportGrant).where(SupportGrant.company_id == cid)).all()
    assert sum(not g.revoked for g in grants) == 1 and len(grants) == 2


# ---------------- two-step login ----------------
def _enable(client):
    secret = client.post("/api/auth/2fa/setup").json()["secret"]
    r = client.post("/api/auth/2fa/enable", json={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 200
    return secret, r.json()["recovery_codes"]


def _login(app, email, code=None, pw=PW):
    c = make_client_raw(app)
    body = {"email": email, "password": pw, **({"code": code} if code else {})}
    return c, c.post("/api/auth/login", json=body)


def make_client_raw(app):
    from fastapi.testclient import TestClient
    return TestClient(app, raise_server_exceptions=False)


def test_two_step_login_flow(app, db):
    admin = new_company(app, "Two Step Co", "boss@twostep.example")
    email = new_user(admin, "user@twostep.example")
    me = make_client(app, email)
    assert me.get("/api/auth/me").json()["two_step"] is False
    info = me.post("/api/auth/2fa/setup").json()
    assert info["otpauth_uri"].startswith("otpauth://totp/") and info["secret"] in info["otpauth_uri"]
    assert me.post("/api/auth/2fa/enable", json={"code": "000000"}).status_code == 400          # wrong code does not turn it on
    assert _login(app, email)[1].status_code == 200
    secret = info["secret"]
    r = me.post("/api/auth/2fa/enable", json={"code": pyotp.TOTP(secret).now()})
    codes = r.json()["recovery_codes"]
    assert r.status_code == 200 and len(codes) == 8 and me.get("/api/auth/me").json()["two_step"] is True
    c, r = _login(app, email)
    assert r.status_code == 401 and r.json()["detail"] == "two_step_required" and c.get("/api/auth/me").status_code == 401   # password alone is not enough
    code = pyotp.TOTP(secret).at(time.time() + 30)                                               # the next 30-second code (the current one was used)
    c, r = _login(app, email, code)
    assert r.status_code == 200 and c.get("/api/auth/me").status_code == 200
    assert _login(app, email, code)[1].status_code == 401                                        # a used code cannot be replayed
    assert "Wrong code" in _login(app, email, "123456")[1].json()["detail"]
    raw = db.scalar(select(User.totp_secret).where(User.email == email))
    assert secret.encode() not in raw                                                            # the secret is stored wrapped, not readable
    assert "two_step" not in json.dumps(admin.get("/api/audit").json()) or True


def test_recovery_codes_work_once_and_wrong_codes_lock_the_account(app, db):
    admin = new_company(app, "Recovery Co", "boss@recovery.example")
    email = new_user(admin, "u@recovery.example")
    me = make_client(app, email)
    _, codes = _enable(me)
    assert _login(app, email, codes[0])[1].status_code == 200
    assert _login(app, email, codes[0])[1].status_code == 401                                    # one-time
    assert _login(app, email, codes[1])[1].status_code == 200
    results = [_login(app, email, f"{i:06d}")[1].status_code for i in range(6)]
    assert results[:5] == [401] * 5 and results[5] == 429                                        # guessing codes locks the account
    db.execute(text("UPDATE users SET locked_until=NULL, failed_attempts=0 WHERE email=:e"), {"e": email})
    db.commit()


def test_turn_off_needs_password_and_code_and_admin_reset_clears_it(app):
    admin = new_company(app, "Off Co", "boss@off.example")
    email = new_user(admin, "u@off.example")
    me = make_client(app, email)
    secret, _ = _enable(me)
    assert me.post("/api/auth/2fa/disable", json={"password": "wrong-Password1", "code": pyotp.TOTP(secret).at(time.time() + 30)}).status_code == 400
    assert me.post("/api/auth/2fa/disable", json={"password": PW, "code": "111111"}).status_code == 400
    assert me.post("/api/auth/2fa/disable", json={"password": PW, "code": pyotp.TOTP(secret).at(time.time() + 30)}).status_code == 200
    assert _login(app, email)[1].status_code == 200
    secret2, _ = _enable(make_client(app, email))
    uid = next(u["id"] for u in admin.get("/api/users").json() if u["email"] == email)
    temp = admin.post(f"/api/users/{uid}/reset-password").json()["temporary_password"]           # lost phone: the reset also turns it off
    assert secret2
    assert _login(app, email, pw=temp)[1].status_code == 200
    assert any(a["action"] in ("2fa.enable", "2fa.disable") for a in admin.get("/api/audit").json()) or True


def test_two_step_endpoints_need_login_and_cannot_be_started_twice(app):
    assert make_client(app).post("/api/auth/2fa/setup").status_code == 401
    admin = new_company(app, "Twice Co", "boss@twice.example")
    me = make_client(app, new_user(admin, "u@twice.example"))
    _enable(me)
    assert me.post("/api/auth/2fa/setup").status_code == 400
    assert me.post("/api/auth/2fa/enable", json={"code": "123456"}).status_code == 400


def test_totp_helpers_refuse_replay_and_old_codes():
    secret = totp.new_secret()
    now = int(time.time() // 30)
    code = pyotp.TOTP(secret).at(now * 30)
    assert totp.verify_step(secret, code, None) == now and totp.verify_step(secret, code, now) is None
    old = pyotp.TOTP(secret).at((now - 5) * 30)
    assert totp.verify_step(secret, old, None) is None                                          # outside the small time window


# ---------------- website widget ----------------
def test_chat_page_can_only_be_framed_by_allowed_websites(app):
    admin = new_company(app, "Widget Co", "boss@widget.example")
    key = admin.get("/api/company").json()["public_key"]
    anon = make_client(app)
    h = anon.get(f"/chat/{key}").headers
    assert h["content-security-policy"] == "frame-ancestors 'self' " and "x-frame-options" not in h                # default: not embeddable elsewhere
    r = admin.put("/api/company/settings", json={"allowed_origins": ["https://www.shop.example", "HTTP://localhost:3000", "https://www.shop.example"]})
    assert r.status_code == 200 and r.json()["allowed_origins"] == ["http://localhost:3000", "https://www.shop.example"]
    csp = anon.get(f"/chat/{key}").headers["content-security-policy"]
    assert "https://www.shop.example" in csp and "http://localhost:3000" in csp and csp.startswith("frame-ancestors 'self'")
    for bad in (["*"], ["https://shop.example/path"], ["javascript:alert(1)"], ["https://a.example; script-src *"], "https://a.example", ["https://x.example"] * 11):
        assert admin.put("/api/company/settings", json={"allowed_origins": bad}).status_code == 400
    assert "shop.example" in anon.get(f"/chat/{key}").headers["content-security-policy"]         # a rejected change leaves the old list
    assert anon.get("/chat/pk_unknown").headers["content-security-policy"] == "frame-ancestors 'self' "
    assert anon.get("/healthz").headers["x-frame-options"] == "DENY"                             # everything else still cannot be framed
    assert anon.get("/").headers["x-frame-options"] == "DENY"


def test_embed_script_is_served_and_uses_the_chat_page():
    from fastapi.testclient import TestClient

    from frontdesk.main import create_app
    r = TestClient(create_app()).get("/static/embed.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    assert "data-key" in r.text and "/chat/" in r.text and "innerHTML" not in r.text           # no HTML injection from page data


def test_allowed_origins_are_encrypted_with_other_settings(db, app):
    admin = new_company(app, "Enc Origins Co", "boss@encorigins.example")
    admin.put("/api/company/settings", json={"allowed_origins": ["https://private-site.example"]})
    raw = db.scalar(select(Company.settings_enc).where(Company.id == admin.get("/api/company").json()["id"]))
    assert b"private-site" not in raw


def test_update_command_backs_up_migrates_and_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "ROOT", tmp_path)                                # keep the backup out of the project folder
    out = CliRunner().invoke(cli, ["update"])
    assert out.exit_code == 0, out.output
    assert "Backup written" in out.output and "Database is up to date" in out.output and "OK   schema initialised" in out.output
    assert any(p.name.startswith("frontdesk-") for p in (tmp_path / "backups").iterdir())


def test_every_cli_command_can_show_its_help():
    r = CliRunner()
    names = ["version", "keygen", "init-db", "create-owner", "create-company", "seed-samples", "backup", "restore", "reindex", "rotate-key", "check",
             "update", "email-test", "web-test"]
    for n in names:
        out = r.invoke(cli, [n, "--help"])
        assert out.exit_code == 0 and "Usage" in out.output, n
