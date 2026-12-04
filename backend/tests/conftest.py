"""Shared fixtures: in-memory async SQLite engine + session + API client."""

import os
from collections.abc import AsyncIterator
from pathlib import Path

# Settings reads "./.env" relative to the CWD: run from the repo root, pytest
# would load the production .env (real secrets, IMPORT_MAX_ARTICLES, …) and
# fail ~12 tests. Move into backend/ — the CWD documented in the README.
os.chdir(Path(__file__).resolve().parents[1])

# F5: test secrets BEFORE any app import (create_app() fails fast on the
# default dev values). JWT_SECRET ≥ 32 bytes (HS256).
os.environ["JWT_SECRET"] = "test-secret-0123456789abcdef-0123456789abcdef"
os.environ["ANON_SALT"] = "test-anon-salt"
# AES-256 master key (Module 7): 64 hex chars = 32 bytes.
os.environ["ENCRYPTION_KEY"] = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
# Celery in eager mode (inline execution, no Redis broker) — batch 4A.
os.environ["CELERY_EAGER"] = "true"
os.environ["COOKIE_SECURE"] = "false"  # HTTP test client; app default: true

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.ratelimit import reset as _reset_ratelimit
from app.db.base import Base
from app.db.models import Project, Search, User, UserRole

# The historical MODULE 5 schema. Used ONLY as explicit test fixture data for
# projects that define this question — never a runtime default (see
# app.schema.project_fields: fields NULL = no question fields, not a fallback).
LEGACY_FIELDS = [
    {"key": "use_ai_behavior", "label": "Uses AI behavior analysis", "type": "boolean"},
    {
        "key": "animal_sex",
        "label": "Animal sex",
        "type": "choice",
        "options": ["MALE_ONLY", "FEMALE_ONLY", "BOTH_SEXES", "UNSPECIFIED"],
    },
]


@pytest.fixture(autouse=True)
def _clean_ratelimit():
    """F7: the rate limiter is in-memory and global → it is cleared before/after each test."""
    _reset_ratelimit()
    yield
    _reset_ratelimit()


@pytest.fixture(autouse=True)
def _no_eager_vectorize(monkeypatch):
    """Imports/watches enqueue vectorize_task.delay. Eager mode would run it on the
    caller's running event loop, where its asyncio.run fails silently (RuntimeWarning
    "coroutine never awaited"). Tests that check the call patch .delay themselves."""
    from app.tasks.vectorize import vectorize_task

    monkeypatch.setattr(vectorize_task, "delay", lambda *a, **kw: None)


@pytest.fixture
async def engine():
    eng = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )

    # SQLite only enforces FKs (CASCADE / SET NULL) if the pragma is enabled.
    @event.listens_for(eng.sync_engine, "connect")
    def _enable_fk(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine) -> AsyncIterator[AsyncSession]:
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as sess:
        yield sess


class MockMailer:
    """Test mailer: captures messages instead of sending real SMTP."""

    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []

    async def send(self, to: str, subject: str, body: str) -> None:
        self.sent.append({"to": to, "subject": subject, "body": body})


@pytest.fixture
def mock_mailer() -> MockMailer:
    return MockMailer()


class FakeRedis:
    """In-memory Redis for the per-model lock tests: SET NX / GET / DEL / EXPIRE.

    ``set_calls``: [(key, value, nx, ex)]; ``expire_calls``: [(key, seconds)];
    ``events``: the scheduling journal.
    """

    def __init__(self) -> None:
        self.store: dict = {}
        self.set_calls: list[tuple] = []
        self.expire_calls: list[tuple] = []
        self.events: list[str] = []

    async def expire(self, key, seconds):
        self.expire_calls.append((key, seconds))
        self.events.append("expire")
        return key in self.store

    async def set(self, key, value, nx=False, ex=None):
        self.set_calls.append((key, value, nx, ex))
        self.events.append("set")
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def eval(self, script, numkeys, *args):
        # The renew script: EXPIRE only if the stored token matches (atomic CAS).
        # Logged as "expire" (that is the operation it performs), so the renew
        # scheduling contract is unchanged from the old GET→EXPIRE path.
        # numkeys is enforced (caveman-review 2026-11-10): a wrong value raises
        # instead of silently passing.
        keys, rest = args[:numkeys], args[numkeys:]
        key, token, ttl = keys[0], rest[0], rest[1]
        if self.store.get(key) == token:
            self.expire_calls.append((key, int(ttl)))
            self.events.append("expire")
            return 1
        return 0

    async def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0

    async def aclose(self):
        pass


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
async def client(engine, session, mock_mailer):
    """API client: real app, in-memory DB, mocked mailer (100% offline)."""
    from httpx import ASGITransport, AsyncClient

    from app.api.deps import get_db, get_mailer
    from app.main import create_app

    app = create_app()

    async def _override_get_db() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_mailer] = lambda: mock_mailer

    # https://: the deployment has TLS upstream (spec §7); the Secure cookie
    # round-trips only on a secure origin. Host with a dot: the standard cookie
    # jar (http.cookiejar) treats dotless hosts as "local" (domain derived as
    # "<host>.local"), which would break the cookie round-trip.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://app.test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _make_user(
    session: AsyncSession,
    email: str,
    role: UserRole,
    password: str,
    consent: bool = False,
    creator: bool = True,
) -> User:
    from app.core.security import hash_password

    user = User(
        email=email,
        hashed_password=hash_password(password),
        role=role,
        data_consent_given=consent,
        can_create_projects=creator,
    )
    session.add(user)
    await session.commit()
    return user


@pytest.fixture
async def admin_user(session) -> User:
    """Admin seeded directly in the DB (not via API), consent already given."""
    return await _make_user(session, "admin@lab.fr", UserRole.ADMIN, "admin-pass-123", consent=True)


@pytest.fixture
async def researcher_user(session) -> User:
    """Researcher seeded in the DB (not via API), no consent (GDPR tests)."""
    return await _make_user(
        session, "researcher@lab.fr", UserRole.RESEARCHER, "researcher-pass-123"
    )


@pytest.fixture
async def default_search(session):
    """The project's default search, created EXPLICITLY (spec 2026-11-20-analyses-runs
    R9: ``create_project`` no longer auto-creates it — fixtures that need one make it)."""

    async def _make(project: Project) -> Search:
        from app.searches import definition_hash, next_search_name

        s = Search(
            project_id=project.id,
            name=await next_search_name(session, project.id),
            question=project.question,
            fields=project.fields,
            text_sections=project.text_sections,
            read_windows=project.read_windows,
            definition_hash=definition_hash(project.question, project.fields),
            is_default=True,
            lot_all=True,
        )
        session.add(s)
        await session.flush()
        return s

    return _make


@pytest.fixture
def do_login(client):
    """Helper: POST /api/v1/auth/login, returns the response."""

    async def _login(email: str, password: str, consent: bool | None = None):
        payload: dict[str, object] = {"email": email, "password": password}
        if consent is not None:
            payload["consent"] = consent
        return await client.post("/api/v1/auth/login", json=payload)

    return _login
