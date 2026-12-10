"""Engine and session handling (SQLAlchemy 2.0). Works on Postgres and SQLite."""
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from frontdesk.settings import ROOT, get_settings

_engine: Engine | None = None
_factory: sessionmaker | None = None


class Base(DeclarativeBase):
    pass


def get_engine() -> Engine:
    global _engine, _factory
    if _engine is None:
        url = make_url(get_settings().database_url)
        kw = {}
        if url.get_backend_name() == "sqlite":
            db = url.database
            if db and not db.startswith("/"):
                url = url.set(database=str(ROOT / db))
            (ROOT / "data").mkdir(exist_ok=True)
            kw["connect_args"] = {"check_same_thread": False}
        else:
            kw["pool_pre_ping"] = True
        _engine = create_engine(url, **kw)
        if url.get_backend_name() == "sqlite":
            @event.listens_for(_engine, "connect")
            def _fk(dbapi, _):
                dbapi.execute("PRAGMA foreign_keys=ON")
        _factory = sessionmaker(_engine, expire_on_commit=False)
    return _engine


def reset_engine() -> None:
    """Used by tests and the CLI after settings change."""
    global _engine, _factory
    if _engine is not None:
        _engine.dispose()
    _engine = _factory = None
    get_settings.cache_clear()


def new_session() -> Session:
    get_engine()
    return _factory()


@contextmanager
def session_scope() -> Iterator[Session]:
    s = new_session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
