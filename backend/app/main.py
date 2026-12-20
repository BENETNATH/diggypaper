"""App factory : middleware (CORS, i18n) + router v1 (prefix /api/v1)."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.api.v1 import (
    admin,
    admin_users,
    agreement_review,
    annotations,
    auth,
    benchmarks,
    citations,
    connectors,
    crate_import,
    documents,
    export,
    gold,
    inference,
    jobs,
    models,
    projects,
    prompts,
    query_assistant,
    rag_chat,
    searches,
    semantic_search,
    team,
    trash,
    users,
    watches,
)
from app.ci import ci_state, commit_sha
from app.core.bootstrap import bootstrap_admin
from app.core.config import get_settings, validate_settings
from app.crate import app_version
from app.i18n import I18nMiddleware
from app.session_slide import SessionSlideMiddleware

logger = logging.getLogger(__name__)

# F8 (spec §7): the app is behind nginx which sets X-Forwarded-For / X-Forwarded-Proto
# (no local TLS). get_client_ip (app/api/deps.py) trusts X-Forwarded-For for the
# rate limiting; nginx must be configured to set these headers reliably.


@asynccontextmanager
async def lifespan(app: FastAPI):
    """At startup: first-admin bootstrap (idempotent, see app/core/bootstrap.py)."""
    settings = get_settings()
    try:
        await bootstrap_admin(settings)
    except Exception:  # noqa: BLE001 - the bootstrap must not block startup
        logger.exception("Admin bootstrap failed (continuing without admin)")
    yield


async def _redis_ping(url: str) -> None:
    from redis import asyncio as redis_asyncio

    r = redis_asyncio.from_url(url, socket_connect_timeout=2, socket_timeout=2)
    try:
        await r.ping()
    finally:
        await r.aclose()


def create_app() -> FastAPI:
    # app.* loggers have no handler under uvicorn (it only configures its own):
    # root handler once. No-op if one exists already (pytest caplog, re-entry).
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = get_settings()
    # F5: fail-fast on the dev default secrets (JWT_SECRET / ANON_SALT).
    validate_settings(settings)
    app = FastAPI(title="Diggypaper API", lifespan=lifespan)
    # Last added = outermost: session-slide (innermost) first, then i18n, then
    # CORS (preflight) — the CORS preflights never reach the slide logic.
    app.add_middleware(SessionSlideMiddleware)
    app.add_middleware(I18nMiddleware)
    # F3: CORS only if origins are configured (default empty = no CORS,
    # the deployment is same-origin behind nginx).
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.include_router(auth.router, prefix="/api/v1")
    app.include_router(users.router, prefix="/api/v1")
    app.include_router(admin.router, prefix="/api/v1")
    app.include_router(admin_users.router, prefix="/api/v1")
    app.include_router(projects.router, prefix="/api/v1")
    app.include_router(annotations.router, prefix="/api/v1")
    app.include_router(agreement_review.router, prefix="/api/v1")
    app.include_router(team.router, prefix="/api/v1")
    app.include_router(searches.router, prefix="/api/v1")
    app.include_router(citations.router, prefix="/api/v1")
    app.include_router(crate_import.router, prefix="/api/v1")
    app.include_router(connectors.router, prefix="/api/v1")
    app.include_router(documents.router, prefix="/api/v1")
    app.include_router(query_assistant.router, prefix="/api/v1")
    app.include_router(export.router, prefix="/api/v1")
    app.include_router(models.router, prefix="/api/v1")
    app.include_router(prompts.router, prefix="/api/v1")
    app.include_router(gold.router, prefix="/api/v1")
    app.include_router(benchmarks.router, prefix="/api/v1")
    app.include_router(inference.router, prefix="/api/v1")
    app.include_router(jobs.router, prefix="/api/v1")
    app.include_router(rag_chat.router, prefix="/api/v1")
    app.include_router(watches.router, prefix="/api/v1")
    app.include_router(trash.router, prefix="/api/v1")
    app.include_router(semantic_search.router, prefix="/api/v1")

    @app.get("/api/v1/health", include_in_schema=False)
    async def health(db: Annotated[AsyncSession, Depends(get_db)]) -> JSONResponse:
        """Liveness + dependencies (DB, Redis if configured): 503 if one is down."""
        try:
            async with asyncio.timeout(3):
                await db.execute(text("SELECT 1"))
                if url := os.environ.get("REDIS_URL"):
                    await _redis_ping(url)
        except Exception:  # noqa: BLE001 - any failure = unhealthy
            logger.warning("health check failed", exc_info=True)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    @app.get("/api/v1/version", include_in_schema=False)
    async def version() -> dict:
        """The Diggypaper version (semver) — public, shown in the footer and the crate."""
        return {"version": app_version()}

    @app.get("/api/v1/ci-status", include_in_schema=False)
    def ci_status() -> dict:  # sync: ci_state does blocking HTTP → threadpool
        """CI state of the running commit (green/red/unknown) — public, shown in the footer.

        Uses the build-time COMMIT_SHA (unknown in dev); the public GitHub API is
        queried non-authenticated and cached a few minutes per SHA.
        """
        return ci_state(commit_sha())

    return app
