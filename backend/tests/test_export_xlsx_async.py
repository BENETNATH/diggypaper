"""Async xlsx export: migration 0049, async API, worker task (spec 2026-12-17-export-xlsx-async).

Non-regression of the sync xlsx route and of the crate export lives in
``test_team_export.py`` — it must stay green WITHOUT modification.
"""

import io
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from conftest import LEGACY_FIELDS
from openpyxl import load_workbook
from sqlalchemy import select

from app.db.models import (
    Article,
    ArticlePrediction,
    ExportJob,
    HumanAnnotation,
    PredictionStatus,
    Project,
    ProjectMember,
    ProjectMemberRole,
    Search,
    UserRole,
)
from app.searches import ensure_default_search


@pytest.fixture
async def lead_project(session, researcher_user, client, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(
        title="Revue test",
        created_by=researcher_user.id,
        question="Q ?",
        fields=LEGACY_FIELDS,
    )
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
    return project


# --- §1 migration ---------------------------------------------------------------


def test_migration_0049_export_jobs_kind(monkeypatch):
    """0049 (after 0048) : colonne ``kind`` (crate|xlsx) sur export_jobs — les
    lignes existantes restent crate (server_default). ADD COLUMN portatif :
    pas de branch dialecte. Fake-op : forme des appels seulement."""
    import importlib.util
    from pathlib import Path

    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    found = sorted(versions.glob("0049_*.py"))
    assert len(found) == 1, "migration 0049 attendue"
    spec = importlib.util.spec_from_file_location("migration_0049", found[0])
    assert spec is not None  # fichier trouvé plus haut
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0049" and mod.down_revision == "0048"

    calls = []

    class Op:
        def add_column(self, table, column):
            calls.append(("add_column", table, column))

        def drop_column(self, table, name):
            calls.append(("drop_column", table, name))

    monkeypatch.setattr(mod, "op", Op())
    mod.upgrade()
    assert len(calls) == 1
    kind_of = calls[0]
    assert kind_of[0] == "add_column" and kind_of[1] == "export_jobs"
    col = kind_of[2]
    assert col.name == "kind" and col.nullable is False
    assert col.server_default is not None and col.server_default.arg == "crate"
    calls.clear()
    mod.downgrade()
    assert calls == [("drop_column", "export_jobs", "kind")]


# --- §3 API ----------------------------------------------------------------------


async def test_post_export_xlsx_creates_job_and_dispatches(
    client, session, lead_project, monkeypatch
):
    """R4 : POST /export/xlsx → 202 + ExportJob(kind="xlsx") + delay ; un seul
    export à la fois : le re-POST PENDING renvoie le même job, pas de renvoi."""
    from app.tasks import export as texport

    await ensure_default_search(session, lead_project)
    queued = []
    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: queued.append(jid))
    r = await client.post(f"/api/v1/projects/{lead_project.id}/export/xlsx")
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "PENDING" and body["download"] is False
    job = (await session.execute(select(ExportJob))).scalars().one()
    assert job.kind == "xlsx" and queued == [str(job.id)] == [body["id"]]
    again = await client.post(f"/api/v1/projects/{lead_project.id}/export/xlsx")
    assert again.json()["id"] == body["id"] and len(queued) == 1


async def test_post_export_xlsx_allows_project_member(
    client, session, lead_project, do_login, monkeypatch
):
    """R4 (décision 2026-12-17, revue) : endpoint niveau MEMBRE — parité avec la
    route sync. Un ANNOTATOR du projet obtient 202 + ExportJob(kind="xlsx")."""
    from app.tasks import export as texport
    from tests.conftest import _make_user

    await ensure_default_search(session, lead_project)
    queued = []
    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: queued.append(jid))
    ann = await _make_user(session, "ann-x@lab.fr", UserRole.RESEARCHER, "ann-pass-12345", True)
    session.add(
        ProjectMember(
            project_id=lead_project.id, user_id=ann.id, role_in_project=ProjectMemberRole.ANNOTATOR
        )
    )
    await session.commit()
    await do_login("ann-x@lab.fr", "ann-pass-12345", consent=True)
    r = await client.post(f"/api/v1/projects/{lead_project.id}/export/xlsx")
    assert r.status_code == 202
    job = (await session.execute(select(ExportJob))).scalars().one()
    assert job.kind == "xlsx" and job.user_id == ann.id
    assert queued == [str(job.id)] == [r.json()["id"]]


async def test_post_export_xlsx_409_while_other_export_in_progress(
    client, session, lead_project, monkeypatch
):
    """R3 : « un export à la fois » reste GLOBAL (pas de filtre kind au POST) — un
    job RUNNING d'un autre search bloque le POST xlsx, et le POST crate aussi."""
    from app.tasks import export as texport

    await ensure_default_search(session, lead_project)
    s2 = Search(project_id=lead_project.id, name="S2", lot_all=True)
    session.add(s2)
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}"
    now = datetime.now(UTC)
    queued = []
    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: queued.append(jid))
    monkeypatch.setattr(texport.export_task, "delay", lambda jid: queued.append(jid))
    # phase 1 : un job xlsx RUNNING (autre search) bloque le POST crate (non-régression)
    session.add(
        ExportJob(
            project_id=lead_project.id,
            kind="xlsx",
            status="RUNNING",
            search_id=s2.id,
            created_at=now,
        )
    )
    await session.commit()
    assert (await client.post(f"{base}/export/crate")).status_code == 409
    # phase 2 : un job crate RUNNING (autre search) bloque le POST xlsx
    session.add(
        ExportJob(
            project_id=lead_project.id,
            kind="crate",
            status="RUNNING",
            search_id=s2.id,
            created_at=now + timedelta(seconds=1),
        )
    )
    await session.commit()
    assert (await client.post(f"{base}/export/xlsx")).status_code == 409
    assert queued == []


async def test_get_export_status_filters_by_kind(client, session, lead_project):
    """R3 : les GET de statut filtrent par kind — le GET crate ne montre jamais un
    job xlsx (non-régression) et inversement."""
    await ensure_default_search(session, lead_project)
    base = f"/api/v1/projects/{lead_project.id}"
    now = datetime.now(UTC)
    crate_job = ExportJob(
        project_id=lead_project.id,
        kind="crate",
        status="COMPLETED",
        filename="c.zip",
        created_at=now - timedelta(minutes=1),
    )
    xlsx_job = ExportJob(
        project_id=lead_project.id,
        kind="xlsx",
        status="RUNNING",
        result_json={"done": 0, "total": 7},
        created_at=now,
    )
    session.add_all([crate_job, xlsx_job])  # le job xlsx est le PLUS récent
    await session.commit()
    c = (await client.get(f"{base}/export/crate")).json()
    assert c["id"] == str(crate_job.id), "le GET crate a montré un job xlsx"
    x = (await client.get(f"{base}/export/xlsx")).json()
    assert x["id"] == str(xlsx_job.id) and x["result"] == {"done": 0, "total": 7}


async def test_download_xlsx_guards_and_payload(
    client, session, lead_project, monkeypatch, tmp_path
):
    """R12 : 404 job inconnu / d'un autre projet / non COMPLETED / sans filename /
    de mauvais kind (les deux sens) ; 410 fichier purgé ; 200 magic zip (PK) +
    media type + filename {-export.xlsx}."""
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    base = f"/api/v1/projects/{lead_project.id}/export/xlsx"
    assert (await client.get(f"{base}/{uuid.uuid4()}/download")).status_code == 404

    other = Project(
        title="Autre", created_by=lead_project.created_by, question="Q", fields=LEGACY_FIELDS
    )
    session.add(other)
    await session.commit()
    foreign = ExportJob(project_id=other.id, kind="xlsx", status="COMPLETED", filename="f.xlsx")
    pending = ExportJob(
        project_id=lead_project.id, kind="xlsx", status="PENDING", filename="p.xlsx"
    )
    nofile = ExportJob(project_id=lead_project.id, kind="xlsx", status="COMPLETED")
    purged = ExportJob(
        project_id=lead_project.id, kind="xlsx", status="COMPLETED", filename="gone.xlsx"
    )
    ok = ExportJob(project_id=lead_project.id, kind="xlsx", status="COMPLETED", filename="ok.xlsx")
    session.add_all([foreign, pending, nofile, purged, ok])
    await session.commit()
    assert (await client.get(f"{base}/{foreign.id}/download")).status_code == 404
    assert (await client.get(f"{base}/{pending.id}/download")).status_code == 404
    assert (await client.get(f"{base}/{nofile.id}/download")).status_code == 404
    assert (await client.get(f"{base}/{purged.id}/download")).status_code == 410

    (tmp_path / "ok.xlsx").write_bytes(b"PK\x03\x04" + b"\x00" * 32)
    r = await client.get(f"{base}/{ok.id}/download")
    assert r.status_code == 200 and r.content.startswith(b"PK")
    assert "spreadsheetml" in r.headers["content-type"]
    assert "Revue-test-export.xlsx" in r.headers["content-disposition"]

    # Revue R12 : garde kind dans les DEUX sens — un id crate refusé sur la route
    # xlsx et inversement, avec le MÊME détail 404 (pas d'oracle de type). Les deux
    # fichiers existent sur le disque : sans la garde, ces requêtes serviraient
    # le fichier de l'autre kind (200).
    crate_done = ExportJob(
        project_id=lead_project.id, kind="crate", status="COMPLETED", filename="c.zip"
    )
    session.add(crate_done)
    await session.commit()
    (tmp_path / "c.zip").write_bytes(b"PK\x03\x04" + b"\x00" * 32)
    crate_base = f"/api/v1/projects/{lead_project.id}/export/crate"
    r = await client.get(f"{base}/{crate_done.id}/download")
    assert r.status_code == 404 and r.json()["detail"] == "export not found"
    r = await client.get(f"{crate_base}/{ok.id}/download")
    assert r.status_code == 404 and r.json()["detail"] == "export not found"


# --- §4 tâche --------------------------------------------------------------------


async def test_run_xlsx_export_completed(
    client, engine, session, lead_project, mock_mailer, monkeypatch, tmp_path
):
    """Cœur de tâche sur mini-projet seedé (motif test_searches) : COMPLETED,
    fichier {job.id}.xlsx sur disque, result_json R8, lignes du classeur ==
    données seedées, e-mail prêt (clés xlsx_export_)."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.i18n import t
    from app.tasks import export as texport
    from app.tasks import inference as tinf

    await ensure_default_search(session, lead_project)
    a1 = Article(project_id=lead_project.id, pmid="42", title="Mice", abstract="abs", doi="10/x")
    a2 = Article(project_id=lead_project.id, pmid="43", title="Rats")
    session.add_all([a1, a2])
    await session.commit()
    session.add_all(
        [
            ArticlePrediction(
                article_id=a1.id,
                model_used="m",
                decision_json={"use_ai_behavior": True},
                confidence_score=0.9,
                status=PredictionStatus.AUTO_ACCEPTED,
            ),
            HumanAnnotation(
                article_id=a2.id,
                user_id=lead_project.created_by,
                decision_json={"use_ai_behavior": False},
            ),
        ]
    )
    await session.commit()

    queued = []
    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: queued.append(jid))
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    r = await client.post(f"/api/v1/projects/{lead_project.id}/export/xlsx")
    assert r.status_code == 202 and len(queued) == 1

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    stats = await texport._run_xlsx_export(
        queued[0], session_factory=factory, directory=str(tmp_path)
    )
    assert stats["articles"] == 2 and stats["predictions"] == 1 and stats["annotated"] == 1
    assert stats["size"] > 0 and stats["seconds"] >= 0

    path = tmp_path / f"{queued[0]}.xlsx"
    assert path.is_file() and not (tmp_path / f"{queued[0]}.xlsx.part").exists()
    wb = load_workbook(io.BytesIO(path.read_bytes()))
    rows = list(wb["Results"].values)
    assert len(rows) == 3  # header + 2 articles
    head = rows[0]
    by_pmid = {r[head.index("PMID")]: r for r in rows[1:]}
    assert set(by_pmid) == {"42", "43"}
    assert by_pmid["42"][head.index("AI status")] == "AUTO_ACCEPTED"
    assert by_pmid["43"][head.index("Final status")] == "ANNOTATED"

    # URL capturée avant expire_all : l'objet expiré ne se relit pas en sync
    base = f"/api/v1/projects/{lead_project.id}"
    session.expire_all()
    status = (await client.get(f"{base}/export/xlsx")).json()
    assert status["status"] == "COMPLETED" and status["download"] is True
    assert mock_mailer.sent, "e-mail prêt non envoyé"
    # utilisateur seedé : language_preference = server_default "fr"
    assert mock_mailer.sent[0]["subject"] == t("fr", "xlsx_export_ready_subject")
    assert "Revue test" in mock_mailer.sent[0]["body"]
    assert "2 articles, 1 prédictions" in mock_mailer.sent[0]["body"]


async def test_run_xlsx_export_failure_marks_failed(
    client, engine, session, lead_project, mock_mailer, monkeypatch, tmp_path
):
    """R6 : builder qui lève → statut FAILED + error + .part nettoyé + e-mail
    d'échec best-effort + exception relancée."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.api.v1 import export as xapi
    from app.i18n import t
    from app.tasks import export as texport
    from app.tasks import inference as tinf

    await ensure_default_search(session, lead_project)
    session.add(Article(project_id=lead_project.id, pmid="1", title="A"))
    await session.commit()

    queued = []
    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: queued.append(jid))
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    def boom(*a, **kw):
        # simule un .part partiellement écrit : le handler FAILED doit l'effacer
        (tmp_path / f"{queued[0]}.xlsx.part").write_bytes(b"partial")
        raise RuntimeError("kaboom")

    monkeypatch.setattr(xapi, "build_workbook", boom)

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    r = await client.post(f"/api/v1/projects/{lead_project.id}/export/xlsx")
    assert r.status_code == 202

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    with pytest.raises(RuntimeError, match="kaboom"):
        await texport._run_xlsx_export(queued[0], session_factory=factory, directory=str(tmp_path))
    session.expire_all()
    job = (await session.execute(select(ExportJob))).scalars().one()
    assert job.status == "FAILED" and job.error == "RuntimeError"
    assert job.completed_at is not None
    assert list(tmp_path.glob("*.part")) == []
    assert mock_mailer.sent and mock_mailer.sent[0]["subject"] == t(
        "fr", "xlsx_export_failed_subject"
    )


async def test_xlsx_notify_failure_does_not_block_completion(
    client, engine, session, lead_project, monkeypatch, tmp_path
):
    """R6/R7 best-effort : le relais qui lève ne transforme pas le job en FAILED —
    il reste COMPLETED (l'exception d'e-mail est avalée et loguée)."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.tasks import export as texport
    from app.tasks import inference as tinf

    await ensure_default_search(session, lead_project)
    session.add(Article(project_id=lead_project.id, pmid="1", title="A"))
    await session.commit()
    queued = []
    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: queued.append(jid))

    class DownMailer:
        async def send(self, *a, **kw):
            raise OSError("relay down")

    async def fake_mailer(_session):
        return DownMailer()

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    r = await client.post(f"/api/v1/projects/{lead_project.id}/export/xlsx")
    assert r.status_code == 202
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    stats = await texport._run_xlsx_export(
        queued[0], session_factory=factory, directory=str(tmp_path)
    )
    assert stats["articles"] == 1 and stats["size"] > 0


# --- §5 i18n ---------------------------------------------------------------------


def test_xlsx_export_keys_in_all_locales():
    """R13 : 4 clés × 4 locales, corps prêt avec les 4 params du contrat."""
    import json
    from pathlib import Path

    m = json.loads((Path(__file__).parent.parent / "app" / "i18n" / "messages.json").read_text())
    keys = (
        "xlsx_export_ready_subject",
        "xlsx_export_ready_body",
        "xlsx_export_failed_subject",
        "xlsx_export_failed_body",
    )
    for lang in ("fr", "en", "de", "es"):
        for key in keys:
            assert key in m[lang], f"{lang} missing {key}"
        body = m[lang]["xlsx_export_ready_body"]
        for param in ("{project}", "{link}", "{articles}", "{predictions}"):
            assert param in body, f"{lang} : {param} absent du corps prêt"
