"""Shared loader of the exports: one query pass for the whole lot (spec 2026-12-17 §2).

Extracted from ``app.api.v1.export._load`` — the sync xlsx route, the async xlsx
task and the RO-Crate all load their data through here. Behaviour is identical
to the former ``_load`` (blind mask, ``in_search`` on the satellite tables,
server-side lot subquery — never a materialized id list: a lot of 62 085
articles exceeds the 32 767 bind parameters of asyncpg).
"""

import hashlib
from dataclasses import dataclass

from sqlalchemy import false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import crate
from app.core.config import get_settings
from app.db.models import (
    Article,
    ArticlePrediction,
    HumanAnnotation,
    ImportJob,
    InferenceJob,
    User,
)
from app.searches import default_search, in_search, job_blind, lot_condition


@dataclass
class ExportData:
    """Everything the workbook builders need for one export scope."""

    articles: list[Article]
    preds: dict  # {article id: last prediction of the search}
    annos: dict  # {article id: [annotations of the search]}
    import_jobs: list[ImportJob]
    inf_job: InferenceJob | None
    blind: bool  # the inf_job's search is blind: its breakdown never leaves


async def load_export_data(
    db: AsyncSession, project, search=None, user=None, where=None
) -> ExportData:
    """Articles + last prediction / annotations per article + jobs, those of ``search``
    (default: the whole initial search).

    Blind search: per-caller annotation mask — if the requester no longer exists
    (orphan job), no human annotation is returned."""
    search = search or await default_search(db, project)
    articles = (
        (
            await db.execute(
                select(Article)
                .where(*(where or [lot_condition(search)]))
                .order_by(Article.created_at, Article.id)
            )
        )
        .scalars()
        .all()
    )
    ids = [a.id for a in articles]
    # Pas d'`article_id IN (ids)` matérialisé : un lot de 62 085 articles dépasse les
    # 32 767 paramètres bind d'asyncpg (même classe que le fix resume, tasks/inference.py)
    # — le filtre lot part en sous-requête serveur, nombre de paramètres constant.
    lot = select(Article.id).where(*(where or [lot_condition(search)]))
    preds: dict = {}
    annos: dict = {}
    if ids:
        for p in (
            await db.execute(
                select(ArticlePrediction)
                .where(
                    ArticlePrediction.article_id.in_(lot),
                    in_search(ArticlePrediction.search_id, search),
                )
                .order_by(ArticlePrediction.created_at.nulls_first(), ArticlePrediction.id)
            )
        ).scalars():
            preds[p.article_id] = p  # the most recent wins
        if search.kind == "blind":
            preds = {}  # blind sample: the AI answers do not come out
            # per-caller mask: only the requester's own reviews leave the project —
            # and if the requester no longer exists (orphan job, FK SET NULL),
            # no review leaves the project at all.
            blind_annos = (HumanAnnotation.user_id == user.id,) if user else (false(),)
        else:
            blind_annos = ()
        for h in (
            await db.execute(
                select(HumanAnnotation)
                .where(
                    HumanAnnotation.article_id.in_(lot),
                    in_search(HumanAnnotation.search_id, search),
                    *blind_annos,
                )
                .order_by(HumanAnnotation.created_at.nulls_first(), HumanAnnotation.id)
            )
        ).scalars():
            annos.setdefault(h.article_id, []).append(h)
        reviewers = {
            u.id: u
            for u in (
                await db.execute(
                    select(User).where(
                        User.id.in_({h.user_id for hs in annos.values() for h in hs if h.user_id})
                    )
                )
            ).scalars()
        }
        salt = get_settings().anon_salt
        for hs in annos.values():
            for h in hs:
                u = reviewers.get(h.user_id)
                h.reviewer = (u.full_name or u.email) if u else None  # name for results.xlsx
                # metadata.json: project-scoped pseudonym, derived from the same salted
                # digest kept at account deletion (``annotator_hash``).
                digest = h.annotator_hash or (
                    hashlib.sha256((salt + u.email).encode("utf-8")).hexdigest() if u else None
                )
                h.reviewer_ref = crate.reviewer_reference(project.id, digest)
    import_jobs = (
        (
            await db.execute(
                select(ImportJob)
                .where(
                    ImportJob.project_id == project.id,
                    or_(ImportJob.kind.is_(None), ImportJob.kind != "fulltext"),
                )
                .order_by(ImportJob.created_at)
            )
        )
        .scalars()
        .all()
    )
    inf_job = (
        (
            await db.execute(
                select(InferenceJob)
                .where(
                    InferenceJob.project_id == project.id,
                    in_search(InferenceJob.search_id, search),
                )
                .order_by(InferenceJob.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    return ExportData(
        articles=articles,
        preds=preds,
        annos=annos,
        import_jobs=import_jobs,
        inf_job=inf_job,
        blind=await job_blind(db, inf_job),
    )
