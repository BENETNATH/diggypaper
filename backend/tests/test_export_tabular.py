"""Export tabulaire (xlsx | csv | csv.gz), preset lite, recyclage du worker
(spec 2026-12-17-export-tabulaire-recyclage-worker).

Le contrat xlsx async existant est testé dans ``test_export_xlsx_async.py`` —
il doit rester VERT sans modification (R1 : parité exacte sans paramètre).
"""

import csv
import gzip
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
    PredictionStatus,
    Project,
    ProjectMember,
    ProjectMemberRole,
)
from app.searches import ensure_default_search

LITE_COLUMNS = ("Extracts (AI)", "Reasoning (AI)")
# En-tête complet du fixture : 31 colonnes fixes + 3 par champ LEGACY_FIELDS
# (AI · / Confidence · / Human ·) — verrou « le preset full ne change pas le
# compte de colonnes » (37 pour le fixture, 103 pour le lot E2E).
FULL_HEADER_LEN = 31 + 3 * len(LEGACY_FIELDS)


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


@pytest.fixture
async def seeded(session, lead_project):
    """3 articles du lot, 1 avec prédiction pour le search visé (spec Tests :
    include_unpredicted true = 3 lignes, false = 1 ligne)."""
    await ensure_default_search(session, lead_project)
    a1 = Article(
        project_id=lead_project.id, pmid="1", title="Mice", authors=["Alice", "Bob"], doi="10/x"
    )
    a2 = Article(project_id=lead_project.id, pmid="2", title="Rats")
    a3 = Article(project_id=lead_project.id, pmid="3", title="Owls")
    session.add_all([a1, a2, a3])
    await session.commit()
    session.add(
        ArticlePrediction(
            article_id=a1.id,
            model_used="m",
            decision_json={"use_ai_behavior": True},
            confidence_score=0.9,
            status=PredictionStatus.AUTO_ACCEPTED,
            evidence_quotes=["quote"],
        )
    )
    await session.commit()
    return a1, a2, a3


async def _post(client, lead_project, monkeypatch, query: str = "") -> str:
    """POST /export/xlsx{query} → 202 ; delay mocké, id du job en file."""
    from app.tasks import export as texport

    queued: list[str] = []
    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: queued.append(jid))
    r = await client.post(f"/api/v1/projects/{lead_project.id}/export/xlsx{query}")
    assert r.status_code == 202
    assert r.json()["id"] == queued[-1]
    return r.json()["id"]


async def _run(job_id: str, engine, tmp_path) -> dict:
    """Cœur de tâche (même appel que le worker) sur le mini-projet seedé."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.tasks import export as texport

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return await texport._run_xlsx_export(job_id, session_factory=factory, directory=str(tmp_path))


def _csv_rows(raw: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter=";"))


# --- §1 POST : format / preset / include_unpredicted ------------------------------


async def test_post_format_carries_kind_and_options(
    client, session, lead_project, seeded, monkeypatch
):
    """R1/R2 : ``format`` porte le kind du job ; preset/include_unpredicted
    voyagent dans result_json (aucune colonne dédiée → aucune migration, R2) ;
    les défauts ne stockent rien (parité exacte du POST sans paramètre)."""
    from app.tasks import export as texport

    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: None)
    r = await client.post(
        f"/api/v1/projects/{lead_project.id}/export/xlsx"
        "?format=csv.gz&preset=lite&include_unpredicted=false"
    )
    assert r.status_code == 202
    job = (await session.execute(select(ExportJob))).scalars().one()
    assert job.kind == "csv.gz"
    assert job.result_json == {"preset": "lite", "include_unpredicted": False}
    first_id = r.json()["id"]  # capturé avant expire_all : l'objet expiré ne se relit pas en sync

    # défauts : kind xlsx + aucun stash (le contrat actuel, inchangé)
    base = f"/api/v1/projects/{lead_project.id}/export/xlsx"  # URL capturée avant expire_all
    session.expire_all()
    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: None)
    job.status = "COMPLETED"  # libère le verrou « un export à la fois »
    await session.commit()
    r = await client.post(base)
    assert r.status_code == 202 and r.json()["id"] != first_id
    job2 = (
        (await session.execute(select(ExportJob).where(ExportJob.id == uuid.UUID(r.json()["id"]))))
        .scalars()
        .one()
    )
    assert job2.kind == "xlsx" and job2.result_json is None


async def test_post_invalid_format_or_preset_is_422(
    client, session, lead_project, seeded, monkeypatch
):
    """Format/préses inconnus : 422 — même mécanisme que les validations
    existantes du fichier (``Query(pattern=...)``, cf. PRISMA_LANGS) ; aucun
    job créé."""
    from app.tasks import export as texport

    monkeypatch.setattr(texport.xlsx_export_task, "delay", lambda jid: None)
    base = f"/api/v1/projects/{lead_project.id}/export/xlsx"
    assert (await client.post(f"{base}?format=pdf")).status_code == 422
    assert (await client.post(f"{base}?format=CSV")).status_code == 422
    assert (await client.post(f"{base}?preset=heavy")).status_code == 422
    assert (await session.execute(select(ExportJob))).scalars().all() == []


# --- §1/§2 tâche : contenu csv, csv.gz, preset, filtre ------------------------------


async def test_run_csv_export_content(
    client, lead_project, seeded, engine, mock_mailer, monkeypatch, tmp_path
):
    """R4 : csv = BOM utf-8-sig + en-tête «;» + lignes attendues (3 articles,
    full = colonnes Extracts/Reasoning présentes) ; séparateur «;» vérifié sur
    une ligne (auteurs «Alice; Bob» = un champ guillemeté)."""
    from app.tasks import inference as tinf

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    job_id = await _post(client, lead_project, monkeypatch, "?format=csv")
    stats = await _run(job_id, engine, tmp_path)
    assert stats["articles"] == 3 and stats["predictions"] == 1 and stats["size"] > 0

    raw = (tmp_path / f"{job_id}.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "BOM utf-8-sig absent"
    rows = _csv_rows(raw)
    assert len(rows) == 4  # en-tête + 3 articles (include_unpredicted défaut true)
    header = rows[0]
    assert header[:6] == ["PMID", "PMCID", "DOI", "Title", "Publication date", "Journal"]
    assert "Extracts (AI)" in header and "Reasoning (AI)" in header  # preset full
    by_pmid = {r[0]: r for r in rows[1:]}
    assert set(by_pmid) == {"1", "2", "3"}
    assert by_pmid["1"][header.index("Authors")] == "Alice; Bob"
    assert by_pmid["1"][header.index("AI status")] == "AUTO_ACCEPTED"
    assert by_pmid["2"][header.index("Final status")] == "NOT TRIAGED"


async def test_run_csvgz_decompresses_identical_to_csv(
    client, lead_project, seeded, engine, mock_mailer, monkeypatch, tmp_path
):
    """R4 : csv.gz = même flux gzipé (compresslevel 6, streaming) : magic
    ``\\x1f\\x8b`` et dézippé IDENTIQUE au csv des mêmes données."""
    from app.tasks import inference as tinf

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    id_csv = await _post(client, lead_project, monkeypatch, "?format=csv")
    await _run(id_csv, engine, tmp_path)
    id_gz = await _post(client, lead_project, monkeypatch, "?format=csv.gz")
    await _run(id_gz, engine, tmp_path)

    gz_raw = (tmp_path / f"{id_gz}.csv.gz").read_bytes()
    assert gz_raw[:2] == b"\x1f\x8b"
    assert gzip.decompress(gz_raw) == (tmp_path / f"{id_csv}.csv").read_bytes()


async def test_preset_lite_drops_ai_columns_in_all_formats(
    client, lead_project, seeded, engine, mock_mailer, monkeypatch, tmp_path
):
    """R7 : lite retire EXACTEMENT « Extracts (AI) » et « Reasoning (AI) »
    (en-tête + données) dans les 3 formats ; full = compte actuel du fixture."""
    from app.tasks import inference as tinf

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)

    # baseline full xlsx : le compte de colonnes actuel du fixture
    id_full = await _post(client, lead_project, monkeypatch)
    await _run(id_full, engine, tmp_path)
    wb = load_workbook(io.BytesIO((tmp_path / f"{id_full}.xlsx").read_bytes()))
    header_full = list(next(wb["Results"].values))
    assert len(header_full) == FULL_HEADER_LEN
    expected_lite = [h for h in header_full if h not in LITE_COLUMNS]
    assert len(expected_lite) == FULL_HEADER_LEN - 2

    for fmt in ("xlsx", "csv", "csv.gz"):
        job_id = await _post(client, lead_project, monkeypatch, f"?format={fmt}&preset=lite")
        await _run(job_id, engine, tmp_path)
        if fmt == "xlsx":
            wb = load_workbook(io.BytesIO((tmp_path / f"{job_id}.xlsx").read_bytes()))
            header = list(next(wb["Results"].values))
        else:
            name = f"{job_id}.{'csv.gz' if fmt == 'csv.gz' else 'csv'}"
            raw = (tmp_path / name).read_bytes()
            if fmt == "csv.gz":
                raw = gzip.decompress(raw)
            header = _csv_rows(raw)[0]
        for col in LITE_COLUMNS:
            assert col not in header, f"{fmt} : {col} présente en preset lite"
        assert header == expected_lite, fmt


async def test_include_unpredicted_false_keeps_predicted_only(
    client, lead_project, seeded, engine, mock_mailer, monkeypatch, tmp_path
):
    """R8 : false → uniquement les articles ayant ≥1 prédiction pour le search
    visé (1 des 3 seedés), dans les 3 formats ; stats et lignes alignées."""
    from app.tasks import inference as tinf

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    job_id = await _post(client, lead_project, monkeypatch, "?format=csv&include_unpredicted=false")
    stats = await _run(job_id, engine, tmp_path)
    assert stats["articles"] == 1
    rows = _csv_rows((tmp_path / f"{job_id}.csv").read_bytes())
    assert [r[0] for r in rows[1:]] == ["1"]  # seul l'article prédit

    # R8 sans restriction de format : idem en xlsx (en-tête + 1 ligne)
    job_id = await _post(client, lead_project, monkeypatch, "?include_unpredicted=false")
    await _run(job_id, engine, tmp_path)
    wb = load_workbook(io.BytesIO((tmp_path / f"{job_id}.xlsx").read_bytes()))
    assert len(list(wb["Results"].values)) == 2


# --- §1 download : noms, mimes, gardes croisées ------------------------------------


async def test_download_names_mimes_and_kind_guards(
    client, session, lead_project, monkeypatch, tmp_path
):
    """R3 : nom de fichier + Content-Type par format ; gardes dans les deux sens
    (crate ↔ tabulaire) avec le MÊME détail 404 « export not found » (pas
    d'oracle de type)."""
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    now = datetime.now(UTC)
    csv_job = ExportJob(
        project_id=lead_project.id,
        kind="csv",
        status="COMPLETED",
        filename="c.csv",
        created_at=now,
    )
    gz_job = ExportJob(
        project_id=lead_project.id,
        kind="csv.gz",
        status="COMPLETED",
        filename="g.csv.gz",
        created_at=now + timedelta(seconds=1),
    )
    crate_job = ExportJob(
        project_id=lead_project.id,
        kind="crate",
        status="COMPLETED",
        filename="c.zip",
        created_at=now + timedelta(seconds=2),
    )
    session.add_all([csv_job, gz_job, crate_job])
    await session.commit()
    body = b"\xef\xbb\xbfPMID;Title\n1;Mice\n"
    (tmp_path / "c.csv").write_bytes(body)
    (tmp_path / "g.csv.gz").write_bytes(gzip.compress(body))
    (tmp_path / "c.zip").write_bytes(b"PK\x03\x04" + b"\x00" * 32)

    base = f"/api/v1/projects/{lead_project.id}"
    r = await client.get(f"{base}/export/xlsx/{csv_job.id}/download")
    assert r.status_code == 200 and r.content == body
    assert r.headers["content-type"] == "text/csv; charset=utf-8"
    assert "Revue-test-export.csv" in r.headers["content-disposition"]
    r = await client.get(f"{base}/export/xlsx/{gz_job.id}/download")
    assert r.status_code == 200 and r.content[:2] == b"\x1f\x8b"
    assert r.headers["content-type"] == "application/gzip"
    assert "Revue-test-export.csv.gz" in r.headers["content-disposition"]

    # les deux sens, même détail (garde existante xlsx↔crate conservée)
    r = await client.get(f"{base}/export/xlsx/{crate_job.id}/download")
    assert r.status_code == 404 and r.json()["detail"] == "export not found"
    r = await client.get(f"{base}/export/crate/{csv_job.id}/download")
    assert r.status_code == 404 and r.json()["detail"] == "export not found"


async def test_get_status_includes_all_tabular_kinds(client, session, lead_project):
    """Le GET de statut montre le plus récent des kinds tabulaires (xlsx/csv/
    csv.gz) — jamais un job crate (R1 « même statut »)."""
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
    csv_job = ExportJob(
        project_id=lead_project.id,
        kind="csv",
        status="COMPLETED",
        filename="c.csv",
        created_at=now,
    )
    gz_job = ExportJob(
        project_id=lead_project.id,
        kind="csv.gz",
        status="COMPLETED",
        filename="g.csv.gz",
        created_at=now + timedelta(seconds=1),
    )
    session.add_all([crate_job, csv_job, gz_job])
    await session.commit()
    assert (await client.get(f"{base}/export/xlsx")).json()["id"] == str(gz_job.id)
    assert (await client.get(f"{base}/export/crate")).json()["id"] == str(crate_job.id)


# --- §1 e-mail ----------------------------------------------------------------------


async def test_csv_mail_subject_mentions_format(
    client, lead_project, seeded, engine, mock_mailer, monkeypatch, tmp_path
):
    """R5 : sujet i18n par format — csv/csv.gz → famille ``csv_export_`` (le
    sujet mentionne le format) ; corps avec les params du contrat."""
    from app.i18n import t
    from app.tasks import inference as tinf

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    for fmt in ("csv", "csv.gz"):
        job_id = await _post(client, lead_project, monkeypatch, f"?format={fmt}")
        await _run(job_id, engine, tmp_path)
        mail = mock_mailer.sent[-1]
        assert mail["subject"] == t("fr", "csv_export_ready_subject")
        assert "CSV" in mail["subject"]
        assert "3 articles, 1 prédictions" in mail["body"]


# --- §3 recyclage du worker ----------------------------------------------------------


def test_worker_recycles_processes_after_each_task():
    """R11/R12 : recyclage activé. billiard vérifie la limite ENTRE tâches —
    la condition de boucle (billiard/pool.py:351) est évaluée avant le
    prochain ``wait_for_job()`` (ligne 352) et la sortie est un EX_RECYCLE
    propre (pool.py:437, replacement pool.py:1394) : une tâche d'inférence
    longue n'est jamais tuée en plein vol."""
    from app.celery_app import celery_app

    assert celery_app.conf.worker_max_tasks_per_child == 1


# --- i18n -----------------------------------------------------------------------------


def test_csv_export_keys_in_all_locales():
    """4 clés e-mail × 4 locales ; corps prêt avec les params du contrat ;
    sujet mentionnant le format."""
    import json
    from pathlib import Path

    m = json.loads((Path(__file__).parent.parent / "app" / "i18n" / "messages.json").read_text())
    keys = (
        "csv_export_ready_subject",
        "csv_export_ready_body",
        "csv_export_failed_subject",
        "csv_export_failed_body",
    )
    for lang in ("fr", "en", "de", "es"):
        for key in keys:
            assert key in m[lang], f"{lang} missing {key}"
        body = m[lang]["csv_export_ready_body"]
        for param in ("{project}", "{link}", "{articles}", "{predictions}"):
            assert param in body, f"{lang} : {param} absent du corps prêt"
        for key in ("csv_export_ready_subject", "csv_export_failed_subject"):
            assert "CSV" in m[lang][key], f"{lang} : {key} ne mentionne pas le format"
