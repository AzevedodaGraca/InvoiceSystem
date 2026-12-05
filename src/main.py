import logging
import os
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager
from typing import Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import anyio
import redis
from sqlalchemy import text as sa_text

from src.api.router import admin_router, auth_router, router
from src.config import Settings, settings
from src.database.session import AsyncSessionLocal

# 1. Setup Logging
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("src")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# Content-Security-Policy tailored for the existing Vanilla JS frontend.
# Note: 'unsafe-inline' is permitted for style-src only because existing HTML/JS
# uses inline style attributes; script-src is strictly limited to 'self'.
FRONTEND_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


def _extract_origin(url_value: str) -> Optional[str]:
    """Extract normalized 'scheme://netloc' origin from an Origin or Referer URL."""
    if not url_value:
        return None
    parsed = urlparse(url_value.strip())
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _get_request_origin(request: Request) -> str:
    """Determine the request's own origin, respecting X-Forwarded-Proto if present."""
    forwarded_proto = request.headers.get("x-forwarded-proto")
    scheme = (forwarded_proto.split(",")[0].strip().lower() if forwarded_proto else request.url.scheme.lower())
    host = (request.headers.get("host") or request.url.netloc).strip().lower()
    return f"{scheme}://{host}"


def create_app(app_settings: Optional[Settings] = None) -> FastAPI:
    """Application factory supporting both default runtime and production/test configurations."""
    cfg = app_settings or settings

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cfg.validate_security_config()
        yield

    # 2. Initialize FastAPI (disable interactive docs in production)
    application = FastAPI(
        title="Automated Invoice Processing API",
        description="Private single-user asynchronous API for parsing PDF invoices and extracting structured data.",
        version="1.0.0",
        docs_url=None if cfg.is_production else "/docs",
        redoc_url=None if cfg.is_production else "/redoc",
        openapi_url=None if cfg.is_production else "/openapi.json",
        lifespan=lifespan,
    )

    # 3. Hardened CORS Middleware (never uses wildcard '*' with credentials)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Accept", "X-Admin-Key", "X-Requested-With"],
    )

    # 4. CSRF Protection Middleware (Origin / Referer / Sec-Fetch-Site validation)
    @application.middleware("http")
    async def csrf_protection_middleware(request: Request, call_next):
        if request.method.upper() in STATE_CHANGING_METHODS:
            trusted_origins = {_get_request_origin(request)}
            for allowed in cfg.cors_origins_list:
                norm = _extract_origin(allowed)
                if norm:
                    trusted_origins.add(norm)

            sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            origin_header = request.headers.get("origin")
            referer_header = request.headers.get("referer")

            if origin_header:
                req_origin = _extract_origin(origin_header)
                if not req_origin or req_origin not in trusted_origins:
                    logger.warning(f"CSRF rejected: untrusted Origin '{origin_header}' on {request.url.path}")
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "CSRF validation failed: untrusted origin."},
                    )
            elif referer_header:
                ref_origin = _extract_origin(referer_header)
                if not ref_origin or ref_origin not in trusted_origins:
                    logger.warning(f"CSRF rejected: untrusted Referer on {request.url.path}")
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "CSRF validation failed: untrusted referer."},
                    )
            elif sec_fetch_site == "cross-site":
                logger.warning(f"CSRF rejected: Sec-Fetch-Site=cross-site on {request.url.path}")
                return JSONResponse(
                    status_code=403,
                    content={"detail": "CSRF validation failed: cross-site request rejected."},
                )

        return await call_next(request)

    # 5. Security Headers & Request-ID Correlation Middleware
    @application.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        raw_req_id = (request.headers.get("x-request-id") or "").strip()
        request_id = raw_req_id if REQUEST_ID_PATTERN.match(raw_req_id) else uuid.uuid4().hex[:16]
        request.state.request_id = request_id

        start = time.monotonic()
        response = await call_next(request)
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 1)

        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        # Apply strict CSP to application routes; allow Swagger/ReDoc assets in dev only
        path = request.url.path
        if cfg.is_production or path not in ("/docs", "/redoc", "/openapi.json"):
            response.headers["Content-Security-Policy"] = FRONTEND_CSP

        # Enable HSTS in production HTTPS deployments only
        if cfg.is_production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        if not path.startswith("/static/"):
            logger.info(
                f"req_id={request_id} method={request.method} path={path} "
                f"status={response.status_code} duration_ms={elapsed_ms}"
            )

        return response

    # 6. Include API Routers
    application.include_router(auth_router)
    application.include_router(admin_router)
    application.include_router(router)

    # 7. Static Files Directory & Mount
    os.makedirs(STATIC_DIR, exist_ok=True)
    application.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # 8. Global Exception Handler
    @application.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        logger.exception(f"Unhandled exception during request {request.url.path}: {str(exc)}")
        return JSONResponse(
            status_code=500,
            content={"detail": "An internal server error occurred. Please contact support."},
        )

    # 9. Health & Readiness Endpoints (unauthenticated, zero secret leakage)
    @application.get("/health", tags=["Health"])
    async def health_check():
        """Lightweight liveness probe confirming the FastAPI process is running."""
        return {"status": "ok"}

    @application.get("/ready", tags=["Health"])
    async def readiness_check():
        """
        Readiness probe verifying PostgreSQL connectivity, Redis connectivity,
        and upload directory writability without exposing sensitive details.
        """
        checks = {
            "database": "error",
            "redis": "error",
            "storage": "error",
        }

        # 1. PostgreSQL check
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(sa_text("SELECT 1"))
            checks["database"] = "ok"
        except Exception as exc:
            logger.error(f"Readiness check failed (database): {type(exc).__name__}")

        # 2. Redis check
        def _ping_redis() -> bool:
            client = redis.from_url(
                cfg.CELERY_BROKER_URL,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            return bool(client.ping())

        try:
            if await anyio.to_thread.run_sync(_ping_redis):
                checks["redis"] = "ok"
        except Exception as exc:
            logger.error(f"Readiness check failed (redis): {type(exc).__name__}")

        # 3. Upload storage check (supports both local and Supabase Storage backends)
        try:
            from src.services.storage_service import get_storage_service

            storage = get_storage_service(cfg)
            storage_ok, _ = await anyio.to_thread.run_sync(storage.health_check)
            if storage_ok:
                checks["storage"] = "ok"
        except Exception as exc:
            logger.error(f"Readiness check failed (storage): {type(exc).__name__}")

        all_ok = all(v == "ok" for v in checks.values())
        if all_ok:
            return {"status": "ready", "checks": checks}
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "checks": checks},
        )

    # 10. Root Route
    @application.get("/", tags=["UI", "Health"])
    async def root(request: Request):
        index_file = os.path.join(STATIC_DIR, "index.html")
        accept_header = request.headers.get("accept", "")
        if os.path.exists(index_file) and "application/json" not in accept_header:
            return FileResponse(index_file, media_type="text/html")
        payload = {
            "app_name": application.title,
            "version": application.version,
            "status": "healthy",
        }
        if not cfg.is_production:
            payload["documentation"] = "/docs"
        return payload

    return application


app = create_app()
