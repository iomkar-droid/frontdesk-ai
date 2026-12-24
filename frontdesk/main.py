"""FastAPI app. Run: uvicorn frontdesk.main:app"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from frontdesk import __version__, reports
from frontdesk.api import auth, data, owner, public, support, workspace
from frontdesk.db.base import session_scope
from frontdesk.db.models import ErrorEvent
from frontdesk.settings import ROOT, get_settings

log = logging.getLogger("frontdesk")


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_settings().validate_for_run()
    sched = reports.start_scheduler() if get_settings().scheduler else None
    yield
    if sched:
        sched.shutdown(wait=False)


def create_app() -> FastAPI:
    app = FastAPI(title="FrontDesk AI", version=__version__, lifespan=lifespan)
    for r in (auth.router, workspace.router, data.router, support.company_router, owner.router, support.owner_router, public.router):
        app.include_router(r)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        """Record the error for the owner health page (route + type only, no content) and return a generic message."""
        route = getattr(request.scope.get("route"), "path", request.url.path)
        log.exception("Unhandled error on %s", route)
        try:
            with session_scope() as s:
                s.add(ErrorEvent(company_id=getattr(request.state, "company_id", None), route=route[:200], error_type=type(exc).__name__[:120]))
        except Exception:
            log.exception("Could not record error event")
        return JSONResponse({"detail": "Something went wrong. The team has been notified."}, status_code=500)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        if "frame-ancestors" not in resp.headers.get("content-security-policy", ""):
            resp.headers.setdefault("X-Frame-Options", "DENY")       # the chat page sets its own allow-list so companies can embed it
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "version": __version__}

    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(ROOT / "static" / "index.html")

    return app


app = create_app()
