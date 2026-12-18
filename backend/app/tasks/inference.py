"""Mass inference task (MODULE 4, lot 5).

Same execution pattern as ``benchmark_task`` / ``import_pubmed_task`` (C1/C2):
sync Celery wrapper → dedicated thread → ``asyncio.run`` of the async core; engine
per run (or ``session_factory`` injected in tests).

The inference runs the validated prompt on **every article** of the corpus (FROZEN),
stores the result in ``article_predictions``, and applies the **automatic
triage** according to the confidence score (spec MODULE 4):

- ``confidence_score > 0.85`` → ``AUTO_ACCEPTED``
- ``confidence_score < 0.15`` → ``AUTO_REJECTED``
- else (or missing score) → ``NEEDS_HUMAN_REVIEW``

On completion, the job goes ``COMPLETED`` (statistics in ``result_json``) and a
notification is sent (best-effort email via ``notify_job_complete``).

Traceability (spec 2026-10-29): after the warm-up, ``job.model_info`` freezes a snapshot of
the models (main + prefilter: identifier, version/digest); each prediction carries
``model_identifier`` / ``model_version`` of the model that produced it (best-effort,
never blocking).
"""

import asyncio
import contextlib
import logging
import os
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from redis.asyncio import Redis as _Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import metrics
from app.article_text import fill_prompt
from app.celery_app import _INTERRUPTED, celery_app
from app.core.config import get_settings
from app.db.base import DATABASE_URL as _IMPORT_TIME_DATABASE_URL
from app.db.base import make_engine
from app.db.models import (
    Article,
    ArticlePrediction,
    GoldArticle,
    InferenceJob,
    InferenceJobStatus,
    ModelRegistry,
    PredictionStatus,
    Project,
    ProjectStatus,
    PromptTemplate,
    Search,
    User,
)
from app.emails import Mailer
from app.gold_examples import examples_block, pick_examples
from app.i18n import t
from app.inference import (
    InferenceError,
    OpenAICompatibleService,
    get_inference_timeout,
    infer_with,
    make_inference_service,
    model_lock_identifier,
    model_lock_key,
    model_snapshot,
    warmup,
)
from app.schema import coerce_prediction, project_fields
from app.searches import ScopedProject, get_search, gold_condition, in_search, lot_condition
from app.settings.service import get_setting
from app.tasks.notify import notify_job_complete

#: SMTP keys read from the DB for ``Mailer.from_settings`` (DB > env).
_SMTP_SETTING_KEYS = (
    "smtp_host",
    "smtp_port",
    "smtp_user",
    "smtp_password",
    "smtp_from_email",
    "use_tls",
)

logger = logging.getLogger(__name__)

#: Test hook: injected session_factory for the real thread+asyncio.run path.
_session_factory_override: async_sessionmaker[AsyncSession] | None = None

#: Triage bounds (spec MODULE 4).
_AUTO_ACCEPT_THRESHOLD = 0.85
_AUTO_REJECT_THRESHOLD = 0.15

#: Per-model lock (local backends): requeue 30 s; wait horizon = 24 h (aligned with
#: the Celery ``visibility_timeout``, a CPU job lasts hours). Lock TTL short and
#: fixed: renewed periodically (every 30 s, independently of the model calls) and
#: before each model call — worker crash → the lock expires in ≤ TTL (90 s = 3 ×
#: the renewal interval: two consecutive misses tolerated, a single one not).
_MODEL_BUSY_RETRY_SECONDS = 30
_MODEL_BUSY_MAX_RETRIES = 24 * 3600 // _MODEL_BUSY_RETRY_SECONDS
_MODEL_BUSY_TTL_GRACE_SECONDS = 300
_MODEL_LOCK_TTL_SECONDS = 90
_MODEL_LOCK_RENEW_SECONDS = 30


class ModelBusy(Exception):
    """Local model already used by another job (Redis lock) → requeue the job."""


def _make_session_factory():
    import os

    url = os.environ.get("DATABASE_URL", _IMPORT_TIME_DATABASE_URL)
    engine = make_engine(url)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


REJECTED = PredictionStatus.AUTO_REJECTED


def _triage(confidence_score, policy=None) -> PredictionStatus:
    """Automatic triage according to the confidence score (spec MODULE 4).

    - ``> accept`` → ``AUTO_ACCEPTED`` (default 0.85)
    - ``< reject`` → ``AUTO_REJECTED`` (default 0.15)
    - else (bounds included, missing or non-numeric score) → ``NEEDS_HUMAN_REVIEW``

    ``policy`` = the project's normalized ``triage_policy`` (spec
    2026-11-09-triage-seuils-fonds-champs R1): ``{"accept": v|None, "reject":
    v|None}`` — ``None`` value = family disabled; ``policy=None`` = defaults.
    Inequalities stay strict (0.85 exact → needs review).
    """
    p = policy if isinstance(policy, dict) else {}
    accept = p.get("accept", _AUTO_ACCEPT_THRESHOLD)
    reject = p.get("reject", _AUTO_REJECT_THRESHOLD)
    confidence_score = metrics.confidence(confidence_score)
    if confidence_score is None:
        return PredictionStatus.NEEDS_HUMAN_REVIEW
    if accept is not None and confidence_score > accept:
        return PredictionStatus.AUTO_ACCEPTED
    if reject is not None and confidence_score < reject:
        return PredictionStatus.AUTO_REJECTED
    return PredictionStatus.NEEDS_HUMAN_REVIEW


def _field_confidences(prediction: dict | None) -> dict[str, float] | None:
    """Per-field confidences from the model response (spec 2026-11-09-triage-seuils
    §2): floats clamped to [0, 1]; absent or invalid fields dropped; empty → None."""
    fc = (prediction or {}).get("field_confidence")
    if not isinstance(fc, dict):
        return None
    out = {}
    for k, v in fc.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        out[str(k)] = min(1.0, max(0.0, float(v)))
    return out or None


@celery_app.task(name="diggypaper.inference", bind=True)
def inference_task(self, inference_job_id: str) -> dict:
    """Sync Celery wrapper: runs the async core in a dedicated thread (C1/C2).

    ``ModelBusy`` (local model locked by another job): requeue after
    ``_MODEL_BUSY_RETRY_SECONDS`` s, up to ``_MODEL_BUSY_MAX_RETRIES``; beyond that,
    the job goes FAILED and the exception is re-raised.
    """
    result: dict = {}
    error: BaseException | None = None

    def _run() -> None:
        nonlocal result, error
        try:
            result = asyncio.run(_run_inference(inference_job_id))
        except BaseException as exc:  # propagated to the main thread
            error = exc

    thread = threading.Thread(target=_run, name="inference")
    thread.start()
    thread.join()
    if error is not None:
        if isinstance(error, ModelBusy):
            if self.request.retries >= _MODEL_BUSY_MAX_RETRIES:
                asyncio.run(_mark_model_busy_failed(inference_job_id))
            raise self.retry(
                countdown=_MODEL_BUSY_RETRY_SECONDS, max_retries=_MODEL_BUSY_MAX_RETRIES
            )
        raise error
    return result


async def _run_inference(
    inference_job_id: str,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    http: httpx.AsyncClient | None = None,
    inference: OpenAICompatibleService | None = None,
    redis: _Redis | None = None,
) -> dict:
    """Async core of the mass inference.

    - ``session_factory`` injectable (tests); else engine per run (C2).
    - ``inference`` injectable (tests); else ``make_inference_service``.
    - ``redis`` injectable (tests); else on-demand client for the per-model lock.
    - Per-model lock (local backends: main + prefilter, sorted keys, all-or-nothing):
      if a model is busy → ``ModelBusy`` (job PENDING, phase ``waiting_model``),
      requeue to the wrapper. The locks are renewed before each model call
      (``heartbeat``) and periodically every 30 s (``_periodic_renew``): a worker
      killed mid-call leaves the lock alive for at most ``_MODEL_LOCK_TTL_SECONDS``.
    - Any other exception before the end of the job (Redis acquisition included)
      → FAILED.
    - Sequential per article (CPU-friendly, spec).
    - Returns the key statistics (``processed``, ``auto_accepted``, ``auto_rejected``,
      ``needs_review``, ``duration_seconds``).
    """
    if session_factory is None:
        session_factory = _session_factory_override
    if session_factory is not None:
        factory, engine = session_factory, None
    else:
        engine, factory = _make_session_factory()
    client = http if http is not None else None
    locks: list[tuple[str, str]] = []  # (key, token) of the per-model locks acquired
    redis_client = redis
    own_redis = False
    try:
        try:
            job_uuid = uuid.UUID(inference_job_id)
        except (TypeError, ValueError) as exc:
            raise LookupError(f"invalid inference job id: {inference_job_id}") from exc

        async with factory() as session:
            job = await session.get(InferenceJob, job_uuid)
            if job is None:
                raise LookupError(f"inference job not found: {inference_job_id}")
            if job.status in (
                InferenceJobStatus.FAILED,
                InferenceJobStatus.COMPLETED,
                InferenceJobStatus.RUNNING,
                InferenceJobStatus.PAUSED,
            ):
                # Redelivery: job already closed, paused (resume re-queues it), or
                # already in flight in another process (a worker restart first goes
                # RUNNING → FAILED).
                return {}
            try:
                registry = {
                    m.name: m
                    for m in (
                        await session.execute(
                            select(ModelRegistry).where(
                                ModelRegistry.name.in_(
                                    [n for n in (job.model_used, job.prefilter_model) if n]
                                ),
                                ModelRegistry.is_active.is_(True),
                            )
                        )
                    ).scalars()
                }
                names = [n for n in (job.model_used, job.prefilter_model) if n]
                if any(n not in registry for n in names):
                    # model deleted or deactivated in the meantime: revocation —
                    # the job does not launch (running jobs finish: no per-article re-check)
                    raise LookupError(
                        f"model not usable (deleted or deactivated): "
                        f"{', '.join(n for n in names if n not in registry)}"
                    )
                # Per-model lock (local backends) / per-key lock (OPENAI_API,
                # spec 2026-12-01-parallelisme-par-lead): one stream per local
                # model, one stream per API key — the same key is never tapped
                # in parallel while distinct keys (distinct leads) stay
                # parallel. All-or-nothing: one refused lock → the ones already
                # taken are released (finally) and the job waits. The
                # acquisition is before RUNNING: a waiting job stays PENDING in
                # the database (the "one job per project" guard is kept).
                keys: list[str] = []
                for name in (job.model_used, job.prefilter_model):
                    m = registry.get(name) if name else None
                    if m is None:
                        continue
                    assert m.backend_type is not None  # server_default OLLAMA
                    key = model_lock_key(m.backend_type, model_lock_identifier(m))
                    if key not in keys:  # same model or same key on both sides: a single key
                        keys.append(key)
                ttl = 0
                if keys:
                    if redis_client is None:
                        from redis import asyncio as redis_asyncio

                        redis_client = redis_asyncio.from_url(
                            os.environ.get("REDIS_URL", "redis://localhost:6379/0")
                        )
                        own_redis = True
                    ttl = _MODEL_LOCK_TTL_SECONDS
                # fixed order: no livelock between jobs with inverted main/prefilter roles
                assert redis_client is not None  # créé ci-dessus si keys non vide
                for key in sorted(keys):
                    token = uuid.uuid4().hex
                    try:
                        acquired = await redis_client.set(key, token, nx=True, ex=ttl)
                    except RedisError as exc:
                        # internal host:port and the lock identifier (key hash):
                        # log only, never in job.error
                        logger.warning(
                            "inference: lock %s indisponible (Redis) : %s",
                            ":".join(key.split(":")[:3]),
                            exc,
                        )
                        raise RuntimeError("model_lock_unavailable") from exc
                    if not acquired:
                        job.result_json = {"phase": "waiting_model"}
                        await session.commit()
                        raise ModelBusy(key)
                    locks.append((key, token))
                job.status = InferenceJobStatus.RUNNING
                await session.commit()

                async def heartbeat() -> None:
                    await _renew_locks(redis_client, locks, ttl)

                if inference is None:
                    inference = await make_inference_service(session, http=client)
                renew_task = asyncio.create_task(
                    _periodic_renew(heartbeat, _MODEL_LOCK_RENEW_SECONDS)
                )
                try:
                    stats = await _do_inference(session, job, inference, heartbeat)
                finally:
                    # finally interne : annuler le renouvellement AVANT le finally
                    # externe qui libère les verrous (et avant les except → FAILED)
                    renew_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await renew_task
            except ModelBusy:
                raise
            except Exception as exc:
                await _record_failure(session, job, exc)
                raise
            if stats.get("cancelled"):
                return stats  # stopped by the user: no "finished" e-mail

            # Results indexing (spec 2026-11-09-sous-analyse-criteres R4):
            # automatic on completion, same pattern as the corpus
            # (vectorize_task.delay). Best-effort: a failure here must never
            # break the finished job.
            s_kind = None
            if job.search_id is not None:
                s_kind = await session.scalar(select(Search.kind).where(Search.id == job.search_id))
                if s_kind != "blind":
                    # A blind lot's results would be an oracle on the masked
                    # answers (same guard as the read paths).
                    from app.tasks.vectorize import vectorize_task

                    try:
                        vectorize_task.delay(str(job.project_id), search_id=str(job.search_id))
                    except Exception:
                        logger.warning(
                            "inference: results indexing trigger failed (project=%s search=%s)",
                            job.project_id,
                            job.search_id,
                        )

            # E-mail notification (best-effort, never breaks the job).
            mailer = await _make_mailer(session)
            if s_kind == "blind":
                # The answer distribution is an oracle on the masked answers —
                # the e-mail keeps only the operational counters (same guard
                # as the read paths).
                mail_stats = {
                    "processed": stats.get("processed"),
                    "duration_seconds": stats.get("duration_seconds"),
                }
            else:
                mail_stats = stats
            await notify_job_complete(
                str(job.project_id),
                "inference",
                mail_stats,
                session_factory=factory,
                mailer=mailer,
            )
            # Corpus watch (spec 2026-11-07): if this job was launched by a watch,
            # evaluate the matches + alert the lead (best-effort, never breaks the job).
            await _watch_hook(session, job, mailer)
            await _start_scheduled(session, job.project_id)
            return stats
    finally:
        for key, token in locks:
            await _release_lock(redis_client, key, token)
        if own_redis:
            try:
                assert redis_client is not None  # propre client (own_redis)
                await redis_client.aclose()
            except Exception:  # noqa: BLE001 - closing the client must not break the job
                pass
        if engine is not None:
            await engine.dispose()


async def _periodic_renew(heartbeat, interval: float) -> None:
    """Appelle ``heartbeat`` toutes les ``interval`` secondes, indépendamment
    des appels modèle (crash worker → les verrous expirent en ≤ TTL, au lieu du
    TTL complet laissé vivant par le worker tué).

    Les erreurs de heartbeat sont best-effort : warning + tick suivant. Le job
    continue même sans verrou : la sérialisation par clé d'API est un
    garde-fou de rate-limit, pas une contrainte de correction (les 429 sont déjà
    gérés par le retry).
    """
    while True:
        await asyncio.sleep(interval)  # pas de renew immédiat : l'acquisition vient de le faire
        try:
            await heartbeat()
        except Exception:  # noqa: BLE001 - best-effort : le job continue sans verrou
            logger.warning("inference: periodic lock renewal failed (the job continues)")


async def _lock_ttl(session: AsyncSession) -> int:
    """Lock TTL = ``inference_timeout`` (same parser as make_inference_service,
    default 120 s) + anti-leak margin: worker crash → the lock will expire at the TTL."""
    return int(await get_inference_timeout(session)) + _MODEL_BUSY_TTL_GRACE_SECONDS


#: Atomic renew of a model lock: EXPIRE only if the value is still our token,
#: so a lock reclaimed by another worker between the check and the set can never
#: be extended (the GET-then-EXPIRE version was non-atomic).
_RENEW_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""


async def _renew_locks(redis_client, locks: list[tuple[str, str]], ttl: int) -> None:
    """Renews the TTL of each held lock atomically (value == our token → EXPIRE,
    same TTL as at acquisition). Best-effort like the release: different token or
    Redis in error → warning, the job continues."""
    for key, token in locks:
        try:
            renewed = await redis_client.eval(_RENEW_SCRIPT, 1, key, token, ttl)
            if not renewed:
                logger.warning("inference: lock %s lost (different token), not renewed", key)
        except Exception:  # noqa: BLE001
            logger.warning("inference: renewing lock %s failed", key)


async def _release_lock(redis_client, key: str, token: str) -> None:
    """Lock release: DEL only if the current value is our token
    (owner check); called in finally (success, failure, cancellation).

    A failure (Redis unreachable) is logged, not re-raised: the TTL will expire the lock.
    """
    try:
        current = await redis_client.get(key)
        if isinstance(current, bytes):
            current = current.decode()
        if current == token:
            await redis_client.delete(key)
    except Exception:  # noqa: BLE001
        logger.warning("inference: releasing lock %s failed (the TTL will expire)", key)


async def _mark_model_busy_failed(inference_job_id: str) -> None:
    """Retries exhausted: job FAILED (same pattern as ``_record_failure``)."""
    factory = _session_factory_override
    engine = None
    if factory is None:
        engine, factory = _make_session_factory()
    try:
        try:
            job_uuid = uuid.UUID(inference_job_id)
        except (TypeError, ValueError):
            return
        async with factory() as session:
            job = await session.get(InferenceJob, job_uuid)
            if job is None:
                return
            job.status = InferenceJobStatus.FAILED
            job.error = (
                f"model busy: abandoned after {_MODEL_BUSY_MAX_RETRIES} attempts (waiting_model)"
            )
            job.completed_at = datetime.now(UTC)
            await session.commit()
    except Exception:  # noqa: BLE001
        logger.exception("inference: marking FAILED (model busy, retries exhausted) failed")
    finally:
        if engine is not None:
            await engine.dispose()


async def _start_scheduled(session: AsyncSession, project_id) -> None:
    """Starts the next scheduled analysis, if one is ready (best-effort)."""
    from app.scheduler import start_ready

    try:
        project = await session.get(Project, project_id)
        if project is not None:
            await start_ready(session, project)
    except Exception:  # noqa: BLE001 - must not fail the analysis that just finished
        logger.exception("scheduler: starting the scheduled analysis failed")


async def _watch_hook(session: AsyncSession, job: InferenceJob, mailer) -> None:
    """Corpus watch: if this job was launched by a watch, evaluate the matches on the
    new articles and alert the lead (best-effort — a failure never breaks the job)."""
    try:
        from app.core.config import get_settings
        from app.tasks.watch import evaluate_watch_matches

        await evaluate_watch_matches(
            session, job, mailer=mailer, app_base_url=get_settings().app_base_url
        )
    except Exception:  # noqa: BLE001 - must not fail the analysis that just finished
        logger.exception("watch: post-inference hook failed (job %s)", job.id)


async def _do_inference(
    session: AsyncSession,
    job: InferenceJob,
    inference: OpenAICompatibleService,
    heartbeat=None,
) -> dict:
    """Inference body: for each article, inference + triage + persistence.

    ``heartbeat`` (async, optional): renews the per-model locks; called just before
    each model call (warm-ups and ``predict``)."""
    prompt = await session.get(PromptTemplate, job.prompt_template_id)
    if prompt is None:
        raise LookupError(f"prompt template not found: {job.prompt_template_id}")

    base_project = await session.get(Project, job.project_id)
    if base_project is None:
        raise LookupError(f"project not found: {job.project_id}")
    search = await get_search(session, base_project, job.search_id)
    # question, items and text parts: those of the search (the project for the rest)
    project = ScopedProject(base_project, search)
    triage_policy = base_project.triage_policy  # R2: applies to these predictions only
    fields = project_fields(project)

    articles = (
        (
            await session.execute(
                select(Article)
                .where(lot_condition(search))
                .order_by(Article.created_at, Article.id)
            )
        )
        .scalars()
        .all()
    )

    # Gold: examples added to the prompt ("educate" the model) and/or validation of the results.
    opts = job.options or {}
    gold_all: dict = {}
    example_ids: list = []
    shots = ""
    if opts.get("gold_examples") or opts.get("validate"):
        gold_all = {
            g.article_id: g.ground_truth_json
            for g in (
                await session.execute(
                    select(GoldArticle).where(await gold_condition(session, base_project, search))
                )
            ).scalars()
            if g.article_id
        }
    if opts.get("gold_examples") and gold_all:
        lot = {a.id for a in articles}
        outside = {i: g for i, g in gold_all.items() if i not in lot}
        k = int(opts["gold_examples"])
        example_ids = pick_examples(outside if len(outside) >= k else gold_all, k, seed=1)
        ex = {
            a.id: a
            for a in (
                await session.execute(select(Article).where(Article.id.in_(example_ids)))
            ).scalars()
        }
        shots = examples_block(
            ex, gold_all, example_ids, project_fields(project), project.text_sections
        )

    # Resume: articles already predicted (same prompt) since the interrupted job's date.
    done_status: dict = {}
    if job.resume_after is not None:
        # No `article_id IN (...)`: a corpus of 62 085 articles exceeds asyncpg's 32 767 bind
        # parameters and the whole resume failed. Filter on the lot client-side instead.
        lot_ids = {a.id for a in articles}
        rows = await session.execute(
            select(ArticlePrediction.article_id, ArticlePrediction.status).where(
                ArticlePrediction.prompt_template_id == prompt.id,
                in_search(ArticlePrediction.search_id, search),
                ArticlePrediction.created_at >= job.resume_after,
            )
        )
        done_status = {aid: st for aid, st in rows.all() if aid in lot_ids}

    start = time.monotonic()
    auto_accepted = 0
    auto_rejected = 0
    needs_review = 0
    processed = 0
    invalid = 0

    def counts() -> dict:
        return {
            "auto_accepted": auto_accepted,
            "auto_rejected": auto_rejected,
            "needs_review": needs_review,
        }

    # Registry models: stage 1 (small fast model, optional) and main model.
    names = [n for n in (job.model_used, job.prefilter_model) if n]
    registry = {
        m.name: m
        for m in (
            await session.execute(
                select(ModelRegistry).where(
                    ModelRegistry.name.in_(names), ModelRegistry.is_active.is_(True)
                )
            )
        )
        .scalars()
        .all()
    }
    pre = registry.get(job.prefilter_model) if job.prefilter_model else None
    main = registry.get(job.model_used)
    prefiltered = 0
    # Cold start: the first call of a local model loads the weights in
    # Ollama (several minutes on CPU) — absorb it in the timeout budget
    # rather than making the first article pay for it.
    for m, name in ((pre, job.prefilter_model), (main, job.model_used)):
        if m is not None and m.backend_type == "OPENAI_API":
            continue  # remote backend: no local loading
        ident = m.model_identifier if m is not None else (name or "")
        if ident:
            if heartbeat:
                await heartbeat()
            await warmup(inference, ident, m)
    # Traceability: model snapshot (Ollama digest read once; best-effort).
    job.model_info = {
        "main": await model_snapshot(main, inference, job.model_used),
        "prefilter": (
            await model_snapshot(pre, inference, job.prefilter_model)
            if job.prefilter_model
            else None
        ),
    }
    # Visible right away (0 / N): the first call may download the model's weights.
    await _progress(session, job, 0, len(articles), 0, counts())

    async def predict(model, article, *, light: bool, meta: dict) -> dict:
        """Model call; ``light`` = stage 1 (title + abstract only); ``meta``
        receives ``served_model`` (version returned by the server)."""
        kinds = ["abstract"] if light else project.text_sections
        user_prompt = fill_prompt(prompt.user_prompt_schema, article, kinds)
        system = prompt.system_prompt or ""
        if shots and not light:
            system = (system + "\n\n" + shots).strip()
        if heartbeat:
            await heartbeat()
        out = await infer_with(
            model, inference, system, user_prompt, name=job.model_used, meta=meta
        )
        if not isinstance(out, dict):
            raise InferenceError("invalid_json")  # valid JSON but not an object
        return out

    def note_served(stage: str, meta: dict) -> None:
        """Non-Ollama backend: the stage's first served version fills the job's
        snapshot, even if that stage does not produce the prediction (a prefilter that
        never rejects)."""
        assert job.model_info is not None  # assigné au démarrage du run (snapshot)
        snap = job.model_info[stage] or {}
        version = meta.get("served_model")
        if version and not snap.get("version") and snap.get("backend") not in (None, "OLLAMA"):
            # new dict (no in-place mutation): otherwise SQLAlchemy does not see the change
            job.model_info = {**job.model_info, stage: {**snap, "version": version}}

    async def cancelled() -> bool:
        # Stop or pause requested from the UI (POST …/inference/cancel → FAILED,
        # …/jobs/{id}/pause → PAUSED, spec 2026-12-08-pause-reprise-jobs R2): the
        # job ends at the next article boundary (the article in flight finishes).
        status = (
            await session.execute(select(InferenceJob.status).where(InferenceJob.id == job.id))
        ).scalar_one_or_none()
        # Ends the read transaction: otherwise it stays "idle in transaction" during the
        # model call (blocks a migration's ALTER TABLE). Nothing pending here (each article
        # ends with a commit) and expire_on_commit=False keeps the loaded objects usable.
        await session.commit()
        return status in (InferenceJobStatus.FAILED, InferenceJobStatus.PAUSED)

    for article in articles:
        if await cancelled():
            return {"cancelled": True, "processed": processed, **counts()}
        if article.id in done_status:  # already done before the interruption: count it, skip it
            st = done_status[article.id]
            auto_accepted += st == PredictionStatus.AUTO_ACCEPTED
            auto_rejected += st == REJECTED
            needs_review += st == PredictionStatus.NEEDS_HUMAN_REVIEW
            processed += 1
            continue
        model_name = job.model_used
        stage = "main"  # stage producing the prediction (traceability)
        prediction = None
        try:
            if pre is not None:
                # Stage 1: title + abstract; a clean rejection discards the article without stage 2.
                try:
                    meta = {}
                    p1 = await predict(pre, article, light=True, meta=meta)
                    note_served("prefilter", meta)
                except InferenceError as exc:
                    code = str(exc)
                    if code != "invalid_json" and not code.startswith("provider_error_"):
                        raise
                    p1 = None  # stage 1 unreadable: the article goes to stage 2
                if (
                    p1 is not None
                    and _triage(p1.get("confidence_score"), triage_policy) == REJECTED
                ):
                    prediction, model_name, stage = p1, pre.name, "prefilter"
                    prefiltered += 1
            if prediction is None:
                meta = {}
                prediction = await predict(main, article, light=False, meta=meta)
                note_served("main", meta)
        except InferenceError as exc:
            # Small models: a non-JSON output must not kill the whole job;
            # timeout / connection / HTTP remain fatal.
            code = str(exc)
            # provider_error_* (upstream error echoed in the content, HTTP 200)
            # is per-article, like invalid_json.
            if code != "invalid_json" and not code.startswith("provider_error_"):
                raise
            invalid += 1
            # Persist the failure per-article (badge in the UI) instead of a silent
            # skip; decision_json carries the error code, not a usable prediction.
            session.add(
                ArticlePrediction(
                    article_id=article.id,
                    search_id=search.id,
                    inference_job_id=job.id,
                    prompt_template_id=prompt.id,
                    model_used=model_name,
                    status=PredictionStatus.ERROR,
                    decision_json={"error": code},
                )
            )
            await _progress(session, job, processed, len(articles), invalid, counts())
            continue
        # Normalisation de la sortie modèle (jamais sur les réponses humaines, R3).
        prediction = coerce_prediction(fields, prediction)
        assert prediction is not None  # entrée dict (predict) → sortie dict
        confidence = metrics.confidence(prediction.get("confidence_score"))
        status = _triage(confidence, triage_policy)
        if status == PredictionStatus.AUTO_ACCEPTED:
            auto_accepted += 1
        elif status == PredictionStatus.AUTO_REJECTED:
            auto_rejected += 1
        else:
            needs_review += 1
        processed += 1
        assert job.model_info is not None  # assigné au démarrage du run (snapshot)
        snap = job.model_info[stage] or {}
        if snap.get("backend") in (None, "OLLAMA"):
            version = snap.get("version")
        else:  # local /v1 or OPENAI_API: version = model returned by the server
            version = meta.get("served_model")
        session.add(
            ArticlePrediction(
                article_id=article.id,
                search_id=search.id,
                inference_job_id=job.id,
                prompt_template_id=prompt.id,
                model_used=model_name,
                model_identifier=snap.get("identifier"),
                model_version=version,
                decision_json=prediction,
                confidence_score=confidence,
                evidence_quotes=prediction.get("evidence_quotes"),
                field_confidences=_field_confidences(prediction),
                status=status,
            )
        )
        await _progress(session, job, processed, len(articles), invalid, counts())

    duration = time.monotonic() - start
    validation = None
    if opts.get("validate") and gold_all:
        in_lot = {a.id for a in articles}
        latest = {  # latest prediction of each batch article in this search
            r.article_id: r.decision_json or {}
            for r in (
                await session.execute(
                    select(ArticlePrediction)
                    .where(
                        in_search(ArticlePrediction.search_id, search),
                        ArticlePrediction.article_id.in_(in_lot),
                        # not the predictions of an earlier run (article with invalid output here)
                        ArticlePrediction.created_at >= (job.resume_after or job.created_at),
                        # ERROR predictions (invalid output) carry no usable decision:
                        # exclude them from scoring, fall back to the previous run's row.
                        ArticlePrediction.status != PredictionStatus.ERROR,
                    )
                    .order_by(ArticlePrediction.created_at.nulls_first(), ArticlePrediction.id)
                )
            ).scalars()
        }
        gold = {i: g for i, g in gold_all.items() if i in in_lot}
        scored = metrics.score(project_fields(project), latest, gold, exclude=set(example_ids))
        target, metric, value = metrics.primary_value(scored, project_fields(project))
        validation = {**scored, "primary": {"item": target, "metric": metric, "value": value}}
    stats = {
        "processed": processed,
        "auto_accepted": auto_accepted,
        "auto_rejected": auto_rejected,
        "needs_review": needs_review,
        "invalid_json": invalid,
        "prefiltered": prefiltered,
        "duration_seconds": round(duration, 2),
    }
    if example_ids:
        stats["gold_examples"] = len(example_ids)
    if validation is not None:
        stats["validation"] = validation
    job.status = InferenceJobStatus.COMPLETED
    job.result_json = stats
    job.completed_at = datetime.now(UTC)
    # m10: finished inference marks the project COMPLETED (reserved for MODULE 4).
    base_project.status = ProjectStatus.COMPLETED
    await session.commit()
    return stats


async def _progress(
    session: AsyncSession, job: InferenceJob, done: int, total: int, invalid: int, counts: dict
) -> None:
    """Progress readable via GET /inference while RUNNING (+ commit per article)."""
    job.result_json = {
        "phase": "running",
        "done": done + invalid,
        "total": total,
        "invalid_json": invalid,
        **counts,
    }
    await session.commit()


async def _make_mailer(session: AsyncSession) -> Mailer | None:
    """Mailer from the settings (DB > env); ``None`` if the config is invalid/absent.

    Best-effort: a config failure does not break the job (the notification is
    simply skipped).
    """
    try:
        db_settings = {key: await get_setting(session, key) for key in _SMTP_SETTING_KEYS}
        return Mailer.from_settings(get_settings(), db_settings)
    except Exception:
        logger.warning("inference: invalid SMTP config, e-mail notification skipped")
        return None


async def _record_failure(session: AsyncSession, job: InferenceJob, exc: Exception) -> None:
    """Failure: job FAILED (best effort)."""
    logger.error("inference failed (job %s): %s", job.id, _sanitize(exc))
    try:
        await session.rollback()
        job.status = InferenceJobStatus.FAILED
        job.error = _sanitize(exc)
        job.completed_at = datetime.now(UTC)
        await session.commit()
    except Exception:
        logger.exception("failed to record inference failure")


def _sanitize(exc: BaseException) -> str:
    """Short message (no raw traceback, no URL or secret)."""
    return str(exc)[:500] or type(exc).__name__


# --- Watchdog : auto-resume borné des jobs FAILED (spec 2026-12-18 §2) -----------

#: Classes d'erreurs transitoires auto-resumées par le watchdog (une panne
#: passerelle ne doit pas tuer un job de plusieurs semaines). Exclues :
#: « cancelled » (volontaire), les autres 4xx (déterministes), 429 (limitation
#: prolongée = décision humaine), toute autre erreur (bogue programme → humain).
_TRANSIENT_ERRORS = frozenset(
    {
        "timeout",
        "connection_error",
        "HTTP 500",
        "HTTP 502",
        "HTTP 503",
        "HTTP 504",
        _INTERRUPTED,  # relance serveur (balayage worker_ready)
    }
)

#: Jobs FAILED transitoires CONSÉCUTIFS au-delà desquels le watchdog ne resume
#: plus et email le lanceur une fois par chaîne (« borné » : 3 auto-resumes
#: par salve d'échecs).
WATCHDOG_MAX_CONSECUTIVE_FAILURES = 4
#: Un échec trop récent est sauté (anti-thrash juste après l'échec) ;
#: ``completed_at`` NULL (legacy) → âge inconnu → pas de grâce, mais pas de
#: relance non plus (cf. ``_WATCHDOG_MAX_JOB_AGE``).
_WATCHDOG_GRACE = timedelta(minutes=5)
#: Fraîcheur maximale d'un candidat : FAILED plus vieux (ou d'âge inconnu) =
#: analyse abandonnée, pas un « incident courant » → jamais resume (spec
#: 2026-12-18-lock-heartbeat : le job SABV du 1er décembre, 17 jours).
_WATCHDOG_MAX_JOB_AGE = timedelta(hours=48)
#: Verrou redis anti-chevauchement des ticks (motif SETNX des verrous modèle,
#: TTL court) : deux ticks chevauchés ne doivent pas double-resumer. Non
#: libéré en fin de tick : le TTL (< période du beat) expire de lui-même.
_WATCHDOG_LOCK_KEY = "inference_watchdog"
_WATCHDOG_LOCK_TTL = 300


def _is_transient_error(error: str | None) -> bool:
    """Classe transitoire (watchdog) : correspondance exacte, ou préfixe
    « model busy: abandoned… » (retries épuisés sur le verrou modèle)."""
    if error is None:
        return False
    return error in _TRANSIENT_ERRORS or error.startswith("model busy: abandoned")


async def _watchdog_alert(session: AsyncSession, last: InferenceJob, project: Project) -> None:
    """E-mail plafond au lanceur (best-effort, même mécanisme et forme que les
    e-mails d'export), PUIS marque du dernier job (``result_json.watchdog_alerted``,
    merge JSONB — pas de migration) : un job déjà marqué n'est jamais re-emailé."""
    try:
        user = await session.get(User, last.created_by) if last.created_by else None
        mailer = await _make_mailer(session)
        if user is not None and user.email and mailer is not None:
            lang = user.language_preference or "en"
            link = f"{get_settings().app_base_url.rstrip('/')}/projects/{project.id}/articles"
            params = {"project": project.title, "run": last.name or "", "link": link}
            await mailer.send(
                user.email,
                t(lang, "inference_watchdog_cap_subject", **params),
                t(lang, "inference_watchdog_cap_body", **params),
            )
    except Exception:  # noqa: BLE001 - e-mail best-effort : ne bloque jamais le watchdog
        logger.exception("inference watchdog: cap e-mail failed (job %s)", last.id)
    last.result_json = {**(last.result_json or {}), "watchdog_alerted": True}
    await session.commit()


async def _watchdog_pass(session: AsyncSession) -> dict:
    """Un tick de watchdog : pour chaque couple (projet, search) dont le DERNIER
    job est FAILED avec une erreur de classe transitoire ET frais (``completed_at``
    connu ≤ 48 h), resume (borné) ou email le lanceur au plafond.

    Resume = réplique du contrat trigger-resume (``api/v1/inference.py``) :
    nouveau job PENDING copiant la définition du dernier, transaction unique
    insert + commit, PUIS ``inference_task.delay`` (risque hérité broker-down →
    PENDING orphelin, déjà documenté dans l'endpoint).
    """
    from app.api.v1.inference import _next_run_name  # import paresseux (précédent tasks/export.py)

    out = {"resumed": 0, "alerted": 0, "skipped": 0}
    # Une ligne par RUN (pas par article) : le scan complet reste bon marché et
    # c'est le seul moyen portable d'obtenir « dernier job par groupe »
    # (pas de DISTINCT ON : les tests tournent sur SQLite).
    rows = (
        (
            await session.execute(
                select(InferenceJob).order_by(
                    InferenceJob.created_at.desc(), InferenceJob.id.desc()
                )
            )
        )
        .scalars()
        .all()
    )
    latest: dict[tuple, InferenceJob] = {}
    for job in rows:  # ordre global descendant → le 1er vu par groupe = le dernier
        latest.setdefault((job.project_id, job.search_id), job)
    for last in latest.values():
        if last.status != InferenceJobStatus.FAILED or not _is_transient_error(last.error):
            continue  # état normal ou échec déterministe : pas un candidat
        reason = None
        # 1. Grâce : échec trop récent → skip. 1bis. Fraîcheur : âge inconnu
        #    (completed_at NULL, legacy) ou > 48 h (analyse abandonnée) → skip.
        #    Avant le comptage de chaîne : un job stale n'entame pas la chaîne n.
        if last.completed_at is not None:
            completed = last.completed_at
            if completed.tzinfo is None:  # SQLite rend des datetimes naive
                completed = completed.replace(tzinfo=UTC)
            age = datetime.now(UTC) - completed
            if age < _WATCHDOG_GRACE:
                reason = "grace period"
            elif age > _WATCHDOG_MAX_JOB_AGE:
                reason = "failed more than 48h ago (stale)"
        else:
            reason = "no completion timestamp (age unknown)"
        # 2. « une analyse à la fois » : tout PENDING/RUNNING du projet (même
        #    garde que le trigger/resume)
        if reason is None:
            active = (
                await session.execute(
                    select(InferenceJob.id)
                    .where(
                        InferenceJob.project_id == last.project_id,
                        InferenceJob.status.in_(
                            [InferenceJobStatus.PENDING, InferenceJobStatus.RUNNING]
                        ),
                    )
                    .limit(1)
                )
            ).first()
            if active is not None:
                reason = "analysis already in progress"
        # 3. Corpus gelé (comme le trigger) ; 4. search_id NOT NULL ; 5. template
        project = search = prompt = None
        if reason is None:
            project = await session.get(Project, last.project_id) if last.project_id else None
            if project is None or project.status not in (
                ProjectStatus.FROZEN,
                ProjectStatus.COMPLETED,
            ):
                reason = "project corpus not frozen"
        if reason is None and last.search_id is None:
            reason = "legacy job without search"
        if reason is None:
            search = await session.get(Search, last.search_id)
            if last.prompt_template_id is not None:
                prompt = await session.get(PromptTemplate, last.prompt_template_id)
            if search is None:
                reason = "search not found"
            elif prompt is None:
                reason = "prompt template not found"
        if reason is not None:
            out["skipped"] += 1
            logger.info("inference watchdog: skip job %s (%s)", last.id, reason)
            continue
        # Chaîne de FAILED transitoires CONSÉCUTIFS pour cette search (rechargée
        # par un COMPLETED ou un échec non transitoire), en remontant depuis le
        # dernier job.
        chain = (
            await session.execute(
                select(InferenceJob.status, InferenceJob.error)
                .where(
                    InferenceJob.project_id == last.project_id,
                    in_search(InferenceJob.search_id, search),
                )
                .order_by(InferenceJob.created_at.desc(), InferenceJob.id.desc())
            )
        ).all()
        n = 0
        for status, error in chain:
            if status == InferenceJobStatus.FAILED and _is_transient_error(error):
                n += 1
            else:
                break
        if n > WATCHDOG_MAX_CONSECUTIVE_FAILURES:
            continue  # au-delà du plafond : silencieux (spec §2)
        if n == WATCHDOG_MAX_CONSECUTIVE_FAILURES:
            if (last.result_json or {}).get("watchdog_alerted"):
                out["skipped"] += 1
                logger.info("inference watchdog: skip job %s (plafond, déjà alerté)", last.id)
                continue
            await _watchdog_alert(session, last, project)
            out["alerted"] += 1
            logger.info(
                "inference watchdog: plafond atteint (job %s, chaîne n=%d), lanceur e-mailé",
                last.id,
                n,
            )
            continue
        # n < plafond : resume (réplique du contrat trigger-resume)
        name = await _next_run_name(session, last.project_id, search)
        job = InferenceJob(
            project_id=last.project_id,
            search_id=last.search_id,
            name=name,
            definition_hash=last.definition_hash,
            options=last.options,
            resume_after=last.resume_after or last.created_at,
            prompt_template_id=last.prompt_template_id,
            model_used=last.model_used,
            prefilter_model=last.prefilter_model,
            status=InferenceJobStatus.PENDING,
            created_by=last.created_by,
        )
        session.add(job)
        await session.commit()  # transaction unique : insert + commit, PUIS delay
        inference_task.delay(str(job.id))
        out["resumed"] += 1
        logger.info(
            "inference watchdog: resume job %s -> %s (%s, chaîne n=%d)", last.id, job.id, name, n
        )
    return out


async def _run_watchdog(
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    redis: _Redis | None = None,
) -> dict:
    """Tick du watchdog : verrou redis (SETNX) anti-chevauchement, puis un pass.

    ``session_factory`` / ``redis`` injectables (tests) ; sinon engine par run +
    client à la demande (même motif que ``_run_inference``). Redis en panne →
    tick sauté (fail-closed comme le verrou modèle : sans verrou, deux ticks
    chevauchés pourraient double-resumer).
    """
    session_factory = session_factory or _session_factory_override
    engine = None
    if session_factory is None:
        engine, session_factory = _make_session_factory()
    redis_client = redis
    own_redis = False
    try:
        if redis_client is None:
            from redis import asyncio as redis_asyncio

            redis_client = redis_asyncio.from_url(
                os.environ.get("REDIS_URL", "redis://localhost:6379/0")
            )
            own_redis = True
        try:
            acquired = await redis_client.set(
                _WATCHDOG_LOCK_KEY, "tick", nx=True, ex=_WATCHDOG_LOCK_TTL
            )
        except RedisError as exc:
            # hôte interne : log seul, jamais dans un job.error
            logger.warning("inference watchdog: Redis indisponible, tick ignoré (%s)", exc)
            return {"skipped": "redis_unavailable"}
        if not acquired:
            logger.info("inference watchdog: tick déjà en cours (verrou held)")
            return {"skipped": "lock_held"}
        async with session_factory() as session:
            return await _watchdog_pass(session)
    finally:
        if own_redis:
            try:
                await redis_client.aclose()
            except Exception:  # noqa: BLE001 - fermer le client ne casse pas le tick
                pass
        if engine is not None:
            await engine.dispose()


@celery_app.task(name="diggypaper.inference_watchdog")
def inference_watchdog_task() -> dict:
    """Beat task (toutes les 10 min, spec 2026-12-18 §2) : auto-resume borné des
    jobs FAILED sur erreurs transitoires + e-mail plafond au lanceur."""
    result = asyncio.run(_run_watchdog())
    logger.info("inference watchdog: %s", result)
    return result
