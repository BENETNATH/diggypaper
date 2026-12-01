"""Generic file-connector import: the pipeline shared by all app/connectors/*.

Execution pattern C1/C2 (cf. app/tasks/__init__.py): the Celery task stays
sync; the async core runs in a dedicated thread via ``asyncio.run`` with its
own engine per run. Success and failure reuse the PubMed helpers
(``_finish_success`` / ``_record_failure``): project PROCESSING -> FROZEN on
success, restored status on failure; vectorization of the project is chained
by ``_finish_success`` (incremental: already-embedded sections are skipped).

Dedup: identity (source, native_id) — a re-imported record is skipped
(neither imported nor failed), exactly like a re-imported PMID.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import uuid
from pathlib import Path

from celery import current_task
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.celery_app import celery_app
from app.connectors import get_connector
from app.core.config import get_settings
from app.db.base import DATABASE_URL, make_engine
from app.db.models import Article, ImportJob, ImportJobStatus, Project, ProjectStatus
from app.pubmed import UNLIMITED
from app.tasks import _already_ran, _finish_success, _record_failure

logger = logging.getLogger(__name__)

#: Commit every N records (m6: partial resilience on a big file).
BATCH = 1_000

#: Test hook: injected session factory (same contract as app/tasks/__init__.py).
_session_factory_override: async_sessionmaker[AsyncSession] | None = None


# spec 2026-12-01-parallelisme-par-lead: file import touches no external API
# (local file → articles) — it runs on the default queue, in parallel with the
# NCBI imports (serialized on « ingest » by the per-process NCBI throttle).
@celery_app.task(name="diggypaper.import_connector")
def import_connector_task(
    project_id: str, connector_code: str, file_path: str, user_id: str | None = None
) -> dict:
    """Sync Celery wrapper: the async core runs in a dedicated thread (C1/C2)."""
    job_id = current_task.request.id
    result: dict = {}
    error: BaseException | None = None

    def _run() -> None:
        nonlocal result, error
        try:
            result = asyncio.run(
                _import_connector(project_id, connector_code, file_path, job_id, user_id)
            )
        except BaseException as exc:
            error = exc

    thread = threading.Thread(target=_run, name=f"import-{connector_code}")
    thread.start()
    thread.join()
    if error is not None:
        raise error
    return result


def _make_session_factory():
    url = os.environ.get("DATABASE_URL", DATABASE_URL)
    engine = make_engine(url)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _import_connector(
    project_id: str,
    connector_code: str,
    file_path: str,
    job_id: str | None,
    user_id: str | None = None,
    session_factory=None,
) -> dict:
    """Async core: engine per run (or the injected test factory)."""
    factory, engine = (session_factory or _session_factory_override), None
    if factory is None:
        engine, factory = _make_session_factory()
    try:
        project_uuid = uuid.UUID(project_id)
        connector = get_connector(connector_code)
        async with factory() as session:
            if await _already_ran(session, job_id):
                return {}
            project = await session.get(Project, project_uuid, with_for_update=True)
            if project is None:
                raise LookupError(f"project not found: {project_id}")
            if project.status == ProjectStatus.PROCESSING:
                raise LookupError(f"project {project_id} is already PROCESSING")
            previous = project.status
            job = ImportJob(
                project_id=project.id,
                query=f"{connector.MANIFEST['label']}: {Path(file_path).name}",
                source=connector_code,
                job_id=job_id,
                # "connector" (not "import"): routes restart-recovery to the
                # default queue — the job no longer runs on « ingest ».
                kind="connector",
                created_by=uuid.UUID(user_id) if user_id else None,
            )
            session.add(job)
            project.status = ProjectStatus.PROCESSING
            await session.commit()
            job.status = ImportJobStatus.RUNNING
            job.result_json = {"phase": "reading"}
            await session.commit()
            try:
                return await _do_import(session, project, job, connector_code, file_path)
            except Exception as exc:
                await _record_failure(session, project, job, exc, restore=previous)
                raise
    finally:
        if engine is not None:
            await engine.dispose()
        Path(file_path).unlink(missing_ok=True)  # the uploaded file is consumed


async def _do_import(
    session: AsyncSession, project: Project, job: ImportJob, connector_code: str, file_path: str
) -> dict:
    from app.connectors import iter_records

    cap = get_settings().import_max_articles
    if cap <= 0:
        cap = UNLIMITED  # 0 = unlimited, cf. app.pubmed._esearch_max (same env var)
    present = {
        nid
        for (nid,) in (
            await session.execute(
                select(Article.native_id).where(
                    Article.project_id == project.id, Article.source == connector_code
                )
            )
        ).all()
        if nid
    }

    imported = failed = done = duplicates = 0
    truncated = False
    batch: list[Article] = []

    async def progress() -> None:
        job.result_json = {
            "phase": "importing",
            "done": done,
            "imported": imported,
            "failed": failed,
            "duplicates": duplicates,
        }
        await session.commit()

    for record in iter_records(connector_code, file_path):
        done += 1
        if imported >= cap:
            truncated = True
            break
        native_id = (record.get("native_id") or "").strip()
        if not native_id or native_id in present:
            duplicates += 1
            continue
        try:
            batch.append(
                Article(
                    project_id=project.id,
                    source=connector_code,
                    native_id=native_id,
                    origin=connector_code,
                    origin_ref=str(job.id),
                    title=record.get("title"),
                    abstract=record.get("abstract"),
                    journal=record.get("journal"),
                    pub_date=record.get("pub_date"),
                    pub_year=record.get("pub_year"),
                    original_language=record.get("original_language") or "en",
                    fulltext_source=connector_code,
                    fulltext_url=record.get("fulltext_url"),
                    sections=record.get("sections") or None,
                    methods_text=record.get("methods_text") or None,
                )
            )
            present.add(native_id)
            imported += 1
        except Exception:
            logger.exception("connector record failed: %s %s", connector_code, native_id)
            failed += 1
        if len(batch) >= BATCH:
            session.add_all(batch)
            await session.commit()
            batch = []
            await progress()
    if batch:
        session.add_all(batch)
        await session.commit()
    if truncated:
        logger.warning("connector import truncated at cap=%d (project %s)", cap, project.id)
    return await _finish_success(
        session,
        project,
        job,
        {
            "imported": imported,
            "failed": failed,
            "duplicates": duplicates,
            "total_count": done,
            "truncated": truncated,
        },
    )
