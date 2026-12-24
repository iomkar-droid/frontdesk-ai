import os
import tempfile
from pathlib import Path

_tmp = Path(tempfile.mkdtemp())
os.environ.update(
    FRONTDESK_DATABASE_URL=os.environ.get("TEST_DATABASE_URL", f"sqlite:///{_tmp}/test.db"),
    FRONTDESK_KEY_FILE=str(_tmp / "master.key"), FRONTDESK_JWT_SECRET_FILE=str(_tmp / "jwt.secret"),
    FRONTDESK_SCHEDULER="false", FRONTDESK_ENV="dev", FRONTDESK_PUBLIC_RATE_PER_MIN="1000",
)
try:                                    # use the Postgres tools bundled with pgserver when present (for backup tests)
    import pgserver
    os.environ.setdefault("FRONTDESK_PG_BIN", str(Path(pgserver.__file__).parent / "pginstall" / "bin"))
except ImportError:
    pass

import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from frontdesk import accounts, ai, samples  # noqa: E402
from frontdesk.db import models  # noqa: E402,F401
from frontdesk.db.base import Base, get_engine, new_session, reset_engine  # noqa: E402
from frontdesk.security import tokens, vault  # noqa: E402
from frontdesk.security.vault import write_key_file  # noqa: E402
from frontdesk.settings import ROOT  # noqa: E402

PW = "Test-Password-123"


class FixedDialer:
    """Scripted pick-up results; records the order numbers were dialled."""
    def __init__(self, results):
        self.results, self.called = list(results), []

    def dial(self, number, timeout):
        self.called.append(number)
        return self.results.pop(0) if self.results else False


@pytest.fixture(scope="session", autouse=True)
def _setup():
    write_key_file(_tmp / "master.key")
    tokens.write_jwt_secret(_tmp / "jwt.secret")
    reset_engine()
    eng = get_engine()
    Base.metadata.drop_all(eng)
    with eng.begin() as c:
        c.execute(text("DROP TABLE IF EXISTS alembic_version"))
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")           # tests run on the real migration
    ai.set_embedder(ai.HashEmbedder())
    ai.set_llm(ai.MockLLM())
    vault.reset_vault()
    yield


@pytest.fixture(scope="session", autouse=True)
def world(_setup):
    """3 sample companies (each with an admin) and a platform owner."""
    s = new_session()
    info = samples.load_samples(s)
    out = {}
    for name, key in (("BrightSmile Dental Clinic", "dental"), ("CloudDesk Software", "software"), ("SwiftHaul Logistics", "logistics")):
        c = info[name]["company"]
        accounts.create_user(s, f"staff@{key}.example", PW, "staff", c.id)
        u = s.execute(text("SELECT email FROM users WHERE company_id=:c AND role='admin'"), {"c": c.id}).scalar()
        s.execute(text("UPDATE users SET password_hash=:h WHERE email=:e"), {"h": accounts.hash_password(PW), "e": u})
        out[key] = {"id": c.id, "name": name, "admin": u, "staff": f"staff@{key}.example", "public_key": c.public_key}
    accounts.create_user(s, "owner@platform.example", PW, "owner")
    s.commit()
    s.close()
    return out


@pytest.fixture()
def db():
    s = new_session()
    yield s
    s.rollback()
    s.close()


@pytest.fixture(scope="session")
def app():
    from frontdesk.main import create_app
    return create_app()


def make_client(app, email=None):
    c = TestClient(app, raise_server_exceptions=False)
    if email:
        r = c.post("/api/auth/login", json={"email": email, "password": PW})
        assert r.status_code == 200, r.text
    return c


@pytest.fixture()
def client(app):
    return lambda email=None: make_client(app, email)


def new_company(app, name, email):
    owner = make_client(app, "owner@platform.example")
    assert owner.post("/api/owner/companies", json={"name": name, "country": "India", "admin_email": email, "admin_password": PW}).status_code == 200
    return make_client(app, email)


def new_user(admin, email, role="staff"):
    assert admin.post("/api/users", json={"email": email, "password": PW, "role": role}).status_code == 200
    return email
