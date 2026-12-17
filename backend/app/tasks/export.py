"""Background exports (RO-Crate zip, tabular xlsx | csv | csv.gz): the file is
written to EXPORT_DIR, e-mail at the end.

Same schema as inference: sync Celery wrapper → thread + ``asyncio.run``. Files
older than 7 days are purged at each new export and by the periodic maintenance.
"""

import asyncio
import logging
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.celery_app import celery_app
from app.core.config import get_settings
from app.db.models import Article, ArticlePrediction, ExportJob, Project, User
from app.i18n import t
from app.searches import ScopedProject, get_search, in_search, lot_condition
from app.tasks import inference as _inf

logger = logging.getLogger(__name__)

KEEP_DAYS = 7
_session_factory_override: async_sessionmaker[AsyncSession] | None = None


@celery_app.task(name="diggypaper.export_crate")
def export_task(export_job_id: str) -> dict:
    """Sync Celery wrapper: the async core runs in a dedicated thread."""
    out: dict = {}
    error: BaseException | None = None

    def _run() -> None:
        nonlocal out, error
        try:
            out = asyncio.run(_run_export(export_job_id))
        except BaseException as exc:
            error = exc

    thread = threading.Thread(target=_run, name="export-crate")
    thread.start()
    thread.join()
    if error is not None:
        raise error
    return out


@celery_app.task(name="diggypaper.export_xlsx")
def xlsx_export_task(export_job_id: str) -> dict:
    """Sync Celery wrapper: the async core runs in a dedicated thread."""
    out: dict = {}
    error: BaseException | None = None

    def _run() -> None:
        nonlocal out, error
        try:
            out = asyncio.run(_run_xlsx_export(export_job_id))
        except BaseException as exc:
            error = exc

    thread = threading.Thread(target=_run, name="export-xlsx")
    thread.start()
    thread.join()
    if error is not None:
        raise error
    return out


async def _purge(session: AsyncSession, directory: Path) -> None:
    """Deletes exports older than KEEP_DAYS days (rows + files)."""
    cutoff = datetime.now(UTC) - timedelta(days=KEEP_DAYS)
    old = (
        (await session.execute(select(ExportJob).where(ExportJob.created_at < cutoff)))
        .scalars()
        .all()
    )
    for job in old:
        if job.filename:
            (directory / job.filename).unlink(missing_ok=True)
        await session.execute(delete(ExportJob).where(ExportJob.id == job.id))
    await session.commit()


async def _notify(
    session: AsyncSession,
    job: ExportJob,
    project: Project | ScopedProject,
    ok: bool,
    stats: dict,
    prefix: str = "export_",
):
    """Email to the requester, in their language (best-effort: never blocking).

    ``prefix``: i18n key family — ``export_`` (RO-Crate: {articles}/{pdf}),
    ``xlsx_export_`` (Excel) or ``csv_export_`` (CSV/gz: {articles}/{predictions});
    the templates pick the stats they use, the extras are ignored by
    ``str.format``."""
    try:
        user = await session.get(User, job.user_id) if job.user_id else None
        mailer = await _inf._make_mailer(session)
        if user is None or not user.email or mailer is None:
            return
        lang = user.language_preference or "en"
        link = f"{get_settings().app_base_url.rstrip('/')}/projects/{project.id}/articles"
        key = "ready" if ok else "failed"
        await mailer.send(
            user.email,
            t(lang, f"{prefix}{key}_subject"),
            t(
                lang,
                f"{prefix}{key}_body",
                project=project.title,
                link=link,
                articles=stats.get("articles", 0),
                pdf=stats.get("pdf", 0),
                predictions=stats.get("predictions", 0),
            ),
        )
    except Exception:
        logger.exception("export: e-mail notification failed (job %s)", job.id)


async def _run_export(
    export_job_id: str,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    directory: str | None = None,
) -> dict:
    from app.api.v1.export import export_dir, write_crate

    session_factory = session_factory or _session_factory_override
    if session_factory is not None:
        factory, engine = session_factory, None
    else:
        engine, factory = _inf._make_session_factory()
    out_dir = Path(directory or export_dir())
    try:
        async with factory() as session:
            job = await session.get(ExportJob, uuid.UUID(export_job_id))
            if job is None:
                raise LookupError(f"export job not found: {export_job_id}")
            if job.status in ("COMPLETED", "FAILED", "RUNNING"):
                return {}  # task redelivered: already closed or already in flight
            project = await session.get(Project, job.project_id)
            assert project is not None  # FK job.project_id
            scope = await get_search(session, project, job.search_id)
            project = ScopedProject(project, scope)
            user = await session.get(User, job.user_id) if job.user_id else None
            if job.user_id is None:
                logger.warning(
                    "export %s: requester no longer exists — blind reviews are masked",
                    job.id,
                )
            job.status, job.result_json = "RUNNING", {"done": 0, "total": 0}
            await session.commit()
            filename = f"{job.id}.zip"
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                await _purge(session, out_dir)
                start = time.monotonic()

                job_ref: ExportJob = job  # capture : le narrowing ne propage pas dans le closure

                async def progress(done: int, total: int) -> None:
                    job_ref.result_json = {"done": done, "total": total}
                    await session.commit()

                tmp = out_dir / f"{filename}.part"
                with tmp.open("wb") as fh:
                    stats = await write_crate(
                        session, project, user.email if user else "", fh, progress, scope, user=user
                    )
                tmp.replace(out_dir / filename)
                job.status, job.filename = "COMPLETED", filename
                job.result_json = {
                    **stats,
                    "size": (out_dir / filename).stat().st_size,
                    "seconds": round(time.monotonic() - start, 1),
                }
                job.completed_at = datetime.now(UTC)
                await session.commit()
            except Exception as exc:
                await session.rollback()
                logger.exception("export failed (job %s)", job.id)
                job = await session.get(ExportJob, job.id)
                assert job is not None  # même job (PK valide)
                job.status, job.error = "FAILED", type(exc).__name__
                job.completed_at = datetime.now(UTC)
                await session.commit()
                (out_dir / f"{filename}.part").unlink(missing_ok=True)
                await _notify(session, job, project, False, {})
                raise
            assert job.result_json is not None  # assigné avant commit
            await _notify(session, job, project, True, job.result_json)
            return job.result_json
    finally:
        if engine is not None:
            await engine.dispose()


async def _run_xlsx_export(
    export_job_id: str,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    directory: str | None = None,
) -> dict:
    """Same skeleton as ``_run_export``: the file is built in the worker (8 Go,
    R10) from the shared loader, written ``.part`` → ``{job.id}{ext}`` (ext per
    kind: .xlsx / .csv / .csv.gz — spec 2026-12-17-export-tabulaire R2), e-mail
    at the end in the format's i18n family (xlsx_export_ / csv_export_)."""
    from app.api.v1.export import build_csv, build_workbook, export_dir
    from app.exports import load_export_data

    session_factory = session_factory or _session_factory_override
    if session_factory is not None:
        factory, engine = session_factory, None
    else:
        engine, factory = _inf._make_session_factory()
    out_dir = Path(directory or export_dir())
    try:
        async with factory() as session:
            job = await session.get(ExportJob, uuid.UUID(export_job_id))
            if job is None:
                raise LookupError(f"export job not found: {export_job_id}")
            if job.status in ("COMPLETED", "FAILED", "RUNNING"):
                return {}  # task redelivered: already closed or already in flight
            project = await session.get(Project, job.project_id)
            assert project is not None  # FK job.project_id
            scope = await get_search(session, project, job.search_id)
            project = ScopedProject(project, scope)
            user = await session.get(User, job.user_id) if job.user_id else None
            if job.user_id is None:
                logger.warning(
                    "xlsx export %s: requester no longer exists — blind reviews are masked",
                    job.id,
                )
            kind = job.kind
            # options stockées par le POST dans result_json (preset /
            # include_unpredicted — aucune colonne dédiée, spec tabulaire R2) :
            # lues puis écrasées par la progression RUNNING.
            opts = job.result_json or {}
            preset = opts.get("preset", "full")
            include_unpredicted = opts.get("include_unpredicted", True)
            job.status, job.result_json = "RUNNING", {"done": 0, "total": 0}
            await session.commit()
            ext = {"xlsx": ".xlsx", "csv": ".csv", "csv.gz": ".csv.gz"}[kind]
            filename = f"{job.id}{ext}"
            prefix = "xlsx_export_" if kind == "xlsx" else "csv_export_"
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                await _purge(session, out_dir)
                start = time.monotonic()
                where = None
                if not include_unpredicted:
                    # R8 : uniquement les articles ayant ≥1 prédiction pour le
                    # search visé (les 3 formats) — sous-requête serveur (jamais
                    # de liste d'ids matérialisée, même raison que le filtre lot
                    # du loader).
                    where = [
                        lot_condition(scope),
                        Article.id.in_(
                            select(ArticlePrediction.article_id).where(
                                in_search(ArticlePrediction.search_id, scope)
                            )
                        ),
                    ]
                data = await load_export_data(
                    session, project, search=scope, user=user, where=where
                )
                # build_workbook/build_csv have no progress callback: the lot size
                # lands once, after the load (R8).
                job.result_json = {"done": 0, "total": len(data.articles)}
                await session.commit()
                tmp = out_dir / f"{filename}.part"
                if kind == "xlsx":
                    blob = await asyncio.to_thread(
                        build_workbook,
                        project,
                        data.articles,
                        data.preds,
                        data.annos,
                        data.import_jobs,
                        data.inf_job,
                        user.email if user else "",
                        data.blind,
                        preset,
                    )
                    tmp.write_bytes(blob)
                else:
                    with tmp.open("wb") as fh:
                        # csv/csv.gz : écriture streaming (gzip niveau 6) — le
                        # fichier complet ne vit jamais en mémoire (R4).
                        await asyncio.to_thread(
                            build_csv,
                            project,
                            data.articles,
                            data.preds,
                            data.annos,
                            fh,
                            preset,
                            kind == "csv.gz",
                        )
                tmp.replace(out_dir / filename)
                job.status, job.filename = "COMPLETED", filename
                job.result_json = {
                    "articles": len(data.articles),
                    "predictions": len(data.preds),
                    "annotated": len(data.annos),
                    "size": (out_dir / filename).stat().st_size,
                    "seconds": round(time.monotonic() - start, 1),
                }
                job.completed_at = datetime.now(UTC)
                await session.commit()
            except Exception as exc:
                await session.rollback()
                logger.exception("xlsx export failed (job %s)", job.id)
                job = await session.get(ExportJob, job.id)
                assert job is not None  # même job (PK valide)
                job.status, job.error = "FAILED", type(exc).__name__
                job.completed_at = datetime.now(UTC)
                await session.commit()
                (out_dir / f"{filename}.part").unlink(missing_ok=True)
                # le rollback a expiré les instances : le projet est relue pour
                # l'e-mail (sans quoi project.title lève un MissingGreenlet avalé
                # par le best-effort et l'e-mail d'échec ne part jamais)
                project = ScopedProject(await session.get(Project, job.project_id), scope)
                await _notify(session, job, project, False, {}, prefix=prefix)
                raise
            assert job.result_json is not None  # assigné avant commit
            await _notify(session, job, project, True, job.result_json, prefix=prefix)
            return job.result_json
    finally:
        if engine is not None:
            await engine.dispose()
