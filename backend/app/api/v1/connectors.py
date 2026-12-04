"""File-connector routes: GET /connectors + POST /projects/{id}/import-connector/{code}.

The list drives the frontend Import page (one dropzone per connector, from the
manifests); the POST streams the uploaded file to EXPORT_DIR/uploads (same
pattern as the RO-Crate import) and launches the generic Celery task. The file
is untrusted input: size cap, connector existence, and an early header
validation happen before anything is imported.
"""

from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, rate_limit_user
from app.api.v1.projects import (
    _require_lead_or_admin,
    _require_no_active_job,
    _require_project_member,
)
from app.connectors import ConnectorError, get_connector, list_connectors
from app.db.models import ProjectStatus, User
from app.tasks.connector_import import import_connector_batch_task, import_connector_task

logger = logging.getLogger(__name__)

router = APIRouter(tags=["connectors"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_user)]

#: Raw upload cap. One ALURES NTS ~ 10-20 Ko: 512 Mo covers the whole EU export.
MAX_CONNECTOR_BYTES = 512 * 1024 * 1024

#: spec 2026-12-03-batch R2: lot caps — 50 files, 512 Mo per file, 2 Go total.
MAX_CONNECTOR_BATCH_FILES = 50
MAX_CONNECTOR_BATCH_BYTES = 2 * 1024 * 1024 * 1024


def upload_dir() -> Path:
    d = Path(os.environ.get("EXPORT_DIR", "/app/exports")) / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


@router.get("/connectors")
async def connectors(user: UserDep) -> list[dict]:
    """The available file connectors (manifests), for the Import page."""
    return list_connectors()


@router.post(
    "/projects/{project_id}/import-connector/{code}",
    status_code=202,
    dependencies=[Depends(rate_limit_user("import_connector", 5))],
)
async def import_connector(
    project_id: uuid.UUID,
    code: str,
    request: Request,
    db: DbDep,
    user: UserDep,
) -> dict:
    """Body = the connector file (raw bytes). Launches the import in the background."""
    project = await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)
    try:
        get_connector(code)
    except ConnectorError:
        raise HTTPException(status_code=404, detail=f"unknown connector: {code}") from None
    if project.status == ProjectStatus.PROCESSING:
        raise HTTPException(status_code=409, detail="import already in progress")
    await _require_no_active_job(db, project.id)

    path = upload_dir() / f"connector-{code}-{uuid.uuid4().hex}.csv"
    size = 0
    try:
        with open(path, "wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_CONNECTOR_BYTES:
                    raise HTTPException(status_code=413, detail="file too large")
                out.write(chunk)
        if size == 0:
            raise HTTPException(status_code=422, detail="empty body")
        _validate_early(code, path)
    except HTTPException:
        path.unlink(missing_ok=True)
        raise
    except BaseException:
        path.unlink(missing_ok=True)
        raise

    job = import_connector_task.delay(str(project_id), code, str(path), str(user.id))
    return {
        "job_id": job.id,
        "project_id": str(project_id),
        "connector": code,
        "bytes": size,
    }


@router.post(
    "/projects/{project_id}/import-connector/{code}/batch",
    status_code=202,
    response_model=None,
    dependencies=[Depends(rate_limit_user("import_connector", 5))],
)
async def import_connector_batch(
    project_id: uuid.UUID,
    code: str,
    db: DbDep,
    user: UserDep,
    files: list[UploadFile] = File(default=[]),  # noqa: B008 — FastAPI marker
) -> JSONResponse | dict:
    """Multipart batch (spec 2026-12-03-batch): field ``files``, 1..50 CSVs.

    One lot = one ImportJob (R3); the worker imports the files in list order
    and stops at the first failure (R4). Every file is validated before the
    job starts (R2): a refusal lists ALL the invalid files and deletes every
    written file. Same rate-limit scope and project guards as the single-file
    endpoint — a lot counts as ONE call (R6)."""
    project = await _require_project_member(db, project_id, user)
    await _require_lead_or_admin(db, project_id, user)
    try:
        get_connector(code)
    except ConnectorError:
        raise HTTPException(status_code=404, detail=f"unknown connector: {code}") from None
    if project.status == ProjectStatus.PROCESSING:
        raise HTTPException(status_code=409, detail="import already in progress")
    await _require_no_active_job(db, project.id)

    if not files:
        raise HTTPException(status_code=422, detail="empty")
    if len(files) > MAX_CONNECTOR_BATCH_FILES:
        raise HTTPException(status_code=422, detail="too_many_files")

    d = upload_dir()
    written: list[tuple[str, Path, int]] = []  # (name, path, size)
    total = 0
    for f in files:
        name = f.filename or "fichier"
        path = d / f"connector-{code}-{uuid.uuid4().hex}.csv"
        size = 0
        try:
            with open(path, "wb") as out:
                while chunk := await f.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_CONNECTOR_BYTES:
                        raise HTTPException(status_code=413, detail="file too large")
                    out.write(chunk)
                    total += len(chunk)
                    if total > MAX_CONNECTOR_BATCH_BYTES:
                        raise HTTPException(status_code=413, detail="batch too large")
            written.append((name, path, size))
        except Exception:
            for _, p, _ in written:
                p.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            raise

    # R2: header check per file, ALL the refusals are listed (not the first one).
    errors: list[dict] = []
    for name, path, size in written:
        if size == 0:
            errors.append({"name": name, "detail": "empty"})
            continue
        detail = _head_detail(code, path)
        if detail is not None:
            errors.append({"name": name, "detail": detail})
    if errors:
        for _, p, _ in written:
            p.unlink(missing_ok=True)
        return JSONResponse(status_code=422, content={"errors": errors})

    job = import_connector_batch_task.delay(
        str(project_id), code, [str(p) for _, p, _ in written], str(user.id)
    )
    return {
        "job_id": job.id,
        "project_id": str(project_id),
        "connector": code,
        "files": [n for n, _, _ in written],
        "bytes": total,
    }


def _head_detail(code: str, path: Path) -> str | None:
    """The connector's header verdict on ONE file (batch, R2): None = conforming,
    else the short refusal message. Connectors without ``validate_head`` pass
    (the task fails cleanly on a bad file: job FAILED, error visible in GET /jobs)."""
    validate = getattr(get_connector(code), "validate_head", None)
    if validate is None:
        return None
    try:
        with open(path, "rb") as f:
            head = f.read(64 * 1024).decode("utf-8", errors="replace")
    except OSError:
        return "unreadable file"
    try:
        validate(head)
    except ConnectorError as exc:
        return str(exc)
    return None


def _validate_early(code: str, path: Path) -> None:
    """Connector header check before the 202 (422 + file deleted if refused).

    The connector may expose ``validate_head(head: str)``: the first 64 KiB of
    the file, decoded tolerantly. A CSV always has its header line in there;
    connectors without ``validate_head`` skip the check (the task fails cleanly
    on a bad file: job FAILED, error visible in GET /jobs).
    """
    connector = get_connector(code)
    validate = getattr(connector, "validate_head", None)
    if validate is None:
        return
    try:
        with open(path, "rb") as f:
            head = f.read(64 * 1024).decode("utf-8", errors="replace")
    except OSError:
        raise HTTPException(status_code=422, detail="unreadable file") from None
    try:
        validate(head)
    except ConnectorError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
