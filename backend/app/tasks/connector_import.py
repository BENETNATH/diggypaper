"""Generic file-connector import: the pipeline shared by all app/connectors/*.

Execution pattern C1/C2 (cf. app/tasks/__init__.py): the Celery task stays
sync; the async core runs in a dedicated thread via ``asyncio.run`` with its
own engine per run. Success and failure reuse the PubMed helpers
(``_finish_success`` / ``_record_failure``): project PROCESSING -> FROZEN on
success, restored status on failure; vectorization of the project is chained
by ``_finish_success`` (incremental: already-embedded sections are skipped).

Dedup: identity (source, native_id) — a re-imported record is skipped
(neither imported nor failed), exactly like a re-imported PMID. A record
carrying a PMID already owned in the project (database, earlier record of the
same file, or copied by a DOI attachment) is skipped and logged (audit K3
2026-12-08) — never re-inserted (uq_articles_project_pmid). A record
carrying a DOI owned by an existing identity of ANOTHER record is attached
to that row instead of inserted (spec 2026-12-04-istex-connector §3.6):
empty fields filled, never overwritten, ``duplicates_doi`` counted.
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
from app.fulltext import safe_fulltext_url
from app.pubmed import UNLIMITED
from app.refimport import clean_doi
from app.tasks import _already_ran, _finish_success, _link_doi_article, _record_failure

logger = logging.getLogger(__name__)

#: Commit every N records (m6: partial resilience on a big file).
BATCH = 1_000

#: Test hook: injected session factory (same contract as app/tasks/__init__.py).
_session_factory_override: async_sessionmaker[AsyncSession] | None = None


class BatchFileError(Exception):
    """spec 2026-12-03-batch R4: the formatted « fichier k/n (nom) : … » error —
    its message becomes ImportJob.error verbatim (via _sanitize_error, which
    passes short messages through)."""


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


@celery_app.task(name="diggypaper.import_connector_batch")
def import_connector_batch_task(
    project_id: str, connector_code: str, file_paths: list[str], user_id: str | None = None
) -> dict:
    """Sync Celery wrapper (same C1/C2 pattern as ``import_connector_task``):
    a lot of 1..50 files → ONE ImportJob (spec 2026-12-03-batch R3), the files
    are imported in list order (R4)."""
    job_id = current_task.request.id
    result: dict = {}
    error: BaseException | None = None

    def _run() -> None:
        nonlocal result, error
        try:
            result = asyncio.run(
                _import_connector_batch(project_id, connector_code, file_paths, job_id, user_id)
            )
        except BaseException as exc:
            error = exc

    thread = threading.Thread(target=_run, name=f"import-batch-{connector_code}")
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
                counters = await _import_file_into_job(
                    session, project, job, connector_code, file_path
                )
                return await _finish_success(session, project, job, counters)
            except Exception as exc:
                await _record_failure(session, project, job, exc, restore=previous)
                raise
    finally:
        if engine is not None:
            await engine.dispose()
        Path(file_path).unlink(missing_ok=True)  # the uploaded file is consumed


async def _import_connector_batch(
    project_id: str,
    connector_code: str,
    file_paths: list[str],
    job_id: str | None,
    user_id: str | None = None,
    session_factory=None,
) -> dict:
    """Async core of the batch (spec 2026-12-03-batch R3/R4): ONE job for the
    lot, created before the first file is processed; the files are imported in
    list order, and the job goes FAILED (formatted error) at the first file
    that fails — the earlier files stay imported (a rerun of the whole lot is
    deduplicated on the native identifiers). The files are consumed in the
    finally, like the single-file path."""
    factory, engine = (session_factory or _session_factory_override), None
    if factory is None:
        engine, factory = _make_session_factory()
    try:
        project_uuid = uuid.UUID(project_id)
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
                query=f"batch: {len(file_paths)} fichiers",
                source=connector_code,
                job_id=job_id,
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
                return await _batch_do_import(session, project, job, connector_code, file_paths)
            except Exception as exc:
                await _record_failure(session, project, job, exc, restore=previous)
                raise
    finally:
        if engine is not None:
            await engine.dispose()
        for file_path in file_paths:
            Path(file_path).unlink(missing_ok=True)  # the uploaded files are consumed


async def _batch_do_import(
    session: AsyncSession,
    project: Project,
    job: ImportJob,
    connector_code: str,
    file_paths: list[str],
) -> dict:
    """The lot: one file after the other, in list order (R4). A failure of
    file k stops the lot — its error becomes the job's, formatted « fichier
    k/n (nom) : … »; the commits of files 1..k−1 are not rolled back."""
    n = len(file_paths)
    result: dict = {
        "imported": 0,
        "failed": 0,
        "duplicates": 0,
        "total_count": 0,
        "truncated": False,
    }
    duplicates_doi = 0
    for i, file_path in enumerate(file_paths, start=1):
        name = Path(file_path).name
        try:
            counters = await _import_file_into_job(
                session,
                project,
                job,
                connector_code,
                file_path,
                file_meta={"file_index": i, "file_count": n, "file_name": name},
            )
        except Exception as exc:
            logger.exception("connector batch file %d/%d failed: %s", i, n, name)
            raise BatchFileError(f"fichier {i}/{n} ({name}) : {exc}") from exc
        for key in ("imported", "failed", "duplicates", "total_count"):
            result[key] += counters[key]
        duplicates_doi += counters.get("duplicates_doi", 0)
        result["truncated"] = result["truncated"] or counters["truncated"]
    # R5: the final result keeps the position of the (last) file processed.
    result |= {"file_index": n, "file_count": n, "file_name": Path(file_paths[-1]).name}
    if duplicates_doi:
        result["duplicates_doi"] = duplicates_doi
    return await _finish_success(session, project, job, result)


async def _import_file_into_job(
    session: AsyncSession,
    project: Project,
    job: ImportJob,
    connector_code: str,
    file_path: str,
    file_meta: dict | None = None,
) -> dict:
    """One connector file → corpus articles, into an EXISTING running job
    (shared by the single-file core and the batch core).

    Counters, commit per record, progress in ``result_json`` — for the batch,
    plus ``file_meta`` = {file_index, file_count, file_name} (1-based, R5).
    ``total`` = the file's record count (a first pass over the same iterator).
    The caller finalizes the job (single file: _finish_success right away;
    batch: only after the last file) and consumes the file (unlink)."""
    from app.connectors import iter_records

    cap = get_settings().import_max_articles
    if cap <= 0:
        cap = UNLIMITED  # 0 = unlimited, cf. app.pubmed._esearch_max (same env var)
    # Identity / DOI / PMID préappel (même requête que ``_do_import``) : dédup
    # des ré-imports de cette source + rattachement inter-sources par DOI
    # (spec 2026-12-04-istex-connector §3.6).
    rows = (
        await session.execute(
            select(Article.source, Article.native_id, Article.doi, Article.pmid).where(
                Article.project_id == project.id
            )
        )
    ).all()
    present = {nid for src, nid, _doi, _pmid in rows if src == connector_code and nid}
    doi_owners: dict[str, set] = {}
    pmid_owners: dict[str, set] = {}
    for src, nid, doi, pmid in rows:
        if key := clean_doi(doi):
            doi_owners.setdefault(key, set()).add((src, nid))
        if pmid:
            pmid_owners.setdefault(pmid, set()).add((src, nid))

    # First pass over the same iterator: the file's record count (the progress
    # bar's done/total, R5 — the connector streams, there is no header count).
    total = sum(1 for _ in iter_records(connector_code, file_path))
    imported = failed = done = duplicates = duplicates_doi = 0
    truncated = False
    # DOIs carried by a record of THIS file: a second one is skipped (attachment
    # only targets existing rows), same semantics as ``_do_import``.
    import_dois: set[str] = set()
    batch: list[Article] = []

    async def progress() -> None:
        job.result_json = {
            "phase": "importing",
            "done": done,
            "total": total,
            "imported": imported,
            "failed": failed,
            "duplicates": duplicates,
            **(file_meta or {}),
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
        doi = clean_doi(record.get("doi"))
        others = doi_owners.get(doi, set()) if doi else set()
        if others:
            # DOI carried by an existing identity (archi § 3) : attachment to the
            # row (empty fields filled, never overwritten) — no insertion.
            link_meta = dict(record) | {"language": record.get("original_language")}
            link_meta.pop("pmcid", None)  # spec §3.6 : pas de pmcid/fulltext_url côté fichiers
            if link_meta.get("pmid") and link_meta["pmid"] in pmid_owners:
                link_meta["pmid"] = None  # PMID owned by another row: never copied
            applied = await _link_doi_article(session, project.id, link_meta, others, None, None)
            await session.commit()  # persisté tout de suite (comme les progress de _do_import)
            if applied:
                # Audit K3 (2026-12-08) : le PMID libre recopié sur la ligne
                # rattachée est possédé dès maintenant — sans cet enregistrement
                # pmid_owners est périmé et une notice ultérieure du fichier le
                # ré-insère (uq_articles_project_pmid → IntegrityError, lot perdu).
                pmid_owners.setdefault(applied, set()).add((connector_code, native_id))
            duplicates_doi += 1
            continue
        if doi and doi in import_dois:
            # A record of this same import already carries the DOI: skip.
            duplicates_doi += 1
            continue
        pmid = record.get("pmid")
        if pmid and pmid in pmid_owners:
            # Audit K3 (2026-12-08) : PMID déjà possédé (base, notice plus tôt
            # dans ce fichier, ou recopié par un rattachement) — la notice est
            # SAUTÉE et journalisée, jamais ré-insérée (uq_articles_project_pmid).
            logger.warning(
                "connector import: PMID %s already owned in project %s — record %s/%s skipped",
                pmid,
                project.id,
                connector_code,
                native_id,
            )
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
                    doi=doi,
                    pmid=pmid,
                    pmcid=record.get("pmcid"),
                    authors=record.get("authors") or None,
                    original_language=record.get("original_language") or "en",
                    fulltext_source=connector_code,
                    # spec 2026-12-06 §5: same filter as the other imports — only
                    # http(s) survives (javascript: would be a stored-XSS vector).
                    fulltext_url=safe_fulltext_url(record.get("fulltext_url")),
                    sections=record.get("sections") or None,
                    methods_text=record.get("methods_text") or None,
                )
            )
            present.add(native_id)
            if doi:
                import_dois.add(doi)
            if pmid:
                pmid_owners.setdefault(pmid, set()).add((connector_code, native_id))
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
    return {
        "imported": imported,
        "failed": failed,
        "duplicates": duplicates,
        "total_count": done,
        "truncated": truncated,
    } | ({"duplicates_doi": duplicates_doi} if duplicates_doi else {})
