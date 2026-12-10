"""Database backup and restore (Postgres via pg_dump/pg_restore, SQLite via its backup API).

IMPORTANT: a backup holds data that is encrypted with company keys, and those keys are wrapped by the MASTER KEY FILE.
The master key file is NOT inside the backup. Store it separately and safely. Without it, a restored database is unreadable.
"""
import hashlib
import os
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.engine import URL, make_url

from frontdesk.db.base import reset_engine
from frontdesk.settings import ROOT, get_settings


def _url() -> URL:
    return make_url(get_settings().database_url)


def _sqlite_path(url: URL) -> Path:
    p = Path(url.database)
    return p if p.is_absolute() else ROOT / p


def _pg_args(url: URL) -> tuple[list[str], dict]:
    host = url.host or url.query.get("host", "")
    args = (["-h", host] if host else []) + (["-p", str(url.port)] if url.port else []) + (["-U", url.username] if url.username else []) + ["-d", url.database]
    return args, {**os.environ, **({"PGPASSWORD": url.password} if url.password else {})}


def _pg_tool(name: str) -> str:
    found = shutil.which(name)
    if not found and os.environ.get("FRONTDESK_PG_BIN"):
        cand = Path(os.environ["FRONTDESK_PG_BIN"]) / name
        found = str(cand) if cand.exists() else None
    if not found:
        raise RuntimeError(f"{name} not found. Install PostgreSQL client tools (e.g. 'brew install libpq') or set FRONTDESK_PG_BIN.")
    return found


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def backup(out_dir: Path | str = "backups") -> Path:
    url, out = _url(), Path(out_dir)
    out = out if out.is_absolute() else ROOT / out
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if url.get_backend_name() == "sqlite":
        dest = out / f"frontdesk-{stamp}.sqlite"
        src, dst = sqlite3.connect(_sqlite_path(url)), sqlite3.connect(dest)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
    else:
        dest = out / f"frontdesk-{stamp}.pgdump"
        args, env = _pg_args(url)
        subprocess.run([_pg_tool("pg_dump"), "-Fc", "-f", str(dest), *args], check=True, env=env, capture_output=True)
    (dest.parent / (dest.name + ".sha256")).write_text(_sha(dest) + "\n")
    os.chmod(dest, 0o600)
    return dest


def prune(out_dir: Path | str, keep: int) -> int:
    """Keeps the newest `keep` backups, deletes older ones (and their checksum files). Returns how many were removed."""
    out = Path(out_dir)
    out = out if out.is_absolute() else ROOT / out
    dumps = sorted(p for p in out.glob("frontdesk-*") if not p.name.endswith(".sha256"))
    old = dumps[:-keep] if keep > 0 else []
    for p in old:
        p.unlink(missing_ok=True)
        (p.parent / (p.name + ".sha256")).unlink(missing_ok=True)
    return len(old)


def run_scheduled() -> Path:
    """Used by the in-app scheduler: back up, then keep only the newest few."""
    conf = get_settings().yaml.get("backup", {})
    path = backup(conf.get("dir", "backups"))
    prune(conf.get("dir", "backups"), int(conf.get("keep", 14)))
    return path


def restore(path: Path | str) -> None:
    path, url = Path(path), _url()
    sumfile = path.parent / (path.name + ".sha256")
    if sumfile.exists() and sumfile.read_text().strip() != _sha(path):
        raise RuntimeError("Backup file is damaged (checksum does not match). Refusing to restore.")
    reset_engine()
    if url.get_backend_name() == "sqlite":
        shutil.copyfile(path, _sqlite_path(url))
    else:
        args, env = _pg_args(url)
        subprocess.run([_pg_tool("pg_restore"), "--clean", "--if-exists", "--no-owner", *args, str(path)], check=True, env=env, capture_output=True)
