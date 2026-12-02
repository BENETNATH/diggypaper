"""Document upload routes: POST /projects/{project_id}/documents.

Batch upload of .txt / .pdf files as project articles. Raw body (no multipart),
one file per request. Deduplication by sha256.
"""

import asyncio
import hashlib
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, rate_limit_user
from app.api.v1.projects import _require_lead_or_admin, _require_project_member
from app.db.models import Article, ArticleFile, User
from app.fulltext import TITLE_COVERAGE, apply_uploaded_pdf, match_scores

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["documents"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_user)]


async def _upload_document(request: Request, db: AsyncSession, user: User, project_id: uuid.UUID):
    from app.fulltext import (
        MAX_PDF_BYTES,
        pdf_sections_and_pages,
        text_to_sections,
    )

    await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)

    data = await request.body()
    filename = request.query_params.get("filename", "unnamed")
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    if ext not in ("txt", "pdf"):
        raise HTTPException(status_code=422, detail="only .txt or .pdf files are accepted")
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=422, detail="file exceeds 25 MB limit")

    # Validation by extension
    methods_text: str | None = None
    page_count: int | None = None
    if ext == "pdf":
        if not data.startswith(b"%PDF"):
            raise HTTPException(status_code=422, detail="not a valid PDF (missing magic)")
        try:
            sections, page_count = await asyncio.to_thread(pdf_sections_and_pages, data)
        except Exception:
            raise HTTPException(status_code=422, detail="unreadable PDF") from None
    else:  # txt
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        text = text.replace("\x00", "")
        lines = text.splitlines()
        sections = text_to_sections(lines)
        methods_text = text.strip() or None

    # Déduplication
    sha = hashlib.sha256(data).hexdigest()
    existing = (
        await db.execute(
            select(Article).where(
                Article.project_id == project_id,
                Article.origin == "upload",
                Article.origin_ref == sha,
            )
        )
    ).scalar_one_or_none()

    if existing:
        return {
            "id": str(existing.id),
            "title": existing.title,
            "has_fulltext": bool(existing.sections),
            "fulltext_source": existing.fulltext_source,
            "fulltext_note": existing.fulltext_note,
            # A re-uploaded scanned PDF still needs its OCR run (the first pass did not run it).
            "needs_ocr": existing.fulltext_note == "no_text_layer" and not existing.sections,
            "page_count": page_count,
            "duplicate": True,
        }

    # Re-upload d'un PDF déjà rattaché à un article du projet (B2) : l'article
    # cible du match porte le fichier — le sha du PDF stocké l'identifie.
    # Sans ce contrôle, le second upload crée un doublon : le rattachement a
    # posé fulltext_source, l'article n'est plus candidat du match ci-dessous.
    if ext == "pdf":
        linked = (
            await db.execute(
                select(Article, ArticleFile.data)
                .join(ArticleFile, ArticleFile.article_id == Article.id)
                .where(
                    Article.project_id == project_id,
                    Article.fulltext_source == "pdf:upload",
                )
            )
        ).all()
        for cand, file_data in linked:
            if hashlib.sha256(file_data).hexdigest() == sha:
                return {
                    "id": str(cand.id),
                    "title": cand.title,
                    "has_fulltext": bool(cand.sections),
                    "fulltext_source": cand.fulltext_source,
                    "fulltext_note": cand.fulltext_note,
                    "page_count": page_count,
                    "duplicate": True,
                }

    # PDF scanné : pas de texte → article créé sans sections
    if ext == "pdf" and not sections:
        art = Article(
            project_id=project_id,
            origin="upload",
            origin_ref=sha,
            title=filename.rsplit(".", 1)[0],
            sections=None,
            fulltext_source=None,
            fulltext_note="no_text_layer",
            methods_text=None,
        )
        db.add(art)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            dup = (
                await db.execute(
                    select(Article).where(
                        Article.project_id == project_id,
                        Article.origin == "upload",
                        Article.origin_ref == sha,
                    )
                )
            ).scalar_one()
            return {
                "id": str(dup.id),
                "title": dup.title,
                "has_fulltext": False,
                "fulltext_source": None,
                "fulltext_note": "no_text_layer",
                "needs_ocr": True,
                "page_count": page_count,
                "duplicate": True,
            }
        db.add(ArticleFile(article_id=art.id, data=data))
        await db.commit()
        return {
            "id": str(art.id),
            "title": art.title,
            "has_fulltext": False,
            "fulltext_source": None,
            "fulltext_note": "no_text_layer",
            "needs_ocr": True,
            "page_count": page_count,
            "duplicate": False,
        }

    # Rattachement automatique (régression 2026-12-02) : avant de créer un nouvel
    # article, on cherche s'il est le texte intégral d'un article existant du
    # projet (DOI en tête de document, ou couverture du titre) qui n'a PAS
    # encore de texte intégral — l'import par liste de DOI laisse des articles
    # « résumé seul » que le dépôt du PDF doit compléter, pas doubler.
    rows = (
        await db.execute(
            select(Article.id, Article.title, Article.doi).where(
                Article.project_id == project_id,
                Article.fulltext_source.is_(None),
            )
        )
    ).all()
    scores = [t for t in match_scores(sections, [tuple(r) for r in rows]) if t[0] >= TITLE_COVERAGE]
    if scores and (len(scores) == 1 or scores[1][0] < scores[0][0] - 0.05):
        target = await db.get(Article, scores[0][1])
        if target is not None and not bool(target.sections):
            await apply_uploaded_pdf(db, target, sections, data)
            await db.commit()
            from app.tasks.vectorize import vectorize_task

            # RAG: the completed sections are new — embed them (spec 2026-11-07 §6)
            vectorize_task.delay(str(project_id), [str(target.id)])
            return {
                "id": str(target.id),
                "title": target.title,
                "has_fulltext": bool(target.sections),
                "fulltext_source": target.fulltext_source,
                "fulltext_note": target.fulltext_note,
                "methods_text": target.methods_text,
                "page_count": page_count,
                "duplicate": False,
                "matched": True,
            }

    # Normal : texte extrait, sections classifiées
    title = filename.rsplit(".", 1)[0]
    if ext == "pdf":
        methods_text = " ".join(s["text"] for s in sections) or None
    # else: methods_text déjà calculé dans le branch txt

    art = Article(
        project_id=project_id,
        origin="upload",
        origin_ref=sha,
        title=title,
        sections=sections,
        fulltext_source="upload",
        fulltext_note=None,
        methods_text=methods_text,
    )
    db.add(art)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        dup = (
            await db.execute(
                select(Article).where(
                    Article.project_id == project_id,
                    Article.origin == "upload",
                    Article.origin_ref == sha,
                )
            )
        ).scalar_one()
        return {
            "id": str(dup.id),
            "title": dup.title,
            "has_fulltext": bool(dup.sections),
            "fulltext_source": dup.fulltext_source,
            "fulltext_note": dup.fulltext_note,
            "duplicate": True,
        }
    db.add(ArticleFile(article_id=art.id, data=data))
    await db.commit()
    if sections:
        from app.tasks.vectorize import vectorize_task

        # RAG: embed the freshly uploaded sections (spec 2026-11-07 §6)
        vectorize_task.delay(str(project_id), [str(art.id)])

    return {
        "id": str(art.id),
        "title": art.title,
        "has_fulltext": bool(sections),
        "fulltext_source": art.fulltext_source,
        "fulltext_note": art.fulltext_note,
        "methods_text": art.methods_text,
        "page_count": page_count,
        "duplicate": False,
        "matched": False,
    }


@router.post(
    "/{project_id}/documents",
    dependencies=[Depends(rate_limit_user("upload_document", 30))],
)
async def upload_document(
    project_id: uuid.UUID,
    request: Request,
    db: DbDep,
    user: UserDep,
):
    return await _upload_document(request, db, user, project_id)


@router.get("/{project_id}/articles/{article_id}/pdf")
async def download_article_pdf(
    project_id: uuid.UUID,
    article_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
):
    """PDF conservé sur l'instance (upload ou copie ouverte), inline dans le
    navigateur — 404 si l'article n'a pas de fichier."""
    await _require_project_member(db, project_id, user)
    art = (
        await db.execute(
            select(Article).where(Article.id == article_id, Article.project_id == project_id)
        )
    ).scalar_one_or_none()
    if art is None:
        raise HTTPException(status_code=404, detail="Article not found")
    data = (
        await db.execute(select(ArticleFile.data).where(ArticleFile.article_id == art.id))
    ).scalar_one_or_none()
    if data is None:
        raise HTTPException(status_code=404, detail="No stored PDF")
    from urllib.parse import quote

    from app.references import pdf_filename

    name = pdf_filename(art)
    if name.isascii():
        disposition = f'inline; filename="{name}"'
    else:  # RFC 5987 — les en-têtes sont latin-1, « … » / « μ » ne passent pas en filename=
        fallback = name.encode("ascii", "ignore").decode().strip() or "article.pdf"
        disposition = f"inline; filename=\"{fallback}\"; filename*=UTF-8''{quote(name)}"
    return Response(
        data,
        media_type="application/pdf",
        headers={"Content-Disposition": disposition},
    )


# ============================================================================
# OCR
# ============================================================================


def ocr_pdf(data: bytes) -> list[dict]:
    """Run Tesseract OCR on a PDF and return IMRaD sections.

    Rasterises pages with PyMuPDF (~300 dpi), runs Tesseract (eng+fre) per
    page, concatenates text, and splits via text_to_sections.
    """

    import fitz  # PyMuPDF
    import pytesseract
    from PIL import Image

    from app.fulltext import MAX_PDF_PAGES, MIN_CHARS, text_to_sections

    doc = fitz.open(stream=data, filetype="pdf")
    lines: list[str] = []
    for page in doc[:MAX_PDF_PAGES]:
        r = page.rect
        scale = _raster_scale(r.width, r.height)
        mat = fitz.Matrix(scale, scale)
        pix = page.get_pixmap(matrix=mat)
        if pix.width > MAX_PX or pix.height > MAX_PX:
            doc.close()
            raise HTTPException(status_code=422, detail="page too large for OCR")
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        text = pytesseract.image_to_string(img, lang="eng+fre")
        lines.extend(text.replace("\x00", "").splitlines())
    doc.close()

    sections = text_to_sections(lines)
    total_chars = sum(len(s["text"]) for s in sections)
    if total_chars < MIN_CHARS:
        raise HTTPException(status_code=422, detail="ocr_empty")
    return sections


MAX_PX = 20000  # per-dimension cap (kept as a post-allocation guard)
# Total pixel budget per rasterized page: bounds the pixmap memory in the shared
# API process (RGB = 3 B/px), not only one dimension. A near-square page of
# >= 4800 pt used to saturate MAX_PX alone (20000x20000 px = 1.2 GB per copy);
# at this budget the worst case is 4000x4000 px (~48 MB per copy).
MAX_OCR_PIXELS = 16_000_000


def _raster_scale(width: float, height: float) -> float:
    """OCR raster scale: 300 dpi, capped by MAX_PX per dimension and by the
    MAX_OCR_PIXELS total budget (the page MediaBox is untrusted upload input)."""
    side = max(width, height, 1)
    return min(300 / 72, MAX_PX / side, MAX_OCR_PIXELS**0.5 / side)


@router.post(
    "/{project_id}/articles/{article_id}/ocr",
    dependencies=[Depends(rate_limit_user("ocr", 3))],
)
async def run_ocr(
    project_id: uuid.UUID,
    article_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
):
    """Manual OCR on a scanned PDF article (no_text_layer). Synchronous."""

    await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)

    art = (
        await db.execute(
            select(Article).where(Article.id == article_id, Article.project_id == project_id)
        )
    ).scalar_one_or_none()
    if art is None:
        raise HTTPException(status_code=404, detail="Article not found")

    # Preconditions: must have a PDF file and be in no_text_layer state
    if art.fulltext_note != "no_text_layer":
        raise HTTPException(
            status_code=409, detail="article already has text or is not marked for OCR"
        )

    af = (
        await db.execute(select(ArticleFile).where(ArticleFile.article_id == article_id))
    ).scalar_one_or_none()
    if af is None:
        raise HTTPException(status_code=409, detail="no file to OCR")

    # Run OCR (CPU-bound, offload to thread)
    try:
        sections = await asyncio.to_thread(ocr_pdf, af.data)
    except HTTPException:
        raise
    except Exception:
        logger.exception("ocr failed for article %s", article_id)
        raise HTTPException(status_code=422, detail="ocr_failed") from None

    # ocr_pdf raises 422 internally if below MIN_CHARS; guard here too
    if not sections:
        raise HTTPException(status_code=422, detail="ocr_empty")

    # Apply: replace sections + set source directly as "ocr"
    from app.fulltext import _apply_fulltext

    await _apply_fulltext(db, art, sections, "ocr", None, af.data)
    art.methods_text = " ".join(s["text"] for s in sections) or None
    await db.commit()
    if sections:
        from app.tasks.vectorize import vectorize_task

        # RAG: the OCR text is new — embed the sections (spec 2026-11-07 §6)
        vectorize_task.delay(str(project_id), [str(art.id)])

    return {
        "id": str(art.id),
        "title": art.title,
        "has_fulltext": True,
        "fulltext_source": "ocr",
        "fulltext_note": None,
    }
