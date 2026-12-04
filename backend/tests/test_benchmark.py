"""Tests for the benchmark task (app/tasks/benchmark.py) — 100% offline."""

import asyncio

import pytest
from conftest import LEGACY_FIELDS
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    Article,
    BenchmarkPrediction,
    BenchmarkRun,
    BenchmarkStatus,
    GoldArticle,
    ModelRegistry,
    Project,
    PromptTemplate,
)
from app.inference import OpenAICompatibleService
from app.searches import ensure_default_search
from app.tasks.benchmark import _run_benchmark


class FakeInference(OpenAICompatibleService):
    """Mocked inference: returns a fixed prediction."""

    def __init__(self, prediction: dict):
        self._prediction = prediction
        self.calls = 0

    async def infer(self, model, system_prompt, user_prompt) -> dict:
        self.calls += 1
        return dict(self._prediction)


def _gt(use_ai=True, sex="BOTH_SEXES", conf=0.9, quotes=("mice were randomized",)):
    return {
        "use_ai_behavior": use_ai,
        "animal_sex": sex,
        "confidence_score": conf,
        "evidence_quotes": list(quotes),
        "reasoning_summary": "ok",
    }


async def _seed(session: AsyncSession, project, prompt, model, gold_gt):
    article = Article(project_id=project.id, pmid="111", title="A", methods_text="Methods text.")
    session.add(article)
    await session.commit()
    session.add(
        GoldArticle(project_id=project.id, article_id=article.id, ground_truth_json=gold_gt)
    )
    await session.commit()


async def test_run_benchmark_completes(engine, session, fake_redis):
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
    await session.commit()
    model = ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b")
    session.add(model)
    await session.commit()
    gt = _gt()
    await _seed(session, project, prompt, model, gt)
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={"use_gold": True},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = FakeInference(gt)
    result = await _run_benchmark(
        str(run.id), session_factory=factory, inference=fake, redis=fake_redis
    )

    assert result["models"] == 1
    assert result["articles"] == 1
    assert result["results"][0]["model_name"] == "Kev-4B"
    assert result["results"][0]["f1_score"] == 1.0
    assert fake.calls == 1
    # run moved to COMPLETED
    await session.refresh(run)
    assert run.status == BenchmarkStatus.COMPLETED


async def test_benchmark_waits_on_locked_local_model(engine, session, fake_redis):
    """A local model already locked (by another job, e.g. an inference) → the
    benchmark raises ModelBusy (requeued) instead of contending on the model."""
    from app.inference import model_lock_key
    from app.tasks import benchmark as bench

    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    prompt = PromptTemplate(project_id=project.id, version_number="v1.0", system_prompt="SYS")
    session.add(prompt)
    await session.commit()
    session.add(ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b"))
    await session.commit()
    await _seed(session, project, prompt, None, _gt())
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()

    key = model_lock_key("OLLAMA", "kef/kev-4b")
    await fake_redis.set(key, "other-worker-token", nx=True, ex=300)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    with pytest.raises(bench.ModelBusy):
        await _run_benchmark(str(run.id), session_factory=factory, redis=fake_redis)

    # The requeued run must stay PENDING: a RUNNING status would hit the
    # redelivery guard forever and the run would never execute (audit sécu
    # 2026-11-10, finding 1 — RUNNING was flipped before the lock acquisition).
    await session.refresh(run)
    assert run.status == BenchmarkStatus.PENDING


async def test_benchmark_lock_redis_error_fails_run_cleanly(engine, session, fake_redis):
    """Audit nit 3: Redis in error at acquisition → the run fails with the clean
    sentinel RuntimeError('model_lock_unavailable'), same as the inference task
    (no raw redis error in the failure log, no silent retry storm)."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    class DownRedis(type(fake_redis)):
        async def set(self, key, value, nx=False, ex=None):
            raise RedisConnectionError("Error 111 connecting to redis:6379")

    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    prompt = PromptTemplate(project_id=project.id, version_number="v1.0", system_prompt="SYS")
    session.add(prompt)
    await session.commit()
    session.add(ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b"))
    await session.commit()
    await _seed(session, project, prompt, None, _gt())
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    with pytest.raises(RuntimeError, match="model_lock_unavailable"):
        await _run_benchmark(str(run.id), session_factory=factory, redis=DownRedis())
    await session.refresh(run)
    assert run.status == BenchmarkStatus.FAILED


async def test_benchmark_busy_retries_exhausted_fails_run(engine, session, monkeypatch):
    """Wrapper: ModelBusy with retries exhausted → run marked FAILED (same guard as
    inference_task). Without it the run stays PENDING forever — Celery gives up
    requeuing and nothing else touches the status (caveman-review 2026-11-10)."""
    from celery.exceptions import MaxRetriesExceededError

    from app.tasks import benchmark as bench
    from app.tasks.benchmark import benchmark_task

    async def _busy(*args, **kwargs):
        raise bench.ModelBusy("bench:lock:OLLAMA:x")

    monkeypatch.setattr(bench, "_run_benchmark", _busy)
    monkeypatch.setattr(
        bench,
        "_session_factory_override",
        async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False),
    )
    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    prompt = PromptTemplate(project_id=project.id, version_number="v1.0", system_prompt="SYS")
    session.add(prompt)
    await session.commit()
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    task = benchmark_task._get_current_object()

    def _invoke():
        task.push_request(retries=bench._MODEL_BUSY_MAX_RETRIES, called_directly=False)
        try:
            benchmark_task(str(run.id))
        finally:
            task.pop_request()

    # asyncio.run (in the wrapper) is impossible from a running event loop
    with pytest.raises(MaxRetriesExceededError):
        await asyncio.to_thread(_invoke)
    await session.refresh(run)
    assert run.status == BenchmarkStatus.FAILED


@pytest.mark.parametrize(("raw", "stored"), [("high", None), ("0.9", 0.9), (85, None)])
async def test_run_benchmark_non_numeric_confidence_completes(
    engine, session, raw, stored, fake_redis
):
    """textual / out-of-[0, 1] confidence_score: the run finishes, Float column = None / float."""
    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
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
    await _seed(session, project, prompt, model, _gt())
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={"use_gold": True},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await _run_benchmark(
        str(run.id),
        session_factory=factory,
        inference=FakeInference(_gt(conf=raw)),
        redis=fake_redis,
    )
    await session.refresh(run)
    assert run.status == BenchmarkStatus.COMPLETED
    pred = (await session.execute(select(BenchmarkPrediction))).scalars().one()
    assert pred.confidence_score == stored


async def test_run_benchmark_no_gold_raises(engine, session, fake_redis):
    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt = PromptTemplate(project_id=project.id, version_number="v1.0", system_prompt="SYS")
    session.add(prompt)
    await session.commit()
    model = ModelRegistry(name="Kev-4B", model_identifier="x")
    session.add(model)
    await session.commit()
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={"use_gold": True},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    with pytest.raises(LookupError):
        await _run_benchmark(
            str(run.id),
            session_factory=factory,
            inference=FakeInference(_gt()),
            redis=fake_redis,
        )


async def test_run_benchmark_inference_failure_marks_failed(
    engine, session, monkeypatch, fake_redis
):
    """make_inference_service fails → run FAILED (not stuck in RUNNING)."""
    import app.tasks.benchmark as bench

    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt = PromptTemplate(project_id=project.id, version_number="v1.0", system_prompt="SYS")
    session.add(prompt)
    await session.commit()
    model = ModelRegistry(name="Kev-4B", model_identifier="x")
    session.add(model)
    await session.commit()
    await _seed(session, project, prompt, model, _gt())
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={"use_gold": True},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _fail_inference(db, http=None):
        raise RuntimeError("LLM config missing")

    monkeypatch.setattr(bench, "make_inference_service", _fail_inference)
    with pytest.raises(RuntimeError):
        await _run_benchmark(str(run.id), session_factory=factory, redis=fake_redis)
    await session.refresh(run)
    assert run.status == BenchmarkStatus.FAILED


async def test_run_benchmark_deactivated_model_fails_before_lock(engine, session, fake_redis):
    """Model deactivated between trigger and launch: PENDING run FAILED (revocation)
    — no lock, zero article, no model call."""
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
    await session.commit()
    model = ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b")
    session.add(model)
    await session.commit()
    await _seed(session, project, prompt, model, _gt())
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    model.is_active = False  # revocation between trigger and launch
    await session.commit()

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = FakeInference(_gt())
    with pytest.raises(LookupError):
        await _run_benchmark(str(run.id), session_factory=factory, inference=fake, redis=fake_redis)
    await session.refresh(run)
    assert run.status == BenchmarkStatus.FAILED
    assert fake.calls == 0
    assert fake_redis.set_calls == []
    assert (await session.execute(select(BenchmarkPrediction))).scalar_one_or_none() is None


class RecordingInference(FakeInference):
    """Remembers the system prompts received (variants, gold examples)."""

    def __init__(self, prediction: dict):
        super().__init__(prediction)
        self.systems: list[str] = []

    async def infer(self, model, system_prompt, user_prompt) -> dict:
        self.systems.append(system_prompt)
        return await super().infer(model, system_prompt, user_prompt)


async def test_benchmark_provider_error_recorded_not_fatal(engine, session, fake_redis):
    """Provider error echoed in the content (HTTP 200): the run completes and the
    prediction stores the error, not the error JSON as a decision."""
    from app.inference import InferenceError

    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt = PromptTemplate(
        project_id=project.id,
        version_number="v1.0",
        system_prompt="SYS",
        user_prompt_schema="Text: {methods_text}",
    )
    session.add(prompt)
    await session.commit()
    model = ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b")
    session.add(model)
    await session.commit()
    good = Article(project_id=project.id, pmid="1", title="G", methods_text="GOOD")
    bad = Article(project_id=project.id, pmid="2", title="B", methods_text="BADMARKER")
    session.add_all([good, bad])
    await session.commit()
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    class Flaky(OpenAICompatibleService):
        def __init__(self) -> None:
            pass

        async def infer(self, model, system_prompt, user_prompt):
            if "BADMARKER" in user_prompt:
                raise InferenceError("provider_error_404")
            return _gt()

    await _run_benchmark(str(run.id), session_factory=factory, inference=Flaky(), redis=fake_redis)
    await session.refresh(run)
    assert run.status == BenchmarkStatus.COMPLETED
    row = (
        await session.execute(
            select(BenchmarkPrediction).where(
                BenchmarkPrediction.benchmark_run_id == run.id,
                BenchmarkPrediction.article_id == bad.id,
            )
        )
    ).scalar_one()
    assert row.error == "provider_error_404"
    assert not row.decision_json
    # the error count is exposed in the variant's results
    from app.db.models import BenchmarkResult

    (res,) = (await session.execute(select(BenchmarkResult))).scalars().all()
    assert res.details["errors"] == 1


async def test_benchmark_retry_errors(engine, session, fake_redis):
    """Retry of the failed predictions only: the error is recomputed in place, the
    run stays COMPLETED and the results (error count) are recomputed."""
    from app.inference import InferenceError
    from app.tasks.benchmark import _retry_benchmark_errors

    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt = PromptTemplate(
        project_id=project.id,
        version_number="v1.0",
        system_prompt="SYS",
        user_prompt_schema="Text: {methods_text}",
    )
    session.add(prompt)
    await session.commit()
    model = ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b")
    session.add(model)
    await session.commit()
    good = Article(project_id=project.id, pmid="1", title="G", methods_text="GOOD")
    bad = Article(project_id=project.id, pmid="2", title="B", methods_text="BADMARKER")
    session.add_all([good, bad])
    await session.commit()
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    class Flaky(OpenAICompatibleService):
        def __init__(self) -> None:
            pass

        async def infer(self, model, system_prompt, user_prompt):
            if "BADMARKER" in user_prompt:
                raise InferenceError("provider_error_404")
            return _gt()

    await _run_benchmark(str(run.id), session_factory=factory, inference=Flaky(), redis=fake_redis)

    fixed = FakeInference(_gt())
    out = await _retry_benchmark_errors(str(run.id), session_factory=factory, inference=fixed)
    assert out == {"retried": 1, "still_failing": 0}
    assert fixed.calls == 1  # only the failed prediction was re-run
    await session.refresh(run)
    assert run.status == BenchmarkStatus.COMPLETED
    row = (
        await session.execute(
            select(BenchmarkPrediction).where(
                BenchmarkPrediction.benchmark_run_id == run.id,
                BenchmarkPrediction.article_id == bad.id,
            )
        )
    ).scalar_one()
    assert row.error is None
    assert row.decision_json
    from app.db.models import BenchmarkResult

    (res,) = (await session.execute(select(BenchmarkResult))).scalars().all()
    assert res.details["errors"] == 0


async def test_benchmark_retry_errors_persistent_failure(engine, session, fake_redis):
    """The provider keeps failing: the prediction keeps the new error code, the run
    stays COMPLETED, the error count stays >= 1."""
    from app.inference import InferenceError
    from app.tasks.benchmark import _retry_benchmark_errors

    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt = PromptTemplate(
        project_id=project.id,
        version_number="v1.0",
        system_prompt="SYS",
        user_prompt_schema="Text: {methods_text}",
    )
    session.add(prompt)
    await session.commit()
    model = ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b")
    session.add(model)
    await session.commit()
    bad = Article(project_id=project.id, pmid="1", title="B", methods_text="BADMARKER")
    session.add(bad)
    await session.commit()
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    class AlwaysBroken(OpenAICompatibleService):
        def __init__(self) -> None:
            pass

        async def infer(self, model, system_prompt, user_prompt):
            raise InferenceError("provider_error_FAILED_PRECONDITION")

    await _run_benchmark(
        str(run.id), session_factory=factory, inference=AlwaysBroken(), redis=fake_redis
    )
    out = await _retry_benchmark_errors(
        str(run.id), session_factory=factory, inference=AlwaysBroken()
    )
    assert out == {"retried": 1, "still_failing": 1}
    await session.refresh(run)
    assert run.status == BenchmarkStatus.COMPLETED
    row = (
        await session.execute(
            select(BenchmarkPrediction).where(BenchmarkPrediction.benchmark_run_id == run.id)
        )
    ).scalar_one()
    assert row.error == "provider_error_FAILED_PRECONDITION"
    assert not row.decision_json
    from app.db.models import BenchmarkResult

    (res,) = (await session.execute(select(BenchmarkResult))).scalars().all()
    assert res.details["errors"] == 1


async def _project_with_articles(session, n=4, fields=None):
    project = Project(title="P", created_by=None, fields=fields)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt = PromptTemplate(
        project_id=project.id, version_number="v1.0", system_prompt="AUTO", user_prompt_schema=None
    )
    session.add_all([prompt, ModelRegistry(name="Kev-4B", model_identifier="x")])
    arts = [
        Article(project_id=project.id, pmid=str(i), title=f"A{i}", abstract=f"abstract {i}")
        for i in range(n)
    ]
    session.add_all(arts)
    await session.commit()
    return project, prompt, arts


async def test_benchmark_variants_store_predictions_and_agreement(engine, session, fake_redis):
    project, prompt, arts = await _project_with_articles(session, 3, fields=LEGACY_FIELDS)
    run = BenchmarkRun(
        project_id=project.id,
        models_tested=["Kev-4B"],
        variants=[
            {"name": "strict", "system_prompt": "Be strict."},
            {"name": "libre", "system_prompt": "Be free."},
        ],
        options={},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = RecordingInference(_gt())
    res = await _run_benchmark(
        str(run.id), session_factory=factory, inference=fake, redis=fake_redis
    )
    assert res["variants"] == 2 and fake.calls == 6  # 3 articles × 2 variantes
    systems = fake.systems
    assert any("Be strict." in s for s in systems) and any("Be free." in s for s in systems)
    # each variant's question is wrapped in the project's field schema (structured)
    assert all("use_ai_behavior" in s and "confidence_score" in s for s in systems)
    rows = (await session.execute(select(BenchmarkPrediction))).scalars().all()
    assert len(rows) == 6 and {r.variant for r in rows} == {"strict", "libre"}
    out = {(r["variant"]): r for r in res["results"]}
    assert (
        set(out) == {"strict", "libre"} and out["strict"]["f1_score"] is None
    )  # no gold requested
    # agreement between variants measured without a reference
    from app.db.models import BenchmarkResult

    results = (await session.execute(select(BenchmarkResult))).scalars().all()
    assert all(r.details["agreement"] == 1.0 for r in results)


async def test_benchmark_gold_examples_in_prompt_and_excluded_from_scoring(
    engine, session, fake_redis
):
    project, prompt, arts = await _project_with_articles(session, 4)
    for a in arts:  # les 4 articles sont au gold ; 2 serviront d'exemples (hors validation)
        session.add(GoldArticle(project_id=project.id, article_id=a.id, ground_truth_json=_gt()))
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={"use_gold": True, "gold_examples": 2},
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = RecordingInference(_gt())
    res = await _run_benchmark(
        str(run.id), session_factory=factory, inference=fake, redis=fake_redis
    )
    assert all("verified answers" in s for s in fake.systems)  # exemples dans le prompt
    from app.db.models import BenchmarkResult

    (r,) = (await session.execute(select(BenchmarkResult))).scalars().all()
    assert r.n_scored == 2 and res["results"][0]["f1_score"] == 1.0  # 4 gold − 2 exemples


def test_benchmark_imports_without_resource(monkeypatch):
    """The Unix ``resource`` module is absent on Windows: the task must still import
    and return ``None`` for the RAM."""
    import importlib
    import sys

    import app.tasks.benchmark as benchmark

    # ``None`` in sys.modules makes ``import resource`` raise ImportError.
    monkeypatch.setitem(sys.modules, "resource", None)
    try:
        importlib.reload(benchmark)
        assert benchmark.resource is None
        assert benchmark._peak_ram_mb() is None
    finally:
        monkeypatch.undo()
        importlib.reload(benchmark)  # restaure le comportement natif de la plateforme


async def test_benchmark_uses_structured_schema(engine, session, fake_redis):
    """2026-11-03: the benchmark wraps each variant's question in the project's
    field schema (structured JSON, like the complete analysis) instead of a bare
    free-form prompt — so the responses have a constant, comparable format."""
    project, prompt, arts = await _project_with_articles(session, 1, fields=LEGACY_FIELDS)
    prompt.system_prompt = "Describe the forced swim test protocol"
    await session.commit()
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["Kev-4B"],
        options={},  # no gold
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake = RecordingInference(_gt())
    await _run_benchmark(str(run.id), session_factory=factory, inference=fake, redis=fake_redis)
    (system,) = fake.systems
    # the variant's question is embedded
    assert "Describe the forced swim test protocol" in system
    # the project's field schema is enforced (structured JSON, not free text)
    assert "use_ai_behavior" in system
    assert "animal_sex" in system
    assert "confidence_score" in system
    assert "evidence_quotes" in system
    assert "Return ONLY a valid JSON object" in system


async def test_benchmark_waits_on_locked_openai_api_key(engine, session, fake_redis):
    """OPENAI_API (spec 2026-12-01-parallelisme-par-lead): a key already locked by
    another job (e.g. an inference) → the benchmark raises ModelBusy (requeued),
    the run stays PENDING — the same key is never tapped in parallel."""
    import hashlib

    from app.tasks import benchmark as bench

    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    prompt = PromptTemplate(project_id=project.id, version_number="v1.0", system_prompt="SYS")
    session.add(prompt)
    await session.commit()
    session.add(
        ModelRegistry(
            name="GPT",
            backend_type="OPENAI_API",
            model_identifier="https://api.x/v1#gpt-4o",
            api_key_hash=hashlib.sha256(b"sk-a").hexdigest(),
        )
    )
    await session.commit()
    await _seed(session, project, prompt, None, _gt())
    run = BenchmarkRun(
        project_id=project.id,
        prompt_template_id=prompt.id,
        models_tested=["GPT"],
        status=BenchmarkStatus.PENDING,
    )
    session.add(run)
    await session.commit()

    await fake_redis.set(
        f"inference:lock:OPENAI_API:key:{hashlib.sha256(b'sk-a').hexdigest()}",
        "other-worker-token",
        nx=True,
        ex=300,
    )

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    with pytest.raises(bench.ModelBusy):
        await _run_benchmark(str(run.id), session_factory=factory, redis=fake_redis)

    await session.refresh(run)
    assert run.status == BenchmarkStatus.PENDING
