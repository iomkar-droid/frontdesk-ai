import json
import threading
from email import message_from_bytes

import pytest
from aiosmtpd.controller import Controller
from conftest import make_client
from sqlalchemy import inspect
from typer.testing import CliRunner

from frontdesk import __version__, backup, reports
from frontdesk.cli import app as cli
from frontdesk.db.base import Base, get_engine, new_session
from frontdesk.db.models import Company


class Inbox:
    def __init__(self):
        self.msgs = []

    async def handle_DATA(self, server, session, envelope):
        self.msgs.append(message_from_bytes(envelope.content))
        return "250 OK"


@pytest.fixture()
def smtp_server():
    import socket
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    box = Inbox()
    ctl = Controller(box, hostname="127.0.0.1", port=port)
    ctl.start()
    yield box, port
    ctl.stop()


def test_send_email_over_smtp(smtp_server):
    box, port = smtp_server
    reports.send_email({"host": "127.0.0.1", "port": port, "security": "none", "from": "bot@x.example"}, "owner@x.example", "Hello", "<p>Body <b>here</b></p>")
    m = box.msgs[0]
    assert m["Subject"] == "Hello" and m["To"] == "owner@x.example" and "<b>here</b>" in m.get_payload()[1].get_payload(decode=True).decode()


def test_company_email_settings_report_in_smtp_mode(app, world, smtp_server):
    box, port = smtp_server
    c = make_client(app, world["logistics"]["admin"])
    r = c.put("/api/company/settings", json={"email_mode": "smtp", "report_email": "boss@swift.example",
                                              "smtp": {"host": "127.0.0.1", "port": port, "user": "", "password": "S3cretPw!", "security": "none"}})
    assert r.status_code == 200 and "S3cretPw!" not in r.text and "S3cretPw!" not in c.get("/api/company").text      # password never sent back
    assert c.post("/api/company/email-test").status_code == 200
    assert c.post("/api/reports/run").status_code == 200
    assert len(box.msgs) == 2 and "SwiftHaul" in box.msgs[1]["Subject"] and box.msgs[1]["To"] == "boss@swift.example"
    c.put("/api/company/settings", json={"smtp": {"host": "127.0.0.1", "port": port, "password": "********", "security": "none"}})     # masked echo keeps the saved password
    from frontdesk.company import get_company_settings
    s = new_session()
    assert get_company_settings(s.get(Company, world["logistics"]["id"]))["smtp"]["password"] == "S3cretPw!"
    s.close()
    c.put("/api/company/settings", json={"email_mode": "preview"})


def test_smtp_failure_gives_clear_error_not_a_crash(app, world):
    c = make_client(app, world["dental"]["admin"])
    c.put("/api/company/settings", json={"smtp": {"host": "127.0.0.1", "port": 1, "security": "none"}})
    r = c.post("/api/company/email-test")
    assert r.status_code == 400 and "Could not send" in r.json()["detail"]
    c.put("/api/company/settings", json={"email_mode": "smtp"})
    assert c.post("/api/reports/run").status_code in (400, 500)
    c.put("/api/company/settings", json={"email_mode": "preview"})


def test_audit_log_records_actions_without_content(app, world, db):
    c = make_client(app, world["dental"]["admin"])
    c.post("/api/documents/text", json={"title": "Audit doc", "text": "Top secret sentence about pricing"})
    c.post("/api/auth/login", json={"email": world["dental"]["admin"], "password": "bad-Password1"})
    rows = c.get("/api/audit").json()
    actions = {(r["action"], r["outcome"]) for r in rows}
    assert {("login", "ok"), ("document.add_text", "ok"), ("login", "failed")} <= actions
    assert "Top secret sentence" not in json.dumps(rows)
    assert all(r["actor"] for r in rows if r["action"] == "document.add_text")
    other = make_client(app, world["software"]["admin"]).get("/api/audit").json()
    assert not any(r["target"] == "Audit doc" for r in other)


def test_unhandled_errors_are_counted_for_owner_without_details(app, world):
    from fastapi import Depends

    from frontdesk.api.deps import company_user

    @app.get("/api/_boom")
    def boom(u=Depends(company_user)):
        raise RuntimeError("secret detail that must not leak")
    c = make_client(app, world["dental"]["admin"])
    r = c.get("/api/_boom")
    assert r.status_code == 500 and "secret detail" not in r.text
    health = make_client(app, "owner@platform.example").get("/api/owner/health").json()
    assert any(e["error_type"] == "RuntimeError" and e["route"] == "/api/_boom" for e in health["recent_errors"])
    assert "secret detail" not in json.dumps(health)
    row = next(x for x in health["companies"] if x["id"] == world["dental"]["id"])
    assert row["errors_24h"] >= 1 and health["version"] == __version__


def test_owner_can_create_company_and_it_logs_in(app, world):
    o = make_client(app, "owner@platform.example")
    r = o.post("/api/owner/companies", json={"name": "New Co", "country": "India", "admin_email": "boss@newco.example", "admin_password": "Boss-Password-1"})
    assert r.status_code == 200
    assert o.post("/api/owner/companies", json={"name": "Dup", "admin_email": "boss@newco.example", "admin_password": "Boss-Password-1"}).status_code == 400
    assert o.post("/api/owner/companies", json={"name": "Weak", "admin_email": "w@newco.example", "admin_password": "weak"}).status_code == 400
    c = TestClientLogin(app, "boss@newco.example", "Boss-Password-1")
    assert c.get("/api/company").json()["name"] == "New Co"
    assert any(a["action"] == "company.create" for a in o.get("/api/owner/audit").json())


def TestClientLogin(app, email, pw):
    from fastapi.testclient import TestClient
    c = TestClient(app, raise_server_exceptions=False)
    assert c.post("/api/auth/login", json={"email": email, "password": pw}).status_code == 200
    return c


def test_backup_and_restore_round_trip(app, world, tmp_path):
    from frontdesk import agent
    c = make_client(app, world["dental"]["admin"])
    c.post("/api/documents/text", json={"title": "Before backup", "text": "Our refund window is 30 days."})
    path = backup.backup(tmp_path)
    assert (tmp_path / (path.name + ".sha256")).exists()
    c.post("/api/documents/text", json={"title": "After backup", "text": "Temporary note."})
    assert any(d["title"] == "After backup" for d in c.get("/api/documents").json())
    bad = tmp_path / "copy.bak"
    bad.write_bytes(path.read_bytes() + b"x")
    (tmp_path / "copy.bak.sha256").write_text((tmp_path / (path.name + ".sha256")).read_text())
    with pytest.raises(RuntimeError):
        backup.restore(bad)                                         # damaged backup is refused
    backup.restore(path)
    titles = [d["title"] for d in make_client(app, world["dental"]["admin"]).get("/api/documents").json()]
    assert "Before backup" in titles and "After backup" not in titles
    s = new_session()
    comp = s.get(Company, world["dental"]["id"])
    assert "30 days" in agent.chat(s, comp, "What is the refund window?")["reply"]                # restored data decrypts with the same key file
    s.close()


def test_migration_matches_models():
    insp = inspect(get_engine())
    assert set(Base.metadata.tables) <= set(insp.get_table_names())
    cols = {c["name"] for c in insp.get_columns("users")}
    assert {"password_hash", "failed_attempts", "locked_until", "token_version"} <= cols


def test_scheduler_runs_due_companies_once(db):
    from frontdesk import accounts
    from frontdesk.company import save_company_settings
    c = accounts.create_company(db, "Scheduled Co")
    save_company_settings(c, {"schedule": "daily", "email_mode": "preview"})
    db.commit()
    assert c.id in reports.run_due()
    assert c.id not in reports.run_due()                            # just ran, so not due again


def test_cli_version_check_and_keygen_refuses_overwrite():
    r = CliRunner()
    assert __version__ in r.invoke(cli, ["version"]).output
    assert r.invoke(cli, ["check"]).exit_code == 0
    out = r.invoke(cli, ["keygen"])
    assert out.exit_code == 1 and "Already exists" in out.output


def test_production_refuses_sqlite_and_http_cookies():
    from frontdesk.settings import Settings
    with pytest.raises(RuntimeError):
        Settings(env="production", database_url="sqlite:///x.db", cookie_secure=True).validate_for_run()
    with pytest.raises(RuntimeError):
        Settings(env="production", database_url="postgresql+psycopg://u:p@h/d", cookie_secure=False).validate_for_run()


def test_conversation_logs_visible_to_owning_company_only(app, world):
    a = make_client(app, world["dental"]["admin"])
    a.post("/api/chat", json={"message": "Visible only to dental"})
    assert "Visible only to dental" in a.get("/api/logs").text
    assert "Visible only to dental" not in make_client(app, world["software"]["admin"]).get("/api/logs").text
    assert threading.active_count() > 0
