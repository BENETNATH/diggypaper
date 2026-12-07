"""Tests for the file-connector pipeline: registry, ALURES parsing, generic import.

The Celery task follows C1/C2 (dedicated thread + asyncio.run): the async core
is exercised with the test session factory (same pattern as test_tasks_import),
eager Celery being set in conftest.
"""

import csv
from pathlib import Path

import pytest
from sqlalchemy import select

from app.connectors import ConnectorError, get_connector, list_connectors
from app.connectors.alures import iter_records, nts_text, validate_head
from app.db.models import Article, ImportJob, ImportJobStatus, Project, ProjectStatus, User
from app.tasks.connector_import import _import_connector, _import_connector_batch

HEADER = [
    "nts_id",
    "title",
    "identifier",
    "publication_date",
    "publication_year",
    "version",
    "country",
    "language_code",
    "eu_submission",
    "project_duration",
    "keywords",
    "purposes",
    "project_objectives",
    "potential_benefits",
    "procedures",
    "expected_impacts",
    "expected_harms",
    "total_number_of_animals",
    "animals_fate",
    "fate_reasons",
    "replacement",
    "reduction",
    "refinement",
    "species_choice_explanation",
    "severe_procedure",
    "nhp_use",
    "url",
    "translated_title",
    "country_code",
    "language",
]


def _nts_row(identifier="NTS-FR-307432", title="Etude de pharmacocin\u00e9tique chez le chat"):
    return {
        "nts_id": "29071.0",
        "title": title,
        "identifier": identifier,
        "publication_date": "31-03-2023",
        "publication_year": "2023.0",
        "version": "1.0",
        "country": "France",
        "language_code": "fr",
        "eu_submission": "yes",
        "project_duration": "12.0",
        "keywords": "\u200bAdministration orale, Pr\u00e9l\u00e8vements sanguins",
        "purposes": "[PT33]Translational and applied research",
        "project_objectives": "\u200bL'objectif du projet.",
        "potential_benefits": "\u200bLes b\u00e9n\u00e9fices attendus.",
        "procedures": "\u200bDeux administrations orales par animal.",
        "expected_impacts": "",
        "expected_harms": "\u200bDouleurs aux sites de pr\u00e9l\u00e8vements.",
        "total_number_of_animals": "24.0",
        "animals_fate": "[{Species : Cats(Felis catus), Reused: 24}]",
        "fate_reasons": "\u200bTous les animaux seront gard\u00e9s en vie.",
        "replacement": "\u200bAucune m\u00e9thode alternative.",
        "reduction": "\u200b24 animaux seront inclus.",
        "refinement": "\u200bH\u00e9bergement par groupe de 2 ou 3.",
        "species_choice_explanation": "\u200bEsp\u00e8ce cible adulte.",
        "severe_procedure": "",
        "nhp_use": "",
        "url": "https://webgate.ec.europa.eu/envdataportal/...",
        "translated_title": "Pharmacokinetic study",
        "country_code": "fr",
        "language": "French",
    }


def _write_csv(path: Path, rows: list[dict]) -> Path:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=HEADER, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


@pytest.fixture
def csv_file(tmp_path) -> Path:
    return _write_csv(tmp_path / "nts.csv", [_nts_row()])


# ---------------------------------------------------------------- registry


def test_registry_lists_alures():
    manifests = list_connectors()
    codes = {m["code"] for m in manifests}
    assert "alures" in codes
    manifest = get_connector("alures").MANIFEST
    assert manifest["label"] == "ALURES (NTS)"
    assert ".csv" in manifest["extensions"]


def test_registry_unknown_code():
    with pytest.raises(ConnectorError):
        get_connector("nope")


def test_validate_head_refuses_missing_columns():
    with pytest.raises(ConnectorError):
        validate_head("wrong,header\n")
    validate_head("Identifier,Title\n")  # case-insensitive, quoted tolerated


# ---------------------------------------------------------------- parsing


def test_article_record_normalized(csv_file):
    (record,) = iter_records(str(csv_file))
    assert record["native_id"] == "NTS-FR-307432"
    # DD-MM-YYYY -> ISO (pub_year is int(date[:4]) downstream: the trap is here)
    assert record["pub_date"] == "2023-03-31"
    assert record["pub_year"] == 2023
    assert record["journal"] == "France"
    assert record["original_language"] == "fr"
    kinds = {s["title"]: s["kind"] for s in record["sections"]}
    assert kinds["Abstract"] == "other" or "abstract" in kinds.get("Abstract", "")
    assert kinds["Methods"] == "methods"
    assert "Procedures:" in nts_text(_nts_row())
    # zero-width spaces are stripped everywhere
    assert "\u200b" not in nts_text(_nts_row())


def test_nts_text_loses_no_column():
    row = _nts_row()
    row["some_future_column"] = "valeur inattendue"
    text = nts_text(row)
    assert "some_future_column: valeur inattendue" in text


def test_iter_records_skips_rows_without_identifier(tmp_path):
    path = _write_csv(
        tmp_path / "nts.csv",
        [_nts_row(), _nts_row(identifier="", title="Sans identifiant")],
    )
    records = list(iter_records(str(path)))
    assert len(records) == 1
    assert records[0]["native_id"] == "NTS-FR-307432"


def test_iter_records_tolerates_oversized_field(tmp_path):
    """A free-text field beyond the csv default limit (131072) still imports."""
    row = _nts_row()
    row["procedures"] = "x" * 200_000  # a very long NTS "Procedures" column
    path = _write_csv(tmp_path / "nts-big.csv", [row])
    records = list(iter_records(str(path)))
    assert len(records) == 1
    assert records[0]["native_id"] == "NTS-FR-307432"
    assert len(records[0]["methods_text"]) > 200_000


def test_iter_records_refuses_bad_header(tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("col1,col2\n1,2\n", encoding="utf-8")
    with pytest.raises(ConnectorError):
        list(iter_records(str(path)))


# ---------------------------------------------------------------- import task


async def test_import_creates_articles(session, csv_file, monkeypatch):
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    project = Project(title="NTS")
    user = User(email="lead@example.org", hashed_password="x")
    session.add(project)
    session.add(user)
    await session.commit()

    result = await _import_connector(
        str(project.id),
        "alures",
        str(csv_file),
        job_id=None,
        user_id=str(user.id),
        session_factory=_factory(session),
    )
    assert result["imported"] == 1
    assert result["duplicates"] == 0
    articles = (await session.execute(select(Article))).scalars().all()
    assert len(articles) == 1
    art = articles[0]
    assert art.source == "alures"
    assert art.native_id == "NTS-FR-307432"
    assert art.origin == "alures"
    assert art.pub_year == 2023
    titles = [s["title"] for s in art.sections]
    assert "Abstract" in titles and "Methods" in titles
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.COMPLETED
    assert job.source == "alures"
    # kind="connector" routes restart-recovery to the default queue
    # (spec 2026-12-01-parallelisme-par-lead)
    assert job.kind == "connector"
    q = select(Project).where(Project.id == project.id).execution_options(populate_existing=True)
    fresh = (await session.execute(q)).scalar_one()
    assert fresh.status == ProjectStatus.FROZEN  # committed by the task session


async def test_reimport_deduplicates(session, csv_file, monkeypatch):
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    project = Project(title="NTS")
    session.add(project)
    await session.commit()

    first = await _import_connector(
        str(project.id), "alures", str(csv_file), job_id=None, session_factory=_factory(session)
    )
    csv2 = _write_csv(Path(str(csv_file) + ".2"), [_nts_row()])
    second = await _import_connector(
        str(project.id), "alures", str(csv2), job_id=None, session_factory=_factory(session)
    )
    assert first["imported"] == 1
    assert second["imported"] == 0
    assert second["duplicates"] == 1
    articles = (await session.execute(select(Article))).scalars().all()
    assert len(articles) == 1  # still one: identity (alures, NTS-FR-307432)
    assert first["truncated"] is False


async def test_import_failure_restores_project(session, tmp_path, monkeypatch):
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    project = Project(title="NTS", status=ProjectStatus.FROZEN)
    session.add(project)
    await session.commit()
    bad = tmp_path / "bad.csv"
    bad.write_text("col1,col2\n1,2\n", encoding="utf-8")

    with pytest.raises(ConnectorError):
        await _import_connector(
            str(project.id), "alures", str(bad), job_id=None, session_factory=_factory(session)
        )
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.FAILED
    assert job.error  # displayable reason
    q = select(Project).where(Project.id == project.id).execution_options(populate_existing=True)
    fresh = (await session.execute(q)).scalar_one()
    assert fresh.status == ProjectStatus.FROZEN  # restored by the task session
    assert not bad.exists()  # the uploaded file is consumed even on failure


async def test_import_cap_truncates(session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    monkeypatch.setattr(get_settings(), "import_max_articles", 2)
    rows = [_nts_row(identifier=f"NTS-FR-{i}") for i in range(3, 8)]
    path = _write_csv(tmp_path / "nts.csv", rows)
    project = Project(title="NTS")
    session.add(project)
    await session.commit()

    result = await _import_connector(
        str(project.id), "alures", str(path), job_id=None, session_factory=_factory(session)
    )
    assert result["imported"] == 2
    assert result["truncated"] is True


async def test_import_cap_zero_is_unlimited(session, tmp_path, monkeypatch):
    """IMPORT_MAX_ARTICLES=0 means UNLIMITED (cf. app.pubmed._esearch_max),
    not "import nothing" — a staging .env uses 0 on purpose."""
    from app.core.config import get_settings
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    monkeypatch.setattr(get_settings(), "import_max_articles", 0)
    rows = [_nts_row(identifier=f"NTS-FR-{i}") for i in range(3, 8)]
    path = _write_csv(tmp_path / "nts.csv", rows)
    project = Project(title="NTS")
    session.add(project)
    await session.commit()

    result = await _import_connector(
        str(project.id), "alures", str(path), job_id=None, session_factory=_factory(session)
    )
    assert result["imported"] == 5
    assert result["truncated"] is False


async def test_import_connector_refuses_non_http_fulltext_url(session, tmp_path, monkeypatch):
    """spec 2026-12-06 §5 : l'adresse du texte intégral d'un import connecteur
    est filtrée comme dans les autres imports — une adresse javascript: n'est
    pas enregistrée (vector de XSS stocké dans le lien « Article en ligne »)."""
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    row = _nts_row(identifier="NTS-FR-XSS")
    row["url"] = "javascript:alert(document.cookie)"
    path = _write_csv(tmp_path / "xss.csv", [row])
    project = Project(title="NTS")
    session.add(project)
    await session.commit()

    result = await _import_connector(
        str(project.id), "alures", str(path), job_id=None, session_factory=_factory(session)
    )
    assert result["imported"] == 1
    art = (await session.execute(select(Article))).scalars().one()
    assert art.fulltext_url is None


async def test_import_connector_keeps_https_fulltext_url(session, tmp_path, monkeypatch):
    """spec 2026-12-06 §5 : une adresse https:// est enregistrée (comportement
    actuel conservé)."""
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    row = _nts_row(identifier="NTS-FR-HTTPS")
    row["url"] = "https://example.org/fulltext.pdf"
    path = _write_csv(tmp_path / "ok.csv", [row])
    project = Project(title="NTS")
    session.add(project)
    await session.commit()

    result = await _import_connector(
        str(project.id), "alures", str(path), job_id=None, session_factory=_factory(session)
    )
    assert result["imported"] == 1
    art = (await session.execute(select(Article))).scalars().one()
    assert art.fulltext_url == "https://example.org/fulltext.pdf"


def _factory(session):
    """Session factory bound to the test engine: new sessions on the same DB."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(session.bind, class_=type(session), expire_on_commit=False)


# ---------------------------------------------------------------- API routes


async def test_connectors_listing(client, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    resp = await client.get("/api/v1/connectors")
    assert resp.status_code == 200, resp.text
    manifests = resp.json()
    codes = {m["code"] for m in manifests}
    assert "alures" in codes


async def test_import_connector_endpoint(
    client, session, researcher_user, do_login, csv_file, tmp_path, monkeypatch
):

    from sqlalchemy.ext.asyncio import async_sessionmaker

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    from app.db.models import ProjectMember, ProjectMemberRole

    project = Project(title="P", created_by=researcher_user.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id,
            user_id=researcher_user.id,
            role_in_project=ProjectMemberRole.LEAD,
        )
    )
    await session.commit()
    factory = async_sessionmaker(session.bind, class_=type(session), expire_on_commit=False)
    monkeypatch.setattr("app.tasks.connector_import._session_factory_override", factory)

    resp = await client.post(
        f"/api/v1/projects/{project.id}/import-connector/alures",
        content=csv_file.read_bytes(),
        headers={"content-type": "text/csv"},
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["connector"] == "alures"
    articles = (
        (await session.execute(select(Article).where(Article.project_id == project.id)))
        .scalars()
        .all()
    )
    assert len(articles) == 1
    assert articles[0].native_id == "NTS-FR-307432"


async def test_import_connector_refuses_bad_header(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    from app.db.models import ProjectMember, ProjectMemberRole

    project = Project(title="P", created_by=researcher_user.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id,
            user_id=researcher_user.id,
            role_in_project=ProjectMemberRole.LEAD,
        )
    )
    await session.commit()

    resp = await client.post(
        f"/api/v1/projects/{project.id}/import-connector/alures",
        content=b"col1,col2\n1,2\n",
        headers={"content-type": "text/csv"},
    )
    assert resp.status_code == 422, resp.text
    assert "missing_columns" in resp.json()["detail"]
    articles = (
        (await session.execute(select(Article).where(Article.project_id == project.id)))
        .scalars()
        .all()
    )
    assert articles == []  # nothing imported


async def test_import_connector_unknown_code(client, session, researcher_user, do_login):
    from app.db.models import ProjectMember, ProjectMemberRole

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id,
            user_id=researcher_user.id,
            role_in_project=ProjectMemberRole.LEAD,
        )
    )
    await session.commit()
    resp = await client.post(
        f"/api/v1/projects/{project.id}/import-connector/nope",
        content=b"x",
        headers={"content-type": "text/csv"},
    )
    assert resp.status_code == 404, resp.text


def test_import_connector_runs_on_default_queue():
    """spec 2026-12-01-parallelisme-par-lead: the file import no longer sits on
    the serialized « ingest » queue (NCBI-only) — it runs on the default queue,
    in parallel with the analysis / indexing tasks. (The celery task carries no
    ``queue`` option: the router's default queue applies.)"""
    from app.tasks.connector_import import import_connector_task

    assert getattr(import_connector_task, "queue", None) != "ingest"


# ---------------------------------------------------------------- batch task


async def test_batch_task_happy_path(session, tmp_path, monkeypatch):
    """2 files → one COMPLETED job, result_json carries the last file's
    {file_index, file_count} (R5), all files consumed."""
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    project = Project(title="NTS")
    session.add(project)
    await session.commit()
    a = _write_csv(tmp_path / "a.csv", [_nts_row(identifier="NTS-FR-200")])
    c = _write_csv(tmp_path / "c.csv", [_nts_row(identifier="NTS-FR-201")])

    result = await _import_connector_batch(
        str(project.id),
        "alures",
        [str(a), str(c)],
        job_id=None,
        session_factory=_factory(session),
    )
    assert result["imported"] == 2
    assert result["duplicates"] == 0
    assert result["file_index"] == 2
    assert result["file_count"] == 2
    articles = (await session.execute(select(Article))).scalars().all()
    assert [x.native_id for x in articles] == ["NTS-FR-200", "NTS-FR-201"]
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.COMPLETED
    assert job.source == "alures"
    assert job.kind == "connector"
    assert job.query == "batch: 2 fichiers"
    assert job.result_json["file_index"] == 2
    assert job.result_json["file_count"] == 2
    assert not a.exists() and not c.exists()  # consumed, like the single-file path
    q = select(Project).where(Project.id == project.id).execution_options(populate_existing=True)
    assert (await session.execute(q)).scalar_one().status == ProjectStatus.FROZEN


async def test_batch_task_second_file_fails(session, tmp_path, monkeypatch):
    """R4: file 2 of 3 is bad → job FAILED with « fichier 2/3 (b.csv) : … »,
    file 1's articles stay, file 3 is not processed, the files are consumed."""
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    project = Project(title="NTS", status=ProjectStatus.FROZEN)
    session.add(project)
    await session.commit()
    a = _write_csv(tmp_path / "a.csv", [_nts_row(identifier="NTS-FR-100")])
    b = tmp_path / "b.csv"
    b.write_text("col1,col2\n1,2\n", encoding="utf-8")
    c = _write_csv(tmp_path / "c.csv", [_nts_row(identifier="NTS-FR-102")])

    with pytest.raises(Exception) as ei:
        await _import_connector_batch(
            str(project.id),
            "alures",
            [str(a), str(b), str(c)],
            job_id=None,
            session_factory=_factory(session),
        )
    assert "fichier 2/3 (b.csv)" in str(ei.value)
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.FAILED
    assert "fichier 2/3 (b.csv)" in (job.error or "")
    assert job.error  # displayable reason
    articles = (await session.execute(select(Article))).scalars().all()
    assert [x.native_id for x in articles] == ["NTS-FR-100"]  # file 3 unprocessed
    assert not a.exists() and not b.exists() and not c.exists()
    q = select(Project).where(Project.id == project.id).execution_options(populate_existing=True)
    assert (await session.execute(q)).scalar_one().status == ProjectStatus.FROZEN  # restored


async def test_batch_reimport_deduplicates(session, tmp_path, monkeypatch):
    """R4: rerunning the whole lot is safe — the native identifiers already
    imported are deduplicated (same property as test_reimport_deduplicates)."""
    from app.tasks import vectorize

    monkeypatch.setattr(vectorize.vectorize_task, "delay", lambda *a, **kw: None)
    project = Project(title="NTS")
    session.add(project)
    await session.commit()
    lot1 = [
        _write_csv(tmp_path / "l1a.csv", [_nts_row(identifier="NTS-FR-300")]),
        _write_csv(tmp_path / "l1b.csv", [_nts_row(identifier="NTS-FR-301")]),
    ]
    first = await _import_connector_batch(
        str(project.id),
        "alures",
        [str(p) for p in lot1],
        job_id=None,
        session_factory=_factory(session),
    )
    assert first["imported"] == 2
    lot2 = [
        _write_csv(tmp_path / "l2a.csv", [_nts_row(identifier="NTS-FR-300")]),
        _write_csv(tmp_path / "l2b.csv", [_nts_row(identifier="NTS-FR-301")]),
    ]
    second = await _import_connector_batch(
        str(project.id),
        "alures",
        [str(p) for p in lot2],
        job_id=None,
        session_factory=_factory(session),
    )
    assert second["imported"] == 0
    assert second["duplicates"] == 2
    articles = (await session.execute(select(Article))).scalars().all()
    assert len(articles) == 2  # identities (alures, NTS-FR-30x) untouched
    jobs = (await session.execute(select(ImportJob))).scalars().all()
    assert all(j.status == ImportJobStatus.COMPLETED for j in jobs)


# ---------------------------------------------------------------- batch API


async def _lead_project(session, user) -> Project:
    from app.db.models import ProjectMember, ProjectMemberRole

    project = Project(title="P", created_by=user.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id,
            user_id=user.id,
            role_in_project=ProjectMemberRole.LEAD,
        )
    )
    await session.commit()
    return project


def _batch_url(project_id) -> str:
    return f"/api/v1/projects/{project_id}/import-connector/alures/batch"


async def test_import_connector_batch_endpoint(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    """3 files → 202 with {job_id, files, bytes}, ONE job (R3), 3 articles
    (the eager task ran the lot in order)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.api.v1.connectors import upload_dir

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = await _lead_project(session, researcher_user)
    factory = async_sessionmaker(session.bind, class_=type(session), expire_on_commit=False)
    monkeypatch.setattr("app.tasks.connector_import._session_factory_override", factory)

    paths = [
        _write_csv(tmp_path / f"nts-{i}.csv", [_nts_row(identifier=f"NTS-FR-{i}")])
        for i in (1, 2, 3)
    ]
    resp = await client.post(
        _batch_url(project.id),
        files=[("files", (p.name, p.read_bytes(), "text/csv")) for p in paths],
    )
    assert resp.status_code == 202, resp.text
    payload = resp.json()
    assert payload["connector"] == "alures"
    assert payload["project_id"] == str(project.id)
    assert payload["files"] == [p.name for p in paths]
    assert payload["bytes"] == sum(p.stat().st_size for p in paths)
    assert payload["job_id"]

    jobs = (await session.execute(select(ImportJob))).scalars().all()
    assert len(jobs) == 1  # one lot = one job
    assert jobs[0].kind == "connector"
    assert jobs[0].source == "alures"
    assert jobs[0].query == "batch: 3 fichiers"
    assert jobs[0].status == ImportJobStatus.COMPLETED
    articles = (await session.execute(select(Article))).scalars().all()
    assert [x.native_id for x in articles] == ["NTS-FR-1", "NTS-FR-2", "NTS-FR-3"]
    assert not any(upload_dir().iterdir())  # the worker consumed the uploads


async def test_import_connector_batch_empty(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    """R2: 0 file → 422 « empty », no job, nothing written."""
    from app.api.v1.connectors import upload_dir

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = await _lead_project(session, researcher_user)
    resp = await client.post(_batch_url(project.id), data={})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "empty"
    assert (await session.execute(select(ImportJob))).scalars().all() == []
    assert not any(upload_dir().iterdir())


async def test_import_connector_batch_too_many_files(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    """R2: >50 files → 422 « too_many_files », nothing written."""
    from app.api.v1.connectors import upload_dir

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = await _lead_project(session, researcher_user)
    files = [
        ("files", (f"f{i}.csv", b"nts_id,identifier\n1,NTS-FR-1\n", "text/csv")) for i in range(51)
    ]
    resp = await client.post(_batch_url(project.id), files=files)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "too_many_files"
    assert (await session.execute(select(ImportJob))).scalars().all() == []
    assert not any(upload_dir().iterdir())


async def test_import_connector_batch_lists_all_invalid_headers(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    """R2: the 422 refusal lists EVERY invalid file (not the first one), no
    job is created, and every written file is deleted."""
    from app.api.v1.connectors import upload_dir

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = await _lead_project(session, researcher_user)
    good = _write_csv(tmp_path / "good.csv", [_nts_row()])
    bad1 = tmp_path / "bad1.csv"
    bad1.write_text("col1,col2\n1,2\n", encoding="utf-8")
    bad2 = tmp_path / "bad2.csv"
    bad2.write_text("other,header\n3,4\n", encoding="utf-8")
    resp = await client.post(
        _batch_url(project.id),
        files=[
            ("files", ("good.csv", good.read_bytes(), "text/csv")),
            ("files", ("bad1.csv", bad1.read_bytes(), "text/csv")),
            ("files", ("bad2.csv", bad2.read_bytes(), "text/csv")),
        ],
    )
    assert resp.status_code == 422, resp.text
    errors = resp.json()["errors"]
    assert {e["name"] for e in errors} == {"bad1.csv", "bad2.csv"}
    assert all("missing_columns" in e["detail"] for e in errors)
    assert (await session.execute(select(ImportJob))).scalars().all() == []
    assert not any(upload_dir().iterdir())  # written files deleted before the refusal


async def test_import_connector_batch_empty_file_refused(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    """R2: a 0-byte file is refused (422, named) before any job; the valid
    file is also deleted (nothing is partially accepted)."""
    from app.api.v1.connectors import upload_dir

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = await _lead_project(session, researcher_user)
    good = _write_csv(tmp_path / "good.csv", [_nts_row()])
    resp = await client.post(
        _batch_url(project.id),
        files=[
            ("files", ("empty.csv", b"", "text/csv")),
            ("files", ("good.csv", good.read_bytes(), "text/csv")),
        ],
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"] == [{"name": "empty.csv", "detail": "empty"}]
    assert (await session.execute(select(ImportJob))).scalars().all() == []
    assert not any(upload_dir().iterdir())


async def test_import_connector_batch_file_too_large_413(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    """R2: one file beyond MAX_CONNECTOR_BYTES → 413, written files deleted, no job."""
    from app.api.v1 import connectors as conn_api
    from app.api.v1.connectors import upload_dir

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(conn_api, "MAX_CONNECTOR_BYTES", 10)
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = await _lead_project(session, researcher_user)
    good = _write_csv(tmp_path / "good.csv", [_nts_row()])  # far more than 10 bytes
    resp = await client.post(
        _batch_url(project.id), files=[("files", ("good.csv", good.read_bytes(), "text/csv"))]
    )
    assert resp.status_code == 413, resp.text
    assert (await session.execute(select(ImportJob))).scalars().all() == []
    assert not any(upload_dir().iterdir())


async def test_import_connector_batch_total_too_large_413(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    """R2: the lot beyond MAX_CONNECTOR_BATCH_BYTES → 413, written files deleted."""
    from app.api.v1 import connectors as conn_api
    from app.api.v1.connectors import upload_dir

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(conn_api, "MAX_CONNECTOR_BYTES", 512 * 1024 * 1024)
    monkeypatch.setattr(conn_api, "MAX_CONNECTOR_BATCH_BYTES", 30)
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = await _lead_project(session, researcher_user)
    resp = await client.post(
        _batch_url(project.id),
        files=[
            ("files", ("a.csv", b"0" * 16, "text/csv")),
            ("files", ("b.csv", b"0" * 16, "text/csv")),  # total 32 > 30
        ],
    )
    assert resp.status_code == 413, resp.text
    assert (await session.execute(select(ImportJob))).scalars().all() == []
    assert not any(upload_dir().iterdir())


async def test_import_connector_batch_active_job_409(client, session, researcher_user, do_login):
    """R6: same guard as the single-file endpoint — no active job per project."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = await _lead_project(session, researcher_user)
    session.add(ImportJob(project_id=project.id, query="x", status=ImportJobStatus.RUNNING))
    await session.commit()
    resp = await client.post(_batch_url(project.id), files=[("files", ("a.csv", b"x", "text/csv"))])
    assert resp.status_code == 409, resp.text


async def test_import_connector_batch_rate_limit_shared_scope(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    """R6: the batch shares the « import_connector » scope — 2 single-file
    calls + 3 lots = 5, the 6th call (a lot) is rate-limited."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = await _lead_project(session, researcher_user)
    factory = async_sessionmaker(session.bind, class_=type(session), expire_on_commit=False)
    monkeypatch.setattr("app.tasks.connector_import._session_factory_override", factory)
    csv = _write_csv(tmp_path / "nts.csv", [_nts_row()])
    mono = f"/api/v1/projects/{project.id}/import-connector/alures"
    for _ in range(2):
        r = await client.post(mono, content=csv.read_bytes(), headers={"content-type": "text/csv"})
        assert r.status_code == 202, r.text
    for _ in range(3):
        r = await client.post(
            f"{mono}/batch", files=[("files", ("nts.csv", csv.read_bytes(), "text/csv"))]
        )
        assert r.status_code == 202, r.text
    r = await client.post(
        f"{mono}/batch", files=[("files", ("nts.csv", csv.read_bytes(), "text/csv"))]
    )
    assert r.status_code == 429, r.text
    assert r.json()["detail"] == "rate_limited"
