from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.v1 import admin, auth, compose, health, mail, realtime, rules, users
from app.core.config import get_settings
from app.core.errors import install_error_handlers
from app.core.logging import configure_logging
from app.imap import idle
from app.imap.pool import get_imap_pool

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Cross-Origin-Resource-Policy": "same-site",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    idle.stop_all()
    get_imap_pool().close_all()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(title="Techomato Email API", version="0.1.0",
                  docs_url=None if settings.is_production else "/docs",
                  redoc_url=None, openapi_url=None if settings.is_production else "/openapi.json",
                  lifespan=lifespan)
    install_error_handlers(app)

    @app.middleware("http")
    async def csrf_and_headers(request: Request, call_next) -> Response:  # noqa: ANN001
        # A custom header can't be sent cross-origin without a CORS preflight, which only
        # CORS_ORIGINS pass — this blocks form-post CSRF on every endpoint, signed in or not.
        if request.method in UNSAFE and request.headers.get("x-requested-with") != "Techomato Email":
            return JSONResponse({"error": {"code": "csrf_failed", "message": "Missing X-Requested-With header.",
                                           "details": None}}, 403)
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        if request.url.path == "/docs":  # dev-only Swagger UI needs its CDN assets
            del response.headers["Content-Security-Policy"]
        if settings.is_production:
            response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    # Added after the middleware above so CORS runs first and answers preflights.
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_credentials=True,
                       allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
                       allow_headers=["Content-Type", "X-Requested-With", "X-CSRF-Token"], max_age=600)

    v1 = APIRouter(prefix=settings.api_prefix)
    for module in (health, auth, users, mail, compose, rules, realtime, admin):
        v1.include_router(module.router)
    app.include_router(v1)
    return app


app = create_app()
