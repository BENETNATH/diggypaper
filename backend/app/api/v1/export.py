"""Tabular export of a project (xlsx | csv | csv.gz): corpus + analysis results
+ human re-read + parameters."""

import asyncio
import csv
import gzip
import io
import json
import os
import re
import struct
import uuid
import zipfile
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import crate, prisma, references
from app.api.deps import get_current_user, get_db, rate_limit_user
from app.api.v1.projects import (
    STATUS_PATTERN,
    _require_lead_or_admin,
    _require_project_member,
    article_filter,
)
from app.db.models import (
    Article,
    ArticleFile,
    ExportJob,
    ModelRegistry,
    PromptTemplate,
    Search,
    User,
)
from app.exports import load_export_data
from app.result_text import display_value
from app.schema import project_fields
from app.searches import (
    ScopedProject,
    default_search,
    get_search,
    in_search,
    job_blind,
    lot_condition,
)
from app.sources import source_label, source_name

router = APIRouter(prefix="/projects", tags=["export"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_user)]

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

EXPORT_FORMATS = "^(xlsx|csv|csv\\.gz)$"  # POST ?format= (spec 2026-12-17-export-tabulaire R1)
EXPORT_PRESETS = "^(full|lite)$"  # POST ?preset= (R7)
_TABULAR_KINDS = ("xlsx", "csv", "csv.gz")  # kinds d'ExportJob des routes tabulaires (R2/R3)
_DL_META = {  # par kind : (Content-Type, suffixe du nom de fichier) (R3)
    "xlsx": (_XLSX, ".xlsx"),
    "csv": ("text/csv; charset=utf-8", ".csv"),
    "csv.gz": ("application/gzip", ".csv.gz"),
}


def export_dir() -> str:
    """Directory of the generated zips (backend/worker shared volume)."""
    return os.environ.get("EXPORT_DIR", "/app/exports")


_MAX_CELL = 32000  # Excel limit: 32 767 characters per cell


def _cell(v):
    """Excel-compatible value: lists/dicts flattened, text cleaned and truncated."""
    if v is None or isinstance(v, bool | int | float):
        return v
    if isinstance(v, list):
        v = "\n".join(str(x) for x in v)
    elif isinstance(v, dict):
        v = "; ".join(f"{k}: {x}" for k, x in v.items())
    return crate.neutralize(ILLEGAL_CHARACTERS_RE.sub("", str(v))[:_MAX_CELL])


def _sheet(ws, header: list[str], rows: list[list], widths: dict[int, int] | None = None) -> None:
    ws.append(header)
    for r in rows:
        ws.append([_cell(v) for v in r])
    fill = PatternFill("solid", fgColor="DDE7F5")
    for c in ws[1]:
        c.font, c.fill = Font(bold=True), fill
        c.alignment = Alignment(vertical="top", wrap_text=True)
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions
    for i in range(1, len(header) + 1):
        ws.column_dimensions[get_column_letter(i)].width = (widths or {}).get(i, 18)


def _model_rows(label: str, name: str | None, snap: dict | None) -> list[list]:
    """ "Project" lines of a stage: name, identifier, version and snapshot details."""
    snap = snap or {}
    rows = [
        [label, name],
        [f"{label} · identifier", snap.get("identifier") or "not recorded"],
        [f"{label} · version", snap.get("version") or "not recorded"],
    ]
    keys = ("endpoint", "parameter_size", "quantization", "family", "format", "size", "modified_at")
    details = {k: snap[k] for k in keys if snap.get(k)}
    if details:
        rows.append([f"{label} · details", details])
    return rows


def _import_source(job) -> str:
    """Database queried by an import; references / crate: mixed sources (Source column)."""
    if job.source:
        name = source_name(job.source)
        assert name is not None  # code truthy → nom du dictionnaire ou le code lui-même
        return name
    return "per-article sources" if job.kind in ("references", "crate") else "not recorded"


def _results_table(
    fields: list[dict], articles, preds: dict, annos: dict, preset: str = "full"
) -> tuple[list, list]:
    """(en-tête, lignes) de la feuille Results — partagés par le classeur et le
    CSV (spec 2026-12-17-export-tabulaire R4/R7) : mêmes colonnes, une ligne par
    article. ``preset="lite"`` retire EXACTEMENT « Extracts (AI) » et
    « Reasoning (AI) » (en-tête + données)."""
    lite = preset == "lite"
    header = ["PMID", "PMCID", "DOI", "Title", "Publication date", "Journal"]
    header += ["First author", "Last author", "Authors", "Publication types", "Language"]
    header += ["DOI link", "Full text / PDF link", "Source", "Source identifier"]
    header += ["Analyzed text", "AI status", "AI relevance", "Model"]
    header += ["Model identifier", "Model version", "AI decision"]
    header += [f"AI · {f['label']}" for f in fields]
    header += [f"Confidence · {f['label']}" for f in fields]
    if not lite:
        header += ["Extracts (AI)", "Reasoning (AI)"]
    header += ["Human annotations", "Final status"]
    header += ["Reviewed by", "Review status", "Reviewed on"]
    header += [f"Human · {f['label']}" for f in fields] + ["Human notes", "Abstract"]
    rows = []
    for a in articles:
        p, hs = preds.get(a.id), annos.get(a.id, [])
        pd_ = (p.decision_json or {}) if p else {}
        h = hs[-1] if hs else None
        hd = (h.decision_json or {}) if h else {}
        final = "ANNOTATED" if h else (p.status.value if p and p.status else "NOT TRIAGED")
        au = a.authors or []
        row = [a.pmid, a.pmcid, a.doi, a.title, a.pub_date, a.journal]
        row += [au[0] if au else None, au[-1] if len(au) > 1 else None, "; ".join(au)]
        row += ["; ".join(a.pub_types or []), a.original_language]
        row += [f"https://doi.org/{a.doi}" if a.doi else None, a.fulltext_url]
        row += [source_label(a.source, a.native_id), a.native_id]
        row += [a.fulltext_source or ("abstract" if a.abstract else "—")]
        row += [p.status.value if p and p.status else None, p.confidence_score if p else None]
        row += [p.model_used if p else None]
        row += [p.model_identifier if p else None, p.model_version if p else None]
        row += [pd_.get("decision")]
        row += [pd_.get(f["key"]) for f in fields]
        row += [(pd_.get("field_confidence") or {}).get(f["key"]) for f in fields]
        if not lite:
            row += [(p.evidence_quotes if p else None), pd_.get("reasoning_summary")]
        row += [len(hs), final]
        row += [
            getattr(h, "reviewer", None),
            hd.get("review_status"),
            f"{h.created_at:%Y-%m-%d %H:%M}" if h and h.created_at else None,
        ]
        row += [hd.get(f["key"]) for f in fields]
        row += [h.notes if h else None, a.abstract]
        rows.append(row)
    return header, rows


def build_workbook(
    project,
    articles,
    preds,
    annos,
    import_jobs,
    inf_job,
    user_email,
    blind: bool = False,
    preset: str = "full",
) -> bytes:
    fields = project_fields(project)
    header, rows = _results_table(fields, articles, preds, annos, preset)
    wb = Workbook()

    ws = wb.active
    ws.title = "Results"
    _sheet(ws, header, rows, {4: 60, 5: 12, 6: 28, 9: 40})
    for r in ws.iter_rows(min_row=2):
        for c in r:
            c.alignment = Alignment(vertical="top", wrap_text=c.column in (4, 9))
            # clickable links (DOI, full text); never javascript:/file: etc.
            if c.column in (12, 13) and str(c.value or "").startswith(("http://", "https://")):
                c.hyperlink = c.value
                c.style = "Hyperlink"

    # --- Summary ------------------------------------------------------------------
    counts: dict[str, int] = {}
    for row in rows:
        counts[row[header.index("Final status")]] = (
            counts.get(row[header.index("Final status")], 0) + 1
        )
    ws2 = wb.create_sheet("Summary")
    _sheet(ws2, ["Final status", "Articles"], [[k, v] for k, v in sorted(counts.items())], {1: 28})
    ws2.append([])
    ws2.append(["Total", len(rows)])
    ws2.append(["With full text", sum(1 for a in articles if a.sections)])

    # --- Project / method (reproducibility) -----------------------------------
    ws3 = wb.create_sheet("Project")
    info = [
        ["Project", project.title],
        ["Question", project.question],
        ["Text parts read", ", ".join(project.text_sections or ["methods"])],
        ["Reading windows", project.read_windows],
        ["Exported on", datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")],
        ["Exported by", user_email],
        [],
        ["Answer fields", "Type / options"],
    ]
    info += [
        [f["label"], f"{f['type']} {', '.join(f.get('options') or [])}".strip()] for f in fields
    ]
    info += [[], ["Imports", "Date · source · imported articles"]]
    info += [
        [
            j.query,
            f"{j.created_at:%Y-%m-%d} · {_import_source(j)} · "
            f"{(j.result_json or {}).get('imported', '')}",
        ]
        for j in import_jobs
    ]
    if inf_job is not None:
        res = inf_job.result_json or {}
        info += [[], ["Last analysis", inf_job.created_at.strftime("%Y-%m-%d %H:%M")]]
        snaps = inf_job.model_info or {}  # frozen snapshot; never the live registry
        info += _model_rows("Model (stage 2)", inf_job.model_used, snaps.get("main"))
        if inf_job.prefilter_model:
            info += _model_rows(
                "Prefilter (stage 1)", inf_job.prefilter_model, snaps.get("prefilter")
            )
        else:
            info.append(["Prefilter (stage 1)", inf_job.prefilter_model])
        # blind lot: the result rows are the distribution of the masked AI
        # answers — they never leave the project
        if not blind:
            info += [[k, v] for k, v in res.items()]
    for r in info:
        ws3.append([_cell(v) for v in r])
    ws3.column_dimensions["A"].width, ws3.column_dimensions["B"].width = 34, 90
    for c in ws3["A"]:
        c.font = Font(bold=True)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_csv(project, articles, preds, annos, fh, preset: str = "full", gz: bool = False) -> None:
    """CSV de la même table que le classeur (spec 2026-12-17-export-tabulaire R4) :
    mêmes colonnes (``_results_table``), séparateur «;», utf-8-sig (BOM),
    QUOTE_MINIMAL — écrit en STREAMING dans le fichier binaire ``fh`` (gzip niveau
    6 si ``gz``) : le fichier complet ne vit jamais en mémoire. Valeurs via
    ``_cell`` (aplatissement listes/dicts + neutralisation injection de formule)."""
    header, rows = _results_table(project_fields(project), articles, preds, annos, preset)
    gzfh = gzip.GzipFile(fileobj=fh, mode="wb", compresslevel=6) if gz else None
    tw = io.TextIOWrapper(gzfh or fh, encoding="utf-8-sig", newline="")
    w = csv.writer(tw, delimiter=";", quoting=csv.QUOTE_MINIMAL)
    w.writerow(header)
    for r in rows:
        w.writerow([_cell(v) for v in r])
    # vide le texte, ferme le flux binaire (gzip : trailer CRC) ; fh par l'appelant
    tw.close()


async def _load(db: AsyncSession, project, where=None, search=None, user=None):
    """Thin wrapper on the shared loader (``app.exports.load_export_data``, spec
    2026-12-17-export-xlsx-async §2): identical rows, same signature as before
    the extraction — the dataclass also carries the blind flag."""
    data = await load_export_data(db, project, search=search, user=user, where=where)
    return data.articles, data.preds, data.annos, data.import_jobs, data.inf_job


def _slug(project) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", project.title).strip("-")[:40] or "projet"


@router.get("/{project_id}/export.xlsx")
async def export_xlsx(
    project_id: uuid.UUID, db: DbDep, user: UserDep, search: uuid.UUID | None = None
) -> Response:
    project = await _require_project_member(db, project_id, user)
    scope = await get_search(db, project, search)
    articles, preds, annos, import_jobs, inf_job = await _load(db, project, search=scope, user=user)
    project = ScopedProject(project, scope)
    data = await asyncio.to_thread(
        build_workbook,
        project,
        articles,
        preds,
        annos,
        import_jobs,
        inf_job,
        user.email,
        await job_blind(db, inf_job),
    )
    return Response(
        data,
        media_type=_XLSX,
        headers={"Content-Disposition": f'attachment; filename="diggypaper-{_slug(project)}.xlsx"'},
    )


# ZIP « stored » (PDF déjà compressés) : les en-têtes se calculent pendant le
# flux, sans repasser dans les données — le zip est écrit membre par membre.
_LOCAL = struct.Struct("<4sHHHHHIIIHH")
_CENTRAL = struct.Struct("<4sHHHHHHIIIHHHHHII")
_END = struct.Struct("<4sHHHHIIH")
_DOS_TIME = (0, 0x0021)  # 1980-01-01 00:00:00, epoch du ZIP
_ZIP32_MAX = 0xFFFFFFFF  # sans ZIP64 : offsets et tailles sur 32 bits
EXPORT_PDFS_RATE_LIMIT = 10  # downloads / 15 min / user


def _zip_member(name: str, data: bytes, offset: int) -> tuple[bytes, bytes]:
    """(bloc local + nom + données, entrée du répertoire central) d'un membre « stored »."""
    nb = name.encode("utf-8")
    crc = zlib.crc32(data) & 0xFFFFFFFF
    head = _LOCAL.pack(
        b"PK\x03\x04", 20, 0x0800, 0, *_DOS_TIME, crc, len(data), len(data), len(nb), 0
    )
    central = (
        _CENTRAL.pack(
            b"PK\x01\x02",
            20,
            20,
            0x0800,
            0,
            *_DOS_TIME,
            crc,
            len(data),
            len(data),
            len(nb),
            0,
            0,
            0,
            0,
            0,
            offset,
        )
        + nb
    )
    return head + nb + data, central


async def _pdf_zip_plan(db, project_id: uuid.UUID, user, search: uuid.UUID | None):
    """(project, {article id: member name}) of the PDF ZIP; 404 without PDF, 413 beyond
    what a ZIP without ZIP64 holds (32-bit offsets/sizes, 65,535 members)."""
    project = await _require_project_member(db, project_id, user)
    scope = await get_search(db, project, search)
    where = lot_condition(scope)
    articles = (
        (
            await db.execute(
                select(Article)
                .join(ArticleFile, ArticleFile.article_id == Article.id)
                .where(where)
                .order_by(Article.created_at, Article.id)
            )
        )
        .scalars()
        .all()
    )
    if not articles:
        raise HTTPException(status_code=404, detail="no_pdf")
    taken: set[str] = set()
    names = {a.id: references.pdf_filename(a, taken) for a in articles}
    data_size = await db.scalar(
        select(func.sum(func.length(ArticleFile.data)))
        .join(Article, ArticleFile.article_id == Article.id)
        .where(where)
    )
    zip_size = (
        (data_size or 0)
        + sum(_LOCAL.size + _CENTRAL.size + 2 * len(n.encode()) for n in names.values())
        + _END.size
    )
    if len(names) > 0xFFFF or zip_size > _ZIP32_MAX:
        raise HTTPException(status_code=413, detail="zip_too_large")
    return project, names


@router.get("/{project_id}/export/pdfs/check")
async def export_pdfs_check(
    project_id: uuid.UUID, db: DbDep, user: UserDep, search: uuid.UUID | None = None
) -> Response:
    """Same checks as the download, without the ZIP: the download is a plain link, its
    404/413/429 would only show as a failed download — the UI calls this first."""
    from app.api.ratelimit import is_rate_limited

    await _pdf_zip_plan(db, project_id, user, search)
    if is_rate_limited(f"export_pdfs:user:{user.id}", EXPORT_PDFS_RATE_LIMIT):
        raise HTTPException(status_code=429, detail="rate_limited")
    return Response(status_code=204)


@router.get(
    "/{project_id}/export/pdfs",
    dependencies=[Depends(rate_limit_user("export_pdfs", EXPORT_PDFS_RATE_LIMIT))],
)
async def export_pdfs(
    project_id: uuid.UUID, db: DbDep, user: UserDep, search: uuid.UUID | None = None
) -> Response:
    """ZIP des PDF conservés du lot, nommés comme le RO-Crate ; streaming paresseux
    (un PDF chargé à la fois, rien n'est bufferisé en bloc). Zéro PDF → 404."""
    project, names = await _pdf_zip_plan(db, project_id, user, search)

    async def stream():
        centrals: list[bytes] = []
        offset = 0
        # Une requête par PDF : un SELECT global serait prébufferisé en entier
        # par la session async (tous les PDF du lot en RAM).
        for aid, name in names.items():
            data = await db.scalar(select(ArticleFile.data).where(ArticleFile.article_id == aid))
            if data is None:  # supprimé pendant le flux
                continue
            block, central = _zip_member(name, data, offset)
            centrals.append(central)
            offset += len(block)
            yield block
        cd = b"".join(centrals)
        yield cd + _END.pack(b"PK\x05\x06", 0, 0, len(centrals), len(centrals), len(cd), offset, 0)

    return StreamingResponse(
        stream(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="pdfs-{_slug(project)}.zip"'},
    )


def _notes(articles, preds: dict, fields: list[dict]) -> dict:
    """Note per article: AI status, relevance and answers (to recover the sort in Zotero)."""
    out = {}
    for a in articles:
        p = preds.get(a.id)
        if p is None:
            continue
        dec = p.decision_json or {}
        # Liste → « A, B » (même helper d'affichage que render_response, R8).
        answers = "; ".join(
            f"{f['label']}: {display_value(dec[f['key']])}" for f in fields if f["key"] in dec
        )
        rel = f" ({round(p.confidence_score * 100)} %)" if p.confidence_score is not None else ""
        ident = f" ({p.model_identifier})" if p.model_identifier else ""
        version = p.model_version or "not recorded"
        out[a.id] = (
            f"Diggypaper: {p.status.value if p.status else ''}{rel}. {answers}"
            f" Model: {p.model_used}{ident}, version {version}."
        ).strip()
    return out


async def _references(
    project_id, db, user, status, answers, fmt: str, search=None, q=None, fulltext=None
) -> Response:
    project = await _require_project_member(db, project_id, user)
    scope = await get_search(db, project, search)
    where = article_filter(scope, status, answers, q, fulltext)[0]
    articles, preds, *_ = await _load(db, project, where, scope, user=user)
    project = ScopedProject(project, scope)
    notes = _notes(articles, preds, project_fields(project))
    if fmt == "ris":
        body, mime = references.to_ris(articles, notes), references.RIS_MIME
    else:
        body, mime = references.to_bibtex(articles, notes), references.BIBTEX_MIME
    return Response(
        body.encode("utf-8"),
        media_type=f"{mime}; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{_slug(project)}.{fmt}"'},
    )


async def _prisma_origin(db, project, scope) -> dict | None:
    """A search other than the initial one: its starting point and its criteria."""
    if scope.is_default:
        return None
    parent = await db.get(Search, scope.parent_id) if scope.parent_id else None
    lot = parent or scope
    size = (
        await db.execute(select(func.count()).select_from(Article).where(lot_condition(lot)))
    ).scalar_one()
    spec = dict(scope.parent_spec or {})
    if "ids" in spec:  # not the list of identifiers in the diagram / project.json
        spec["n_ids"] = len(spec.pop("ids"))
    return {
        "name": (parent or scope).name,
        "size": size,
        "criteria": spec,
        "labels": {f["key"]: f["label"] for f in (lot.fields or [])},
    }


async def _prisma_triage(scope) -> dict | None:
    """Exclusion criteria of the main search only (A4): a derived search is
    unchanged and a blind search never carries a triage behaviour (anti-oracle)."""
    if not scope.is_default or scope.kind == "blind":
        return None
    return prisma.triage_spec(scope.fields, scope.text_sections)


PRISMA_LANGS = "^(fr|en|de|es)$"


@router.get("/{project_id}/prisma")
async def get_prisma(
    project_id: uuid.UUID, db: DbDep, user: UserDep, search: uuid.UUID | None = None
) -> dict:
    """Counts of the PRISMA 2020 flow diagram of a search."""
    project = await _require_project_member(db, project_id, user)
    scope = await get_search(db, project, search)
    articles, preds, annos, import_jobs, _ = await _load(db, project, search=scope, user=user)
    return prisma.prisma_counts(
        articles,
        preds,
        annos,
        import_jobs,
        await _prisma_origin(db, project, scope),
        triage=await _prisma_triage(scope),
    )


@router.get("/{project_id}/prisma.svg")
async def get_prisma_svg(
    project_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    lang: Annotated[str | None, Query(pattern=PRISMA_LANGS)] = None,
    search: uuid.UUID | None = None,
) -> Response:
    """PRISMA 2020 diagram in SVG (language: ``lang`` if given, else the project's)."""
    project = await _require_project_member(db, project_id, user)
    scope = await get_search(db, project, search)
    articles, preds, annos, import_jobs, _ = await _load(db, project, search=scope, user=user)
    counts = prisma.prisma_counts(
        articles,
        preds,
        annos,
        import_jobs,
        await _prisma_origin(db, project, scope),
        triage=await _prisma_triage(scope),
    )
    parts = prisma.identified_parts(articles, import_jobs)
    svg = prisma.render_svg(counts, lang or project.default_language or "fr", *parts)
    return Response(
        svg,
        media_type="image/svg+xml",
        headers={"Content-Disposition": f'inline; filename="{_slug(project)}-prisma.svg"'},
    )


@router.get("/{project_id}/prisma.pdf")
async def get_prisma_pdf(
    project_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    lang: Annotated[str | None, Query(pattern=PRISMA_LANGS)] = None,
    search: uuid.UUID | None = None,
) -> Response:
    """PRISMA 2020 diagram as a vectorial PDF (same content as the SVG)."""
    project = await _require_project_member(db, project_id, user)
    scope = await get_search(db, project, search)
    articles, preds, annos, import_jobs, _ = await _load(db, project, search=scope, user=user)
    counts = prisma.prisma_counts(
        articles,
        preds,
        annos,
        import_jobs,
        await _prisma_origin(db, project, scope),
        triage=await _prisma_triage(scope),
    )
    parts = prisma.identified_parts(articles, import_jobs)
    pdf = prisma.svg_to_pdf(
        prisma.render_svg(counts, lang or project.default_language or "fr", *parts)
    )
    return Response(
        pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{_slug(project)}-prisma.pdf"'},
    )


@router.get("/{project_id}/export.ris")
async def export_ris(
    project_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    status: Annotated[str | None, Query(pattern=STATUS_PATTERN)] = None,
    answers: Annotated[str | None, Query(max_length=4000)] = None,
    search: uuid.UUID | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    fulltext: bool | None = None,
) -> Response:
    """RIS references (Zotero, EndNote, Mendeley...); same filters as the article list."""
    return await _references(project_id, db, user, status, answers, "ris", search, q, fulltext)


@router.get("/{project_id}/export.bib")
async def export_bibtex(
    project_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    status: Annotated[str | None, Query(pattern=STATUS_PATTERN)] = None,
    answers: Annotated[str | None, Query(max_length=4000)] = None,
    search: uuid.UUID | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    fulltext: bool | None = None,
) -> Response:
    """BibTeX references; same filters as the article list."""
    return await _references(project_id, db, user, status, answers, "bib", search, q, fulltext)


async def write_crate(
    db: AsyncSession, project, user_email: str, tmp, progress=None, search=None, user=None
) -> dict:
    """Writes the RO-Crate (zip) into the binary file ``tmp`` -> {articles, pdf, text}.

    ``progress(done, total)`` (async, optional) is called every 10 articles.
    ``user`` (the job's requester): in a blind search, only their own reviews
    leave the project (same per-caller mask as the xlsx route); if the requester
    no longer exists, no review leaves the project (orphan mask).
    """
    search = search or await default_search(db, project)
    articles, preds, annos, import_jobs, inf_job = await _load(
        db, project, search=search, user=user
    )
    fields = project_fields(project)
    # Living registry: only as a fallback, for an old job without a snapshot.
    names = {n for n in (inf_job.model_used, inf_job.prefilter_model) if n} if inf_job else set()
    models = {}
    if names and not inf_job.model_info:
        rows = await db.execute(select(ModelRegistry).where(ModelRegistry.name.in_(names)))
        models = {m.name: m for m in rows.scalars()}
    ptid = inf_job.prompt_template_id if inf_job else None
    prompt = await db.get(PromptTemplate, ptid) if ptid else None
    blind = await job_blind(db, inf_job)
    info = crate.project_info(project, fields, import_jobs, inf_job, models, prompt, blind=blind)
    keys = crate.assign_keys(articles)
    xlsx = await asyncio.to_thread(
        build_workbook, project, articles, preds, annos, import_jobs, inf_job, user_email, blind
    )

    files: dict[str, list[str]] = {}
    taken: set[str] = set()
    n_pdf = n_text = 0
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:

        def put(path: str, data: bytes | str, stored: bool = False) -> None:
            z.writestr(
                path,
                data,
                compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED,
            )

        for i, a in enumerate(articles, 1):
            key, folder = keys[a.id], f"articles/{keys[a.id]}/"
            rec = crate.article_record(a, key, preds.get(a.id), annos.get(a.id, []), fields)
            present = ["metadata.json"]
            put(folder + "metadata.json", json.dumps(rec, ensure_ascii=False, indent=2))
            if a.sections:
                n_text += 1
                present.append("fulltext.md")
                put(folder + "fulltext.md", crate.fulltext_markdown(a))
            elif a.abstract:
                present.append("abstract.md")
                put(folder + "abstract.md", crate.fulltext_markdown(a))
            pdf = (
                await db.execute(select(ArticleFile.data).where(ArticleFile.article_id == a.id))
            ).scalar_one_or_none()
            if pdf:
                n_pdf += 1
                pdf_name = references.pdf_filename(a, taken)
                present.append(pdf_name)
                put(folder + pdf_name, pdf, stored=True)
            files[key] = present
            if progress and i % 10 == 0:
                await progress(i, len(articles))
        now = datetime.now(UTC).isoformat(timespec="seconds")
        counts = prisma.prisma_counts(
            articles, preds, annos, import_jobs, await _prisma_origin(db, project, search)
        )
        info["prisma"] = counts
        put(
            "prisma.svg",
            prisma.render_svg(
                counts,
                project.default_language or "fr",
                *prisma.identified_parts(articles, import_jobs),
            ),
        )
        put("README.md", crate.readme(project, len(articles), n_pdf, n_text))
        put("project.json", json.dumps(info, ensure_ascii=False, indent=2))
        notes = _notes(articles, preds, fields)
        put("references.ris", references.to_ris(articles, notes))
        put("references.bib", references.to_bibtex(articles, notes))
        put("extraction.csv", crate.extraction_csv(articles, keys, preds, annos, fields))
        put("results.xlsx", xlsx)
        graph = crate.build_graph(project, articles, keys, files, info, now)
        put("ro-crate-metadata.json", json.dumps(graph, ensure_ascii=False, indent=2))
    return {"articles": len(articles), "pdf": n_pdf, "text": n_text}


def _export_payload(job: ExportJob) -> dict:
    return {
        "id": str(job.id),
        "status": job.status,
        "result": job.result_json,
        "error": job.error,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "download": job.status == "COMPLETED" and bool(job.filename),
    }


async def _latest_export(
    db: AsyncSession, project_id: uuid.UUID, search=None, kind: str | None = None
) -> ExportJob | None:
    """Last export of the project (or of this search if ``search`` is given), of
    this ``kind`` if given — the status GETs filter by kind, the POSTs do not
    (one export at a time per project, R3)."""
    cond = [ExportJob.project_id == project_id]
    if search is not None:
        cond.append(in_search(ExportJob.search_id, search))
    if kind is not None:
        kinds = (kind,) if isinstance(kind, str) else tuple(kind)
        cond.append(ExportJob.kind.in_(kinds))
    return (
        (
            await db.execute(
                select(ExportJob)
                .where(*cond)
                .order_by(ExportJob.created_at.desc(), ExportJob.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


@router.post(
    "/{project_id}/export/crate",
    status_code=202,
    dependencies=[Depends(rate_limit_user("export_crate", 10))],
)
async def start_crate_export(
    project_id: uuid.UUID, db: DbDep, user: UserDep, search: uuid.UUID | None = None
) -> dict:
    """Launches the RO-Crate export in the background (e-mail at the end); only one at a time."""
    from app.tasks.export import export_task

    project = await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)
    job = await _latest_export(db, project.id)
    scope = await get_search(db, project, search)
    if (
        job is not None
        and job.status in ("PENDING", "RUNNING")
        and (job.search_id or (await default_search(db, project)).id) != scope.id
    ):  # one export at a time per project: do not silently return another search's
        raise HTTPException(status_code=409, detail="another export is in progress")
    if job is None or job.status not in ("PENDING", "RUNNING"):
        job = ExportJob(
            project_id=project.id, user_id=user.id, search_id=scope.id, status="PENDING"
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)
        export_task.delay(str(job.id))
        await db.refresh(job)
    return _export_payload(job)


@router.get("/{project_id}/export/crate")
async def get_crate_export(
    project_id: uuid.UUID, db: DbDep, user: UserDep, search: uuid.UUID | None = None
) -> dict | None:
    """Last RO-Crate export of the search (status, progress, downloadable?)."""
    project = await _require_project_member(db, project_id, user)
    job = await _latest_export(db, project_id, await get_search(db, project, search), kind="crate")
    return _export_payload(job) if job else None


@router.get("/{project_id}/export/crate/{job_id}/download")
async def download_crate(
    project_id: uuid.UUID, job_id: uuid.UUID, db: DbDep, user: UserDep
) -> FileResponse:
    project = await _require_project_member(db, project_id, user)
    job = await db.get(ExportJob, job_id)
    if (
        job is None
        or job.project_id != project.id
        or job.kind != "crate"
        or job.status != "COMPLETED"
        or not job.filename
    ):  # same 404 for every mismatch (incl. a wrong-kind id): no type oracle
        raise HTTPException(status_code=404, detail="export not found")
    path = Path(export_dir()) / job.filename
    if not path.is_file():  # purged (over 7 days): rerun needed
        raise HTTPException(status_code=410, detail="export expired")
    return FileResponse(
        path, media_type="application/zip", filename=f"{_slug(project)}-ro-crate.zip"
    )


# --- Tabular export (xlsx | csv | csv.gz), asynchronous
# (spec 2026-12-17-export-xlsx-async §3 + 2026-12-17-export-tabulaire §1) ---------
# Same pattern as the RO-Crate above: POST 202 + worker task + e-mail at the end,
# status and download of the last job. The sync route GET /{project_id}/export.xlsx
# is kept as-is (R9) — a 62 k-article lot no longer builds inside the API process.


@router.post(
    "/{project_id}/export/xlsx",
    status_code=202,
    dependencies=[Depends(rate_limit_user("export_xlsx", 10))],
)
async def start_xlsx_export(
    project_id: uuid.UUID,
    db: DbDep,
    user: UserDep,
    search: uuid.UUID | None = None,
    format: Annotated[str, Query(pattern=EXPORT_FORMATS)] = "xlsx",
    preset: Annotated[str, Query(pattern=EXPORT_PRESETS)] = "full",
    include_unpredicted: bool = True,
) -> dict:
    """Launches the tabular export (xlsx | csv | csv.gz) in the background (e-mail
    at the end); only one export at a time per project — the check has no kind
    filter (R3). Sans paramètre : le comportement exact du xlsx async existant
    (spec 2026-12-17-export-tabulaire R1)."""
    from app.tasks.export import xlsx_export_task

    project = await _require_project_member(db, project_id, user)
    job = await _latest_export(db, project.id)
    scope = await get_search(db, project, search)
    if (
        job is not None
        and job.status in ("PENDING", "RUNNING")
        and (job.search_id or (await default_search(db, project)).id) != scope.id
    ):  # one export at a time per project: do not silently return another search's
        raise HTTPException(status_code=409, detail="another export is in progress")
    if job is None or job.status not in ("PENDING", "RUNNING"):
        job = ExportJob(
            project_id=project.id,
            user_id=user.id,
            search_id=scope.id,
            kind=format,
            status="PENDING",
        )
        if preset != "full" or not include_unpredicted:
            # options du worker : pas de colonne dédiée (aucune migration — R2),
            # elles voyagent dans result_json jusqu'à consommation par la tâche.
            job.result_json = {"preset": preset, "include_unpredicted": include_unpredicted}
        db.add(job)
        await db.commit()
        await db.refresh(job)
        xlsx_export_task.delay(str(job.id))
        await db.refresh(job)
    return _export_payload(job)


@router.get("/{project_id}/export/xlsx")
async def get_xlsx_export(
    project_id: uuid.UUID, db: DbDep, user: UserDep, search: uuid.UUID | None = None
) -> dict | None:
    """Last tabular export of the search (xlsx | csv | csv.gz — status, progress,
    downloadable?)."""
    project = await _require_project_member(db, project_id, user)
    job = await _latest_export(
        db, project_id, await get_search(db, project, search), kind=_TABULAR_KINDS
    )
    return _export_payload(job) if job else None


@router.get("/{project_id}/export/xlsx/{job_id}/download")
async def download_xlsx(
    project_id: uuid.UUID, job_id: uuid.UUID, db: DbDep, user: UserDep
) -> FileResponse:
    project = await _require_project_member(db, project_id, user)
    job = await db.get(ExportJob, job_id)
    if (
        job is None
        or job.project_id != project.id
        or job.kind not in _TABULAR_KINDS
        or job.status != "COMPLETED"
        or not job.filename
    ):  # same 404 for every mismatch (incl. a wrong-kind id): no type oracle
        raise HTTPException(status_code=404, detail="export not found")
    path = Path(export_dir()) / job.filename
    if not path.is_file():  # purged (over 7 days): rerun needed
        raise HTTPException(status_code=410, detail="export expired")
    media_type, ext = _DL_META[job.kind]
    return FileResponse(path, media_type=media_type, filename=f"{_slug(project)}-export{ext}")
