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
from app.tasks.connector_import import _import_connector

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
