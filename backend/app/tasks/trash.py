"""Corbeille commune — purges beat (spec 2026-12-20-corbeille-commune §2/R4).

Hard-delete quotidien des modèles/gold/benchmarks soft-deletés au-delà de la
rétention (copies du purge veilles, ``tasks/watch.py``). Les poids OLLAMA ne
partent QU'ICI — jamais au soft delete (la corbeille doit rester restaurable,
poids compris) : la purge appelle la suppression de poids existante
(``_ollama_delete``) avant de supprimer la ligne, comme ``delete_model`` le
faisait avant la généralisation.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.models import _ollama_delete, _require_ollama
from app.celery_app import celery_app
from app.db.models import BenchmarkRun, GoldArticle, ModelRegistry
from app.inference import ollama_ref
from app.tasks import _make_session_factory, _session_factory_override

logger = logging.getLogger(__name__)

#: Retention: a soft-deleted row is hard-deleted after this many days (R4,
#: shared by the three purges — the watches keep their own constant).
RETENTION_DAYS = 30


async def purge_deleted_models(session: AsyncSession, now: datetime | None = None) -> int:
    """Hard-delete the trash models past the retention. OLLAMA: the weights go
    BEFORE the row; a weight failure (Ollama unreachable, HTTP >= 400) keeps the
    row — the next pass retries. Another OLLAMA row sharing the identifier keeps
    the weights (not ours to delete). ``model_shares`` rides along (FK CASCADE)."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=RETENTION_DAYS)
    stale = (
        (
            await session.execute(
                select(ModelRegistry).where(
                    ModelRegistry.deleted_at.is_not(None), ModelRegistry.deleted_at < cutoff
                )
            )
        )
        .scalars()
        .all()
    )
    purged = 0
    for m in stale:
        if m.backend_type == "OLLAMA":
            try:
                await _require_ollama(session)
                managed = True
            except HTTPException:
                managed = False
            if managed:
                # "qwen3" == "qwen3:latest" for Ollama: normalized identifiers.
                others = (
                    await session.execute(
                        select(ModelRegistry.model_identifier).where(
                            ModelRegistry.backend_type == "OLLAMA", ModelRegistry.id != m.id
                        )
                    )
                ).scalars()
                shared = any(ollama_ref(o) == ollama_ref(m.model_identifier) for o in others)
                if not shared:
                    try:
                        await _ollama_delete(session, m.model_identifier)
                    except HTTPException as exc:
                        logger.warning("model purge: weights kept for %s (%s)", m.name, exc.detail)
                        continue  # row stays: the next pass retries
        await session.delete(m)
        purged += 1
    await session.commit()
    return purged


async def purge_deleted_gold(session: AsyncSession, now: datetime | None = None) -> int:
    """Hard-delete the trash gold references past the retention. No incoming FK
    on ``gold_articles`` → a direct delete, no order to respect."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=RETENTION_DAYS)
    r = await session.execute(
        delete(GoldArticle).where(
            GoldArticle.deleted_at.is_not(None), GoldArticle.deleted_at < cutoff
        )
    )
    await session.commit()
    return r.rowcount or 0  # ty: ignore[missing-attribute] — CursorResult.rowcount, stubs élargissent en Result


async def purge_deleted_benchmarks(session: AsyncSession, now: datetime | None = None) -> int:
    """Hard-delete the trash runs past the retention; results/predictions/votes
    go with them (FK ondelete=CASCADE — the soft delete had kept them, R9)."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=RETENTION_DAYS)
    r = await session.execute(
        delete(BenchmarkRun).where(
            BenchmarkRun.deleted_at.is_not(None), BenchmarkRun.deleted_at < cutoff
        )
    )
    await session.commit()
    return r.rowcount or 0  # ty: ignore[missing-attribute] — CursorResult.rowcount, stubs élargissent en Result


async def _run_purge(purge, session_factory=None) -> dict:
    engine = None
    sf = session_factory or _session_factory_override
    if sf is None:
        engine, sf = _make_session_factory()
    try:
        async with sf() as session:
            return {"purged": await purge(session)}
    finally:
        if engine is not None:
            await engine.dispose()


@celery_app.task(name="diggypaper.purge_deleted_models")
def purge_deleted_models_task() -> dict:
    """Celery beat (daily): hard-delete the models deleted for more than
    RETENTION_DAYS; the OLLAMA weights go with them (R4)."""
    result = asyncio.run(_run_purge(purge_deleted_models))
    logger.info("model purge: %s", result)
    return result


@celery_app.task(name="diggypaper.purge_deleted_gold")
def purge_deleted_gold_task() -> dict:
    """Celery beat (daily): hard-delete the gold references deleted for more
    than RETENTION_DAYS."""
    result = asyncio.run(_run_purge(purge_deleted_gold))
    logger.info("gold purge: %s", result)
    return result


@celery_app.task(name="diggypaper.purge_deleted_benchmarks")
def purge_deleted_benchmarks_task() -> dict:
    """Celery beat (daily): hard-delete the runs deleted for more than
    RETENTION_DAYS (results/predictions cascade)."""
    result = asyncio.run(_run_purge(purge_deleted_benchmarks))
    logger.info("benchmark purge: %s", result)
    return result
