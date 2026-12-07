"""Annotation routes (MODULE 5) - mobile-first annotation viewer.

- GET  /projects/{project_id}/articles/{article_id}            : article alone (methods_text)
- GET  /projects/{project_id}/articles/{article_id}/prediction : most recent prediction
- POST /projects/{project_id}/articles/{article_id}/annotation : annotation submission

Authorization: ``_require_project_member`` -> 403 if the user is not a
member of the project (LEAD/ANNOTATOR) and not a global ADMIN. The article must belong
to the project (404 otherwise) - no cross-project leakage.
"""

import asyncio
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, rate_limit_user
from app.api.v1.projects import (
    _require_lead_or_admin,
    _require_project_member,
    biblio_payload,
    human_payload,
    latest_reviews,
    review_payload,
)
from app.article_text import compose_text
from app.db.models import (
    Article,
    ArticleFile,
    ArticlePrediction,
    HumanAnnotation,
    Project,
    Search,
    User,
)
from app.schema import validate_decision
from app.searches import in_search, resolve_search

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["annotations"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_user)]

_META_KEYS = {"confidence_score", "evidence_quotes", "reasoning_summary", "review_status"}


async def _require_article(
    db: AsyncSession, project_id: uuid.UUID, article_id: uuid.UUID, user: User
) -> Article:
    """Loads the article; 403/404 if not a member of the project, 404 if the article is not in it.

    The 403 (non-member) is raised BEFORE any check of the article: a
    non-member cannot enumerate the articles of a project.
    """
    project = await _require_project_member(db, project_id, user)
    article = await db.get(Article, article_id)
    if article is None or article.project_id != project.id:
        raise HTTPException(status_code=404, detail="Article not found")
    return article


async def _scope(
    db: AsyncSession, project_id: uuid.UUID, search_id: uuid.UUID | None
) -> Search | None:
    """Requested search (default the initial search) or None when the project has no
    analysis (corpus mode, spec 2026-11-20-fiche-article-corpus R1)."""
    project = await db.get(Project, project_id)
    assert project is not None  # _require_project_member (404) avant chaque appel
    return await resolve_search(db, project, search_id)


def _article_payload(a: Article, has_pdf: bool = False) -> dict:
    return {
        "id": str(a.id),
        "pmid": a.pmid,
        "pmcid": a.pmcid,
        "doi": a.doi,
        "title": a.title,
        "abstract": a.abstract,
        "methods_text": a.methods_text,
        # The document shown on the fiche: every stored section. The models read the
        # search's own text_sections separately (fill_prompt, app/tasks/inference.py) —
        # scoping the display would hide deposited full text behind an abstract-only
        # analysis (spec 2026-11-21, option A).
        "text": compose_text(a, ["all"]),
        "has_fulltext": bool(a.sections),
        "fulltext_source": a.fulltext_source,
        "fulltext_note": a.fulltext_note,
        **biblio_payload(a, has_pdf=has_pdf),
        "original_language": a.original_language,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


def _prediction_payload(p: ArticlePrediction) -> dict:
    return {
        "id": str(p.id),
        "article_id": str(p.article_id) if p.article_id else None,
        "prompt_template_id": str(p.prompt_template_id) if p.prompt_template_id else None,
        "model_used": p.model_used,
        "model_identifier": p.model_identifier,
        "model_version": p.model_version,
        "decision_json": p.decision_json,
        "confidence_score": p.confidence_score,
        "evidence_quotes": p.evidence_quotes,
        "field_confidences": p.field_confidences,  # spec 2026-11-09-triage-seuils §2
        "status": p.status,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


@router.get("/{project_id}/articles/{article_id}")
async def get_article(
    project_id: uuid.UUID,
    article_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    search: uuid.UUID | None = None,
) -> dict:
    """Article alone (with methods_text) for the annotation viewer; the text is the full
    document (every stored section) — corpus mode or not (spec 2026-11-21, option A)."""
    article = await _require_article(db, project_id, article_id, user)
    # Validates the requested search (404 when foreign); the payload text is the full document.
    await _scope(db, project_id, search)
    has_pdf = (
        await db.execute(
            select(ArticleFile.id).where(ArticleFile.article_id == article.id).limit(1)
        )
    ).first() is not None
    return _article_payload(article, has_pdf=has_pdf)


async def _require_lead_article(
    db: AsyncSession, project_id: uuid.UUID, article_id: uuid.UUID, user: User
) -> Article:
    """DESTRUCTIVE: LEAD or global ADMIN only; the article must belong to the project (404)."""
    await _require_lead_or_admin(db, project_id, user)
    article = await db.get(Article, article_id)
    if article is None or article.project_id != project_id:
        raise HTTPException(status_code=404, detail="Article not found")
    return article


class BulkDeleteRequest(BaseModel):
    article_ids: list[uuid.UUID]


@router.delete("/{project_id}/articles/{article_id}", status_code=204)
async def delete_article(
    project_id: uuid.UUID,
    article_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
) -> None:
    """Deletes an article (its text file, predictions, annotations, gold, search links and
    benchmark rows cascade). LEAD / ADMIN only."""
    article = await _require_lead_article(db, project_id, article_id, user)
    await db.delete(article)
    await db.commit()


@router.post("/{project_id}/articles/bulk-delete")
async def bulk_delete_articles(
    project_id: uuid.UUID,
    payload: BulkDeleteRequest,
    db: DbDep,
    user: UserDep,
) -> dict:
    """Deletes a series of articles (e.g. the result of a search). LEAD / ADMIN only.
    Only the articles that actually belong to the project are deleted; returns the count."""
    await _require_lead_or_admin(db, project_id, user)
    ids = list(dict.fromkeys(payload.article_ids))
    if not ids:
        return {"deleted": 0}
    rows = (
        (
            await db.execute(
                select(Article).where(Article.id.in_(ids), Article.project_id == project_id)
            )
        )
        .scalars()
        .all()
    )
    for art in rows:
        await db.delete(art)
    await db.commit()
    return {"deleted": len(rows)}


@router.post(
    "/{project_id}/articles/{article_id}/fulltext/search",
    dependencies=[Depends(rate_limit_user("fulltext_search", 10))],
)
async def search_fulltext(
    project_id: uuid.UUID,
    article_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    search: uuid.UUID | None = None,
) -> dict:
    """Re-runs the full-text search of THIS article (open sources), after
    re-reading its PubMed record (a published preprint changes PMCID/DOI/title). A
    manually deposited text is not overwritten. Returns ``{found, source, article}``.
    LEAD / ADMIN only (MD-1, spec 2026-12-06): the search rewrites the reference
    data (title, identifiers, full text) — the same power as the manual deposit."""
    import httpx

    from app import fulltext as ft
    from app.settings.service import get_setting

    article = await _require_article(db, project_id, article_id, user)
    await _require_lead_or_admin(db, project_id, user)
    email = (
        await get_setting(db, "contact_email")
        or await get_setting(db, "smtp_from_email")
        or "diggypaper@example.org"
    )
    async with httpx.AsyncClient(timeout=45.0) as http:
        try:
            await ft.refresh_article_metadata(db, article, http)
        except Exception:  # noqa: BLE001 - NCBI unavailable: search with what we have
            logger.warning("metadata refresh failed for article %s", article.id, exc_info=True)
        source = await ft.complete_article(db, article, email, http)
    await db.commit()
    if source is not None:
        from app.tasks.vectorize import vectorize_task

        # RAG: the completed full-text is new — embed the sections (spec 2026-11-07 §6)
        vectorize_task.delay(str(project_id), [str(article.id)])
    await _scope(db, project_id, search)
    has_pdf = (
        await db.execute(
            select(ArticleFile.id).where(ArticleFile.article_id == article.id).limit(1)
        )
    ).first() is not None
    return {
        "found": source is not None,
        "source": source,
        "article": _article_payload(article, has_pdf=has_pdf),
    }


@router.post("/{project_id}/fulltext/match")
async def match_fulltext_pdf(
    project_id: uuid.UUID, request: Request, db: DbDep, user: UserDep
) -> dict:
    """Batch deposit: a PDF whose article is not designated. We find the article of the
    project it represents (DOI or title at the top of the document) and attach this text
    to it. A single clear candidate is required: 404 ``no_match`` otherwise, 409
    ``ambiguous`` if several."""
    from app.api.v1.projects import _require_lead_or_admin
    from app.fulltext import (
        MAX_PDF_BYTES,
        MIN_CHARS,
        TITLE_COVERAGE,
        apply_uploaded_pdf,
        match_scores,
        pdf_to_sections,
    )

    await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)
    data = await request.body()
    if not data.startswith(b"%PDF") or len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=422, detail="a PDF file (max 25 MB) is required")
    try:
        sections = await asyncio.to_thread(pdf_to_sections, data)
    except Exception:  # noqa: BLE001 - corrupted / encrypted PDF
        raise HTTPException(status_code=422, detail="unreadable PDF") from None
    if sum(len(s["text"]) for s in sections) < MIN_CHARS:
        raise HTTPException(status_code=422, detail="no text found in the PDF (scanned?)")
    rows = (
        await db.execute(
            select(Article.id, Article.title, Article.doi).where(Article.project_id == project_id)
        )
    ).all()
    scores = [s for s in match_scores(sections, [tuple(r) for r in rows]) if s[0] >= TITLE_COVERAGE]
    if not scores:
        raise HTTPException(status_code=404, detail="no_match")
    if len(scores) > 1 and scores[1][0] >= scores[0][0] - 0.05:
        raise HTTPException(status_code=409, detail="ambiguous")
    article = await db.get(Article, scores[0][1])
    if article is None:  # disparu entre la mesure et l'upload (course)
        raise HTTPException(status_code=404, detail="Article not found")
    await apply_uploaded_pdf(db, article, sections, data)
    await db.commit()
    return {
        "article_id": str(article.id),
        "title": article.title,
        "score": round(min(scores[0][0], 1.0), 2),
    }


@router.post("/{project_id}/articles/{article_id}/fulltext")
async def upload_fulltext(
    project_id: uuid.UUID,
    article_id: uuid.UUID,
    request: Request,
    db: DbDep,
    user: UserDep,
    force: bool = False,
    search: uuid.UUID | None = None,
) -> dict:
    """Manual deposit of an article's PDF (institutional access): body = PDF bytes.

    The text is extracted and cut into sections; it replaces the existing full text.
    The PDF must be the article's one (title, or DOI if no title, at the top of the document):
    otherwise 422 ``pdf_mismatch``, except with ``force=true`` (scan, unreadable title...).
    """
    from app.fulltext import (
        MAX_PDF_BYTES,
        MIN_CHARS,
        apply_uploaded_pdf,
        pdf_matches_article,
        pdf_to_sections,
    )

    article = await _require_article(db, project_id, article_id, user)
    from app.api.v1.projects import _require_lead_or_admin

    await _require_lead_or_admin(db, project_id, user)
    data = await request.body()
    if not data.startswith(b"%PDF") or len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=422, detail="a PDF file (max 25 MB) is required")
    try:
        sections = await asyncio.to_thread(pdf_to_sections, data)
    except Exception:  # noqa: BLE001 - corrupted / encrypted PDF
        raise HTTPException(status_code=422, detail="unreadable PDF") from None
    if sum(len(s["text"]) for s in sections) < MIN_CHARS:
        raise HTTPException(status_code=422, detail="no text found in the PDF (scanned?)")
    verdict = pdf_matches_article(article.title, article.doi, sections)
    if verdict is False and not force:
        raise HTTPException(status_code=422, detail="pdf_mismatch")
    await apply_uploaded_pdf(db, article, sections, data)
    await db.commit()
    await _scope(db, project_id, search)
    payload = _article_payload(article, has_pdf=True)
    payload["pdf_check"] = {True: "match", False: "forced", None: "unverified"}[verdict]
    return payload


@router.get("/{project_id}/articles/{article_id}/prediction")
async def get_prediction(
    project_id: uuid.UUID,
    article_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    search: uuid.UUID | None = None,
) -> dict | None:
    """Most recent prediction of the article in this search (null if none).
    Corpus mode (no search): no analysis → null."""
    article = await _require_article(db, project_id, article_id, user)
    scope = await _scope(db, project_id, search)
    if scope is None:
        return None
    if scope.kind == "blind":
        # Blind sample: prediction visible only after the user's re-read.
        mine = (
            await db.execute(
                select(HumanAnnotation.id)
                .where(
                    HumanAnnotation.article_id == article.id,
                    HumanAnnotation.user_id == user.id,
                    in_search(HumanAnnotation.search_id, scope),
                )
                .limit(1)
            )
        ).first()
        if mine is None:
            return None
    prediction = (
        (
            await db.execute(
                select(ArticlePrediction)
                .where(
                    ArticlePrediction.article_id == article.id,
                    in_search(ArticlePrediction.search_id, scope),
                )
                .order_by(
                    ArticlePrediction.created_at.desc().nulls_last(),
                    ArticlePrediction.id.desc(),
                )
            )
        )
        .scalars()
        .first()
    )
    if prediction is None:
        return None
    # latest re-read for the AI+human per-field coupling (spec R4): blind → her own only
    reviewer = user.id if scope.kind == "blind" else None
    own = [HumanAnnotation.user_id == reviewer] if reviewer else []
    ann_row = (
        await db.execute(
            select(HumanAnnotation, User)
            .join(User, User.id == HumanAnnotation.user_id, isouter=True)
            .where(
                HumanAnnotation.article_id == article.id,
                in_search(HumanAnnotation.search_id, scope),
                *own,
            )
            .order_by(
                HumanAnnotation.created_at.desc().nulls_last(),
                HumanAnnotation.id.desc(),
            )
            .limit(1)
        )
    ).first()
    payload = _prediction_payload(prediction)
    payload["human"] = human_payload(*ann_row) if ann_row else None
    return payload


@router.get("/{project_id}/articles/{article_id}/annotation")
async def get_annotation(
    project_id: uuid.UUID,
    article_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    search: uuid.UUID | None = None,
) -> dict | None:
    """Last human re-read of the article in this search (answers + re-reader +
    status), null if none. Corpus mode (no search): no analysis → null."""
    article = await _require_article(db, project_id, article_id, user)
    scope = await _scope(db, project_id, search)
    if scope is None:
        return None
    if scope.kind == "blind":  # blind: only their own review, never another reviewer's
        own = (
            await db.execute(
                select(HumanAnnotation)
                .where(
                    HumanAnnotation.article_id == article.id,
                    HumanAnnotation.user_id == user.id,
                    in_search(HumanAnnotation.search_id, scope),
                )
                .order_by(HumanAnnotation.created_at.desc().nulls_last(), HumanAnnotation.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        ann, reviewer = (own, user) if own else (None, None)
    else:
        ann, reviewer = (await latest_reviews(db, [article.id], scope)).get(
            article.id, (None, None)
        )
    if ann is None:
        return None
    return {
        "decision_json": ann.decision_json,
        "notes": ann.notes,
        **_review(ann, reviewer),
    }


def _review(ann: HumanAnnotation, user: User | None) -> dict:
    payload = review_payload(ann, user)
    assert payload is not None  # ann non-None (caller vérifie)
    return payload


def _review_status(decision: dict, prediction: ArticlePrediction | None) -> str:
    """VALIDATED = AI answers unchanged; CORRECTED = modified; MANUAL = without AI."""
    pred = (prediction.decision_json or {}) if prediction else {}
    keys = [k for k in decision if k not in _META_KEYS and k in pred]
    if not prediction or not pred:
        return "MANUAL"
    return "VALIDATED" if all(decision[k] == pred[k] for k in keys) else "CORRECTED"


@router.post("/{project_id}/articles/{article_id}/annotation", status_code=201)
async def create_annotation(
    project_id: uuid.UUID,
    article_id: uuid.UUID,
    payload: Annotated[dict, Body()],
    db: DbDep,
    user: UserDep,
    search: uuid.UUID | None = None,
) -> dict:
    """Submits a human annotation for the search ``search`` (``blind``: done without seeing
    the model's prediction, cf. blind sample).

    The payload is stored in ``decision_json`` (schema spec \u00a75); the
    ``reasoning_summary`` is also kept in ``notes`` (Text column).
    """
    article = await _require_article(db, project_id, article_id, user)
    scope = await _scope(db, project_id, search)
    if scope is None:  # an annotation answers a question — the project has none
        raise HTTPException(status_code=400, detail="no analysis in this project")
    fields = scope.fields or []
    decision: dict = {}
    if fields:
        # Search-specific schema: defined fields + optional standard keys.
        errors = validate_decision(fields, payload)
        if errors:
            raise HTTPException(status_code=422, detail=errors)
        # only the answered keys: inactive conditional fields are absent from the
        # payload (the model prompt and the frontend omit them — B1, audit 2026-12-02)
        decision.update({f["key"]: payload[f["key"]] for f in fields if f["key"] in payload})
    else:
        # No question fields defined: store the standard keys only — no legacy
        # hardcoded question (the MODULE 5 biology schema is a relic).
        c = payload.get("confidence_score", 1.0)
        if not isinstance(c, (int, float)) or isinstance(c, bool) or not 0 <= c <= 1:
            raise HTTPException(status_code=422, detail=["confidence_score: number in [0, 1]"])
        decision["confidence_score"] = c
    decision.setdefault("confidence_score", payload.get("confidence_score", 1.0))
    decision["evidence_quotes"] = [str(q) for q in payload.get("evidence_quotes") or []][:100]
    decision["reasoning_summary"] = str(payload.get("reasoning_summary") or "")[:5000]
    latest = (
        (
            await db.execute(
                select(ArticlePrediction)
                .where(
                    ArticlePrediction.article_id == article.id,
                    in_search(ArticlePrediction.search_id, scope),
                )
                .order_by(
                    ArticlePrediction.created_at.desc().nulls_last(), ArticlePrediction.id.desc()
                )
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    decision["review_status"] = _review_status(decision, latest)
    ann = HumanAnnotation(
        article_id=article.id,
        user_id=user.id,
        search_id=scope.id,
        blind=scope.kind == "blind",
        decision_json=decision,
        notes=decision["reasoning_summary"],
    )
    db.add(ann)
    await db.commit()
    await db.refresh(ann)
    return {
        "id": str(ann.id),
        "article_id": str(ann.article_id) if ann.article_id else None,
        "user_id": str(ann.user_id) if ann.user_id else None,
        "annotator_hash": ann.annotator_hash,
        "decision_json": ann.decision_json,
        "notes": ann.notes,
        "created_at": ann.created_at.isoformat() if ann.created_at else None,
        **_review(ann, user),
    }
