"""Searches of a project: a question (with its items) asked to a batch of articles.

Several searches per project, on the same batch or on a batch derived from another's results
("the articles where search 1 answered yes"). Read: member. Write: LEAD.
"""

import random
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.api.v1.auth import _rate_limit_dependency
from app.api.v1.projects import (
    STATUS_PATTERN,
    _require_lead_or_admin,
    _require_project_member,
    article_filter,
)
from app.api.v1.semantic_search import VECTORIZE_RATE_LIMIT
from app.db.models import (
    Article,
    ArticlePrediction,
    BenchmarkRun,
    GoldArticle,
    HumanAnnotation,
    InferenceJob,
    Project,
    Search,
    SearchArticle,
    SectionEmbedding,
    User,
    VectorizeProgress,
)
from app.model_access import usable_models
from app.scheduler import selection_dict, start_ready
from app.schema import check_fields
from app.searches import (
    default_origin,
    definition_hash,
    get_search,
    in_search,
    lot_condition,
    next_search_name,
)

router = APIRouter(prefix="/projects", tags=["searches"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_user)]


class Selection(BaseModel):
    """Which articles: all, or those that answer to criteria (on the results of a
    search), a random draw, or a list. Criteria accumulate (AND)."""

    from_search_id: uuid.UUID | None = (
        None  # search whose results we filter (default: the initial one)
    )
    status: str | None = Field(default=None, pattern=STATUS_PATTERN)
    answers: dict[str, str | bool] | None = None  # {item: valeur}
    reviewed: bool | None = None  # reviewed by a human (in from_search)
    has_fulltext: bool | None = None
    q: str | None = Field(
        default=None, max_length=200
    )  # recherche rapide titre / auteurs / PMID / DOI
    confidence_min: float | None = Field(default=None, ge=0, le=1)
    confidence_max: float | None = Field(default=None, ge=0, le=1)
    ids: list[uuid.UUID] | None = Field(default=None, max_length=20000)
    sample_n: int | None = Field(default=None, ge=1, le=20000)  # random sample from the result
    seed: int | None = None  # tirage reproductible


class ScheduleIn(BaseModel):
    """Scheduled analysis: starts when the origin search (``selection.from_search_id``) has
    finished; the batch = its results filtered by ``selection``, or its batch if no criteria."""

    model: str = Field(min_length=1)
    prefilter_model: str | None = None
    instructions: str | None = Field(default=None, max_length=2000)


class SearchCreate(BaseModel):
    name: str | None = Field(default=None, max_length=200)  # vide : AAMMJJ-n
    question: str | None = Field(default=None, max_length=2000)
    fields: list[dict] | None = None
    text_sections: list[str] | None = None
    read_windows: int | None = Field(default=None, ge=1, le=32)
    # standard; tuning (fine-tuning: compare variants); blind (blind re-read sample)
    kind: Literal["standard", "tuning", "blind"] = "standard"
    selection: Selection = Selection()
    schedule: ScheduleIn | None = None  # schedule the analysis after the original search

    @field_validator("fields")
    @classmethod
    def _check(cls, v: list[dict] | None) -> list[dict] | None:
        return None if v is None else check_fields(v)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return (v or "").strip() or None


class SearchUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)


def _is_all(sel: Selection) -> bool:
    return not sel.model_dump(exclude_none=True)


async def select_articles(db: AsyncSession, project: Project, sel: Selection) -> list[uuid.UUID]:
    """Identifiers of the project's articles that answer to ``sel`` (stable order)."""
    import json

    # No explicit origin: the "initial search" — the project's default search,
    # or its settings themselves when it does not exist (R9: no auto-creation).
    if sel.from_search_id is not None:
        src = await get_search(db, project, sel.from_search_id)
    else:
        src = await default_origin(db, project)
    if src.kind == "blind" and any(
        v is not None
        for v in (sel.status, sel.answers, sel.reviewed, sel.confidence_min, sel.confidence_max)
    ):  # otherwise these criteria would be an oracle on the masked answers
        raise HTTPException(status_code=422, detail="criteria unavailable on a blind search")
    answers = json.dumps(sel.answers) if sel.answers else None
    where, _ps, pconf, _pd, _fc, annotated = article_filter(src, sel.status, answers, sel.q)
    on_results = any(
        v is not None
        for v in (
            sel.status,
            sel.answers,
            sel.reviewed,
            sel.confidence_min,
            sel.confidence_max,
            sel.q,
        )
    )
    if on_results:  # criteria on the results (and the batch) of the original search
        cond = list(where)
    elif sel.from_search_id:  # "same batch as this search"
        cond = [lot_condition(src)]
    else:  # no criteria: the whole corpus
        cond = [Article.project_id == project.id]
    if sel.reviewed is True:
        cond.append(annotated)
    elif sel.reviewed is False:
        cond.append(~annotated)
    if sel.has_fulltext is True:
        cond.append(Article.fulltext_source.is_not(None))
    elif sel.has_fulltext is False:
        cond.append(Article.fulltext_source.is_(None))
    if sel.confidence_min is not None:
        cond.append(pconf >= sel.confidence_min)
    if sel.confidence_max is not None:
        cond.append(pconf <= sel.confidence_max)
    if sel.ids:
        cond.append(Article.id.in_(sel.ids))
    ids = list((await db.execute(select(Article.id).where(*cond).order_by(Article.id))).scalars())
    if sel.sample_n and sel.sample_n < len(ids):
        ids = sorted(random.Random(sel.seed).sample(ids, sel.sample_n))
    return ids


async def _stats(db: AsyncSession, s: Search) -> dict:
    lot = (
        await db.execute(select(func.count()).select_from(Article).where(lot_condition(s)))
    ).scalar_one()
    predicted = (
        await db.execute(
            select(func.count(func.distinct(ArticlePrediction.article_id)))
            .join(Article, Article.id == ArticlePrediction.article_id)
            .where(Article.project_id == s.project_id, in_search(ArticlePrediction.search_id, s))
        )
    ).scalar_one()
    reviewed = (
        await db.execute(
            select(func.count(func.distinct(HumanAnnotation.article_id)))
            .join(Article, Article.id == HumanAnnotation.article_id)
            .where(Article.project_id == s.project_id, in_search(HumanAnnotation.search_id, s))
        )
    ).scalar_one()
    breakdown: dict = {}
    to_review = 0
    if s.kind != "blind":  # blind: no distribution of the AI answers
        _where, pstatus, _c, _d, _fc, annotated = article_filter(s, None, None)
        rows = await db.execute(
            select(pstatus, func.count())
            .select_from(Article)
            .where(lot_condition(s))
            .group_by(pstatus)
        )
        breakdown = {(k or "NONE"): n for k, n in rows}
        to_review = (
            await db.execute(
                select(func.count())
                .select_from(Article)
                .where(lot_condition(s), pstatus == "NEEDS_HUMAN_REVIEW", ~annotated)
            )
        ).scalar_one()
    job = (
        (
            await db.execute(
                select(InferenceJob)
                .where(
                    InferenceJob.project_id == s.project_id, in_search(InferenceJob.search_id, s)
                )
                .order_by(InferenceJob.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    bench = (
        (
            await db.execute(
                select(BenchmarkRun)
                .where(BenchmarkRun.search_id == s.id)
                .order_by(BenchmarkRun.created_at.desc(), BenchmarkRun.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    return {
        "lot_size": lot,
        "predicted": predicted,
        "reviewed": reviewed,
        "breakdown": breakdown,  # {AUTO_ACCEPTED, AUTO_REJECTED, NEEDS_HUMAN_REVIEW, NONE}
        "to_review": to_review,  # uncertain, not yet reviewed
        # Latest benchmark run on this lot: lets the analyses list point to it
        # (spec 2026-11-03 pointers) when the lot has no question of its own.
        "last_benchmark": (
            {
                "id": str(bench.id),
                "status": bench.status,
                "created_at": bench.created_at,
            }
            if bench
            else None
        ),
        "last_job": (
            {
                "status": job.status,
                "model": job.model_used,
                "model_version": ((job.model_info or {}).get("main") or {}).get("version"),
            }
            if job
            else None
        ),
    }


def _payload(s: Search, stats: dict, parent: Search | None, author: User | None) -> dict:
    return {
        "id": str(s.id),
        "name": s.name,
        "kind": s.kind,
        "is_default": s.is_default,
        "question": s.question,
        # The search's own items (None: no question -> no answer filters; no
        # fallback to DEFAULT_FIELDS, which would show a legacy hardcoded question).
        "fields": s.fields or [],
        "text_sections": s.text_sections,
        "read_windows": s.read_windows,
        "parent": {"id": str(parent.id), "name": parent.name} if parent else None,
        "parent_spec": s.parent_spec,
        "schedule_state": s.schedule_state,
        "schedule": (
            {k: v for k, v in (s.schedule or {}).items() if k != "selection"}
            if s.schedule
            else None
        ),
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "created_by": (author.full_name or author.email) if author else None,
        **stats,
    }


async def _full_payload(db: AsyncSession, s: Search) -> dict:
    parent = await db.get(Search, s.parent_id) if s.parent_id else None
    author = await db.get(User, s.created_by) if s.created_by else None
    return _payload(s, await _stats(db, s), parent, author)


@router.get("/{project_id}/searches")
async def list_searches(project_id: uuid.UUID, db: DbDep, user: UserDep) -> dict:
    project = await _require_project_member(db, project_id, user)
    rows = (
        (
            await db.execute(
                select(Search)
                .where(Search.project_id == project.id)
                .order_by(Search.is_default.desc(), Search.created_at, Search.id)
            )
        )
        .scalars()
        .all()
    )
    return {"items": [await _full_payload(db, s) for s in rows]}


@router.get("/{project_id}/overview")
async def project_overview(project_id: uuid.UUID, db: DbDep, user: UserDep) -> dict:
    """Overview: global corpus figures (distinct articles, all searches
    together) and state of each search."""
    project = await _require_project_member(db, project_id, user)
    in_project = Article.project_id == project.id

    async def count(stmt) -> int:
        return (await db.execute(stmt)).scalar_one()

    articles = await count(select(func.count()).select_from(Article).where(in_project))
    fulltext = await count(
        select(func.count())
        .select_from(Article)
        .where(in_project, Article.fulltext_source.is_not(None))
    )
    analysed = await count(
        select(func.count(func.distinct(ArticlePrediction.article_id)))
        .join(Article, Article.id == ArticlePrediction.article_id)
        .where(in_project)
    )
    reviewed = await count(
        select(func.count(func.distinct(HumanAnnotation.article_id)))
        .join(Article, Article.id == HumanAnnotation.article_id)
        .where(in_project)
    )
    gold = await count(
        select(func.count(func.distinct(GoldArticle.article_id))).where(
            GoldArticle.project_id == project.id
        )
    )
    rows = (
        (
            await db.execute(
                select(Search)
                .where(Search.project_id == project.id)
                .order_by(Search.is_default.desc(), Search.created_at, Search.id)
            )
        )
        .scalars()
        .all()
    )
    return {
        "articles": articles,
        "fulltext": fulltext,
        "analysed": analysed,
        "reviewed": reviewed,
        "gold": gold,
        "searches": [await _full_payload(db, s) for s in rows],
    }


@router.post("/{project_id}/searches/preview")
async def preview_selection(
    project_id: uuid.UUID, sel: Selection, db: DbDep, user: UserDep
) -> dict:
    """How many articles answer to this selection (before creating the search)."""
    project = await _require_project_member(db, project_id, user)
    return {"count": len(await select_articles(db, project, sel))}


@router.post("/{project_id}/searches", status_code=201)
async def create_search(
    project_id: uuid.UUID, payload: SearchCreate, db: DbDep, user: UserDep
) -> dict:
    """Creates a search. Its default question and items are those of the search the batch is
    derived from (``selection.from_search_id``), else those of the initial search."""
    project = await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)
    sel = payload.selection
    sched = payload.schedule
    # An explicit origin or a schedule needs a REAL search (the lot/parent derive
    # from it); a plain whole-corpus search falls back to the project settings
    # when the project has no default search (R9: no auto-creation).
    if sel.from_search_id is not None or sched is not None:
        origin = await get_search(db, project, sel.from_search_id)
    else:
        origin = await default_origin(db, project)
    if sched is not None:
        if origin.kind == "blind" or payload.kind == "blind":
            raise HTTPException(status_code=422, detail="cannot schedule on a blind search")
        names = [n for n in (sched.model, sched.prefilter_model) if n]
        if len(await usable_models(db, user, names, project_id)) != len(set(names)):
            raise HTTPException(status_code=422, detail="unknown model")
        ids: list = []  # the batch will be computed when the origin finishes
    else:
        ids = await select_articles(db, project, sel)
        if not ids:
            raise HTTPException(status_code=422, detail="selection is empty")
    question = payload.question if payload.question is not None else origin.question
    fields = payload.fields if payload.fields is not None else origin.fields
    sections = payload.text_sections if payload.text_sections is not None else origin.text_sections
    s = Search(
        project_id=project.id,
        name=payload.name or await next_search_name(db, project.id),
        question=(question or "").strip() or None,
        fields=fields,
        text_sections=sections,
        read_windows=payload.read_windows or origin.read_windows,
        kind=payload.kind,
        lot_all=False,
        parent_id=origin.id if (sched or not _is_all(sel)) else None,
        parent_spec=None if _is_all(sel) else sel.model_dump(mode="json", exclude_none=True),
        schedule=(
            {**sched.model_dump(), "selection": selection_dict(sel, origin.id)} if sched else None
        ),
        schedule_state="waiting" if sched else None,
        created_by=user.id,
    )
    s.definition_hash = definition_hash(s.question, s.fields)
    db.add(s)
    await db.flush()
    db.add_all(SearchArticle(search_id=s.id, article_id=i) for i in ids)
    await db.commit()
    if sched:
        await start_ready(db, project)  # the origin may have already finished
    await db.refresh(s)
    return await _full_payload(db, s)


class DuplicateIn(BaseModel):
    target_project_id: uuid.UUID
    name: str | None = Field(default=None, max_length=200)


@router.post("/{project_id}/searches/{search_id}/duplicate", status_code=201)
async def duplicate_search(
    project_id: uuid.UUID,
    search_id: uuid.UUID,
    payload: DuplicateIn,
    db: DbDep,
    user: UserDep,
) -> dict:
    """Duplicate a standard search into another project (spec R1–R5). The copy is a
    fresh ``create_search`` on the target project: same guards, empty-lot 422,
    recalculated definition_hash, whole-corpus snapshot — no logic duplicated. Only
    the question and its items move (no runs, no references, no schedule)."""
    src_project = await _require_project_member(db, project_id, user)
    s = await get_search(db, src_project, search_id)
    if s.kind != "standard":
        raise HTTPException(status_code=422, detail="only standard searches can be duplicated")
    name = (payload.name or "").strip() or s.name  # R5: strip, empty → the source name
    target = SearchCreate(
        name=name,
        question=s.question,
        fields=s.fields,
        text_sections=s.text_sections,
        read_windows=s.read_windows,
        kind="standard",
    )
    return await create_search(payload.target_project_id, target, db, user)


@router.get("/{project_id}/searches/{search_id}")
async def get_search_detail(
    project_id: uuid.UUID, search_id: uuid.UUID, db: DbDep, user: UserDep
) -> dict:
    project = await _require_project_member(db, project_id, user)
    return await _full_payload(db, await get_search(db, project, search_id))


@router.get("/{project_id}/searches/{search_id}/results-index")
async def results_index(
    project_id: uuid.UUID, search_id: uuid.UUID, db: DbDep, user: UserDep
) -> dict:
    """State of the results index (R4/R5): ready | indexing | failed |
    not_started | empty + the progress figures. The project's single
    ``vectorize_progress`` row is shared with the corpus scope — a corpus run
    in flight reads as ``indexing`` (visible trade-off, no composite key)."""
    project = await _require_project_member(db, project_id, user)
    s = await get_search(db, project, search_id)
    if s.kind == "blind":
        # The results index would be an oracle on the masked answers (404,
        # never a hint — same guard as the results-mode chat).
        raise HTTPException(status_code=404, detail="search not found")
    n = (
        await db.execute(
            select(func.count())
            .select_from(SectionEmbedding)
            .where(SectionEmbedding.search_id == s.id)
        )
    ).scalar_one()
    prog = await db.scalar(
        select(VectorizeProgress).where(VectorizeProgress.project_id == s.project_id)
    )
    if prog is not None and prog.status == "RUNNING":
        return {"status": "indexing", "done": prog.done, "total": prog.total}
    if n > 0:
        return {"status": "ready", "done": n, "total": n}
    if prog is not None and prog.status == "ERROR":
        return {"status": "failed", "done": prog.done, "total": prog.total}
    if prog is not None and prog.status == "DONE":
        return {"status": "empty", "done": 0, "total": prog.total}
    return {"status": "not_started", "done": 0, "total": 0}


@router.post(
    "/{project_id}/searches/{search_id}/results-index",
    dependencies=[Depends(_rate_limit_dependency("vectorize", VECTORIZE_RATE_LIMIT))],
)
async def index_results(
    project_id: uuid.UUID, search_id: uuid.UUID, db: DbDep, user: UserDep
) -> dict:
    """Re-triggers the results indexing pass (retry on failure — lead only)."""
    project = await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)
    s = await get_search(db, project, search_id)
    if s.kind == "blind":
        # Indexing a blind lot would be an oracle on the masked answers.
        raise HTTPException(status_code=404, detail="search not found")
    from app.tasks.vectorize import vectorize_task

    vectorize_task.delay(str(project_id), search_id=str(s.id))
    return {"status": "started"}


@router.patch("/{project_id}/searches/{search_id}")
async def update_search(
    project_id: uuid.UUID, search_id: uuid.UUID, payload: SearchUpdate, db: DbDep, user: UserDep
) -> dict:
    project = await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)
    s = await get_search(db, project, search_id)
    if payload.name is not None:
        s.name = payload.name.strip() or s.name
    await db.commit()
    return await _full_payload(db, s)


@router.delete("/{project_id}/searches/{search_id}", status_code=204)
async def delete_search(
    project_id: uuid.UUID, search_id: uuid.UUID, db: DbDep, user: UserDep
) -> None:
    """Deletes the search with its results, re-reads, analyses and references. The
    references (gold) are kept: attached to a sibling of the same definition, or
    project-global (search_id NULL) when the initial search is deleted without one."""
    project = await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)
    s = await get_search(db, project, search_id)
    # The gold is shared by the searches with the same question: we attach it to one of them
    # rather than erase it with this search.
    heir = (
        await db.execute(
            select(Search.id)
            .where(
                Search.project_id == project.id,
                Search.definition_hash == s.definition_hash,
                Search.id != s.id,
            )
            .order_by(Search.is_default.desc(), Search.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    if heir is not None:
        await db.execute(
            update(GoldArticle).where(GoldArticle.search_id == s.id).values(search_id=heir)
        )
    elif s.is_default:
        # The initial search's references stay project-global (NULL rows: gold_condition).
        await db.execute(
            update(GoldArticle).where(GoldArticle.search_id == s.id).values(search_id=None)
        )
    await db.delete(s)
    await db.commit()
