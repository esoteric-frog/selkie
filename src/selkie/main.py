"""FastAPI application factory and static/artifact mounting for Selkie."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from selkie.config import Settings, get_settings
from selkie.db import init_db
from selkie.routes import compare, inbox, onboarding, profile, rank, submit, triage
from selkie.routes import settings as settings_routes
from selkie.routes.deps import MAX_NUMBER, get_db, render_page, stage_label

_PACKAGE_DIR = Path(__file__).resolve().parent
_STATIC_DIR = _PACKAGE_DIR / "static"
_TEMPLATES_DIR = _PACKAGE_DIR / "templates"
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}


def _split_address(url: str) -> SplitResult:
    """Split an address a client sent. A malformed one comes back empty."""
    try:
        return urlsplit(url)
    except ValueError:
        return urlsplit("")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure a FastAPI instance for Selkie."""
    resolved_settings = settings or get_settings()
    if settings is not None:
        init_db(resolved_settings.db_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        init_db(resolved_settings.db_path)
        (resolved_settings.data_dir / "resumes").mkdir(parents=True, exist_ok=True)
        yield

    application = FastAPI(title="Selkie", version="0.1.0", lifespan=lifespan)
    application.state.settings = resolved_settings
    application.state.templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    application.state.templates.env.globals["max_number"] = MAX_NUMBER
    application.state.templates.env.filters["stage_label"] = stage_label

    @application.middleware("http")
    async def reject_cross_site(request: Request, call_next):
        """Stop other websites from reading or changing this local app."""
        host = request.headers.get("host", "")
        if _split_address(f"//{host}").hostname not in _LOCAL_HOSTS:
            return PlainTextResponse("Unknown host", status_code=400)
        origin = request.headers.get("origin")
        if request.method not in ("GET", "HEAD", "OPTIONS") and origin and _split_address(origin).netloc != host:
            return PlainTextResponse("Cross-site request blocked", status_code=403)
        path = request.scope["path"]
        if "\0" in path or len(path.encode()) > 512 or any(len(part.encode()) > 255 for part in path.split("/")):
            return PlainTextResponse("Not found", status_code=404)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        return response

    @application.exception_handler(OverflowError)
    async def number_too_large(request: Request, exc: OverflowError) -> PlainTextResponse:
        return PlainTextResponse("That number is too large.", status_code=400)

    @application.exception_handler(StarletteHTTPException)
    async def missing_page(request: Request, exc: StarletteHTTPException) -> Response:
        """Show a browser a page with the menu for a missing page or an oversized form."""
        too_long = exc.status_code == 400 and "exceeded maximum size" in str(exc.detail)
        if not (exc.status_code == 404 or too_long) or "text/html" not in request.headers.get("accept", ""):
            return await http_exception_handler(request, exc)
        message = "That text is too long." if too_long else exc.detail
        with contextmanager(get_db)(request) as conn:
            return render_page(request, conn, "not_found.html", "", {"message": message}, exc.status_code)

    application.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @application.get("/api/health")
    def health() -> dict[str, str]:
        """Return service health status."""
        return {"status": "ok"}

    @application.get("/files/resumes/{filename}")
    def serve_resume_artifact(filename: str) -> FileResponse:
        """Serve generated resume PDF/PNG artifacts safely without path traversal."""
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(status_code=404, detail="File not found")
        if Path(filename).name != filename:
            raise HTTPException(status_code=404, detail="File not found")

        resumes_dir = (resolved_settings.data_dir / "resumes").resolve()
        target = (resumes_dir / filename).resolve()
        if not target.is_relative_to(resumes_dir) or not target.is_file():
            raise HTTPException(status_code=404, detail="File not found")

        return FileResponse(target)

    application.include_router(onboarding.router)
    application.include_router(triage.router)
    application.include_router(rank.router)
    application.include_router(submit.router)
    application.include_router(compare.router)
    application.include_router(inbox.router)
    application.include_router(profile.router)
    application.include_router(settings_routes.router)

    return application


app = create_app()
