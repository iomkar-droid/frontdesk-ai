import io
import shutil
import tempfile
import time
from datetime import timedelta
from pathlib import Path

import pyotp
import pytest
import segno
from conftest import make_client, new_company, new_user
from sqlalchemy import func, select, text
from typer.testing import CliRunner

from frontdesk import backup, drill, plans, reports
from frontdesk.cli import app as cli
from frontdesk.db.models import Company, utcnow
from frontdesk.security import totp
from frontdesk.security.vault import write_key_file
from frontdesk.settings import get_settings

OWNER = "owner@platform.example"


def _setup(app, name, email, **plan):
    admin = new_company(app, name, email)
    cid = admin.get("/api/company").json()["id"]
    owner = make_client(app, OWNER)
    if plan:
        assert owner.patch(f"/api/owner/companies/{cid}/plan", json=plan).status_code == 200
    return admin, owner, cid, admin.get("/api/company").json()["public_key"]


def _visitor(app, key):
    v = make_client(app)

    def send(msg="hello", conv=None):
        r = v.post(f"/api/public/{key}/chat", json={"message": msg, "conversation_id": conv})
        assert r.status_code == 200, r.text
        return r.json()
    return v, send


def _status(admin):
    return admin.get("/api/usage").json()["plan_status"]


# =============== plan enforcement ===============
def test_new_companies_start_in_warn_only_mode_with_grace(app):
    admin, owner, cid, _ = _setup(app, "Default Plan Co", "boss@defplan.example")
    row = next(r for r in owner.get("/api/owner/usage").json()["companies"] if r["id"] == cid)
    assert row["enforcement"] == "warn" and row["grace_days"] == 3 and row["state"]["level"] == "ok"
    assert _status(admin)["level"] == "ok" and _status(admin)["message"] == ""


def test_warning_appears_at_80_percent(app):
    admin, owner, cid, _ = _setup(app, "Warn80 Co", "boss@warn80.example", monthly_message_limit=10)
    levels = []
    for _ in range(11):
        admin.post("/api/chat", json={"message": "hello"})
        levels.append(_status(admin)["level"])
    assert levels[:7] == ["ok"] * 7                                       # up to 70%
    assert levels[7:10] == ["warning"] * 3 and levels[10] == "over"       # 80%, 90%, 100% warn; 110% is over
    st = _status(admin)
    assert "over this month's limit" in st["message"]
    row = next(r for r in owner.get("/api/owner/usage").json()["companies"] if r["id"] == cid)
    assert row["state"]["level"] == "over"                                # the owner sees it too


def test_warning_message_text_and_percent(app):
    admin, _, _, _ = _setup(app, "Warn Text Co", "boss@warntext.example", monthly_message_limit=5)
    for _ in range(4):
        admin.post("/api/chat", json={"message": "hello"})
    st = _status(admin)
    assert st["level"] == "warning" and st["percent"] == 80 and "80%" in st["message"] and "4 of 5" in st["message"]


def test_warn_only_never_blocks_visitors(app):
    admin, _, _, key = _setup(app, "Warn Only Co", "boss@warnonly.example", monthly_message_limit=2)
    _, send = _visitor(app, key)
    assert [send()["outcome"] for _ in range(8)] == ["greeting"] * 8
    st = _status(admin)
    assert st["level"] == "over" and st["paused"] is False and "Chat keeps working" in st["message"]


def test_pause_blocks_visitors_but_keeps_the_lead(app):
    admin, _, _, key = _setup(app, "Pause Co", "boss@pause.example", monthly_message_limit=2, enforcement="pause", grace_days=0)
    v, send = _visitor(app, key)
    assert [send()["outcome"] for _ in range(3)] == ["greeting"] * 3        # 3 messages used, limit 2 passed
    used = admin.get("/api/usage").json()["usage"]["messages"]
    r = send("Please call me about a quote")
    assert r["outcome"] == "paused" and r["need_callback"] is True and "call you back" in r["reply"]
    assert set(r) == {"conversation_id", "outcome", "reply", "need_callback"}
    cb = v.post(f"/api/public/{key}/callback", json={"conversation_id": r["conversation_id"], "name": "Asha", "contact": "9999999"})
    assert cb.status_code == 200                                            # no lead is lost
    logs = admin.get("/api/logs").json()
    assert any(m["text"] == "Please call me about a quote" for m in logs["messages"])            # the visitor's message is kept for the company
    assert any(m["outcome"] == "paused" for m in logs["messages"]) and any(c["name"] == "Asha" for c in logs["callbacks"])
    assert admin.get("/api/usage").json()["usage"]["messages"] == used      # paused messages are not billed
    st = _status(admin)
    assert st["level"] == "paused" and st["paused"] is True and "paused" in st["message"]


def test_paused_company_keeps_login_export_support_and_data(app):
    admin, owner, cid, key = _setup(app, "Paused Keeps Co", "boss@pkeeps.example", monthly_message_limit=1, enforcement="pause", grace_days=0)
    admin.post("/api/documents/text", json={"title": "kept", "text": "We open at 9 AM daily."})
    _, send = _visitor(app, key)
    for _ in range(3):
        send()
    assert send()["outcome"] == "paused"
    assert admin.get("/api/company").status_code == 200 and admin.get("/api/usage").status_code == 200
    assert admin.post("/api/chat", json={"message": "hello"}).json()["outcome"] == "greeting"      # staff can still test in the dashboard
    ex = admin.get("/api/company/export")
    assert ex.status_code == 200 and "We open at 9 AM" in ex.text
    assert admin.post("/api/support/grant", json={"hours": 1}).status_code == 200
    assert owner.get(f"/api/owner/support/{cid}/documents").status_code == 200
    assert [d["title"] for d in admin.get("/api/documents").json()] == ["kept"]                    # data untouched
    phrase = admin.get("/api/company/delete-data/phrase").json()["phrase"]
    assert admin.post("/api/company/delete-data", json={"confirm": phrase}).status_code == 200     # can still delete its data


def test_grace_period_holds_then_pause_starts(app, db):
    admin, _, cid, key = _setup(app, "Grace Co", "boss@grace.example", monthly_message_limit=1, enforcement="pause", grace_days=3)
    _, send = _visitor(app, key)
    assert [send()["outcome"] for _ in range(5)] == ["greeting"] * 5       # over the limit, but inside the grace period
    st = _status(admin)
    assert st["level"] == "over" and st["paused"] is False and "will pause on" in st["message"] and st["pause_starts"]
    db.execute(text("UPDATE companies SET limit_exceeded_at=:t WHERE id=:c"), {"t": utcnow() - timedelta(days=4), "c": cid})
    db.commit()
    assert send()["outcome"] == "paused" and _status(admin)["level"] == "paused"


def test_expired_plan_follows_the_same_rules(app):
    past = (utcnow() - timedelta(days=1)).isoformat()
    a, _, _, ka = _setup(app, "Expired Warn Co", "boss@expwarn.example", active_until=past)
    assert _visitor(app, ka)[1]()["outcome"] == "greeting" and _status(a)["level"] == "expired"            # warn-only: never blocks
    b, _, _, kb = _setup(app, "Expired Pause Co", "boss@exppause.example", active_until=past, enforcement="pause", grace_days=0)
    assert _visitor(app, kb)[1]()["outcome"] == "paused" and _status(b)["level"] == "paused" and "plan ended" in _status(b)["message"]
    c, _, _, kc = _setup(app, "Expired Grace Co", "boss@expgrace.example", active_until=past, enforcement="pause", grace_days=3)
    assert _visitor(app, kc)[1]()["outcome"] == "greeting" and _status(c)["level"] == "expired" and "will pause on" in _status(c)["message"]
    future = (utcnow() + timedelta(days=30)).isoformat()
    d, _, _, kd = _setup(app, "Future Plan Co", "boss@future.example", active_until=future, enforcement="pause", grace_days=0)
    assert _visitor(app, kd)[1]()["outcome"] == "greeting" and _status(d)["level"] == "ok"


def test_other_companies_are_never_affected(app, world):
    _, _, _, kp = _setup(app, "Paused Neighbour Co", "boss@neighbour.example", monthly_message_limit=1, enforcement="pause", grace_days=0)
    _, send_p = _visitor(app, kp)
    for _ in range(3):
        send_p()
    assert send_p()["outcome"] == "paused"
    _, _, _, kq = _setup(app, "Healthy Co", "boss@healthy.example", monthly_message_limit=1000, enforcement="pause", grace_days=0)
    assert _visitor(app, kq)[1]()["outcome"] == "greeting"
    dental_key = make_client(app, world["dental"]["admin"]).get("/api/company").json()["public_key"]
    assert _visitor(app, dental_key)[1]()["outcome"] == "greeting"


def test_raising_the_limit_or_a_new_month_resumes_chat(app, db):
    admin, owner, cid, key = _setup(app, "Resume Co", "boss@resume.example", monthly_message_limit=1, enforcement="pause", grace_days=0)
    _, send = _visitor(app, key)
    for _ in range(3):
        send()
    assert send()["outcome"] == "paused"
    owner.patch(f"/api/owner/companies/{cid}/plan", json={"monthly_message_limit": 100})
    assert send()["outcome"] == "greeting"                                   # upgrading resumes chat at once
    db.rollback()
    assert db.scalar(select(Company.limit_exceeded_at).where(Company.id == cid)) is None
    owner.patch(f"/api/owner/companies/{cid}/plan", json={"monthly_message_limit": 1})
    assert send()["outcome"] == "paused"
    db.execute(text("UPDATE usage_counters SET month='2020-01' WHERE company_id=:c"), {"c": cid})      # pretend it is a new month
    db.commit()
    assert send()["outcome"] == "greeting" and _status(admin)["level"] in ("ok", "warning")


def test_plan_settings_are_validated_and_owner_only(app, world):
    admin, owner, cid, _ = _setup(app, "Validate Co", "boss@validate.example")
    url = f"/api/owner/companies/{cid}/plan"
    for bad in ({"enforcement": "maybe"}, {"grace_days": -1}, {"grace_days": 61}, {"enforcement": None}, {"grace_days": None}, {"plan": None}):
        assert owner.patch(url, json=bad).status_code == 422, bad
    assert owner.patch(url, json={"enforcement": "pause", "grace_days": 7}).json()["enforcement"] == "pause"
    assert admin.patch(url, json={"enforcement": "warn"}).status_code == 403
    assert make_client(app, world["dental"]["staff"]).patch(url, json={"enforcement": "warn"}).status_code == 403
    assert make_client(app).patch(url, json={"enforcement": "warn"}).status_code == 401


def test_paused_messages_do_not_distort_the_advisor(app):
    admin, _, _, key = _setup(app, "Advisor Paused Co", "boss@advpaused.example", monthly_message_limit=1, enforcement="pause", grace_days=0)
    _, send = _visitor(app, key)
    for _ in range(3):
        send("What is the price?")
    for _ in range(4):
        send("What is the price?")
    assert admin.get("/api/suggestions").status_code == 200
    seg = admin.get("/api/personas").json()["visitor_segments"]
    assert all(s["count"] <= 3 for s in seg)                                  # only the 3 real conversations count


def test_plans_evaluate_edges(db):
    c = Company(name="x", public_key="pk_x", wrapped_key=b"x", monthly_message_limit=0, enforcement="warn", grace_days=0)
    st = plans.evaluate(db, c, used=0)
    assert st["percent"] == 100 and st["level"] == "warning"                  # a zero limit means "nothing included"
    c.monthly_message_limit = None
    assert plans.evaluate(db, c, used=10_000)["level"] == "ok"                # no limit set = unlimited


# =============== QR code for two-step setup ===============
def test_setup_returns_a_real_unique_qr_code(app):
    admin = new_company(app, "Qr Co", "boss@qr.example")
    a, b = make_client(app, new_user(admin, "a@qr.example")), make_client(app, new_user(admin, "b@qr.example"))
    ra, rb = a.post("/api/auth/2fa/setup").json(), b.post("/api/auth/2fa/setup").json()
    assert ra["qr_svg"].startswith("<svg") and "<path" in ra["qr_svg"]
    assert ra["secret"] != rb["secret"] and ra["qr_svg"] != rb["qr_svg"]        # unique per person
    again = a.post("/api/auth/2fa/setup").json()
    assert again["secret"] != ra["secret"] and again["qr_svg"] != ra["qr_svg"]  # starting again gives a new code
    assert ra["secret"] not in ra["qr_svg"] and "href" not in ra["qr_svg"] and "<image" not in ra["qr_svg"]    # drawn locally, nothing external
    assert ra["qr_svg"] == totp.qr_svg(ra["otpauth_uri"])                          # the picture encodes exactly the setup link
    assert "a%40qr.example" in ra["otpauth_uri"] or "a@qr.example" in ra["otpauth_uri"]


def test_qr_needs_login_and_is_not_offered_once_two_step_is_on(app):
    assert make_client(app).post("/api/auth/2fa/setup").status_code == 401
    admin = new_company(app, "Qr Once Co", "boss@qronce.example")
    me = make_client(app, new_user(admin, "u@qronce.example"))
    r = me.post("/api/auth/2fa/setup").json()
    assert me.post("/api/auth/2fa/enable", json={"code": pyotp.TOTP(r["secret"]).now()}).status_code == 200
    assert me.post("/api/auth/2fa/setup").status_code == 400                        # the QR code is never shown again


def test_qr_scans_back_to_the_setup_link():
    zxingcpp = pytest.importorskip("zxingcpp")
    pil = pytest.importorskip("PIL.Image")
    uri = totp.uri(totp.new_secret(), "scan@test.example")
    buf = io.BytesIO()
    segno.make(uri, error="m").save(buf, kind="png", scale=8, border=4, dark="#000000", light="#ffffff")
    buf.seek(0)
    assert zxingcpp.read_barcodes(pil.open(buf))[0].text == uri


# =============== restore drill ===============
@pytest.fixture()
def fresh_backup(tmp_path):
    return backup.backup(tmp_path)


def test_drill_passes_on_a_good_backup_and_leaves_live_data_alone(db, fresh_backup):
    before = db.scalar(select(func.count()).select_from(Company))
    r = drill.run_drill(fresh_backup)
    assert r["ok"] is True, r
    names = [c["name"] for c in r["checks"]]
    assert "checksum matches" in names and "all tables present" in names and any(n.startswith("decrypt data of") for n in names)
    db.rollback()
    assert db.scalar(select(func.count()).select_from(Company)) == before


def test_drill_picks_the_newest_backup_by_default(tmp_path):
    old = backup.backup(tmp_path)
    time.sleep(1.1)
    new = backup.backup(tmp_path)
    assert drill.newest_backup(tmp_path) == new != old
    assert drill.run_drill(backups_dir=str(tmp_path))["backup"] == str(new)


def test_drill_catches_a_master_key_that_does_not_match(tmp_path, fresh_backup, monkeypatch):
    other = tmp_path / "other.key"
    write_key_file(other)
    monkeypatch.setattr(get_settings(), "key_file", str(other))
    r = drill.run_drill(fresh_backup)
    bad = [c for c in r["checks"] if not c["ok"]]
    assert r["ok"] is False and bad and "does NOT match" in bad[0]["detail"]


def test_drill_catches_damaged_missing_and_unreadable_backups(tmp_path, fresh_backup):
    damaged = tmp_path / ("frontdesk-20200101-000000" + fresh_backup.suffix)
    damaged.write_bytes(fresh_backup.read_bytes() + b"x")
    (tmp_path / (damaged.name + ".sha256")).write_text((tmp_path / (fresh_backup.name + ".sha256")).read_text())
    r = drill.run_drill(damaged)
    assert r["ok"] is False and [c["name"] for c in r["checks"] if not c["ok"]] == ["checksum matches"]       # stops early, no crash
    nosum = tmp_path / ("frontdesk-20200102-000000" + fresh_backup.suffix)
    nosum.write_bytes(fresh_backup.read_bytes())
    assert drill.run_drill(nosum)["ok"] is False
    junk = tmp_path / ("frontdesk-20200103-000000" + fresh_backup.suffix)
    junk.write_bytes(b"this is not a database")
    (tmp_path / (junk.name + ".sha256")).write_text(backup._sha(junk) + "\n")
    r = drill.run_drill(junk)
    assert r["ok"] is False and any(not c["ok"] for c in r["checks"])                                          # a clear FAIL, not an exception
    empty = tmp_path / "nothing"
    empty.mkdir()
    r = drill.run_drill(backups_dir=str(empty))
    assert r["ok"] is False and "No backup yet" in r["checks"][0]["detail"]


def test_drill_cleans_up_its_scratch_copy(fresh_backup, db):
    before = set(Path(tempfile.gettempdir()).glob("fd_drill_*"))
    drill.run_drill(fresh_backup)
    assert set(Path(tempfile.gettempdir()).glob("fd_drill_*")) == before
    if db.get_bind().dialect.name == "postgresql":
        assert db.scalar(text("SELECT COUNT(*) FROM pg_database WHERE datname LIKE 'frontdesk_drill_%'")) == 0


def test_drill_cli_exit_codes(tmp_path, fresh_backup):
    ok = CliRunner().invoke(cli, ["restore-drill", "--file", str(fresh_backup)])
    assert ok.exit_code == 0 and "Restore drill passed." in ok.output and "OK   checksum matches" in ok.output
    bad = tmp_path / ("frontdesk-20200105-000000" + fresh_backup.suffix)
    shutil.copyfile(fresh_backup, bad)                                       # no checksum file beside it
    out = CliRunner().invoke(cli, ["restore-drill", "--file", str(bad)])
    assert out.exit_code == 1 and "FAILED" in out.output and "FAIL" in out.output


def test_weekly_drill_job_reports_failures_to_the_owner(app, monkeypatch):
    def events():
        h = make_client(app, OWNER).get("/api/owner/health").json()["recent_errors"]
        return [e for e in h if e["route"] == "scheduler:restore-drill"]

    def boom(*a, **k):
        raise RuntimeError("disk")
    monkeypatch.setattr(drill, "run_drill", lambda *a, **k: {"ok": True, "checks": [], "backup": "x"})
    reports._drill_job()
    assert events() == []
    monkeypatch.setattr(drill, "run_drill", lambda *a, **k: {"ok": False, "checks": [], "backup": "x"})
    reports._drill_job()
    assert events()[0]["error_type"] == "DrillFailed"
    monkeypatch.setattr(drill, "run_drill", boom)
    reports._drill_job()
    assert any(e["error_type"] == "RuntimeError" for e in events())
