"""Watchdog : auto-resume borné des jobs FAILED (spec 2026-12-18 §2) — 100% offline.

Propriétés vérifiées (spec §3) : classes d'erreurs transitoires vs exclues,
gardes (grâce, fraîcheur ≤ 48 h + âge connu, job actif, projet gelé, search
legacy, template supprimé),
plafond (n==4 → e-mail UNE fois + marqueur JSONB, n==5 → silencieux, chaîne
rechargée par un COMPLETED), contrat resume du trigger (champs copiés,
``inference_task.delay`` après commit), verrou anti-chevauchement des ticks,
entrée beat ``crontab(minute="*/10")`` et clés i18n 4 locales.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from celery.schedules import crontab
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.celery_app import _INTERRUPTED, celery_app
from app.db.models import (
    InferenceJob,
    InferenceJobStatus,
    LanguageCode,
    Project,
    ProjectStatus,
    PromptTemplate,
    User,
    UserRole,
)
from app.searches import ensure_default_search
from app.tasks import inference as tinf

MODEL_BUSY_ERROR = "model busy: abandoned after 2880 attempts (waiting_model)"


def _factory(engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def _today() -> str:
    return datetime.now(UTC).strftime("%y%m%d")


async def _context(session, *, project_status=ProjectStatus.FROZEN, with_user=True):
    """project + search par défaut + prompt (+ lanceur) — le socle du watchdog."""
    project = Project(title="Passerelle P", status=project_status)
    session.add(project)
    await session.commit()
    search = await ensure_default_search(session, project)
    prompt = PromptTemplate(
        project_id=project.id,
        version_number="v1.0",
        system_prompt="SYS",
        user_prompt_schema="Article Text:\n{methods_text}",
    )
    session.add(prompt)
    await session.commit()
    user = None
    if with_user:
        user = User(
            email="lead@lab.fr",
            hashed_password="not-used",
            role=UserRole.RESEARCHER,
            language_preference=LanguageCode.FR,
            data_consent_given=True,
            can_create_projects=True,
        )
        session.add(user)
        await session.commit()
    return project, search, prompt, user


def _job(
    project_id,
    search_id,
    prompt_id,
    *,
    created_at,
    completed_at=None,
    error="HTTP 504",
    status=InferenceJobStatus.FAILED,
    name=None,
    resume_after=None,
    created_by=None,
    definition_hash=None,
    options=None,
    model_used="Kev-4B",
    prefilter_model=None,
    result_json=None,
):
    return InferenceJob(
        project_id=project_id,
        search_id=search_id,
        prompt_template_id=prompt_id,
        model_used=model_used,
        prefilter_model=prefilter_model,
        name=name,
        definition_hash=definition_hash,
        options=options,
        resume_after=resume_after,
        status=status,
        error=error,
        created_by=created_by,
        created_at=created_at,
        completed_at=completed_at,
        result_json=result_json,
    )


async def _seed_failed_chain(
    session,
    ctx,
    *,
    n=1,
    error="HTTP 504",
    completed_ago=timedelta(minutes=10),
    names=None,
    **last_fields,
):
    """n jobs FAILED consécutifs avec `error` (du plus ancien au plus récent) ;
    retourne le dernier. ``completed_ago=None`` → ``completed_at`` NULL (legacy)."""
    project, search, prompt, _user = ctx
    now = datetime.now(UTC)
    last = None
    for i in range(n):
        is_last = i == n - 1
        created = now - timedelta(hours=n - i)
        name = names[i] if names else None
        if is_last:
            completed = now - completed_ago if completed_ago is not None else None
            fields = dict(last_fields)
        else:
            completed = created + timedelta(minutes=1)
            fields = {}
        job = _job(
            project.id,
            search.id if search is not None else None,
            prompt.id if prompt is not None else None,
            created_at=created,
            completed_at=completed,
            error=error,
            name=name,
            **fields,
        )
        session.add(job)
        if is_last:
            last = job
    await session.commit()
    return last


async def _jobs(engine):
    async with _factory(engine)() as s:
        return (await s.execute(select(InferenceJob))).scalars().all()


def _record_delay(monkeypatch):
    delayed: list[str] = []
    monkeypatch.setattr(tinf.inference_task, "delay", lambda jid: delayed.append(jid))
    return delayed


def _mock_mailer(monkeypatch, mock_mailer):
    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)


# --- resume : contrat trigger-resume (réplique) --------------------------------


@pytest.mark.parametrize("resume_after_set", [False, True])
async def test_watchdog_resumes_transient_failed(
    engine, session, fake_redis, monkeypatch, resume_after_set
):
    """FAILED « HTTP 504 » (grâce écoulée, n=1) → nouveau job PENDING avec les
    champs exacts copiés du dernier + ``inference_task.delay(new_job_id)``.
    Nom = plus petit rang libre de la search (1 et 3 pris → 2)."""
    ctx = await _context(session)
    project, search, prompt, user = ctx
    today = _today()
    now = datetime.now(UTC)
    old = _job(
        project.id,
        search.id,
        prompt.id,
        status=InferenceJobStatus.COMPLETED,
        error=None,
        created_at=now - timedelta(hours=3),
        completed_at=now - timedelta(hours=2),
        name=f"{today}-1",
    )
    session.add(old)
    await session.commit()
    seeded_resume_after = now - timedelta(minutes=90)
    last = await _seed_failed_chain(
        session,
        ctx,
        names=[f"{today}-3"],
        created_by=user.id,
        resume_after=seeded_resume_after if resume_after_set else None,
        definition_hash="b" * 32,
        options={"validate": True},
        prefilter_model="MiniLM",
    )
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 1
    jobs = await _jobs(engine)
    new = [j for j in jobs if j.id not in (old.id, last.id)]
    assert len(new) == 1
    j = new[0]
    assert j.status == InferenceJobStatus.PENDING
    assert j.project_id == project.id
    assert j.search_id == search.id
    assert j.prompt_template_id == prompt.id
    assert j.name == f"{today}-2"  # plus petit rang libre (1 et 3 pris)
    assert j.definition_hash == "b" * 32
    assert j.options == {"validate": True}
    assert j.model_used == "Kev-4B"
    assert j.prefilter_model == "MiniLM"
    assert j.created_by == user.id
    async with _factory(engine)() as s:
        last_reloaded = await s.get(InferenceJob, last.id)
        expected = last_reloaded.resume_after if resume_after_set else last_reloaded.created_at
        assert expected is not None
        assert j.resume_after == expected
    assert delayed == [str(j.id)]


@pytest.mark.parametrize("error", [_INTERRUPTED, MODEL_BUSY_ERROR])
async def test_watchdog_resumes_interrupted_and_model_busy(
    engine, session, fake_redis, monkeypatch, error
):
    """« Interrupted by a server restart… » et « model busy: abandoned… » sont
    de classe transitoire → resume."""
    ctx = await _context(session)
    await _seed_failed_chain(session, ctx, error=error)
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 1 and len(delayed) == 1


# --- classes exclues ------------------------------------------------------------


@pytest.mark.parametrize("error", ["cancelled", "HTTP 400", "HTTP 429", "invalid_response"])
async def test_watchdog_no_resume_for_excluded_errors(
    engine, session, fake_redis, monkeypatch, error
):
    """« cancelled » (volontaire), 4xx déterministes (400, 429 hors classe),
    erreur inconnue (bogue programme) → aucun resume."""
    ctx = await _context(session)
    await _seed_failed_chain(session, ctx, error=error)
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0 and out["alerted"] == 0
    assert len(await _jobs(engine)) == 1
    assert delayed == []


# --- gardes ----------------------------------------------------------------------


@pytest.mark.parametrize("active_status", [InferenceJobStatus.PENDING, InferenceJobStatus.RUNNING])
async def test_watchdog_no_resume_while_job_active(
    engine, session, fake_redis, monkeypatch, active_status
):
    """Un job PENDING/RUNNING dans le projet (« une analyse à la fois ») → skip."""
    ctx = await _context(session)
    project, search, prompt, _user = ctx
    now = datetime.now(UTC)
    active = _job(
        project.id,
        search.id,
        prompt.id,
        status=active_status,
        error=None,
        created_at=now - timedelta(hours=2),
    )
    session.add(active)
    await session.commit()
    await _seed_failed_chain(session, ctx)  # plus récent → dernier du groupe
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0
    assert len(await _jobs(engine)) == 2
    assert delayed == []


async def test_watchdog_skips_within_grace(engine, session, fake_redis, monkeypatch):
    """Échec il y a < 5 min → pas de resume à ce tick (anti-thrash)."""
    ctx = await _context(session)
    await _seed_failed_chain(session, ctx, completed_ago=timedelta(minutes=2))
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0
    assert len(await _jobs(engine)) == 1
    assert delayed == []


async def test_watchdog_resumes_just_after_grace(engine, session, fake_redis, monkeypatch):
    """``completed_at`` = now - 6 min : grâce (5 min) passée → resume. (Adapté de
    « no_grace_when_completed_at_null » : depuis la fenêtre de fraîcheur, NULL =
    âge inconnu → skip, cf. ``test_watchdog_skips_unknown_age_job``.)"""
    ctx = await _context(session)
    await _seed_failed_chain(session, ctx, completed_ago=timedelta(minutes=6))
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 1 and len(delayed) == 1


async def test_watchdog_no_resume_project_not_frozen(engine, session, fake_redis, monkeypatch):
    """Projet DRAFT (corpus non gelé, comme le trigger) → skip."""
    ctx = await _context(session, project_status=ProjectStatus.DRAFT)
    await _seed_failed_chain(session, ctx)
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0
    assert delayed == []


async def test_watchdog_no_resume_legacy_without_search(engine, session, fake_redis, monkeypatch):
    """Job legacy sans search (``search_id`` NULL) → skip, pas de crash."""
    ctx = await _context(session)
    project, _search, prompt, _user = ctx
    now = datetime.now(UTC)
    session.add(
        _job(
            project.id,
            None,
            prompt.id,
            created_at=now - timedelta(hours=1),
            completed_at=now - timedelta(minutes=10),
        )
    )
    await session.commit()
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0
    assert len(await _jobs(engine)) == 1
    assert delayed == []


async def test_watchdog_no_resume_template_deleted(engine, session, fake_redis, monkeypatch):
    """Template du dernier job supprimé → skip + log, pas de crash."""
    ctx = await _context(session)
    _project, _search, prompt, _user = ctx
    await _seed_failed_chain(session, ctx)
    prompt_id = prompt.id
    # suppression brute : la FK bloquerait un DELETE ORM (SQLite pragma OFF)
    ac_engine = engine.execution_options(isolation_level="AUTOCOMMIT")
    async with ac_engine.connect() as c:
        await c.execute(text("PRAGMA foreign_keys=OFF"))
        r = await c.execute(
            text("DELETE FROM prompt_templates WHERE id = :i"), {"i": prompt_id.hex}
        )
        assert r.rowcount == 1
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0
    assert len(await _jobs(engine)) == 1
    assert delayed == []


# --- fenêtre de fraîcheur (âge max d'un candidat) — spec 2026-12-18-lock-heartbeat §2 ---


async def test_watchdog_skips_stale_failed_job(engine, session, fake_redis, monkeypatch, caplog):
    """FAILED transitoire vieux de 49 h (analyse abandonnée — cas SABV du 1er
    décembre) : skip « stale », jamais resume, aucun job recréé."""
    ctx = await _context(session)
    await _seed_failed_chain(session, ctx, completed_ago=timedelta(hours=49))
    delayed = _record_delay(monkeypatch)
    with caplog.at_level("INFO", logger="app.tasks.inference"):
        out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0 and out["skipped"] == 1
    assert len(await _jobs(engine)) == 1  # aucun job recréé
    assert delayed == []
    assert any("stale" in r.getMessage() for r in caplog.records)


async def test_watchdog_skips_unknown_age_job(engine, session, fake_redis, monkeypatch, caplog):
    """``completed_at`` NULL (legacy) : âge inconnu → pas vérifiable frais → skip
    (CHANGEMENT : NULL était éligible avant la fenêtre de fraîcheur)."""
    ctx = await _context(session)
    await _seed_failed_chain(session, ctx, completed_ago=None)
    delayed = _record_delay(monkeypatch)
    with caplog.at_level("INFO", logger="app.tasks.inference"):
        out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0 and out["skipped"] == 1
    assert len(await _jobs(engine)) == 1
    assert delayed == []
    assert any("age unknown" in r.getMessage() for r in caplog.records)


async def test_watchdog_resumes_fresh_failed_job(engine, session, fake_redis, monkeypatch):
    """Cas nominal avec âge explicite : échec il y a 10 min (grâce passée, < 48 h)
    → resume."""
    ctx = await _context(session)
    await _seed_failed_chain(session, ctx, completed_ago=timedelta(minutes=10))
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 1 and len(delayed) == 1
    assert len(await _jobs(engine)) == 2


@pytest.mark.parametrize(
    "ago,resumed",
    [
        (timedelta(hours=48) - timedelta(minutes=1), 1),  # ≤ 48 h → éligible
        (timedelta(hours=48) + timedelta(minutes=1), 0),  # > 48 h → stale
    ],
)
async def test_watchdog_stale_boundary_48h(engine, session, fake_redis, monkeypatch, ago, resumed):
    """Frontière 48 h : 48 h - 1 min resume, 48 h + 1 min skip."""
    ctx = await _context(session)
    await _seed_failed_chain(session, ctx, completed_ago=ago)
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == resumed
    assert len(delayed) == resumed


# --- plafond : e-mail UNE fois, puis silence -------------------------------------


async def test_watchdog_cap_four_emails_once_and_marks(
    engine, session, fake_redis, mock_mailer, monkeypatch
):
    """n == 4 FAILED transitoires consécutifs → PAS de resume + e-mail au lanceur
    UNE fois (marqueur ``result_json.watchdog_alerted`` fusionné) ; tick suivant :
    déjà marqué → pas de second e-mail."""
    ctx = await _context(session)
    project, _search, _prompt, user = ctx
    _mock_mailer(monkeypatch, mock_mailer)
    today = _today()
    last = await _seed_failed_chain(
        session,
        ctx,
        n=4,
        names=[f"{today}-{i}" for i in range(1, 5)],
        created_by=user.id,
        result_json={"processed": 10},
    )
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0 and out["alerted"] == 1
    assert delayed == []
    jobs = await _jobs(engine)
    assert len(jobs) == 4  # aucun nouveau job
    async with _factory(engine)() as s:
        marked = await s.get(InferenceJob, last.id)
        # merge JSONB : la clé existante est préservée
        assert marked.result_json == {"processed": 10, "watchdog_alerted": True}
    assert len(mock_mailer.sent) == 1
    mail = mock_mailer.sent[0]
    assert mail["to"] == "lead@lab.fr"
    assert project.title in mail["subject"]
    assert "relances" in mail["subject"]  # langue du lanceur (fr) utilisée
    assert f"{today}-4" in mail["body"]  # nom du dernier run
    assert f"/projects/{project.id}/articles" in mail["body"]
    # second tick (verrou expiré) : chaîne toujours à n=4, déjà marqué → silence
    fake_redis.store.clear()
    out2 = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out2["resumed"] == 0 and out2["alerted"] == 0
    assert len(mock_mailer.sent) == 1


async def test_watchdog_cap_five_is_silent(engine, session, fake_redis, mock_mailer, monkeypatch):
    """n == 5 → rien (silencieux) : pas de resume, pas de second e-mail."""
    ctx = await _context(session)
    _project, _search, _prompt, user = ctx
    _mock_mailer(monkeypatch, mock_mailer)
    await _seed_failed_chain(session, ctx, n=5, created_by=user.id)
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0 and out["alerted"] == 0
    assert len(await _jobs(engine)) == 5
    assert mock_mailer.sent == []
    assert delayed == []


async def test_watchdog_chain_reloads_after_completed(engine, session, fake_redis, monkeypatch):
    """Après un COMPLETED, la chaîne se recharge : 4 échecs, COMPLETED, 1 échec
    frais → n=1 → resume (pas d'e-mail plafond)."""
    ctx = await _context(session)
    project, search, prompt, _user = ctx
    now = datetime.now(UTC)
    for hours in (6, 5, 4, 3):
        created = now - timedelta(hours=hours)
        session.add(
            _job(
                project.id,
                search.id,
                prompt.id,
                created_at=created,
                completed_at=created + timedelta(minutes=1),
            )
        )
    session.add(
        _job(
            project.id,
            search.id,
            prompt.id,
            status=InferenceJobStatus.COMPLETED,
            error=None,
            created_at=now - timedelta(hours=2),
            completed_at=now - timedelta(hours=2) + timedelta(minutes=5),
        )
    )
    session.add(
        _job(
            project.id,
            search.id,
            prompt.id,
            created_at=now - timedelta(hours=1),
            completed_at=now - timedelta(minutes=10),
        )
    )
    await session.commit()
    delayed = _record_delay(monkeypatch)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 1 and out["alerted"] == 0
    assert len(delayed) == 1
    assert len(await _jobs(engine)) == 7


# --- best-effort e-mail + verrou de tick ------------------------------------------


async def test_watchdog_email_failure_does_not_crash(engine, session, fake_redis, monkeypatch):
    """SMTP en panne → la tâche ne crashe pas (best-effort, comme les exports)."""

    class BoomMailer:
        async def send(self, *_args, **_kwargs):
            raise RuntimeError("smtp down")

    ctx = await _context(session)
    _project, _search, _prompt, user = ctx

    async def fake_mailer(_session):
        return BoomMailer()

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    await _seed_failed_chain(session, ctx, n=4, created_by=user.id)
    out = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out["resumed"] == 0 and out["alerted"] == 1
    assert len(await _jobs(engine)) == 4


async def test_watchdog_lock_prevents_double_resume(engine, session, fake_redis, monkeypatch):
    """Verrou SETNX : deux ticks chevauchés ne double-resument pas."""
    ctx = await _context(session)
    await _seed_failed_chain(session, ctx)
    delayed = _record_delay(monkeypatch)
    out1 = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out1["resumed"] == 1
    out2 = await tinf._run_watchdog(session_factory=_factory(engine), redis=fake_redis)
    assert out2["skipped"] == "lock_held"
    assert len(delayed) == 1
    assert len(await _jobs(engine)) == 2  # 1 seedé + 1 repris (pas de double)


# --- beat + i18n --------------------------------------------------------------------


def test_watchdog_beat_entry_every_10_minutes():
    """L'entrée beat existe, en crontab horloge murale toutes les 10 min, et la
    tâche est bien enregistrée sous ce nom."""
    entry = celery_app.conf.beat_schedule["inference_watchdog"]
    assert entry["task"] == "diggypaper.inference_watchdog"
    assert isinstance(entry["schedule"], crontab)
    assert entry["schedule"]._orig_minute == "*/10"
    assert "diggypaper.inference_watchdog" in celery_app.tasks


def test_watchdog_cap_keys_in_all_locales():
    """2 clés e-mail × 4 locales ; sujet avec {project}, corps prêt avec
    {project}/{run}/{link} (contrat d'envoi)."""
    m = json.loads((Path(__file__).parent.parent / "app" / "i18n" / "messages.json").read_text())
    for lang in ("fr", "en", "de", "es"):
        subject = m[lang]["inference_watchdog_cap_subject"]
        body = m[lang]["inference_watchdog_cap_body"]
        assert "{project}" in subject
        for param in ("{project}", "{run}", "{link}"):
            assert param in body
