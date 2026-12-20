"""Benchmark route tests (app/api/v1/benchmarks.py) — 100% offline."""

import uuid
from unittest.mock import MagicMock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.db.models import (
    Article,
    BenchmarkPrediction,
    BenchmarkRun,
    BenchmarkStatus,
    GoldArticle,
    ModelRegistry,
    ModelShare,
    Project,
    ProjectMember,
    ProjectMemberRole,
    PromptTemplate,
    Search,
    User,
    UserRole,
)
from app.searches import ensure_default_search


async def _make_user(session: AsyncSession, email: str, role: UserRole, password: str) -> User:
    user = User(
        email=email,
        hashed_password=hash_password(password),
        role=role,
        data_consent_given=True,
    )
    session.add(user)
    await session.commit()
    return user


async def _create_project(client, title: str = "P1") -> str:
    resp = await client.post("/api/v1/projects", json={"title": title})
    assert resp.status_code == 201
    return resp.json()["id"]


async def _seed_benchmark_prereqs(session, project_id: str) -> tuple[str, str]:
    """Creates prompt + model + 1 gold article; returns (prompt_id, model_name)."""
    project = await session.get(Project, uuid.UUID(project_id))
    prompt = PromptTemplate(
        project_id=project.id,
        version_number="v1.0",
        system_prompt="SYS",
        user_prompt_schema="Article Text:\n{methods_text}",
    )
    session.add(prompt)
    await session.commit()
    model = ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b")
    session.add(model)
    await session.commit()
    # model authorized for the project
    session.add(ModelShare(model_id=model.id, project_id=project.id))
    await session.commit()
    article = Article(project_id=project.id, pmid="111", title="A", methods_text="Methods.")
    session.add(article)
    await session.commit()
    session.add(
        GoldArticle(
            project_id=project.id,
            article_id=article.id,
            ground_truth_json={
                "use_ai_behavior": True,
                "animal_sex": "BOTH_SEXES",
                "confidence_score": 0.9,
                "evidence_quotes": ["mice were randomized"],
                "reasoning_summary": "ok",
            },
        )
    )
    await session.commit()
    return str(prompt.id), model.name


def _mock_benchmark_task(monkeypatch, state: str = "PENDING"):
    mock_result = MagicMock()
    mock_result.id = "bench-123"
    mock_result.state = state
    mock_delay = MagicMock(return_value=mock_result)
    import app.tasks.benchmark as bench_tasks

    monkeypatch.setattr(bench_tasks.benchmark_task, "delay", mock_delay)
    return mock_delay


# --- POST /projects/{id}/benchmarks ---


async def test_trigger_benchmark_lead(client, session, researcher_user, do_login, monkeypatch):
    """Project LEAD: 202 {run_id, status} + run PERSISTED in the DB."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    mock_delay = _mock_benchmark_task(monkeypatch)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={"prompt_template_id": prompt_id, "models": [model_name]},
    )
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "PENDING"
    assert data["run_id"]
    mock_delay.assert_called_once_with(data["run_id"])
    run = await session.get(BenchmarkRun, uuid.UUID(data["run_id"]))
    assert run is not None
    assert run.status == BenchmarkStatus.PENDING
    assert run.models_tested == [model_name]


async def test_trigger_benchmark_blind_422(client, session, researcher_user, do_login, monkeypatch):
    """A blind lot: benchmarking it would publish the model answers on the
    masked articles -> 422 at the trigger (same spirit as "cannot schedule on
    a blind search")."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    _mock_benchmark_task(monkeypatch)
    project = await session.get(Project, uuid.UUID(project_id))
    search = Search(project_id=project.id, name="blind-1", kind="blind", lot_all=True)
    session.add(search)
    await session.commit()
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={"prompt_template_id": prompt_id, "models": [model_name], "search_id": str(search.id)},
    )
    assert resp.status_code == 422, resp.text
    assert "blind" in resp.json()["detail"].lower()


async def test_benchmark_blind_run_reads_and_reruns_404(client, session, researcher_user, do_login):
    """A pre-release benchmark run on a blind search: its reads (aggregated
    scores, per-article decisions) and its reruns are oracles on the masked
    answers -> 404, never a hint (the run stays deletable: the purge path)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    project = await session.get(Project, uuid.UUID(project_id))
    search = Search(project_id=project.id, name="blind-1", kind="blind")
    session.add(search)
    await session.commit()
    run = BenchmarkRun(
        project_id=project.id,
        search_id=search.id,
        prompt_template_id=uuid.UUID(prompt_id),
        models_tested=[model_name],
        status=BenchmarkStatus.COMPLETED,
    )
    session.add(run)
    await session.commit()
    base = f"/api/v1/projects/{project_id}/benchmarks"
    for path in (f"{base}/{run.id}", f"{base}/{run.id}/articles"):
        resp = await client.get(path)
        assert resp.status_code == 404, f"GET {path} -> {resp.status_code}"
    for path in (f"{base}/{run.id}/rerun", f"{base}/{run.id}/retry-errors"):
        resp = await client.post(path)
        assert resp.status_code == 404, f"POST {path} -> {resp.status_code}"
    resp = await client.delete(f"{base}/{run.id}")
    assert resp.status_code == 204


async def test_trigger_benchmark_admin(client, session, admin_user, do_login, monkeypatch):
    """Global ADMIN: allowed even without membership."""
    other = await _make_user(session, "other@lab.fr", UserRole.RESEARCHER, "other-pass-123")
    project = Project(title="Foreign", created_by=other.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id, user_id=other.id, role_in_project=ProjectMemberRole.LEAD
        )
    )
    await session.commit()
    prompt_id, model_name = await _seed_benchmark_prereqs(session, str(project.id))
    _mock_benchmark_task(monkeypatch)
    await do_login("admin@lab.fr", "admin-pass-123", consent=True)
    resp = await client.post(
        f"/api/v1/projects/{project.id}/benchmarks",
        json={"prompt_template_id": prompt_id, "models": [model_name]},
    )
    assert resp.status_code == 202


async def test_trigger_benchmark_non_lead_403(client, session, researcher_user, do_login):
    """ANNOTATOR member (not LEAD) → 403."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    # the creator is LEAD; demote them to ANNOTATOR
    member = await session.get(ProjectMember, (uuid.UUID(project_id), researcher_user.id))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={"prompt_template_id": prompt_id, "models": [model_name]},
    )
    assert resp.status_code == 403


async def test_trigger_benchmark_non_member_403(client, session, researcher_user, do_login):
    other = await _make_user(session, "other@lab.fr", UserRole.RESEARCHER, "other-pass-123")
    project = Project(title="Foreign", created_by=other.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id, user_id=other.id, role_in_project=ProjectMemberRole.LEAD
        )
    )
    await session.commit()
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    resp = await client.post(
        f"/api/v1/projects/{project.id}/benchmarks",
        json={"prompt_template_id": "00000000-0000-0000-0000-000000000000", "models": ["x"]},
    )
    assert resp.status_code == 403


async def test_trigger_benchmark_unknown_prompt_422(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    await _seed_benchmark_prereqs(session, project_id)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={
            "prompt_template_id": str(uuid.uuid4()),
            "models": ["Kev-4B"],
        },
    )
    assert resp.status_code == 422


async def test_trigger_benchmark_prompt_other_project_422(
    client, session, researcher_user, do_login
):
    """Prompt from another project → 422 (no cross-project)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    await _seed_benchmark_prereqs(session, project_id)
    other = await _make_user(session, "other@lab.fr", UserRole.RESEARCHER, "other-pass-123")
    other_project = Project(title="Other", created_by=other.id)
    session.add(other_project)
    await session.commit()
    other_prompt = PromptTemplate(project_id=other_project.id, version_number="v1.0")
    session.add(other_prompt)
    await session.commit()
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={"prompt_template_id": str(other_prompt.id), "models": ["Kev-4B"]},
    )
    assert resp.status_code == 422


async def test_trigger_benchmark_unknown_model_422(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, _ = await _seed_benchmark_prereqs(session, project_id)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={"prompt_template_id": prompt_id, "models": ["Inexistant"]},
    )
    assert resp.status_code == 422


async def test_trigger_benchmark_deactivated_model_422(client, session, researcher_user, do_login):
    """Deactivated model (is_active=false) -> 422 (revocation)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    model = (await session.execute(select(ModelRegistry))).scalar_one()
    model.is_active = False
    await session.commit()
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={"prompt_template_id": prompt_id, "models": [model_name]},
    )
    assert resp.status_code == 422


async def test_trigger_benchmark_duplicate_models_422(client, session, researcher_user, do_login):
    """Duplicate in models → 422 (len(models) != len(set))."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={"prompt_template_id": prompt_id, "models": [model_name, model_name]},
    )
    assert resp.status_code == 422


async def test_trigger_benchmark_no_gold_422(client, session, researcher_user, do_login):
    """Aucun gold article → 422."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    project = await session.get(Project, uuid.UUID(project_id))
    await ensure_default_search(session, project)
    prompt = PromptTemplate(project_id=project.id, version_number="v1.0")
    session.add(prompt)
    await session.commit()
    model = ModelRegistry(name="Kev-4B", model_identifier="x")
    session.add(model)
    await session.commit()
    session.add(ModelShare(model_id=model.id, project_id=project.id))
    await session.commit()
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={"prompt_template_id": str(prompt.id), "models": ["Kev-4B"]},
    )
    assert resp.status_code == 422


async def test_trigger_benchmark_active_run_409(client, session, researcher_user, do_login):
    """An existing PENDING/RUNNING run → 409 (one benchmark per project)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    for status in (BenchmarkStatus.PENDING, BenchmarkStatus.RUNNING):
        run = BenchmarkRun(
            project_id=uuid.UUID(project_id),
            prompt_template_id=uuid.UUID(prompt_id),
            models_tested=[model_name],
            status=status,
        )
        session.add(run)
        await session.commit()
        resp = await client.post(
            f"/api/v1/projects/{project_id}/benchmarks",
            json={"prompt_template_id": prompt_id, "models": [model_name]},
        )
        assert resp.status_code == 409, f"run {status} devrait bloquer"
        run.status = BenchmarkStatus.COMPLETED
        await session.commit()


async def test_trigger_benchmark_rate_limit_6th_429(
    client, session, researcher_user, do_login, monkeypatch
):
    """6th trigger same IP → 429 (limit 5/15min)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    _mock_benchmark_task(monkeypatch)
    for i in range(5):
        resp = await client.post(
            f"/api/v1/projects/{project_id}/benchmarks",
            json={"prompt_template_id": prompt_id, "models": [model_name]},
        )
        assert resp.status_code == 202, f"trigger {i + 1} devrait passer"
        # move the run to COMPLETED so the 409 guard does not block
        runs = (
            (
                await session.execute(
                    select(BenchmarkRun).where(BenchmarkRun.project_id == uuid.UUID(project_id))
                )
            )
            .scalars()
            .all()
        )
        for r in runs:
            r.status = BenchmarkStatus.COMPLETED
        await session.commit()
    resp = await client.post(
        f"/api/v1/projects/{project_id}/benchmarks",
        json={"prompt_template_id": prompt_id, "models": [model_name]},
    )
    assert resp.status_code == 429
    assert resp.json()["detail"] == "rate_limited"


# --- GET /projects/{id}/benchmarks ---


async def test_list_benchmarks_member(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    resp = await client.get(f"/api/v1/projects/{project_id}/benchmarks")
    assert resp.status_code == 200
    assert resp.json() == {"items": []}


async def test_list_benchmarks_non_member_403(client, session, researcher_user, do_login):
    other = await _make_user(session, "other@lab.fr", UserRole.RESEARCHER, "other-pass-123")
    project = Project(title="Foreign", created_by=other.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id, user_id=other.id, role_in_project=ProjectMemberRole.LEAD
        )
    )
    await session.commit()
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    resp = await client.get(f"/api/v1/projects/{project.id}/benchmarks")
    assert resp.status_code == 403


async def test_list_benchmarks_not_found_404(client, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    resp = await client.get(f"/api/v1/projects/{uuid.uuid4()}/benchmarks")
    assert resp.status_code == 404


# --- GET /projects/{id}/benchmarks/{run_id} ---


async def test_get_benchmark_with_results(client, session, researcher_user, do_login):
    from app.db.models import BenchmarkResult

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = BenchmarkRun(
        project_id=uuid.UUID(project_id),
        models_tested=["Kev-4B"],
        status=BenchmarkStatus.COMPLETED,
    )
    session.add(run)
    await session.commit()
    session.add(
        BenchmarkResult(
            benchmark_run_id=run.id,
            model_name="Kev-4B",
            execution_time_seconds=1.5,
            accuracy=0.9,
            precision_score=0.8,
            recall_score=0.8,
            f1_score=0.8,
        )
    )
    await session.commit()
    resp = await client.get(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "COMPLETED"
    assert len(data["results"]) == 1
    assert data["results"][0]["model_name"] == "Kev-4B"
    assert data["results"][0]["f1_score"] == 0.8


async def test_get_benchmark_404(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    resp = await client.get(f"/api/v1/projects/{project_id}/benchmarks/{uuid.uuid4()}")
    assert resp.status_code == 404


async def test_get_benchmark_other_project_404(client, session, researcher_user, do_login):
    """Run from another project → 404 (no cross-project leak)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    other = await _make_user(session, "other@lab.fr", UserRole.RESEARCHER, "other-pass-123")
    other_project = Project(title="Other", created_by=other.id)
    session.add(other_project)
    await session.commit()
    run = BenchmarkRun(
        project_id=other_project.id, models_tested=["x"], status=BenchmarkStatus.COMPLETED
    )
    session.add(run)
    await session.commit()
    resp = await client.get(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    assert resp.status_code == 404


async def test_cancel_benchmark(client, session, researcher_user, do_login, monkeypatch):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    _mock_benchmark_task(monkeypatch)
    base = f"/api/v1/projects/{project_id}/benchmarks"
    run_id = (
        await client.post(base, json={"prompt_template_id": prompt_id, "models": [model_name]})
    ).json()["run_id"]
    r = await client.post(f"{base}/{run_id}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "FAILED"
    assert (await client.post(f"{base}/{run_id}/cancel")).status_code == 409  # already stopped
    assert (await client.post(f"{base}/{uuid.uuid4()}/cancel")).status_code == 404


# --- POST /projects/{id}/benchmarks/{run_id}/rerun (spec 2026-11-03 pointers) ---


async def _make_run(session, project_id: str, status: BenchmarkStatus, **extra) -> BenchmarkRun:
    run = BenchmarkRun(
        project_id=uuid.UUID(project_id),
        status=status,
        models_tested=extra.pop("models_tested", ["Kev-4B"]),
        **extra,
    )
    session.add(run)
    await session.commit()
    return run


async def test_rerun_failed_benchmark(client, session, researcher_user, do_login, monkeypatch):
    """A failed run is relaunched: a new PENDING run with the same configuration."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    mock_delay = _mock_benchmark_task(monkeypatch)
    base = f"/api/v1/projects/{project_id}/benchmarks"
    run_id = (
        await client.post(
            base,
            json={
                "prompt_template_id": prompt_id,
                "models": [model_name],
                "variants": [{"name": "direct", "system_prompt": "S1"}],
                "use_gold": True,
            },
        )
    ).json()["run_id"]
    run = await session.get(BenchmarkRun, uuid.UUID(run_id))
    run.status = BenchmarkStatus.FAILED
    await session.commit()
    resp = await client.post(f"{base}/{run_id}/rerun")
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "PENDING" and data["run_id"] != run_id
    new = await session.get(BenchmarkRun, uuid.UUID(data["run_id"]))
    assert new.status == BenchmarkStatus.PENDING
    assert new.search_id == run.search_id
    assert new.prompt_template_id == run.prompt_template_id
    assert new.models_tested == [model_name]
    assert new.variants == [{"name": "direct", "system_prompt": "S1"}]
    # SQLite JSON round-trip: booleans come back as 0/1
    assert new.options.get("use_gold") in (True, 1)
    assert new.created_by == researcher_user.id
    mock_delay.assert_called_with(data["run_id"])
    # the failed run stays in history
    assert len((await client.get(base)).json()["items"]) == 2


async def test_rerun_active_source_409(client, session, researcher_user, do_login, monkeypatch):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    _mock_benchmark_task(monkeypatch)
    run = await _make_run(session, project_id, BenchmarkStatus.PENDING)
    resp = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/rerun")
    assert resp.status_code == 409


async def test_rerun_second_active_blocked_409(
    client, session, researcher_user, do_login, monkeypatch
):
    """One active benchmark per project: rerun is refused while another runs."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    _mock_benchmark_task(monkeypatch)
    await _make_run(session, project_id, BenchmarkStatus.RUNNING)
    done = await _make_run(session, project_id, BenchmarkStatus.COMPLETED)
    resp = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{done.id}/rerun")
    assert resp.status_code == 409


async def test_rerun_unknown_404(client, session, researcher_user, do_login, monkeypatch):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    _mock_benchmark_task(monkeypatch)
    resp = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{uuid.uuid4()}/rerun")
    assert resp.status_code == 404


async def test_rerun_non_lead_403(client, session, researcher_user, do_login, monkeypatch):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    _mock_benchmark_task(monkeypatch)
    run = await _make_run(session, project_id, BenchmarkStatus.FAILED)
    member = await session.get(ProjectMember, (uuid.UUID(project_id), researcher_user.id))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/rerun")
    assert resp.status_code == 403


# --- DELETE /projects/{id}/benchmarks/{run_id} ---


async def test_delete_benchmark_run(client, session, researcher_user, do_login):
    """LEAD deletes a finished run: 204 soft — the run leaves the history but the
    row AND its results stay (corbeille 30 j, spec 2026-12-20-corbeille-commune R9 ;
    le hard-delete des résultats n'arrive qu'au purge). Test migré : il assertait
    le hard-delete des results."""
    from app.db.models import BenchmarkResult

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = await _make_run(session, project_id, BenchmarkStatus.COMPLETED)
    result = BenchmarkResult(benchmark_run_id=run.id, model_name="Kev-4B")
    session.add(result)
    await session.commit()
    rid = str(result.id)
    resp = await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    assert resp.status_code == 204
    assert (await client.get(f"/api/v1/projects/{project_id}/benchmarks")).json() == {"items": []}
    # R9 : soft delete — results/predictions conservés (FK CASCADE seulement au purge)
    row = await session.execute(
        select(BenchmarkResult.id).where(BenchmarkResult.id == uuid.UUID(rid))
    )
    assert row.first() is not None
    r = (await session.execute(select(BenchmarkRun).where(BenchmarkRun.id == run.id))).scalar_one()
    assert r.deleted_at is not None and r.deleted_by == researcher_user.id


async def test_delete_benchmark_already_deleted_404(client, session, researcher_user, do_login):
    """R2 : un run soft-deleted 404 sur toute opération d'écriture (re-DELETE)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = await _make_run(session, project_id, BenchmarkStatus.COMPLETED)
    assert (
        await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    ).status_code == 204
    assert (
        await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    ).status_code == 404


async def test_restore_benchmark(client, session, researcher_user, do_login):
    """R3 : restore → 200 + payload, le run revient dans la liste ; re-restore →
    409 benchmark_not_deleted ; inconnu → 404."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = await _make_run(session, project_id, BenchmarkStatus.COMPLETED)
    await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    r = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/restore")
    assert r.status_code == 200, r.text
    assert r.json()["id"] == str(run.id)
    fresh = (
        await session.execute(select(BenchmarkRun).where(BenchmarkRun.id == run.id))
    ).scalar_one()
    assert fresh.deleted_at is None
    items = (await client.get(f"/api/v1/projects/{project_id}/benchmarks")).json()["items"]
    assert [i["id"] for i in items] == [str(run.id)]
    r = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/restore")
    assert r.status_code == 409
    assert r.json()["detail"] == "benchmark_not_deleted"
    r = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{uuid.uuid4()}/restore")
    assert r.status_code == 404


async def test_restore_benchmark_is_a_single_conditional_update(
    client, session, researcher_user, do_login
):
    """R3 atomicité : UN seul UPDATE conditionnel (WHERE deleted_at IS NOT NULL)."""
    from sqlalchemy import event

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = await _make_run(session, project_id, BenchmarkStatus.COMPLETED)
    await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")

    statements = []

    @event.listens_for(session.bind.sync_engine, "before_cursor_execute")
    def _rec(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    r = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/restore")
    assert r.status_code == 200, r.text

    updates = [
        s for s in statements if "benchmark_runs" in s and s.lstrip().upper().startswith("UPDATE")
    ]
    assert len(updates) == 1, f"restore = un seul UPDATE conditionnel, vu : {updates}"
    assert "deleted_at IS NOT NULL" in updates[0], (
        f"UPDATE non conditionnel — race double-restore R3 : {updates[0]}"
    )


async def test_restore_benchmark_non_lead_403(client, session, researcher_user, do_login):
    """Restore = mêmes droits que la suppression : LEAD seulement."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = await _make_run(session, project_id, BenchmarkStatus.COMPLETED)
    member = await session.get(ProjectMember, (uuid.UUID(project_id), researcher_user.id))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    r = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/restore")
    assert r.status_code == 403


async def test_rerun_deleted_benchmark_404(client, session, researcher_user, do_login):
    """R2 : un run soft-deleted 404 sur les opérations le visant (rerun)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = await _make_run(session, project_id, BenchmarkStatus.COMPLETED)
    await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    r = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/rerun")
    assert r.status_code == 404


async def test_vote_on_deleted_benchmark_404(client, session, researcher_user, do_login):
    """R2 : un run soft-deleted 404 sur toute opération d'écriture le visant —
    y compris les votes (PUT avec un article inconnu = 500 FK avant le garde,
    DELETE = 204 no-op avant le garde)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = await _make_run(session, project_id, BenchmarkStatus.COMPLETED)
    await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    url = f"/api/v1/projects/{project_id}/benchmarks/{run.id}/articles/{uuid.uuid4()}/vote"
    r = await client.put(url, json={"model_name": "Kev-4B"})
    assert r.status_code == 404
    assert r.json()["detail"] == "benchmark run not found"
    assert (await client.delete(url)).status_code == 404


async def test_delete_active_run_409(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = await _make_run(session, project_id, BenchmarkStatus.RUNNING)
    resp = await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    assert resp.status_code == 409


async def test_delete_unknown_404(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    resp = await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{uuid.uuid4()}")
    assert resp.status_code == 404


async def test_delete_non_lead_403(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    run = await _make_run(session, project_id, BenchmarkStatus.FAILED)
    member = await session.get(ProjectMember, (uuid.UUID(project_id), researcher_user.id))
    member.role_in_project = ProjectMemberRole.ANNOTATOR
    await session.commit()
    resp = await client.delete(f"/api/v1/projects/{project_id}/benchmarks/{run.id}")
    assert resp.status_code == 403


# --- POST /projects/{id}/benchmarks/{run_id}/retry-errors ---


async def test_retry_errors_enqueues_task(client, session, researcher_user, do_login, monkeypatch):
    """A completed run with a failed prediction: the retry task is enqueued on that run
    (the predictions are recomputed in place by the task)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    prompt_id, model_name = await _seed_benchmark_prereqs(session, project_id)
    mock_delay = MagicMock(return_value=MagicMock(id="retry-1", state="PENDING"))
    import app.tasks.benchmark as bench_tasks

    monkeypatch.setattr(bench_tasks.retry_benchmark_errors_task, "delay", mock_delay)
    run = await _make_run(
        session, project_id, BenchmarkStatus.COMPLETED, prompt_template_id=uuid.UUID(prompt_id)
    )
    article = (
        await session.execute(select(Article).where(Article.project_id == uuid.UUID(project_id)))
    ).scalar_one()
    session.add(
        BenchmarkPrediction(
            benchmark_run_id=run.id,
            article_id=article.id,
            model_name=model_name,
            decision_json={},
            error="provider_error_404",
        )
    )
    await session.commit()
    resp = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/retry-errors")
    assert resp.status_code == 202
    data = resp.json()
    assert data["run_id"] == str(run.id)
    assert data["errors"] == 1
    mock_delay.assert_called_with(str(run.id))


async def test_retry_errors_no_errors_409(client, session, researcher_user, do_login, monkeypatch):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    await _seed_benchmark_prereqs(session, project_id)
    run = await _make_run(session, project_id, BenchmarkStatus.COMPLETED)
    resp = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/retry-errors")
    assert resp.status_code == 409


async def test_retry_errors_active_run_409(client, session, researcher_user, do_login, monkeypatch):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _create_project(client)
    await _seed_benchmark_prereqs(session, project_id)
    run = await _make_run(session, project_id, BenchmarkStatus.RUNNING)
    resp = await client.post(f"/api/v1/projects/{project_id}/benchmarks/{run.id}/retry-errors")
    assert resp.status_code == 409
