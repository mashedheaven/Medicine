"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import jinja2
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__
from ..config import Settings
from ..db import Database
from ..ocr import pipeline
from ..ocr.engines import get_engine
from ..services import inventory, prefs
from ..services.photos import photo_url
from ..utils import format_expiry, format_qty, humanize_days, to_local, utcnow
from . import auth

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"
FLASH_COOKIE = "medpi_flash"
ACTOR_COOKIE = "medpi_actor"
# /cal/<token>.ics is protected by its secret token (calendar apps can't log in).
PUBLIC_PATHS = ("/static/", "/login", "/api/v1/health", "/healthz", "/manifest.webmanifest", "/favicon.ico", "/cal/")

STATE_LABELS = {
    "expired": "Expired",
    "expiring": "Expiring soon",
    "ok": "OK",
    "unknown": "No date",
    "used_up": "Used up",
    "discarded": "Discarded",
}


def _ago(dt: datetime | None) -> str:
    if dt is None:
        return ""
    seconds = int((utcnow() - dt).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    days = seconds // 86400
    if days < 14:
        return "yesterday" if days == 1 else f"{days} days ago"
    return to_local(dt).strftime("%d %b %Y")


def _localtime(dt: datetime | None, fmt: str = "%d %b %Y, %H:%M") -> str:
    return to_local(dt).strftime(fmt) if dt else ""


def _filesize(n: int | None) -> str:
    if not n:
        return "0 B"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def asset_version() -> str:
    """Cache-buster for /static URLs: changes whenever any static file changes."""
    import hashlib

    digest = hashlib.sha1(__version__.encode())
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(STATIC_DIR).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def build_templates() -> Jinja2Templates:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES_DIR),
        autoescape=jinja2.select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters.update(
        qty=format_qty,
        humanize_days=humanize_days,
        localtime=_localtime,
        ago=_ago,
        filesize=_filesize,
        expiry=format_expiry,
    )
    env.globals.update(photo_url=photo_url, STATE_LABELS=STATE_LABELS, version=__version__, asset_v=asset_version())
    return Jinja2Templates(env=env)


templates = build_templates()


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_database(request: Request) -> Database:
    return request.app.state.db


def actor_name(request: Request) -> str:
    raw = request.cookies.get(ACTOR_COOKIE, "")
    if "|" in raw:
        return unquote(raw.split("|", 1)[1])[:60]
    return ""


def actor_id(request: Request) -> int | None:
    raw = request.cookies.get(ACTOR_COOKIE, "")
    try:
        return int(raw.split("|", 1)[0]) if raw else None
    except ValueError:
        return None


def render(request: Request, name: str, status_code: int = 200, **ctx) -> Response:
    settings = get_settings(request)
    if "prefs" not in ctx:
        with get_database(request).session() as db:
            ctx["prefs"] = prefs.load(db)
    flash_raw = request.cookies.get(FLASH_COOKIE)
    flash = None
    if flash_raw:
        kind, _, message = unquote(flash_raw).partition("|")
        flash = {"kind": kind if kind in ("ok", "error", "info") else "info", "message": message}
    context = {
        "flash": flash,
        "nav": "",
        "auth_enabled": bool(settings.access_code),
        "actor": actor_name(request),
        "today": date.today(),
        **ctx,
    }
    response = templates.TemplateResponse(request, name, context, status_code=status_code)
    if flash_raw:
        response.delete_cookie(FLASH_COOKIE)
    return response


def redirect(url: str, flash: str | None = None, kind: str = "ok") -> RedirectResponse:
    response = RedirectResponse(url, status_code=303)
    if flash:
        response.set_cookie(FLASH_COOKIE, quote(f"{kind}|{flash}"), max_age=60, httponly=True, samesite="lax")
    return response


def safe_next(url: str | None, default: str = "/") -> str:
    """Only allow local redirects."""
    if not url or not url.startswith("/") or url.startswith("//") or "\\" in url:
        return default
    return url


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.ensure_dirs()
    settings.resolve_secret_key()
    database = Database(settings.db_path, settings.backups_dir)
    with database.session() as db:
        inventory.ensure_seed(db)
    pipeline.set_concurrency(settings.ocr_workers)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()
        # Load OCR models in the background so the first scan isn't slow.
        loop.run_in_executor(None, get_engine, settings.ocr_engine, settings.tesseract_cmd, settings.tesseract_lang)
        task = None
        if settings.scheduler:
            from ..scheduler import run_forever

            task = asyncio.create_task(run_forever(database, settings))
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            database.dispose()

    app = FastAPI(
        title="MedPi",
        version=__version__,
        description="Self-hosted home medicine cabinet. All data stays on your device.",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.settings = settings
    app.state.db = database

    @app.middleware("http")
    async def security(request: Request, call_next):
        path = request.url.path
        # Block cross-site form posts / fetches (CSRF) for every state-changing request.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin is not None:
                host = request.headers.get("host", "")
                if origin == "null" or urlsplit(origin).netloc != host:
                    return PlainTextResponse("Cross-site request blocked.", status_code=403)
        if settings.access_code and not path.startswith(PUBLIC_PATHS) and not auth.is_authenticated(request, settings):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Access code required"}, status_code=401)
            target = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/login?next={quote(target)}", status_code=303)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        if not path.startswith("/api/docs"):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; connect-src 'self'; frame-ancestors 'self'; form-action 'self'; base-uri 'self'",
            )
        return response

    @app.exception_handler(inventory.NotFound)
    async def not_found(request: Request, exc: inventory.NotFound):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": str(exc)}, status_code=404)
        return render(request, "error.html", status_code=404, title="Not found", message=str(exc))

    @app.exception_handler(inventory.Invalid)
    async def invalid(request: Request, exc: inventory.Invalid):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": str(exc)}, status_code=400)
        return render(request, "error.html", status_code=400, title="Something isn't right", message=str(exc))

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api/") or exc.status_code not in (404, 405):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        return render(request, "error.html", status_code=exc.status_code, title="Page not found",
                      message="That page doesn't exist.")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.mount("/photos", StaticFiles(directory=settings.photos_dir), name="photos")

    from .api import router as api_router
    from .pages import router as pages_router

    app.include_router(api_router, prefix="/api/v1")
    app.include_router(pages_router)
    return app
