"""Tests for the iSTEX file connector (spec 2026-12-04-istex-connector.md).

The tar.gz fixtures are built LOCALLY (tmp_path), frozen on the real schema
observed on the example corpus `istex-50notices.tar.gz` (spec
2026-12-04-istex-connector §3.4): manifest.json at the root + one folder per
notice named after its `_id` hash (40 hex) containing the homonymous `.json`.
Zero network: the connector module imports stdlib only (asserted below).
"""

import io
import json
import logging
import tarfile
from pathlib import Path

import pytest
from sqlalchemy import select

from app.connectors import ConnectorError, get_connector, list_connectors
from app.connectors.istex import article_record, iter_records
from app.db.models import Article, ImportJob, ImportJobStatus, Project, ProjectStatus
from app.sources import source_label, source_name
from app.tasks.connector_import import _import_connector, _import_connector_batch

ARK1 = "ark:/67375/6GQ-QWTLTF8R-6"


def _json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _notice(ark: str = ARK1, **overrides) -> dict:
    """A complete iSTEX notice, on the export schema (LODEX)."""
    notice = {
        "_id": "0123456789abcdef" * 2 + "01234567",  # 40 hex
        "arkIstex": ark,
        "title": "Étude de cas sur les corpus iSTEX",
        "abstract": "Résumé de la notice.",
        "author": [
            {"name": "Dupont Jean", "affiliations": ["CNRS"]},
            {"name": "Untel Marie", "affiliations": []},
        ],
        "host": {"title": "Revue de test", "issn": "1234-5678", "genre": "journal"},
        "publicationDate": "1937",  # year only in the example corpus
        "language": ["eng"],  # ISO 639-2 codes
        "doi": ["10.1000/istex.un"],  # LIST of strings
        "pmid": ["12345678"],
        "corpusName": "cambridge",
    }
    return notice | overrides


def _members(
    notices: list[dict], extra: list[tuple[str, bytes]] | None = None
) -> list[tuple[str, bytes]]:
    """manifest.json + one folder per notice (named after its _id hash) + extras."""
    members = [
        (
            "manifest.json",
            _json_bytes(
                {
                    "manifestVersion": "1.0",
                    "creationDate": "2026-12-04T10:00:00Z",
                    "query": {"q": "arkIstex.raw:(...)"},
                }
            ),
        )
    ]
    for i, notice in enumerate(notices):
        h = f"{i:040x}"
        members.append((f"{h}/{h}.json", _json_bytes(notice)))
    members += extra or []
    return members


#: The spec fixtures: 1 notice without ARK + 1 non-.json member + 1 invalid .json.
SKIP_EXTRA = [
    ("checksums.txt", b"sha256  not-a-json-member"),
    ("f" * 40 + "/" + "f" * 40 + ".json", b"{invalid json"),
    ("e" * 40 + "/" + "e" * 40 + ".json", _json_bytes({"title": "Notice sans ARK"})),
]


def _archive(tmp_path: Path, members: list[tuple[str, bytes]], name: str = "corpus.tar.gz") -> Path:
    path = tmp_path / name
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for member_name, data in members:
            info = tarfile.TarInfo(member_name)
            info.size = len(data)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    path.write_bytes(buf.getvalue())
    return path


def _corpus_file(tmp_path: Path, notices: list[dict] | None = None, name: str = "corpus.tar.gz"):
    return _archive(
        tmp_path, _members(notices if notices is not None else [_notice()], SKIP_EXTRA), name
    )


def _factory(session):
    """Session factory bound to the test engine: new sessions on the same DB."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(session.bind, class_=type(session), expire_on_commit=False)


# ---------------------------------------------------------------- mapping (unit)


def test_iter_records_maps_notices(tmp_path):
    """The notice mapping, on the two date variants (year only / full date)."""
    n1 = _notice(
        pmid=None, publicationDate="2024-05-17", language=["fre"], doi=["10.1000/istex.deux"]
    )
    path = _corpus_file(tmp_path, [_notice(), n1])
    records = list(iter_records(str(path)))
    assert len(records) == 2  # manifest.json, checksums.txt, invalid json and no-ARK skipped
    first = records[0]
    assert first["native_id"] == ARK1
    assert first["title"] == "Étude de cas sur les corpus iSTEX"
    assert first["abstract"] == "Résumé de la notice."
    assert first["authors"] == ["Dupont Jean", "Untel Marie"]
    assert first["journal"] == "Revue de test"
    assert first["pub_date"] == "1937"
    assert first["pub_year"] == 1937
    assert first["original_language"] == "en"  # ISO 639-2 → the ISO 639-1 of other sources
    assert first["doi"] == "10.1000/istex.un"
    assert first["pmid"] == "12345678"
    assert first["pmcid"] is None
    second = records[1]
    assert second["pub_date"] == "2024-05-17"  # YYYY-MM-DD: first 10 chars
    assert second["pub_year"] == 2024
    assert second["original_language"] == "fr"
    assert second["pmid"] is None


def test_iter_records_skips_and_warns(tmp_path, caplog):
    """Invalid .json and notice without ARK: skipped + warning (member name), never fatal."""
    path = _corpus_file(tmp_path, [_notice()])
    with caplog.at_level(logging.WARNING, logger="app.connectors.istex"):
        records = list(iter_records(str(path)))
    assert [r["native_id"] for r in records] == [ARK1]
    warnings = " | ".join(r.getMessage() for r in caplog.records)
    assert "ffffffff" in warnings  # the invalid member's name is in the warning
    assert "eeeeeeee" in warnings  # the ARK-less notice's name is in the warning
    assert "manifest.json" not in warnings  # the archive's manifest is not a notice


def test_iter_records_skips_an_oversized_member(tmp_path, monkeypatch, caplog):
    """A member larger than the per-notice bound is skipped before it is read (a
    gzip bomb would otherwise be decompressed into memory by json.load)."""
    monkeypatch.setattr("app.connectors.istex.MAX_NOTICE_BYTES", 2_000)
    big = _notice(ark="ark:/67375/BIG", abstract="x" * 5_000)
    path = _corpus_file(tmp_path, [_notice(), big])
    with caplog.at_level(logging.WARNING, logger="app.connectors.istex"):
        records = list(iter_records(str(path)))
    assert [r["native_id"] for r in records] == [ARK1]
    assert "too large" in caplog.text


def test_article_record_defaults():
    """Absent fields are tolerated (plan §3.4): no title → ARK, no language → "en",
    "unknown" keeps the existing mapping behavior (raw label, like _map_language)."""
    record = article_record({"arkIstex": ARK1, "language": ["unknown"]})
    assert record is not None
    assert record["title"] == ARK1  # clean(title) or ARK (ALURES precedent)
    assert record["abstract"] is None
    assert record["authors"] is None
    assert record["journal"] is None
    assert record["original_language"] == "unknown"
    record = article_record({"arkIstex": ARK1})
    assert record is not None
    assert record["original_language"] == "en"  # language absent → "en"
    assert article_record({"title": "Sans ARK"}) is None  # no identity → None


def test_iter_records_corrupt_archive_raises(tmp_path):
    """Unreadable archive / not a tar → ConnectorError (job FAILED, short error)."""
    for name, payload in (
        ("garbage.tar.gz", b"ceci n'est pas une archive gzip"),
        ("vide.tar.gz", b""),
    ):
        path = tmp_path / name
        path.write_bytes(payload)
        with pytest.raises(ConnectorError):
            list(iter_records(str(path)))


def test_istex_module_imports_stdlib_and_app_connectors_only():
    """Zero network (spec §Périmètre 1): stdlib + app.connectors only — no httpx,
    no requests, no app.tasks (the file channel makes no outgoing call)."""
    import ast
    from pathlib import Path as _Path

    import app.connectors.istex as istex

    tree = ast.parse(_Path(istex.__file__).read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module)
    assert modules <= {
        "__future__",
        "json",
        "logging",
        "re",
        "tarfile",
        "collections.abc",
        "app.connectors",
    }


def test_registry_lists_istex():
    assert "istex" in {m["code"] for m in list_connectors()}
    manifest = get_connector("istex").MANIFEST
    assert manifest["label"] == "ISTEX (IStex Search)"
    assert manifest["extensions"] == [".tar.gz"]
    assert manifest["accept"] == ".tar.gz"
    # Source label (article lists / exports): "ISTEX" + the ARK, no identifier kind.
    assert source_name("istex") == "ISTEX"
    assert source_label("istex", ARK1) == f"ISTEX {ARK1}"


# ---------------------------------------------------------------- import (core)


async def test_import_creates_articles(session, tmp_path):
    path = _corpus_file(
        tmp_path,
        [
            _notice(),
            _notice(
                ark="ark:/67375/AAA-BBBB-1",
                publicationDate="2024-05-17",
                doi=["10.1000/autre"],
                pmid=None,
            ),
        ],
    )
    project = Project(title="Istex")
    session.add(project)
    await session.commit()

    result = await _import_connector(
        str(project.id), "istex", str(path), job_id=None, session_factory=_factory(session)
    )
    assert result["imported"] == 2
    assert result["failed"] == 0
    assert result["duplicates"] == 0
    assert result["truncated"] is False
    articles = (await session.execute(select(Article))).scalars().all()
    assert len(articles) == 2
    art = next(a for a in articles if a.native_id == ARK1)
    assert art.source == "istex"
    assert art.origin == "istex"
    assert art.doi == "10.1000/istex.un"
    assert art.pmid == "12345678"
    assert art.authors == ["Dupont Jean", "Untel Marie"]
    assert art.journal == "Revue de test"
    assert art.pub_year == 1937
    assert art.original_language == "en"
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.COMPLETED
    assert job.source == "istex"
    assert job.kind == "connector"
    q = select(Project).where(Project.id == project.id).execution_options(populate_existing=True)
    assert (await session.execute(q)).scalar_one().status == ProjectStatus.FROZEN
    assert not path.exists()  # the uploaded file is consumed


async def test_reimport_deduplicates_on_ark(session, tmp_path):
    notices = [
        _notice(),
        _notice(ark="ark:/67375/AAA-BBBB-2", doi=["10.1000/deux"], pmid=None),
    ]  # pmid=None : le PMID par défaut serait un doublon K3 — ce test porte la dédup ARK
    first_path = _corpus_file(tmp_path, notices, name="c1.tar.gz")
    second_path = _corpus_file(tmp_path, notices, name="c2.tar.gz")  # the same archive, re-uploaded
    project = Project(title="Istex")
    session.add(project)
    await session.commit()

    first = await _import_connector(
        str(project.id), "istex", str(first_path), job_id=None, session_factory=_factory(session)
    )
    second = await _import_connector(
        str(project.id), "istex", str(second_path), job_id=None, session_factory=_factory(session)
    )
    assert first["imported"] == 2
    assert second["imported"] == 0
    assert second["duplicates"] == 2  # dedup on the ARK: (project, source, native_id)
    articles = (await session.execute(select(Article))).scalars().all()
    assert len(articles) == 2


async def test_doi_link_cross_source(session, tmp_path):
    """An iSTEX notice carrying the DOI of an article from another source: no
    insertion, attachment to the existing row (empty fields filled, never
    overwritten, identity intact), duplicates_doi counted (spec §3.6)."""
    project = Project(title="Istex")
    session.add(project)
    await session.commit()
    session.add(
        Article(
            project_id=project.id,
            source="pubmed",
            native_id="999",
            doi="10.1000/shared",
            title="Titre existant",
            origin="pubmed",
            origin_ref="job-1",
        )
    )
    await session.commit()
    notice = _notice(
        ark="ark:/67375/LINK-0001",
        doi=["10.1000/shared"],
        title="Titre istex",
        abstract="Résumé istex",
        author=[{"name": "Autrice Anne", "affiliations": []}],
        host={"title": "Revue istex"},
        publicationDate="2020",
        language=["fre"],
        pmid=None,
    )
    path = _corpus_file(tmp_path, [notice])

    result = await _import_connector(
        str(project.id), "istex", str(path), job_id=None, session_factory=_factory(session)
    )
    assert result["imported"] == 0
    assert result["duplicates_doi"] == 1
    articles = (await session.execute(select(Article))).scalars().all()
    assert len(articles) == 1  # no insertion
    row = articles[0]
    assert (row.source, row.native_id) == ("pubmed", "999")  # identity intact
    assert row.origin == "pubmed"
    assert row.title == "Titre existant"  # never overwritten
    assert row.abstract == "Résumé istex"  # empty field filled
    assert row.journal == "Revue istex"
    assert row.authors == ["Autrice Anne"]
    assert row.pub_year == 2020


async def test_pmid_collisions_are_not_copied(session, tmp_path, caplog):
    """uq_articles_project_pmid : un PMID déjà possédé
    (ligne existante en base, ou notice plus tôt dans le même fichier) n'est
    jamais ré-inséré — la notice qui le porte est SAUTÉE et journalisée ; les
    notices libres sont importées."""
    project = Project(title="Istex")
    session.add(project)
    await session.commit()
    session.add(
        Article(
            project_id=project.id,
            source="pubmed",
            native_id="111",
            pmid="111",
            title="Existant",
            origin="pubmed",
        )
    )
    await session.commit()
    path = _corpus_file(
        tmp_path,
        [
            _notice(ark="ark:/67375/P1", doi=None, pmid=["111"]),  # possédé par la ligne pubmed
            _notice(ark="ark:/67375/P2", doi=None, pmid=["222"]),  # libre : importée
            _notice(ark="ark:/67375/P3", doi=None, pmid=["222"]),  # porté par P2 dans ce fichier
        ],
    )
    with caplog.at_level(logging.WARNING, logger="app.tasks.connector_import"):
        result = await _import_connector(
            str(project.id), "istex", str(path), job_id=None, session_factory=_factory(session)
        )
    assert result["imported"] == 1  # P2 seulement — pas d'IntegrityError, pas de failed
    assert result["duplicates"] == 2  # P1 + P3 sautées (PMID possédés)
    assert result["failed"] == 0
    warnings = " | ".join(r.getMessage() for r in caplog.records)
    assert "111" in warnings and "222" in warnings
    by_ark = {
        a.native_id: a.pmid
        for a in (await session.execute(select(Article).where(Article.source == "istex"))).scalars()
    }
    assert by_ark == {"ark:/67375/P2": "222"}  # P1/P3 non insérées


async def test_doi_attach_copies_pmid_then_same_pmid_record_skipped(session, tmp_path, caplog):
    """Une notice rattachée par DOI recopie son PMID libre sur la
    ligne existante ; la notice ultérieure du MÊME fichier portant ce PMID est
    sautée et journalisée — pas d'IntegrityError (uq_articles_project_pmid), rien
    d'inséré de partiel, la fin du lot reste cohérente."""
    project = Project(title="Istex")
    session.add(project)
    await session.commit()
    session.add(
        Article(
            project_id=project.id,
            source="crossref",
            native_id="10.1000/k3-shared",
            doi="10.1000/k3-shared",
            title="Existant sans PMID",
            origin="crossref",
        )
    )
    await session.commit()
    path = _corpus_file(
        tmp_path,
        [
            _notice(ark="ark:/67375/K3A", doi=["10.1000/k3-shared"], pmid=["777001"]),
            _notice(ark="ark:/67375/K3B", doi=None, pmid=["777001"]),  # même PMID, déjà porté
            _notice(ark="ark:/67375/K3C", doi=None, pmid=["777002"]),  # libre : importée
        ],
    )
    with caplog.at_level(logging.WARNING, logger="app.tasks.connector_import"):
        result = await _import_connector(
            str(project.id), "istex", str(path), job_id=None, session_factory=_factory(session)
        )
    assert result["imported"] == 1  # K3C seulement
    assert result["duplicates"] == 1  # K3B sautée (PMID possédé par la ligne rattachée)
    assert result["duplicates_doi"] == 1  # K3A rattachée
    assert result["failed"] == 0
    warnings = " | ".join(r.getMessage() for r in caplog.records)
    assert "777001" in warnings  # le PMID sauté est journalisé
    assert "ark:/67375/K3B" in warnings  # avec la référence de la notice
    articles = (await session.execute(select(Article))).scalars().all()
    assert len(articles) == 2  # la ligne existante (PMID recopié) + K3C, rien de partiel
    row = next(a for a in articles if a.source == "crossref")
    assert row.pmid == "777001"  # le rattachement DOI a recopié le PMID libre
    k3c = next(a for a in articles if a.native_id == "ark:/67375/K3C")
    assert k3c.pmid == "777002"


async def test_record_with_pmid_already_in_db_is_skipped_and_counted(session, tmp_path, caplog):
    """Audit K3 (b) : un lot dont 1 PMID existe déjà en base — pas d'IntegrityError,
    compteurs exacts : la notice au PMID possédé est sautée (journalisée), les
    autres importées."""
    project = Project(title="Istex")
    session.add(project)
    await session.commit()
    session.add(
        Article(
            project_id=project.id,
            source="pubmed",
            native_id="999001",
            pmid="999001",
            title="Existant",
            origin="pubmed",
        )
    )
    await session.commit()
    path = _corpus_file(
        tmp_path,
        [
            _notice(ark="ark:/67375/K3D", doi=None, pmid=["999001"]),  # possédé en base
            _notice(ark="ark:/67375/K3E", doi=None, pmid=None),  # libre
            _notice(ark="ark:/67375/K3F", doi=None, pmid=["888001"]),  # libre
        ],
    )
    with caplog.at_level(logging.WARNING, logger="app.tasks.connector_import"):
        result = await _import_connector(
            str(project.id), "istex", str(path), job_id=None, session_factory=_factory(session)
        )
    assert result["imported"] == 2  # K3E + K3F
    assert result["duplicates"] == 1  # K3D sautée = « skippés = 1 »
    assert result["failed"] == 0
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.COMPLETED
    warnings = " | ".join(r.getMessage() for r in caplog.records)
    assert "999001" in warnings and "ark:/67375/K3D" in warnings
    by_ark = {
        a.native_id: a.pmid
        for a in (await session.execute(select(Article).where(Article.source == "istex"))).scalars()
    }
    assert by_ark == {"ark:/67375/K3E": None, "ark:/67375/K3F": "888001"}


async def test_failed_chunk_rolls_back_its_doi_links(session, tmp_path, monkeypatch):
    """A DOI attachment is committed with the chunk of inserts it belongs to: when
    that chunk fails, the existing row is left as it was (no partial import)."""
    from sqlalchemy.ext.asyncio import AsyncSession

    project = Project(title="Istex", status=ProjectStatus.FROZEN)
    session.add(project)
    await session.commit()
    session.add(
        Article(
            project_id=project.id,
            source="pubmed",
            native_id="999",
            doi="10.1000/a",
            title="Existant",
            origin="pubmed",
        )
    )
    await session.commit()
    path = _corpus_file(
        tmp_path,
        [
            _notice(ark="ark:/67375/L1", doi=["10.1000/a"], abstract="Résumé istex"),
            # no PMID: the default one would be a duplicate of the one L1 hands to the existing row
            _notice(ark="ark:/67375/L2", doi=["10.1000/b"], pmid=None),
        ],
    )

    def boom(self, instances):
        raise RuntimeError("chunk insert failed")

    monkeypatch.setattr(AsyncSession, "add_all", boom)
    with pytest.raises(RuntimeError):
        await _import_connector(
            str(project.id), "istex", str(path), job_id=None, session_factory=_factory(session)
        )
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.FAILED
    rows = (
        (await session.execute(select(Article).execution_options(populate_existing=True)))
        .scalars()
        .all()
    )
    assert [(a.native_id, a.abstract) for a in rows] == [("999", None)]


async def test_same_doi_twice_in_one_archive(session, tmp_path):
    """A second record of the SAME import carrying an already-inserted DOI:
    skipped and counted (same semantics as _do_import's import_dois)."""
    project = Project(title="Istex")
    session.add(project)
    await session.commit()
    path = _corpus_file(
        tmp_path,
        [
            _notice(ark="ark:/67375/D1", doi=["10.1000/dup"]),
            _notice(ark="ark:/67375/D2", doi=["10.1000/dup"]),
        ],
    )
    result = await _import_connector(
        str(project.id), "istex", str(path), job_id=None, session_factory=_factory(session)
    )
    assert result["imported"] == 1
    assert result["duplicates_doi"] == 1
    articles = (await session.execute(select(Article))).scalars().all()
    assert [a.native_id for a in articles] == ["ark:/67375/D1"]


async def test_batch_two_archives_with_doi_link(session, tmp_path):
    """Batch: one archive linked by DOI (duplicates_doi aggregated), the other
    imported — the lot is ONE job (spec 2026-12-03-batch pattern)."""
    project = Project(title="Istex")
    session.add(project)
    await session.commit()
    session.add(
        Article(
            project_id=project.id,
            source="openalex",
            native_id="W1",
            doi="10.1000/batch",
            title="Existant OpenAlex",
            origin="openalex",
        )
    )
    await session.commit()
    a = _corpus_file(
        tmp_path, [_notice(ark="ark:/67375/BA", doi=["10.1000/batch"])], name="a.tar.gz"
    )
    b = _corpus_file(
        tmp_path,
        [_notice(ark="ark:/67375/BB", doi=["10.1000/bb"], pmid=None)],
        name="b.tar.gz",
    )  # pmid=None : le PMID par défaut serait recopié sur W1 par le rattachement de A

    result = await _import_connector_batch(
        str(project.id), "istex", [str(a), str(b)], job_id=None, session_factory=_factory(session)
    )
    assert result["imported"] == 1
    assert result["duplicates_doi"] == 1
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.COMPLETED
    assert job.result_json["duplicates_doi"] == 1


async def test_batch_failure_error_hides_the_sql(session, tmp_path, monkeypatch):
    """The batch error (« fichier k/n (nom) : … ») goes through the same sanitizer
    as the single-file path: no raw SQL in job.error."""
    from sqlalchemy.exc import IntegrityError

    project = Project(title="Istex")
    session.add(project)
    await session.commit()
    path = _corpus_file(tmp_path, [_notice()], name="a.tar.gz")

    async def failing(*args, **kwargs):
        raise IntegrityError("INSERT INTO articles (pmid) VALUES (?)", ("555",), Exception("uq"))

    monkeypatch.setattr("app.tasks.connector_import._import_file_into_job", failing)
    with pytest.raises(Exception, match="fichier 1/1"):
        await _import_connector_batch(
            str(project.id), "istex", [str(path)], job_id=None, session_factory=_factory(session)
        )
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.FAILED
    assert job.error == "fichier 1/1 (a.tar.gz) : database error (Exception)"


async def test_corrupt_archive_fails_job(session, tmp_path):
    """Non-gzip archive → ConnectorError → job FAILED (short displayable
    error), project status restored, nothing imported, file consumed."""
    project = Project(title="Istex", status=ProjectStatus.FROZEN)
    session.add(project)
    await session.commit()
    path = tmp_path / "corrupt.tar.gz"
    path.write_bytes(b"pas du tout une archive")

    with pytest.raises(ConnectorError):
        await _import_connector(
            str(project.id), "istex", str(path), job_id=None, session_factory=_factory(session)
        )
    job = (await session.execute(select(ImportJob))).scalars().one()
    assert job.status == ImportJobStatus.FAILED
    assert "unreadable_archive" in (job.error or "")
    assert (await session.execute(select(Article))).scalars().all() == []
    q = select(Project).where(Project.id == project.id).execution_options(populate_existing=True)
    assert (await session.execute(q)).scalar_one().status == ProjectStatus.FROZEN
    assert not path.exists()


async def test_cap_truncates_5001_notices(session, tmp_path, monkeypatch):
    """import_max_articles (5000, no new constant): an archive of 5001 notices
    imports 5000 and flags truncated=true (spec §Tests)."""
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "import_max_articles", 5000)
    notices = [
        {
            "_id": f"{i:040x}",
            "arkIstex": f"ark:/67375/{i:08d}-BULK",
            "title": f"Notice {i}",
            "host": {"title": "Bulk"},
            "publicationDate": "2001",
            "language": ["eng"],
        }
        for i in range(5001)
    ]
    path = _corpus_file(tmp_path, notices, name="bulk.tar.gz")
    project = Project(title="Istex")
    session.add(project)
    await session.commit()

    result = await _import_connector(
        str(project.id), "istex", str(path), job_id=None, session_factory=_factory(session)
    )
    assert result["imported"] == 5000
    assert result["truncated"] is True


# ---------------------------------------------------------------- API routes


async def test_connectors_listing_includes_istex(client, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    resp = await client.get("/api/v1/connectors")
    assert resp.status_code == 200, resp.text
    istex = [m for m in resp.json() if m["code"] == "istex"]
    assert len(istex) == 1
    assert istex[0]["extensions"] == [".tar.gz"]


async def test_import_connector_endpoint_istex_and_reupload(
    client, session, researcher_user, do_login, tmp_path, monkeypatch
):
    """Upload via the existing endpoint (pattern test_connector_import.py):
    job COMPLETED, counters correct; re-upload of the same archive →
    imported=0, duplicates=N (ARK dedup)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db.models import ProjectMember, ProjectMemberRole

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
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
    factory = async_sessionmaker(session.bind, class_=type(session), expire_on_commit=False)
    monkeypatch.setattr("app.tasks.connector_import._session_factory_override", factory)

    path = _corpus_file(
        tmp_path,
        [_notice(), _notice(ark="ark:/67375/AAA-BBBB-3", doi=["10.1000/trois"], pmid=None)],
        name="istex-corpus.tar.gz",
    )
    payload = path.read_bytes()
    url = f"/api/v1/projects/{project.id}/import-connector/istex"
    headers = {"content-type": "application/gzip"}

    resp = await client.post(url, content=payload, headers=headers)
    assert resp.status_code == 202, resp.text
    assert resp.json()["connector"] == "istex"

    resp = await client.post(url, content=payload, headers=headers)
    assert resp.status_code == 202, resp.text

    jobs = (await session.execute(select(ImportJob))).scalars().all()
    assert len(jobs) == 2
    assert all(j.status == ImportJobStatus.COMPLETED for j in jobs)
    by_imported = {j.result_json["imported"]: j for j in jobs}
    assert 2 in by_imported and 0 in by_imported
    assert by_imported[0].result_json["duplicates"] == 2
    assert by_imported[2].result_json["duplicates"] == 0
    articles = (await session.execute(select(Article))).scalars().all()
    assert len(articles) == 2  # the re-import created nothing
