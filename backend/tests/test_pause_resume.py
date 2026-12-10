"""Pause/resume des tâches long-courrier (spec 2026-12-08-pause-reprise-jobs).

Trois familles de jobs : ImportJob (import/references/citations/fulltext),
InferenceJob, BenchmarkRun. 100% offline : fake broker = monkeypatch ``.delay``
(motif test_inference_api.py), revoke mocké, pas de Testcontainers.

API : transitions 200/403/404/409/429. Tasks : arrêt sain sur PAUSED (même
chemin que l'annulation), reprise depuis le checkpoint (progrès conservés).
"""

import uuid
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.security import hash_password
from app.db.models import (
    Article,
    ArticlePrediction,
    BenchmarkPrediction,
    BenchmarkResult,
    BenchmarkRun,
    BenchmarkStatus,
    GoldArticle,
    ImportJob,
    ImportJobStatus,
    InferenceJob,
    InferenceJobStatus,
    ModelRegistry,
    ModelShare,
    Project,
    ProjectMember,
    ProjectMemberRole,
    ProjectStatus,
    PromptTemplate,
    Search,
    User,
    UserRole,
)
from app.inference import OpenAICompatibleService
from app.searches import ensure_default_search
from app.tasks import _complete_fulltext, _import_pubmed
from app.tasks.benchmark import _run_benchmark
from app.tasks.inference import _run_inference

# resume_json écrit par le task à la création de la ligne (spec R4).
RESUME_IMPORT = {
    "task": "import_pubmed",
    "query": "mice",
    "refs": None,
    "options": None,
    "date_from": None,
    "date_to": None,
    "source": "pubmed",
}
RESUME_FULLTEXT = {"task": "complete_fulltext"}


# --- helpers ----------------------------------------------------------------


async def _make_user(session: AsyncSession, email: str, role: UserRole, password: str) -> User:
    user = User(
        email=email, hashed_password=hash_password(password), role=role, data_consent_given=True
    )
    session.add(user)
    await session.commit()
    return user


async def _project_via_api(client, title: str = "P1") -> str:
    """Projet créé par l'utilisateur connecté → il en est LEAD (membership)."""
    resp = await client.post("/api/v1/projects", json={"title": title})
    assert resp.status_code == 201
    return resp.json()["id"]


async def _seed_prompt_model(session: AsyncSession, project: Project):
    prompt = PromptTemplate(
        project_id=project.id,
        version_number="v1.0",
        system_prompt="SYS",
        user_prompt_schema="Article Text:\n{methods_text}",
    )
    model = ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b")
    session.add(prompt)
    session.add(model)
    await session.flush()  # UUID PK côté Python : id assigné avant le ModelShare
    session.add(ModelShare(model_id=model.id, project_id=project.id))
    await session.commit()
    return prompt, model


async def _seed_articles(session: AsyncSession, project: Project, n: int = 2) -> list[Article]:
    arts = [
        Article(project_id=project.id, pmid=str(100 + i), title=f"A{i}", methods_text=f"M{i}.")
        for i in range(n)
    ]
    session.add_all(arts)
    await session.commit()
    return arts


@pytest.fixture
async def lead_project(session, researcher_user, client, do_login):
    """Projet DRAFT dont l'utilisateur connecté est LEAD (motif test_audit_api_fixes)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id, status=ProjectStatus.DRAFT)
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
def revoked(monkeypatch):
    """revoke Celery capturé (motif test_audit_api_fixes)."""
    from app.celery_app import celery_app

    calls = []
    monkeypatch.setattr(
        celery_app.control, "revoke", lambda task_id, **kw: calls.append((task_id, kw))
    )
    return calls


def _mock_inference_delay(monkeypatch) -> MagicMock:
    mock_result = MagicMock()
    mock_result.id = "inf-123"
    mock_result.state = "PENDING"
    mock_delay = MagicMock(return_value=mock_result)
    import app.tasks.inference as inf_tasks

    monkeypatch.setattr(inf_tasks.inference_task, "delay", mock_delay)
    return mock_delay


def _mock_benchmark_delay(monkeypatch) -> MagicMock:
    mock_result = MagicMock()
    mock_result.id = "bench-123"
    mock_result.state = "PENDING"
    mock_delay = MagicMock(return_value=mock_result)
    import app.tasks.benchmark as bench_tasks

    monkeypatch.setattr(bench_tasks.benchmark_task, "delay", mock_delay)
    return mock_delay


def _mock_import_delays(monkeypatch):
    import app.tasks as tasks

    imp_result = MagicMock()
    imp_result.id = "imp-1"
    imp_result.state = "PENDING"
    ft_result = MagicMock()
    ft_result.id = "ft-1"
    ft_result.state = "PENDING"
    d_import = MagicMock(return_value=imp_result)
    d_fulltext = MagicMock(return_value=ft_result)
    monkeypatch.setattr(tasks.import_pubmed_task, "delay", d_import)
    monkeypatch.setattr(tasks.complete_fulltext_task, "delay", d_fulltext)
    return d_import, d_fulltext


async def _inference_job(
    client, session, researcher_user, do_login, status: InferenceJobStatus, **job_kwargs
):
    """Projet FROZEN + corpus + prompt + modèle + un InferenceJob au statut donné."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _project_via_api(client)
    project = await session.get(Project, uuid.UUID(project_id))
    project.status = ProjectStatus.FROZEN
    await ensure_default_search(session, project)
    await _seed_articles(session, project)
    prompt, _model = await _seed_prompt_model(session, project)
    job = InferenceJob(
        project_id=project.id,
        prompt_template_id=prompt.id,
        model_used="Kev-4B",
        status=status,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),  # server_default : tie en test
        **job_kwargs,
    )
    session.add(job)
    await session.commit()
    return project, job, prompt


# --- INFÉRENCE : API pause ---------------------------------------------------


async def test_pause_inference_running_200(client, session, researcher_user, do_login):
    """RUNNING → PAUSED (200), statut persisté ; le worker s'arramera seul (R2)."""
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.RUNNING
    )
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/pause")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"job_id": str(job.id), "status": "PAUSED"}
    await session.refresh(job)
    assert job.status == InferenceJobStatus.PAUSED


async def test_pause_inference_pending_200(client, session, researcher_user, do_login):
    """PENDING → PAUSED direct (le garde de redelivery du task laissera passer ni
    l'un ni l'autre : le job en file démarre au resume, pas avant)."""
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PENDING
    )
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/pause")
    assert resp.status_code == 200, resp.text
    await session.refresh(job)
    assert job.status == InferenceJobStatus.PAUSED


@pytest.mark.parametrize(
    "status",
    [InferenceJobStatus.COMPLETED, InferenceJobStatus.FAILED],
)
async def test_pause_inference_finished_409(client, session, researcher_user, do_login, status):
    project, job, _ = await _inference_job(client, session, researcher_user, do_login, status)
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/pause")
    assert resp.status_code == 409


async def test_pause_inference_twice_409(client, session, researcher_user, do_login):
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PAUSED
    )
    url = f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/pause"
    assert (await client.post(url)).status_code == 409


async def test_pause_inference_unknown_404(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _project_via_api(client)
    resp = await client.post(f"/api/v1/projects/{project_id}/inference/jobs/{uuid.uuid4()}/pause")
    assert resp.status_code == 404


async def test_pause_inference_other_project_403(client, session, researcher_user, do_login):
    """Job d'un AUTRE projet → 403 (l'utilisateur est LEAD du projet de l'URL)."""
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PENDING
    )
    other = await _make_user(session, "other@lab.fr", UserRole.RESEARCHER, "other-pass-123")
    foreign = Project(title="Foreign", created_by=other.id, status=ProjectStatus.FROZEN)
    session.add(foreign)
    await session.commit()
    job.project_id = foreign.id
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/pause")
    assert resp.status_code == 403


async def test_pause_inference_annotator_403(client, session, researcher_user, do_login):
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PENDING
    )
    member = await session.get(ProjectMember, (project.id, researcher_user.id))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/pause")
    assert resp.status_code == 403


async def test_pause_inference_admin_200(client, session, admin_user, do_login):
    """ADMIN global : autorisé sans membership (miroir du trigger)."""
    other = await _make_user(session, "owner@lab.fr", UserRole.RESEARCHER, "owner-pass-123")
    project = Project(title="P", created_by=other.id, status=ProjectStatus.FROZEN)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt, _model = await _seed_prompt_model(session, project)
    job = InferenceJob(
        project_id=project.id,
        prompt_template_id=prompt.id,
        model_used="Kev-4B",
        status=InferenceJobStatus.PENDING,
    )
    session.add(job)
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123", consent=True)
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/pause")
    assert resp.status_code == 200, resp.text


async def test_pause_inference_blind_404(client, session, researcher_user, do_login):
    """Job d'une recherche blind → 404 (même garde que cancel, R8)."""
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PENDING
    )
    blind = Search(project_id=project.id, name="Blind", kind="blind")
    session.add(blind)
    await session.commit()
    job.search_id = blind.id
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/pause")
    assert resp.status_code == 404


# --- INFÉRENCE : API resume --------------------------------------------------


async def test_resume_inference_requeues_from_checkpoint(
    client, session, researcher_user, do_login, monkeypatch
):
    """PAUSED → PENDING + .delay(id) + resume_after = created_at (miroir du
    trigger resume) ; le checkpoint (prédictions) est intact."""
    mock_delay = _mock_inference_delay(monkeypatch)
    project, job, prompt = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PAUSED
    )
    arts = (
        (await session.execute(select(Article).where(Article.project_id == project.id)))
        .scalars()
        .all()
    )
    session.add(
        ArticlePrediction(
            article_id=arts[0].id,
            prompt_template_id=prompt.id,
            model_used="Kev-4B",
            inference_job_id=job.id,
            created_at=datetime(2026, 12, 2, tzinfo=UTC),
        )
    )
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/resume")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"job_id": str(job.id), "status": "PENDING"}
    mock_delay.assert_called_once_with(str(job.id))
    await session.refresh(job)
    assert job.status == InferenceJobStatus.PENDING
    assert job.resume_after == job.created_at
    preds = (await session.execute(select(ArticlePrediction))).scalars().all()
    assert len(preds) == 1  # progrès conservé (R3)


async def test_resume_inference_keeps_existing_resume_after(
    client, session, researcher_user, do_login, monkeypatch
):
    """Deuxième pause/reprise : resume_after déjà posé → conservé (pas écrasé)."""
    _mock_inference_delay(monkeypatch)
    # naive : SQLite restitue les DateTime sans tz (comparaison directe possible)
    first = datetime(2026, 11, 1)
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PAUSED, resume_after=first
    )
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/resume")
    assert resp.status_code == 200, resp.text
    await session.refresh(job)
    assert job.resume_after == first


@pytest.mark.parametrize(
    "status",
    [
        InferenceJobStatus.PENDING,
        InferenceJobStatus.RUNNING,
        InferenceJobStatus.COMPLETED,
        InferenceJobStatus.FAILED,
    ],
)
async def test_resume_inference_not_paused_409(
    client, session, researcher_user, do_login, monkeypatch, status
):
    _mock_inference_delay(monkeypatch)
    project, job, _ = await _inference_job(client, session, researcher_user, do_login, status)
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/resume")
    assert resp.status_code == 409


async def test_resume_inference_other_active_job_409(
    client, session, researcher_user, do_login, monkeypatch
):
    """Un autre job PENDING/RUNNING du projet → 409 (garde miroir du trigger)."""
    _mock_inference_delay(monkeypatch)
    project, job, prompt = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PAUSED
    )
    other = InferenceJob(
        project_id=project.id,
        prompt_template_id=prompt.id,
        model_used="Kev-4B",
        status=InferenceJobStatus.PENDING,
    )
    session.add(other)
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/resume")
    assert resp.status_code == 409


async def test_resume_inference_annotator_403(client, session, researcher_user, do_login):
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PAUSED
    )
    member = await session.get(ProjectMember, (project.id, researcher_user.id))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/resume")
    assert resp.status_code == 403


async def test_resume_inference_unknown_404(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _project_via_api(client)
    resp = await client.post(f"/api/v1/projects/{project_id}/inference/jobs/{uuid.uuid4()}/resume")
    assert resp.status_code == 404


async def test_resume_inference_other_project_403(client, session, researcher_user, do_login):
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PAUSED
    )
    other = await _make_user(session, "other@lab.fr", UserRole.RESEARCHER, "other-pass-123")
    foreign = Project(title="Foreign", created_by=other.id, status=ProjectStatus.FROZEN)
    session.add(foreign)
    await session.commit()
    job.project_id = foreign.id
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/resume")
    assert resp.status_code == 403


async def test_resume_inference_blind_404(client, session, researcher_user, do_login):
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PAUSED
    )
    blind = Search(project_id=project.id, name="Blind", kind="blind")
    session.add(blind)
    await session.commit()
    job.search_id = blind.id
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/resume")
    assert resp.status_code == 404


async def test_cancel_inference_accepts_paused(client, session, researcher_user, do_login):
    """R8 : annuler un job PAUSED → FAILED « cancelled » (cancel existant étendu)."""
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PAUSED
    )
    resp = await client.post(f"/api/v1/projects/{project.id}/inference/cancel")
    assert resp.status_code == 200, resp.text
    await session.refresh(job)
    assert job.status == InferenceJobStatus.FAILED and job.error == "cancelled"


async def test_resume_inference_rate_limit_6th_429(
    client, session, researcher_user, do_login, monkeypatch
):
    """Rate-limit miroir du trigger (même scope/limite) : 6e resume → 429."""
    _mock_inference_delay(monkeypatch)
    project, job, _ = await _inference_job(
        client, session, researcher_user, do_login, InferenceJobStatus.PAUSED
    )
    url = f"/api/v1/projects/{project.id}/inference/jobs/{job.id}/resume"
    for i in range(5):
        assert (await client.post(url)).status_code in (200, 409), f"appel {i + 1}"
    assert (await client.post(url)).status_code == 429


# --- IMPORT : API pause ------------------------------------------------------


async def _import_job(
    session,
    project,
    status: ImportJobStatus,
    resume_json=RESUME_IMPORT,
    **kwargs,
) -> ImportJob:
    job = ImportJob(
        project_id=project.id,
        query="mice",
        kind="import",
        source="pubmed",
        job_id="celery-1",
        status=status,
        resume_json=resume_json,
        **kwargs,
    )
    session.add(job)
    await session.commit()
    return job


async def test_pause_import_running_releases_project(client, session, lead_project, revoked):
    """RUNNING → PAUSED + projet relâché (FROZEN s'il a des articles) + revoke
    (même chemin que cancel_import, R2)."""
    lead_project.status = ProjectStatus.PROCESSING
    session.add(Article(project_id=lead_project.id, pmid="1", title="kept"))
    job = await _import_job(session, lead_project, ImportJobStatus.RUNNING)
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/pause")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"job_id": str(job.id), "status": "PAUSED"}
    await session.refresh(job)
    await session.refresh(lead_project)
    assert job.status == ImportJobStatus.PAUSED
    assert lead_project.status == ProjectStatus.FROZEN
    assert revoked == [("celery-1", {"terminate": True})]


async def test_pause_import_pending_without_articles_releases_to_draft(
    client, session, lead_project, revoked
):
    """PENDING → PAUSED ; projet sans articles → DRAFT (règle _release_projects)."""
    job = await _import_job(session, lead_project, ImportJobStatus.PENDING)
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/pause")
    assert resp.status_code == 200, resp.text
    await session.refresh(lead_project)
    await session.refresh(job)
    assert job.status == ImportJobStatus.PAUSED
    assert lead_project.status == ProjectStatus.DRAFT
    assert revoked == [("celery-1", {"terminate": True})]


async def test_pause_import_twice_409(client, session, lead_project, revoked):
    job = await _import_job(session, lead_project, ImportJobStatus.PAUSED)
    url = f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/pause"
    assert (await client.post(url)).status_code == 409


@pytest.mark.parametrize("status", [ImportJobStatus.COMPLETED, ImportJobStatus.FAILED])
async def test_pause_import_finished_409(client, session, lead_project, revoked, status):
    job = await _import_job(session, lead_project, status)
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/pause")
    assert resp.status_code == 409


async def test_pause_import_annotator_403(client, session, researcher_user, lead_project, revoked):
    job = await _import_job(session, lead_project, ImportJobStatus.PENDING)
    member = await session.get(ProjectMember, (lead_project.id, researcher_user.id))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/pause")
    assert resp.status_code == 403


async def test_pause_import_unknown_404(client, session, lead_project, revoked):
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{uuid.uuid4()}/pause")
    assert resp.status_code == 404


async def test_pause_import_other_project_403(client, session, lead_project, revoked):
    other = await _make_user(session, "other@lab.fr", UserRole.RESEARCHER, "other-pass-123")
    foreign = Project(title="Foreign", created_by=other.id)
    session.add(foreign)
    await session.commit()
    job = ImportJob(
        project_id=foreign.id,
        query="mice",
        job_id="c-1",
        status=ImportJobStatus.PENDING,
        resume_json=RESUME_IMPORT,
    )
    session.add(job)
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/pause")
    assert resp.status_code == 403


# --- IMPORT : API resume -----------------------------------------------------


async def test_resume_import_requeues_same_query(
    client, session, lead_project, do_login, monkeypatch
):
    """PAUSED → PENDING + re-queue du MÊME job avec les paramètres de resume_json
    (query, dates) + resume_job_id (R4)."""
    d_import, d_fulltext = _mock_import_delays(monkeypatch)
    resume_json = {
        **RESUME_IMPORT,
        "date_from": "2026-01-01",
        "date_to": "2026-06-30",
        "source": "pubmed",
    }
    job = await _import_job(session, lead_project, ImportJobStatus.PAUSED, resume_json=resume_json)
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/resume")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"job_id": str(job.id), "status": "PENDING"}
    d_import.assert_called_once()
    args, kwargs = d_import.call_args
    assert args[0] == str(lead_project.id)
    assert "mice" in args
    assert kwargs.get("resume_job_id") == str(job.id)
    assert kwargs.get("date_from") == date(2026, 1, 1)
    assert kwargs.get("date_to") == date(2026, 6, 30)
    assert d_fulltext.call_count == 0
    await session.refresh(job)
    assert job.status == ImportJobStatus.PENDING


async def test_resume_import_fulltext_requeues_fulltext_task(
    client, session, lead_project, do_login, monkeypatch
):
    """Job kind=fulltext : le resume re-queue complete_fulltext_task (même ligne)."""
    d_import, d_fulltext = _mock_import_delays(monkeypatch)
    job = ImportJob(
        project_id=lead_project.id,
        query="fulltext",
        kind="fulltext",
        job_id="celery-1",
        status=ImportJobStatus.PAUSED,
        resume_json=RESUME_FULLTEXT,
    )
    session.add(job)
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/resume")
    assert resp.status_code == 200, resp.text
    d_fulltext.assert_called_once()
    _args, kwargs = d_fulltext.call_args
    assert kwargs.get("resume_job_id") == str(job.id)
    assert d_import.call_count == 0


async def test_resume_import_not_replayable_409(
    client, session, lead_project, do_login, monkeypatch
):
    """R7 : resume_json absent (crate/connector/legacy) → 409 explicite."""
    _mock_import_delays(monkeypatch)
    job = await _import_job(session, lead_project, ImportJobStatus.PAUSED, resume_json=None)
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/resume")
    assert resp.status_code == 409


async def test_resume_import_other_active_job_409(
    client, session, lead_project, do_login, monkeypatch
):
    _mock_import_delays(monkeypatch)
    paused = await _import_job(session, lead_project, ImportJobStatus.PAUSED)
    other = ImportJob(
        project_id=lead_project.id,
        query="q2",
        kind="import",
        source="pubmed",
        job_id="celery-2",
        status=ImportJobStatus.PENDING,
    )
    session.add(other)
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{paused.id}/resume")
    assert resp.status_code == 409


async def test_resume_import_project_processing_409(
    client, session, lead_project, do_login, monkeypatch
):
    _mock_import_delays(monkeypatch)
    lead_project.status = ProjectStatus.PROCESSING
    job = await _import_job(session, lead_project, ImportJobStatus.PAUSED)
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/resume")
    assert resp.status_code == 409


@pytest.mark.parametrize(
    "status",
    [
        ImportJobStatus.PENDING,
        ImportJobStatus.RUNNING,
        ImportJobStatus.COMPLETED,
        ImportJobStatus.FAILED,
    ],
)
async def test_resume_import_not_paused_409(
    client, session, lead_project, do_login, monkeypatch, status
):
    _mock_import_delays(monkeypatch)
    job = await _import_job(session, lead_project, status)
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/resume")
    assert resp.status_code == 409


async def test_resume_import_annotator_403(client, session, lead_project, do_login):
    job = await _import_job(session, lead_project, ImportJobStatus.PAUSED)
    member = await session.get(ProjectMember, (lead_project.id, lead_project.created_by))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/resume")
    assert resp.status_code == 403


async def test_resume_import_unknown_404(client, session, lead_project, do_login):
    resp = await client.post(
        f"/api/v1/projects/{lead_project.id}/import/jobs/{uuid.uuid4()}/resume"
    )
    assert resp.status_code == 404


async def test_cancel_import_accepts_paused(client, session, lead_project, revoked):
    """R8 : annuler un import PAUSED → FAILED « cancelled » (cancel existant étendu)."""
    job = await _import_job(session, lead_project, ImportJobStatus.PAUSED)
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/cancel")
    assert resp.status_code == 200, resp.text
    await session.refresh(job)
    assert job.status == ImportJobStatus.FAILED and job.error == "cancelled"


async def test_resume_import_keeps_articles(client, session, lead_project, do_login, monkeypatch):
    """R3 : la pause ne supprime aucun article déjà importé."""
    _mock_import_delays(monkeypatch)
    session.add(Article(project_id=lead_project.id, pmid="111", title="kept"))
    job = await _import_job(session, lead_project, ImportJobStatus.PAUSED)
    resp = await client.post(f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/resume")
    assert resp.status_code == 200, resp.text
    count = (await session.execute(select(func.count()).select_from(Article))).scalar_one()
    assert count == 1


async def test_resume_import_rate_limit_6th_429(
    client, session, lead_project, do_login, monkeypatch
):
    _mock_import_delays(monkeypatch)
    job = await _import_job(session, lead_project, ImportJobStatus.PAUSED)
    url = f"/api/v1/projects/{lead_project.id}/import/jobs/{job.id}/resume"
    for i in range(5):
        assert (await client.post(url)).status_code in (200, 409), f"appel {i + 1}"
    assert (await client.post(url)).status_code == 429


# --- BENCHMARK : API ---------------------------------------------------------


async def _benchmark_run(
    client, session, researcher_user, do_login, status: BenchmarkStatus, **run_kwargs
):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _project_via_api(client)
    project = await session.get(Project, uuid.UUID(project_id))
    prompt, _model = await _seed_prompt_model(session, project)
    session.add(Article(project_id=project.id, pmid="111", title="A", methods_text="M."))
    await session.commit()
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={"use_gold": False},
        status=status,
        **run_kwargs,
    )
    session.add(run)
    await session.commit()
    return project, run


async def test_pause_benchmark_running_200_keeps_progress(
    client, session, researcher_user, do_login
):
    project, run = await _benchmark_run(
        client,
        session,
        researcher_user,
        do_login,
        BenchmarkStatus.RUNNING,
        progress={"done": 3, "total": 10},
    )
    resp = await client.post(f"/api/v1/projects/{project.id}/benchmarks/{run.id}/pause")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "PAUSED"
    assert data["progress"] == {"done": 3, "total": 10}  # progrès conservé (R3)
    await session.refresh(run)
    assert run.status == BenchmarkStatus.PAUSED


async def test_pause_benchmark_twice_409(client, session, researcher_user, do_login):
    project, run = await _benchmark_run(
        client, session, researcher_user, do_login, BenchmarkStatus.PAUSED
    )
    url = f"/api/v1/projects/{project.id}/benchmarks/{run.id}/pause"
    assert (await client.post(url)).status_code == 409


@pytest.mark.parametrize("status", [BenchmarkStatus.COMPLETED, BenchmarkStatus.FAILED])
async def test_pause_benchmark_finished_409(client, session, researcher_user, do_login, status):
    project, run = await _benchmark_run(client, session, researcher_user, do_login, status)
    resp = await client.post(f"/api/v1/projects/{project.id}/benchmarks/{run.id}/pause")
    assert resp.status_code == 409


async def test_pause_benchmark_unknown_404(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _project_via_api(client)
    resp = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{uuid.uuid4()}/pause")
    assert resp.status_code == 404


async def test_pause_benchmark_other_project_403(client, session, researcher_user, do_login):
    project, run = await _benchmark_run(
        client, session, researcher_user, do_login, BenchmarkStatus.PENDING
    )
    other = await _make_user(session, "other@lab.fr", UserRole.RESEARCHER, "other-pass-123")
    foreign = Project(title="Foreign", created_by=other.id)
    session.add(foreign)
    await session.commit()
    run.project_id = foreign.id
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/benchmarks/{run.id}/pause")
    assert resp.status_code == 403


async def test_pause_benchmark_annotator_403(client, session, researcher_user, do_login):
    project, run = await _benchmark_run(
        client, session, researcher_user, do_login, BenchmarkStatus.PENDING
    )
    member = await session.get(ProjectMember, (project.id, researcher_user.id))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/benchmarks/{run.id}/pause")
    assert resp.status_code == 403


async def test_resume_benchmark_200_requeues(
    client, session, researcher_user, do_login, monkeypatch
):
    mock_delay = _mock_benchmark_delay(monkeypatch)
    project, run = await _benchmark_run(
        client,
        session,
        researcher_user,
        do_login,
        BenchmarkStatus.PAUSED,
        progress={"done": 3, "total": 10},
    )
    resp = await client.post(f"/api/v1/projects/{project.id}/benchmarks/{run.id}/resume")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "PENDING"
    assert data["progress"] == {"done": 3, "total": 10}
    mock_delay.assert_called_once_with(str(run.id))
    await session.refresh(run)
    assert run.status == BenchmarkStatus.PENDING


async def test_resume_benchmark_not_paused_409(
    client, session, researcher_user, do_login, monkeypatch
):
    _mock_benchmark_delay(monkeypatch)
    project, run = await _benchmark_run(
        client, session, researcher_user, do_login, BenchmarkStatus.RUNNING
    )
    resp = await client.post(f"/api/v1/projects/{project.id}/benchmarks/{run.id}/resume")
    assert resp.status_code == 409


async def test_resume_benchmark_other_active_run_409(
    client, session, researcher_user, do_login, monkeypatch
):
    _mock_benchmark_delay(monkeypatch)
    project, run = await _benchmark_run(
        client, session, researcher_user, do_login, BenchmarkStatus.PAUSED
    )
    other = BenchmarkRun(
        project_id=project.id, models_tested=["Kev-4B"], status=BenchmarkStatus.PENDING
    )
    session.add(other)
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/benchmarks/{run.id}/resume")
    assert resp.status_code == 409


async def test_resume_benchmark_annotator_403(client, session, researcher_user, do_login):
    project, run = await _benchmark_run(
        client, session, researcher_user, do_login, BenchmarkStatus.PAUSED
    )
    member = await session.get(ProjectMember, (project.id, researcher_user.id))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project.id}/benchmarks/{run.id}/resume")
    assert resp.status_code == 403


async def test_cancel_benchmark_accepts_paused(client, session, researcher_user, do_login):
    """R8 : annuler un benchmark PAUSED → FAILED (cancel existant étendu)."""
    project, run = await _benchmark_run(
        client, session, researcher_user, do_login, BenchmarkStatus.PAUSED
    )
    resp = await client.post(f"/api/v1/projects/{project.id}/benchmarks/{run.id}/cancel")
    assert resp.status_code == 200, resp.text
    await session.refresh(run)
    assert run.status == BenchmarkStatus.FAILED


async def test_resume_benchmark_rate_limit_6th_429(
    client, session, researcher_user, do_login, monkeypatch
):
    _mock_benchmark_delay(monkeypatch)
    project, run = await _benchmark_run(
        client, session, researcher_user, do_login, BenchmarkStatus.PAUSED
    )
    url = f"/api/v1/projects/{project.id}/benchmarks/{run.id}/resume"
    for i in range(5):
        assert (await client.post(url)).status_code in (200, 409), f"appel {i + 1}"
    assert (await client.post(url)).status_code == 429


# --- TASKS : inférence -------------------------------------------------------


class FakeInference(OpenAICompatibleService):
    """Inférence mockée (motif test_inference_task.py) : prédiction fixe + warm-up."""

    def __init__(self, confidence: float | str = 0.9):
        self._confidence = confidence
        self.calls = 0
        self.warmups = 0

    async def infer(self, model, system_prompt, user_prompt) -> dict:
        self.calls += 1
        if '{"ok": true}' in user_prompt:
            self.warmups += 1
        return {
            "use_ai_behavior": True,
            "animal_sex": "BOTH_SEXES",
            "confidence_score": self._confidence,
            "evidence_quotes": ["mice were randomized"],
            "reasoning_summary": "ok",
        }


async def _infer_task_setup(session: AsyncSession, n_articles: int = 4, **job_kwargs):
    project = Project(title="P", created_by=None, status=ProjectStatus.FROZEN)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt = PromptTemplate(
        project_id=project.id,
        version_number="v1.0",
        system_prompt="SYS",
        user_prompt_schema="Article Text:\n{methods_text}",
    )
    session.add(prompt)
    model = ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b")
    session.add(model)
    await session.commit()
    arts = await _seed_articles(session, project, n=n_articles)
    job = InferenceJob(
        project_id=project.id,
        prompt_template_id=prompt.id,
        model_used="Kev-4B",
        status=InferenceJobStatus.PENDING,
        **job_kwargs,
    )
    session.add(job)
    await session.commit()
    return project, prompt, job, arts


async def test_inference_task_stops_on_paused(engine, session, fake_redis):
    """R2 : pause mi-parcours → le worker s'arrête à la frontière d'article
    suivante (même chemin que l'annulation) ; le job RESTE PAUSED."""
    _project, _prompt, job, _arts = await _infer_task_setup(session, n_articles=4)

    class PauseAfterFirst(FakeInference):
        async def infer(self, model, system_prompt, user_prompt) -> dict:
            out = await super().infer(model, system_prompt, user_prompt)
            if '{"ok": true}' in user_prompt:
                return out  # warm-up : pas de pause simulée pendant celui-ci
            row = await session.get(InferenceJob, job.id)
            row.status = InferenceJobStatus.PAUSED  # clic « Pause » du LEAD
            await session.commit()
            return out

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = PauseAfterFirst()
    result = await _run_inference(
        str(job.id), session_factory=factory, inference=fake, redis=fake_redis
    )
    assert result["cancelled"] is True and result["processed"] == 1
    assert fake.calls == 2  # warm-up + 1 article, puis arrêt
    await session.refresh(job)
    assert job.status == InferenceJobStatus.PAUSED  # pas écrasé en FAILED/COMPLETED
    assert job.error is None
    preds = (await session.execute(select(ArticlePrediction))).scalars().all()
    assert len(preds) == 1  # progrès conservé (R3)


async def test_inference_task_paused_pending_job_exits(engine, session, fake_redis):
    """Garde de redelivery : job PAUSED en file → le task sort sans tourner."""
    _project, _prompt, job, _arts = await _infer_task_setup(session, n_articles=2)
    job.status = InferenceJobStatus.PAUSED
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = FakeInference()
    result = await _run_inference(
        str(job.id), session_factory=factory, inference=fake, redis=fake_redis
    )
    assert result == {}
    assert fake.calls == 0
    await session.refresh(job)
    assert job.status == InferenceJobStatus.PAUSED


# --- TASKS : benchmark -------------------------------------------------------


class FakeBenchInference(OpenAICompatibleService):
    """Benchmark mocké (motif test_benchmark.py) : prédiction fixe."""

    def __init__(self, prediction: dict):
        self._prediction = prediction
        self.calls = 0

    async def infer(self, model, system_prompt, user_prompt) -> dict:
        self.calls += 1
        return dict(self._prediction)


GT = {
    "use_ai_behavior": True,
    "animal_sex": "BOTH_SEXES",
    "confidence_score": 0.9,
    "evidence_quotes": ["mice were randomized"],
    "reasoning_summary": "ok",
}


async def _bench_task_setup(session: AsyncSession, n_articles: int = 2, use_gold: bool = True):
    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt = PromptTemplate(
        project_id=project.id,
        version_number="v1.0",
        system_prompt="SYS",
        user_prompt_schema="Article Text:\n{methods_text}",
    )
    session.add(prompt)
    model = ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b")
    session.add(model)
    await session.commit()
    arts = [
        Article(project_id=project.id, pmid=str(100 + i), title=f"A{i}", methods_text=f"M{i}.")
        for i in range(n_articles)
    ]
    session.add_all(arts)
    await session.commit()
    if use_gold:
        session.add_all(
            GoldArticle(project_id=project.id, article_id=a.id, ground_truth_json=dict(GT))
            for a in arts
        )
        await session.commit()
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={"use_gold": use_gold},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    return project, prompt, run, arts


async def test_benchmark_task_stops_on_paused(engine, session, fake_redis):
    """R2 : pause mi-parcours → arrêt à la frontière d'article suivante ; le run
    RESTE PAUSED."""
    _project, _prompt, run, _arts = await _bench_task_setup(session, n_articles=2, use_gold=False)

    class PauseAfterFirst(FakeBenchInference):
        async def infer(self, model, system_prompt, user_prompt) -> dict:
            out = await super().infer(model, system_prompt, user_prompt)
            row = await session.get(BenchmarkRun, run.id)
            row.status = BenchmarkStatus.PAUSED  # clic « Pause » du LEAD
            await session.commit()
            return out

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = PauseAfterFirst(dict(GT))
    result = await _run_benchmark(
        str(run.id), session_factory=factory, inference=fake, redis=fake_redis
    )
    assert result["cancelled"] is True
    assert fake.calls == 1  # article 1 inféré, puis arrêt avant l'article 2
    await session.refresh(run)
    assert run.status == BenchmarkStatus.PAUSED
    preds = (
        (
            await session.execute(
                select(BenchmarkPrediction).where(BenchmarkPrediction.benchmark_run_id == run.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(preds) == 1  # progrès conservé (R3)


async def test_benchmark_task_paused_run_exits(engine, session, fake_redis):
    """Garde de redelivery : run PAUSED en file → le task sort sans tourner."""
    _project, _prompt, run, _arts = await _bench_task_setup(session, use_gold=False)
    run.status = BenchmarkStatus.PAUSED
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = FakeBenchInference(dict(GT))
    result = await _run_benchmark(
        str(run.id), session_factory=factory, inference=fake, redis=fake_redis
    )
    assert result == {}
    assert fake.calls == 0
    await session.refresh(run)
    assert run.status == BenchmarkStatus.PAUSED


async def test_benchmark_resume_skips_existing_predictions(engine, session, fake_redis):
    """R4 : au reprise, les (modèle, variante, article) déjà prédits sont SAUTÉS
    (pas d'appel modèle), la ligne BenchmarkResult existante est réutilisée
    (pas de doublon), métriques recalculées, run COMPLETED."""
    _project, _prompt, run, arts = await _bench_task_setup(session, n_articles=2, use_gold=True)
    run.status = BenchmarkStatus.PENDING  # posé par l'API avant .delay
    await session.commit()
    # checkpoint : article 1 déjà prédit (variante résolue « v1.0 ») + résultat déjà créé
    session.add(
        BenchmarkPrediction(
            benchmark_run_id=run.id,
            article_id=arts[0].id,
            model_name="Kev-4B",
            variant="v1.0",
            decision_json=dict(GT),
            confidence_score=0.9,
            seconds=2.0,
        )
    )
    session.add(BenchmarkResult(benchmark_run_id=run.id, model_name="Kev-4B", variant=None))
    await session.commit()

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = FakeBenchInference(dict(GT))
    result = await _run_benchmark(
        str(run.id), session_factory=factory, inference=fake, redis=fake_redis
    )
    assert fake.calls == 1  # seul l'article 2 interroge le modèle
    assert result["models"] == 1 and result["articles"] == 2
    preds = (
        (
            await session.execute(
                select(BenchmarkPrediction).where(BenchmarkPrediction.benchmark_run_id == run.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(preds) == 2  # 1 existante + 1 neuve, pas de doublon
    results = (
        (
            await session.execute(
                select(BenchmarkResult).where(BenchmarkResult.benchmark_run_id == run.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(results) == 1  # ligne réutilisée, pas de doublon
    assert results[0].f1_score == 1.0  # métriques recalculées sur les 2 prédictions
    await session.refresh(run)
    assert run.status == BenchmarkStatus.COMPLETED


# --- TASKS : import / fulltext ----------------------------------------------


def _esearch_zero_handler(request: httpx.Request) -> httpx.Response:
    """NCBI mocké : volume de résultats nul → import terminé sans article."""
    return httpx.Response(200, json={"esearchresult": {"count": "0"}})


async def test_import_resume_reuses_row(engine, session):
    """R4 : le resume réutilise la MÊME ligne ImportJob (même id, job_id Celery
    courant, RUNNING puis COMPLETED) ; aucune nouvelle ligne, articles intacts."""
    project = Project(title="P", created_by=None, status=ProjectStatus.DRAFT)
    session.add(project)
    await session.commit()
    session.add(Article(project_id=project.id, pmid="111", title="kept", methods_text="M."))
    await session.commit()
    job = ImportJob(
        project_id=project.id,
        query="mice",
        kind="import",
        source="pubmed",
        job_id="old-celery",
        status=ImportJobStatus.PENDING,  # posé par l'API avant .delay
        resume_json=RESUME_IMPORT,
    )
    session.add(job)
    await session.commit()
    job_pk = job.id

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_esearch_zero_handler)) as http:
        result = await _import_pubmed(
            str(project.id),
            "mice",
            session_factory=factory,
            http=http,
            job_id="new-celery",
            resume_job_id=str(job_pk),
        )
    assert result["imported"] == 0
    await session.refresh(job)
    assert job.id == job_pk  # même ligne
    assert job.job_id == "new-celery"  # id Celery courant mis à jour
    assert job.status == ImportJobStatus.COMPLETED
    await session.refresh(project)
    assert project.status == ProjectStatus.FROZEN
    count = (await session.execute(select(func.count()).select_from(ImportJob))).scalar_one()
    assert count == 1  # pas de nouvelle ligne ImportJob


async def test_import_resume_row_not_resumable_defensive(engine, session):
    """Sortie défensive : ligne pas dans PENDING/PAUSED (redelivery, race) →
    le task ne rejoue rien et ne modifie rien."""
    project = Project(title="P", created_by=None, status=ProjectStatus.DRAFT)
    session.add(project)
    await session.commit()
    job = ImportJob(
        project_id=project.id,
        query="mice",
        kind="import",
        source="pubmed",
        job_id="old-celery",
        status=ImportJobStatus.RUNNING,
        resume_json=RESUME_IMPORT,
    )
    session.add(job)
    await session.commit()

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_esearch_zero_handler)) as http:
        result = await _import_pubmed(
            str(project.id),
            "mice",
            session_factory=factory,
            http=http,
            job_id="new-celery",
            resume_job_id=str(job.id),
        )
    assert result == {}
    await session.refresh(job)
    assert job.status == ImportJobStatus.RUNNING and job.job_id == "old-celery"


async def test_fulltext_resume_reuses_row(engine, session, monkeypatch):
    """R4 : le fulltext en pause reprend sur la même ligne (job_id mis à jour,
    aucune nouvelle ligne) et se termine COMPLETED."""
    project = Project(title="P", created_by=None, status=ProjectStatus.FROZEN)
    session.add(project)
    await session.commit()
    session.add(Article(project_id=project.id, pmid="123", title="T", sections=[]))
    await session.commit()
    job = ImportJob(
        project_id=project.id,
        query="fulltext",
        kind="fulltext",
        job_id="old-celery",
        status=ImportJobStatus.PENDING,
        resume_json=RESUME_FULLTEXT,
    )
    session.add(job)
    await session.commit()
    job_pk = job.id

    monkeypatch.setattr("app.tasks.backfill_metadata", AsyncMock(return_value=0))
    monkeypatch.setattr("app.fulltext.find_open_fulltext", AsyncMock(return_value=None))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with httpx.AsyncClient() as http:
        result = await _complete_fulltext(
            str(project.id),
            session_factory=factory,
            http=http,
            job_id="new-celery",
            resume_job_id=str(job_pk),
        )
    assert result["phase"] == "done"
    await session.refresh(job)
    assert job.id == job_pk
    assert job.job_id == "new-celery"
    assert job.status == ImportJobStatus.COMPLETED
    count = (await session.execute(select(func.count()).select_from(ImportJob))).scalar_one()
    assert count == 1
