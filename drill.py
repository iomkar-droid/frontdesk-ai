"""Restore drill: restores the newest backup into a SCRATCH database (never the live one) and checks it can really be used.

The most important check: the current master key file can decrypt data inside the restored backup. A backup that
restores but cannot be decrypted is useless, and this finds that out before a real emergency.
"""
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import create_engine, inspect, text

from frontdesk import backup
from frontdesk.db import models  # noqa: F401  (registers the tables)
from frontdesk.db.base import Base
from frontdesk.security.vault import FileKeyProvider
from frontdesk.settings import ROOT, get_settings


def newest_backup(out_dir: str | Path = "backups") -> Path | None:
    d = Path(out_dir)
    d = d if d.is_absolute() else ROOT / d
    found = sorted(p for p in d.glob("frontdesk-*") if not p.name.endswith(".sha256")) if d.exists() else []
    return found[-1] if found else None


def _checks_on(engine, add) -> None:
    insp = inspect(engine)
    names = set(insp.get_table_names())
    missing = sorted(set(Base.metadata.tables) - names)
    add("all tables present", not missing, ("missing: " + ", ".join(missing)) if missing else f"{len(names)} tables")
    with engine.connect() as c:
        if engine.dialect.name == "sqlite":
            res = c.execute(text("PRAGMA integrity_check")).scalar()
            add("database file is intact", res == "ok", str(res))
        order = [r.revision for r in ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).walk_revisions()]   # newest first
        ver = c.execute(text("SELECT version_num FROM alembic_version")).scalar() if "alembic_version" in names else None
        if ver in order:
            note = "up to date" if ver == order[0] else f"older ({ver}); run frontdesk update after a real restore"
            add("schema version known", True, note)
        else:
            add("schema version known", False, f"{ver!r} is not one this version knows")
        counts = {t: c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar() for t in ("companies", "users", "documents", "chunks", "messages") if t in names}
        add("data present", True, ", ".join(f"{k} {v}" for k, v in counts.items()))
        rows = c.execute(text("SELECT c.name, c.wrapped_key, (SELECT text_enc FROM chunks k WHERE k.company_id=c.id ORDER BY k.id LIMIT 1) "
                              "FROM companies c ORDER BY c.id")).all()
    try:
        provider = FileKeyProvider(get_settings().path(get_settings().key_file))
    except Exception as e:
        add("master key file readable", False, str(e)[:120])
        return
    tested = 0
    for name, wrapped, chunk in rows:
        if chunk is None:
            continue
        tested += 1
        try:
            Fernet(provider.unwrap(wrapped)).decrypt(chunk)
            add(f"decrypt data of '{name}'", True, "the current master key opens this backup")
        except InvalidToken:
            add(f"decrypt data of '{name}'", False, "the master key file does NOT match this backup")
        if tested >= 3:
            break
    if not tested:
        add("decrypt test", True, "this backup has no encrypted documents to test")


def run_drill(file: str | Path | None = None, backups_dir: str = "backups") -> dict:
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> bool:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    def done(path) -> dict:
        return {"backup": str(path) if path else "", "ok": all(c["ok"] for c in checks), "checks": checks}

    path = Path(file) if file else newest_backup(backups_dir)
    if path is None or not path.exists():
        add("backup file found", False, "No backup yet. Run: frontdesk backup")
        return done(path)
    add("backup file found", True, path.name)
    sumfile = path.parent / (path.name + ".sha256")
    if not sumfile.exists():
        add("checksum file present", False, "no .sha256 file next to the backup")
        return done(path)
    if sumfile.read_text().strip() != backup._sha(path):
        add("checksum matches", False, "the file changed or is damaged since it was written")
        return done(path)
    add("checksum matches", True, "the file is unchanged since it was written")

    url, scratch_dir, scratch_db, admin = backup._url(), None, None, None
    try:
        if url.get_backend_name() == "sqlite":
            scratch_dir = Path(tempfile.mkdtemp(prefix="fd_drill_"))
            shutil.copyfile(path, scratch_dir / "drill.sqlite")
            engine = create_engine(f"sqlite:///{scratch_dir / 'drill.sqlite'}")
            add("restored into a scratch copy", True, "the live database was not touched")
        else:
            scratch_db = "frontdesk_drill_" + secrets.token_hex(4)
            admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
            with admin.connect() as c:
                c.execute(text(f'CREATE DATABASE "{scratch_db}"'))
            args, env = backup._pg_args(url.set(database=scratch_db))
            try:
                subprocess.run([backup._pg_tool("pg_restore"), "--no-owner", *args, str(path)], check=True, env=env, capture_output=True)
            except subprocess.CalledProcessError as e:
                add("restored into a scratch database", False, (e.stderr or b"").decode(errors="ignore")[:160])
                return done(path)
            engine = create_engine(url.set(database=scratch_db))
            add("restored into a scratch database", True, "the live database was not touched")
        try:
            _checks_on(engine, add)
        except Exception as e:                                           # a damaged backup must give a clear FAIL, never a crash
            add("backup can be read", False, f"{type(e).__name__}: {str(e)[:140]}")
        finally:
            engine.dispose()
    except Exception as e:
        add("scratch restore", False, f"{type(e).__name__}: {str(e)[:140]}")
    finally:
        if scratch_dir:
            shutil.rmtree(scratch_dir, ignore_errors=True)
        if admin is not None:
            if scratch_db:
                with admin.connect() as c:
                    c.execute(text(f'DROP DATABASE IF EXISTS "{scratch_db}" WITH (FORCE)'))
            admin.dispose()
    return done(path)
