"""Massive inference routes (MODULE 4, lot 5).

Read (status): member of the project. Trigger: LEAD of the project, rate limiting per
IP + "one PENDING/RUNNING job per project" guard + "FROZEN project" guard.

The status of the last job + the key statistics are exposed via
``GET /projects/{id}/inference`` (in-app notifications by polling).
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.api.v1.auth import _rate_limit_dependency
from app.api.v1.projects import _require_project_member
from app.api.v1.prompts import ensure_prompt
from app.celery_app import celery_app
from app.db.models import (
    Article,
    ArticlePrediction,
    InferenceJob,
    InferenceJobStatus,
    Project,
    ProjectMember,
    ProjectMemberRole,
    ProjectStatus,
    PromptTemplate,
    Search,
    User,
    UserRole,
)
from app.model_access import usable_models
from app.searches import get_search, in_search, job_blind, job_in_search, resolve_search
from app.tasks.inference import inference_task

router = APIRouter(prefix="/projects", tags=["inference"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_user)]

INFERENCE_RATE_LIMIT = 5


class InferenceCreate(BaseModel):
    prompt_template_id: uuid.UUID | None = None  # default: prompt generated from the question
    model: str = Field(min_length=1)
    prefilter_model: str | None = None  # stage 1: small model on title + abstract, optional
    resume: bool = False  # resumes the last interrupted analysis (skips the articles already done)
    search_id: uuid.UUID | None = None  # analyzed search (default: the initial search)
    gold_examples: int = Field(default=0, ge=0, le=20)  # gold examples added to the prompt
    instructions: str | None = Field(  # instruction added to the prompt
        default=None, max_length=2000
    )
    # score the results against the gold (batch articles in the gold)
    validate_with_gold: bool = False
    # Named output (R4): the run's name (absent: auto YYMMDD-n, R2)
    name: str | None = Field(default=None, max_length=100)
    # Overwrite an existing run of the search (R5): re-prompts on its definition,
    # takes its name, and replaces it (job + predictions deleted)
    overwrite_job_id: uuid.UUID | None = None


async def _require_lead(db: AsyncSession, project_id: uuid.UUID, user: User) -> None:
    if user.role == UserRole.ADMIN:
        return
    member = await db.get(ProjectMember, (project_id, user.id))
    if member is None or member.role_in_project != ProjectMemberRole.LEAD:
        raise HTTPException(status_code=403, detail="lead required")


async def _next_run_name(db: AsyncSession, project_id: uuid.UUID, scope: Search) -> str:
    """Auto run name (R2): ``YYMMDD-n`` (launch day, UTC), n = smallest free rank
    among the run names of THIS search (not of the project)."""
    prefix = datetime.now(UTC).strftime("%y%m%d")
    taken = set(
        (
            await db.execute(
                select(InferenceJob.name).where(
                    InferenceJob.project_id == project_id,
                    in_search(InferenceJob.search_id, scope),
                )
            )
        )
        .scalars()
        .all()
    )
    n = 1
    while f"{prefix}-{n}" in taken:
        n += 1
    return f"{prefix}-{n}"


async def _prepare_run(
    db: AsyncSession,
    project_id: uuid.UUID,
    scope: Search,
    name: str | None,
    overwrite_job_id: uuid.UUID | None,
) -> tuple[str, InferenceJob | None]:
    """The run's name (R1/R2/R4) and, in overwrite mode, the target to delete (R5).

    422: name + overwrite_job_id together; 404: the target is not of this search
    (generic: its existence is not leaked); 409: the target is in progress, or
    the name is already taken in the search (API-level uniqueness, R1).
    """
    if overwrite_job_id is not None:
        if name is not None:
            raise HTTPException(status_code=422, detail="name and overwrite_job_id are exclusive")
        target = await db.get(InferenceJob, overwrite_job_id)
        if target is None or target.project_id != project_id or not job_in_search(target, scope):
            raise HTTPException(status_code=404, detail="job not in this search")
        if target.status in (InferenceJobStatus.PENDING, InferenceJobStatus.RUNNING):
            raise HTTPException(status_code=409, detail="job in progress")
        return target.name or await _next_run_name(db, project_id, scope), target
    run_name = (name or "").strip()
    if not run_name:
        return await _next_run_name(db, project_id, scope), None
    dup = (
        await db.execute(
            select(InferenceJob.id)
            .where(
                InferenceJob.project_id == project_id,
                in_search(InferenceJob.search_id, scope),
                InferenceJob.name == run_name,
            )
            .limit(1)
        )
    ).first()
    if dup is not None:
        raise HTTPException(status_code=409, detail="run name already taken")
    return run_name, None


async def _job_prediction_stats(db: AsyncSession, job_ids: list[uuid.UUID]) -> dict:
    """{job_id: (n_predictions, {status: n})} of the jobs' predictions in ONE
    GROUP BY (no N+1); a NULL status counts as "NONE"."""
    stats: dict[uuid.UUID, tuple[int, dict]] = {jid: (0, {}) for jid in job_ids}
    if stats:
        rows = (
            await db.execute(
                select(
                    ArticlePrediction.inference_job_id,
                    ArticlePrediction.status,
                    func.count(),
                )
                .where(ArticlePrediction.inference_job_id.in_(list(job_ids)))
                .group_by(ArticlePrediction.inference_job_id, ArticlePrediction.status)
            )
        ).all()
        for jid, st, n in rows:
            assert jid is not None  # filtré par in_(job_ids), tous non-None
            total, by_status = stats[jid]
            stats[jid] = (total + n, {**by_status, st or "NONE": n})
    return {jid: (t, m) for jid, (t, m) in stats.items()}


def _job_payload(job: InferenceJob, preds: tuple[int, dict] = (0, {}), mask: bool = False) -> dict:
    n_predictions, breakdown = preds
    return {
        "id": str(job.id),
        "project_id": str(job.project_id) if job.project_id else None,
        "prompt_template_id": str(job.prompt_template_id) if job.prompt_template_id else None,
        "model_used": job.model_used,
        "prefilter_model": job.prefilter_model,
        "model_info": job.model_info,  # frozen snapshot (no secret by construction)
        "search_id": str(job.search_id) if job.search_id else None,
        "name": job.name,  # None = run predating the feature (legacy)
        "definition_hash": job.definition_hash,  # frozen at creation (None: no hash on the search)
        "n_predictions": n_predictions,
        "breakdown": {} if mask else breakdown,  # mask (blind): no distribution of the AI answers
        "status": job.status,
        "result": None if mask else job.result_json,
        "error": job.error,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


@router.post(
    "/{project_id}/inference",
    status_code=202,
    dependencies=[Depends(_rate_limit_dependency("inference", INFERENCE_RATE_LIMIT))],
)
async def trigger_inference(
    project_id: uuid.UUID, payload: InferenceCreate, db: DbDep, user: UserDep
) -> dict:
    """Triggers the massive inference (Celery task). 202 {job_id, status}."""
    project = await _require_project_member(db, project_id, user)
    await _require_lead(db, project_id, user)
    # Guard: the corpus must be FROZEN (reproducibility, spec MODULE 2/4).
    if project.status not in (ProjectStatus.FROZEN, ProjectStatus.COMPLETED):
        raise HTTPException(status_code=409, detail="project corpus not frozen")
    scope = await get_search(db, project, payload.search_id)
    if scope.schedule_state == "waiting":
        raise HTTPException(status_code=409, detail="search is scheduled: it starts by itself")
    run_name, target = await _prepare_run(
        db, project_id, scope, payload.name, payload.overwrite_job_id
    )
    if payload.prompt_template_id is None:
        prompt = await ensure_prompt(db, project, scope, payload.instructions)
    else:
        prompt = await db.get(PromptTemplate, payload.prompt_template_id)
        if prompt is None or prompt.project_id != project_id:
            raise HTTPException(status_code=422, detail="prompt template not in this project")
    if target is not None:
        # R5: the new run re-prompts on the TARGET run's frozen definition
        # (its prompt + options), not on the search's last analysis
        target_prompt = (
            await db.get(PromptTemplate, target.prompt_template_id)
            if target.prompt_template_id
            else None
        )
        if target_prompt is not None:
            prompt = target_prompt
        options = target.options
    else:
        options = {"gold_examples": payload.gold_examples, "validate": payload.validate_with_gold}
    # The model is referenced by name (model_used): check that it is registered.
    # Only the models accessible to this LEAD in this project are launchable (resources).
    if not await usable_models(db, user, [payload.model], project_id):
        raise HTTPException(status_code=422, detail="unknown model")
    if payload.prefilter_model and not await usable_models(
        db, user, [payload.prefilter_model], project_id
    ):
        raise HTTPException(status_code=422, detail="unknown prefilter_model")
    active = (
        await db.execute(
            select(InferenceJob.id)
            .where(
                InferenceJob.project_id == project_id,
                InferenceJob.status.in_([InferenceJobStatus.PENDING, InferenceJobStatus.RUNNING]),
            )
            .limit(1)
        )
    ).first()
    if active is not None:
        raise HTTPException(status_code=409, detail="inference already in progress")
    resume_after = None
    if payload.resume:
        last = (
            (
                await db.execute(
                    select(InferenceJob)
                    .where(
                        InferenceJob.project_id == project_id,
                        in_search(InferenceJob.search_id, scope),
                    )
                    .order_by(InferenceJob.created_at.desc(), InferenceJob.id.desc())
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        if last is None or last.status != InferenceJobStatus.FAILED:
            raise HTTPException(status_code=409, detail="no interrupted analysis to resume")
        if last.prompt_template_id != prompt.id:
            raise HTTPException(status_code=409, detail="question changed: cannot resume")
        resume_after = last.resume_after or last.created_at
    job = InferenceJob(
        project_id=project_id,
        search_id=scope.id,
        name=run_name,
        definition_hash=scope.definition_hash,  # R3: frozen at creation
        options=options,
        resume_after=resume_after,
        prompt_template_id=prompt.id,
        model_used=payload.model,
        prefilter_model=payload.prefilter_model,
        status=InferenceJobStatus.PENDING,
        created_by=user.id,
    )
    db.add(job)
    if target is not None:
        # R5: the target run is replaced — its predictions + the job go in the
        # SAME transaction (the SET NULL FK must not orphan them on the search)
        await db.execute(
            delete(ArticlePrediction).where(ArticlePrediction.inference_job_id == target.id)
        )
        await db.delete(target)
    await db.commit()
    await db.refresh(job)
    result = inference_task.delay(str(job.id))
    status = result.state if celery_app.conf.task_always_eager else "PENDING"
    return {"job_id": str(job.id), "status": status, "name": run_name}


class RerunCreate(BaseModel):
    model: str = Field(min_length=1)  # the model to re-run with (from the user's registry)
    # Named output (R4): absent -> auto YYMMDD-n (R2), even for a plain re-run
    name: str | None = Field(default=None, max_length=100)
    # Overwrite an existing run of the search (R5): same rules as the trigger
    overwrite_job_id: uuid.UUID | None = None


@router.post(
    "/{project_id}/searches/{search_id}/rerun",
    status_code=202,
    dependencies=[Depends(_rate_limit_dependency("inference", INFERENCE_RATE_LIMIT))],
)
async def rerun_inference(
    project_id: uuid.UUID,
    search_id: uuid.UUID,
    payload: RerunCreate,
    db: DbDep,
    user: UserDep,
) -> dict:
    """Re-run the same search with another model (spec 2026-11-07 §2).

    Creates a NEW inference job on the same lot, inheriting the prompt + options
    of the last analysis; previous predictions are kept (each carries its job).
    """
    project = await _require_project_member(db, project_id, user)
    await _require_lead(db, project_id, user)
    if project.status not in (ProjectStatus.FROZEN, ProjectStatus.COMPLETED):
        raise HTTPException(status_code=409, detail="project corpus not frozen")
    scope = await get_search(db, project, search_id)
    run_name, target = await _prepare_run(
        db, project_id, scope, payload.name, payload.overwrite_job_id
    )
    active = (
        await db.execute(
            select(InferenceJob.id)
            .where(
                InferenceJob.project_id == project_id,
                InferenceJob.status.in_([InferenceJobStatus.PENDING, InferenceJobStatus.RUNNING]),
            )
            .limit(1)
        )
    ).first()
    if active is not None:
        raise HTTPException(status_code=409, detail="inference already in progress")
    if not await usable_models(db, user, [payload.model], project_id):
        raise HTTPException(status_code=422, detail="unknown model")
    if target is not None:
        base = target  # R5: the target run's definition, not the search's last analysis
    else:
        base = (
            (
                await db.execute(
                    select(InferenceJob)
                    .where(
                        InferenceJob.project_id == project_id,
                        in_search(InferenceJob.search_id, scope),
                    )
                    .order_by(InferenceJob.created_at.desc(), InferenceJob.id.desc())
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        if base is None:
            raise HTTPException(status_code=409, detail="no analysis to re-run")
    job = InferenceJob(
        project_id=project_id,
        search_id=scope.id,
        name=run_name,
        definition_hash=scope.definition_hash,  # R3: frozen at creation
        options=base.options,  # inherited (gold examples, validation)
        prompt_template_id=base.prompt_template_id,
        model_used=payload.model,
        status=InferenceJobStatus.PENDING,
        created_by=user.id,
    )
    db.add(job)
    if target is not None:
        # R5: the target run is replaced — same transaction as the trigger
        await db.execute(
            delete(ArticlePrediction).where(ArticlePrediction.inference_job_id == target.id)
        )
        await db.delete(target)
    await db.commit()
    await db.refresh(job)
    result = inference_task.delay(str(job.id))
    status = result.state if celery_app.conf.task_always_eager else "PENDING"
    return {"job_id": str(job.id), "status": status, "name": run_name}


def _model_info(job: InferenceJob) -> dict:
    main = (job.model_info or {}).get("main") or {}
    return {"name": job.model_used, "version": main.get("version")}


@router.get("/{project_id}/searches/{search_id}/comparison")
async def compare_jobs(
    project_id: uuid.UUID,
    search_id: uuid.UUID,
    job_a: uuid.UUID,
    job_b: uuid.UUID,
    db: DbDep,
    user: UserDep,
) -> dict:
    """Compares two inference jobs of the same search, article by article (spec §3).

    The denominator is the INTERSECTION of the two lots; articles predicted by
    only one job are excluded (counted in ``n_excluded``). Agreement is measured
    on the main field, normalized ("oui" == "include" == true).
    """
    from app.agreement import field_value, values_agree

    await _require_project_member(db, project_id, user)
    project = await db.get(Project, project_id)
    assert project is not None  # _require_project_member (404)
    scope = await get_search(db, project, search_id)
    if scope.kind == "blind":
        # The comparison would be an oracle on the masked answers (404,
        # never a hint — same guard as the results index).
        raise HTTPException(status_code=404, detail="search not found")
    jobs = {}
    for jid in (job_a, job_b):
        job = await db.get(InferenceJob, jid)
        if job is None or job.project_id != project_id or not job_in_search(job, scope):
            raise HTTPException(status_code=404, detail="job not in this search")
        jobs[jid] = job

    async def preds(job_id: uuid.UUID) -> dict[uuid.UUID, ArticlePrediction]:
        rows = (
            (
                await db.execute(
                    select(ArticlePrediction).where(ArticlePrediction.inference_job_id == job_id)
                )
            )
            .scalars()
            .all()
        )
        return {p.article_id: p for p in rows if p.article_id is not None}

    pred_a, pred_b = await preds(job_a), await preds(job_b)
    common = sorted(set(pred_a) & set(pred_b))
    titles: dict[str, str | None] = {}
    if common:
        rows = (
            await db.execute(select(Article.id, Article.title).where(Article.id.in_(common)))
        ).all()
        titles = {r.id: r.title for r in rows}
    rows_out, disagreements, n_agree = [], [], 0
    for aid in common:
        pa, pb = pred_a[aid], pred_b[aid]
        va = field_value(pa.decision_json, scope.fields)
        vb = field_value(pb.decision_json, scope.fields)
        agree = values_agree(va, vb)
        if agree:
            n_agree += 1
        row = {
            "article_id": aid,
            "title": titles.get(aid),
            "decision_a": va,
            "decision_b": vb,
            "confidence_a": pa.confidence_score,
            "confidence_b": pb.confidence_score,
            "agree": agree,
        }
        rows_out.append(row)
        if not agree:
            disagreements.append(
                {k: row[k] for k in ("article_id", "title", "decision_a", "decision_b")}
            )
    n = len(common)
    return {
        "n": n,
        "n_agree": n_agree,
        "agreement": round(n_agree / n, 4) if n else None,
        "model_a": _model_info(jobs[job_a]),
        "model_b": _model_info(jobs[job_b]),
        "n_excluded": len(pred_a) + len(pred_b) - 2 * n,
        "rows": rows_out,
        "disagreements": disagreements,
    }


@router.get("/{project_id}/searches/{search_id}/jobs")
async def list_search_jobs(
    project_id: uuid.UUID,
    search_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
) -> dict:
    """The inference jobs of a search, newest first (comparison selector, spec §4)."""
    project = await _require_project_member(db, project_id, user)
    scope = await get_search(db, project, search_id)
    rows = (
        (
            await db.execute(
                select(InferenceJob)
                .where(
                    InferenceJob.project_id == project_id, in_search(InferenceJob.search_id, scope)
                )
                .order_by(InferenceJob.created_at.desc(), InferenceJob.id.desc())
            )
        )
        .scalars()
        .all()
    )
    stats = await _job_prediction_stats(db, [j.id for j in rows])
    blind = scope.kind == "blind"  # blind: no distribution of the AI answers
    return {"jobs": [_job_payload(j, stats.get(j.id, (0, {})), mask=blind) for j in rows]}


@router.delete("/{project_id}/searches/{search_id}/jobs/{job_id}", status_code=204)
async def delete_run(
    project_id: uuid.UUID, search_id: uuid.UUID, job_id: uuid.UUID, db: DbDep, user: UserDep
) -> None:
    """Deletes a run: the job + its predictions (R8). 404 if the job is not of
    this search (generic: its existence is not leaked); 409 if it is in
    progress. The search-level re-reads and gold are untouched."""
    project = await _require_project_member(db, project_id, user)
    await _require_lead(db, project_id, user)
    scope = await get_search(db, project, search_id)
    job = await db.get(InferenceJob, job_id)
    if job is None or job.project_id != project_id or not job_in_search(job, scope):
        raise HTTPException(status_code=404, detail="job not in this search")
    if job.status in (InferenceJobStatus.PENDING, InferenceJobStatus.RUNNING):
        raise HTTPException(status_code=409, detail="job in progress")
    await db.execute(delete(ArticlePrediction).where(ArticlePrediction.inference_job_id == job.id))
    await db.delete(job)
    await db.commit()


CANCELLED = "cancelled"  # job.error of a manually stopped analysis (status FAILED, resumable)


@router.post("/{project_id}/inference/cancel")
async def cancel_inference(project_id: uuid.UUID, db: DbDep, user: UserDep) -> dict:
    """Stops the analysis in progress (or pending). Already-analyzed articles are kept;
    "Resume" continues later. The article being processed finishes first."""
    await _require_project_member(db, project_id, user)
    await _require_lead(db, project_id, user)
    job = (
        (
            await db.execute(
                select(InferenceJob)
                .where(
                    InferenceJob.project_id == project_id,
                    # PAUSED aussi : annuler un job en pause est possible (R8).
                    InferenceJob.status.in_(
                        [
                            InferenceJobStatus.PENDING,
                            InferenceJobStatus.RUNNING,
                            InferenceJobStatus.PAUSED,
                        ]
                    ),
                )
                .order_by(InferenceJob.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if job is None:
        raise HTTPException(status_code=409, detail="no analysis in progress")
    if await job_blind(db, job):
        # The returned payload (breakdown, result) is an oracle on the masked
        # answers — 404, never a hint (same guard as the results index).
        raise HTTPException(status_code=404, detail="search not found")
    job.status = InferenceJobStatus.FAILED
    job.error = CANCELLED
    job.completed_at = datetime.now(UTC)
    await db.commit()
    stats = await _job_prediction_stats(db, [job.id])
    return _job_payload(job, stats.get(job.id, (0, {})))


async def _pausable_job(
    db: AsyncSession, project_id: uuid.UUID, job_id: uuid.UUID, user: User
) -> InferenceJob:
    """Charge un job d'analyse pour pause/resume (spec 2026-12-08-pause-reprise-jobs
    §5.1) : 404 job inconnu ou recherche blind (même garde que cancel, R8),
    403 job d'un autre projet."""
    await _require_project_member(db, project_id, user)
    await _require_lead(db, project_id, user)
    job = await db.get(InferenceJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    if job.project_id != project_id:
        raise HTTPException(status_code=403, detail="job not in this project")
    if await job_blind(db, job):
        raise HTTPException(status_code=404, detail="search not found")
    return job


@router.post("/{project_id}/inference/jobs/{job_id}/pause")
async def pause_inference_job(
    project_id: uuid.UUID, job_id: uuid.UUID, db: DbDep, user: UserDep
) -> dict:
    """Met en pause une analyse PENDING/RUNNING (R1) : le worker s'arrête à la
    frontière d'article suivante (même chemin que cancel, R2) ; les prédictions
    déjà faites sont conservées (R3)."""
    job = await _pausable_job(db, project_id, job_id, user)
    if job.status not in (InferenceJobStatus.PENDING, InferenceJobStatus.RUNNING):
        raise HTTPException(status_code=409, detail="job cannot be paused")
    job.status = InferenceJobStatus.PAUSED
    await db.commit()
    return {"job_id": str(job.id), "status": job.status}


@router.post(
    "/{project_id}/inference/jobs/{job_id}/resume",
    dependencies=[Depends(_rate_limit_dependency("inference", INFERENCE_RATE_LIMIT))],
)
async def resume_inference_job(
    project_id: uuid.UUID, job_id: uuid.UUID, db: DbDep, user: UserDep
) -> dict:
    """Reprend une analyse en pause (R4) : le MÊME job est re-queue depuis son
    checkpoint (resume_after = created_at s'il n'est pas déjà posé — mécanisme
    existant du trigger resume). R5 : garde « une analyse à la fois » + rate-limit
    miroir du trigger. Risque hérité (R6) : broker down au resume → job PENDING
    orphelin, exactement comme au trigger."""
    job = await _pausable_job(db, project_id, job_id, user)
    if job.status != InferenceJobStatus.PAUSED:
        raise HTTPException(status_code=409, detail="job is not paused")
    active = (
        await db.execute(
            select(InferenceJob.id)
            .where(
                InferenceJob.project_id == project_id,
                InferenceJob.status.in_([InferenceJobStatus.PENDING, InferenceJobStatus.RUNNING]),
            )
            .limit(1)
        )
    ).first()
    if active is not None:
        raise HTTPException(status_code=409, detail="inference already in progress")
    job.resume_after = job.resume_after or job.created_at
    job.status = InferenceJobStatus.PENDING
    await db.commit()
    inference_task.delay(str(job.id))
    return {"job_id": str(job.id), "status": job.status}


@router.get("/{project_id}/inference")
async def get_inference(
    project_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    search: uuid.UUID | None = None,
    active: bool = False,
) -> dict:
    """Status of the last inference job of the search + statistics (in-app notifications).

    ``active``: the project's job in progress (all searches), else ``{"job": null}`` - one
    analysis at a time per project."""
    project = await _require_project_member(db, project_id, user)
    scope = await resolve_search(db, project, search)
    if active:
        where = [
            InferenceJob.project_id == project_id,
            InferenceJob.status.in_([InferenceJobStatus.PENDING, InferenceJobStatus.RUNNING]),
        ]
    else:
        if scope is None:
            # no default search (R9) and no explicit one: no scoped job can exist
            return {"job": None}
        where = [InferenceJob.project_id == project_id, in_search(InferenceJob.search_id, scope)]
    job = (
        (
            await db.execute(
                select(InferenceJob)
                .where(*where)
                .order_by(InferenceJob.created_at.desc(), InferenceJob.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if job is None:
        return {"job": None}
    if await job_blind(db, job):
        # The payload (breakdown, result) is an oracle on the masked answers —
        # 404, never a hint (same guard as the results index).
        raise HTTPException(status_code=404, detail="search not found")
    stats = await _job_prediction_stats(db, [job.id])
    return {"job": _job_payload(job, stats.get(job.id, (0, {})))}
