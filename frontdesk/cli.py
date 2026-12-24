"""Command line tools. Run: frontdesk --help"""
from pathlib import Path

import typer
from sqlalchemy import inspect, select, text

from frontdesk import __version__

app = typer.Typer(help="FrontDesk AI admin tools", no_args_is_help=True)


def _settings():
    from frontdesk.settings import get_settings
    return get_settings()


@app.command()
def version():
    """Show app version, database type and schema revision."""
    from frontdesk.db.base import get_engine
    st, eng = _settings(), None
    typer.echo(f"frontdesk {__version__}")
    try:
        eng = get_engine()
        with eng.connect() as c:
            rev = c.execute(text("SELECT version_num FROM alembic_version")).scalar() if inspect(eng).has_table("alembic_version") else "not initialised"
        typer.echo(f"database: {eng.dialect.name}   schema: {rev}")
    except Exception as e:
        typer.echo(f"database: unreachable ({type(e).__name__})")
    typer.echo(f"env: {st.env}")


@app.command()
def keygen():
    """Create the master encryption key and the login-signing secret (once). Back these up SEPARATELY from database backups."""
    from frontdesk.security.tokens import write_jwt_secret
    from frontdesk.security.vault import write_key_file
    st = _settings()
    try:
        write_key_file(st.path(st.key_file))
        write_jwt_secret(st.path(st.jwt_secret_file))
    except FileExistsError as e:
        typer.echo(f"Already exists, nothing changed: {e}")
        raise typer.Exit(1) from e
    typer.echo(f"Created {st.path(st.key_file)} and {st.path(st.jwt_secret_file)}.\nBack up the key file somewhere safe. Without it, stored data cannot be read.")


@app.command("init-db")
def init_db():
    """Create or upgrade the database tables (Alembic migrations)."""
    from alembic import command
    from alembic.config import Config

    from frontdesk.settings import ROOT
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
    typer.echo("Database is up to date.")


@app.command("create-owner")
def create_owner(email: str, password: str = typer.Option(..., prompt=True, hide_input=True, confirmation_prompt=True)):
    """Create the platform owner login (you). Owners see health only, never company data."""
    from frontdesk import accounts
    from frontdesk.db.base import session_scope
    with session_scope() as s:
        accounts.create_user(s, email, password, "owner")
    typer.echo("Owner created.")


@app.command("create-company")
def create_company(name: str, admin_email: str, country: str = "India", password: str = typer.Option(..., prompt=True, hide_input=True, confirmation_prompt=True)):
    """Create a company and its first admin login."""
    from frontdesk import accounts
    from frontdesk.db.base import session_scope
    with session_scope() as s:
        c = accounts.create_company(s, name, country)
        accounts.create_user(s, admin_email, password, "admin", c.id)
        typer.echo(f"Created {c.name}. Public chat link key: {c.public_key}")


@app.command("seed-samples")
def seed_samples():
    """Load the 3 FAKE sample companies (dev only) and print their logins."""
    from frontdesk import samples
    from frontdesk.db.base import session_scope
    with session_scope() as s:
        for name, info in samples.load_samples(s).items():
            typer.echo(f"{name}: {info['email']}  password: {info['password'] or '(already existed)'}")


@app.command()
def backup(out: str = "backups", keep: int = typer.Option(0, help="Keep only the newest N backups (0 = keep all)")):
    """Back up the database. The key file is NOT included: back it up separately."""
    from frontdesk import backup as b
    typer.echo(f"Backup written: {b.backup(out)}")
    if keep:
        typer.echo(f"Removed {b.prune(out, keep)} old backup(s).")


@app.command("restore-drill")
def restore_drill(file: Path | None = typer.Option(None, "--file", help="Backup file to test (default: the newest in backups/)")):
    """Practise a restore: opens the newest backup in a SCRATCH database and checks the master key can decrypt it. Live data is never touched."""
    from frontdesk import drill
    r = drill.run_drill(file)
    typer.echo(f"Backup: {r['backup'] or '(none)'}")
    for c in r["checks"]:
        typer.echo(f"{'OK  ' if c['ok'] else 'FAIL'} {c['name']}  {c['detail']}")
    typer.echo("Restore drill passed." if r["ok"] else "Restore drill FAILED. Do not rely on this backup until it is fixed.")
    raise typer.Exit(0 if r["ok"] else 1)


@app.command()
def restore(file: Path, yes: bool = typer.Option(False, "--yes", help="Skip the confirmation")):
    """Restore the database from a backup file (replaces current data)."""
    from frontdesk import backup as b
    if not yes:
        typer.confirm("This replaces the current database. Continue?", abort=True)
    b.restore(file)
    typer.echo("Restored. Run: frontdesk check")


@app.command()
def reindex(company_id: int | None = typer.Option(None, "--company-id", help="Only this company (default: all)")):
    """Rebuild every search index with the CURRENT search model. Run after changing the search model (or once after upgrading to 0.5.0)."""
    from sqlalchemy import select

    from frontdesk import store
    from frontdesk.ai import get_embedder
    from frontdesk.db.base import session_scope
    from frontdesk.db.models import Company
    typer.echo(f"Search model: {get_embedder().id}")
    with session_scope() as s:
        q = select(Company).order_by(Company.id)
        for c in s.scalars(q.where(Company.id == company_id) if company_id else q):
            typer.echo(f"  {c.name}: {store.reindex(s, c.id)} chunks rebuilt")
    typer.echo("Done.")


@app.command("rotate-key")
def rotate_key():
    """Add a new master key and re-wrap every company key with it. Old keys stay in the file so old backups still open."""
    from frontdesk.db.base import session_scope
    from frontdesk.db.models import Company
    from frontdesk.security.vault import FileKeyProvider, get_vault, reset_vault, write_key_file
    st = _settings()
    write_key_file(st.path(st.key_file), add=True)
    reset_vault()
    prov = FileKeyProvider(st.path(st.key_file))
    with session_scope() as s:
        n = 0
        for c in s.scalars(select(Company)):
            c.wrapped_key = prov.rewrap(c.wrapped_key)
            n += 1
    get_vault().forget()
    typer.echo(f"New master key added. {n} company keys re-wrapped.")


@app.command()
def check():
    """Health check: database, schema, keys, login secret."""
    from frontdesk.db.base import get_engine
    from frontdesk.security.tokens import _secret
    from frontdesk.security.vault import FileKeyProvider
    st, ok = _settings(), True

    def line(name, good, note=""):
        nonlocal ok
        ok &= good
        typer.echo(f"{'OK  ' if good else 'FAIL'} {name} {note}")
    try:
        with get_engine().connect() as c:
            c.execute(text("SELECT 1"))
            has = inspect(get_engine()).has_table("alembic_version")
            rev = c.execute(text("SELECT version_num FROM alembic_version")).scalar() if has else None
        line("database reachable", True)
        line("schema initialised", rev is not None, f"({rev})" if rev else "(run: frontdesk init-db)")
    except Exception as e:
        line("database reachable", False, type(e).__name__)
    try:
        FileKeyProvider(st.path(st.key_file))
        line("master key file", True)
    except Exception as e:
        line("master key file", False, f"({e})")
    try:
        _secret()
        line("login secret", True)
    except Exception as e:
        line("login secret", False, f"({e})")
    raise typer.Exit(0 if ok else 1)


@app.command()
def update():
    """Simple update step: back up, migrate the database, check. (Install new code first: git pull && pip install -e .)"""
    from frontdesk import backup as b
    typer.echo(f"Backup written: {b.backup('backups')}")      # not calling the backup command itself: its option defaults only exist on the command line
    init_db()
    check()


@app.command("email-test")
def email_test(to: str, host: str = "smtp.gmail.com", port: int = 587, user: str = "",
               security: str = typer.Option("starttls", help="starttls | ssl | none")):
    """Send a real test email. For Gmail use an App Password (Google Account > Security > App passwords)."""
    from frontdesk import reports
    pw = typer.prompt("SMTP password (hidden)", hide_input=True) if user else ""
    reports.send_email({"host": host, "port": port, "user": user, "password": pw, "security": security}, to, "FrontDesk test email", "<p>It works.</p>")
    typer.echo("Sent. Check the inbox and the spam folder.")


@app.command("web-test")
def web_test(query: str = "dental clinics Belagavi India", pages: int = 3):
    """Small LIVE web lead test (read the rules in UPDATES.md first). Uses a generic query only."""
    from frontdesk.websource import WebSource
    src = WebSource()
    src.max_pages = pages
    for r in src.fetch([query], "India", limit=pages):
        typer.echo(f"- {r['name']}\n  {r['website']}\n  {r['description'][:140]}")


if __name__ == "__main__":
    app()
