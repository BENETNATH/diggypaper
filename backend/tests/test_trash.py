"""Corbeille commune (spec 2026-12-20-corbeille-commune-generalisation) :
migration 0051 (§1), endpoint `GET /trash` (§3), purges beat (§2/R4). 100% offline.

Les tests soft-delete/restore par entité vivent côté module (test_models_api,
test_gold_api, test_benchmarks_api, test_watches) — ce fichier ne porte que le
transversal : la migration, la corbeille commune et les purges.
"""

import importlib.util
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import select

from app.db.models import (
    Article,
    BenchmarkPrediction,
    BenchmarkResult,
    BenchmarkRun,
    BenchmarkStatus,
    GoldArticle,
    ModelRegistry,
    ModelShare,
    Project,
    ProjectMember,
    ProjectMemberRole,
    User,
    UserRole,
    Watch,
)
from app.searches import ensure_default_search


def _load_migration(name_glob: str, mod_name: str):
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    found = sorted(versions.glob(name_glob))
    assert len(found) == 1, f"migration {name_glob} attendue"
    spec = importlib.util.spec_from_file_location(mod_name, found[0])
    assert spec is not None  # fichier trouvé plus haut
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_0051_corbeille_commune(monkeypatch):
    """0051 (down 0050) : ``deleted_by`` sur watches ; ``deleted_at``+``deleted_by``
    sur model_registry / gold_articles / benchmark_runs ; l'index unique gold devient
    PARTIEL (``WHERE deleted_at IS NULL``, R7). Fake-op : forme des appels seulement.

    Le drop de l'index gold vise un INDEX (créé par ``op.create_index`` en 0021,
    jamais une contrainte) — vérifié dans 0021_search_indexes.py.
    """
    mod = _load_migration("0051_*.py", "migration_0051")
    assert mod.revision == "0051" and mod.down_revision == "0050"

    calls: list = []

    class Op:
        def add_column(self, table, column):
            calls.append(("add_column", table, column))

        def drop_column(self, table, name):
            calls.append(("drop_column", table, name))

        def drop_index(self, name, table_name=None):
            calls.append(("drop_index", name, table_name))

        def create_index(self, name, table, columns, unique=False, **kw):
            calls.append(("create_index", name, table, columns, unique, kw))

    monkeypatch.setattr(mod, "op", Op())
    mod.upgrade()

    added = {(c[1], c[2].name): c[2] for c in calls if c[0] == "add_column"}
    assert len(calls) == 9  # 7 colonnes + drop_index + create_index
    for table in ("model_registry", "gold_articles", "benchmark_runs"):
        col = added[(table, "deleted_at")]
        assert col.nullable is True
        assert col.server_default is None  # R12 : pas de backfill
        assert (table, "deleted_by") in added
    # deleted_by : FK users.id SET NULL (purge admin → la trace survient à null)
    for key in (
        ("watches", "deleted_by"),
        ("model_registry", "deleted_by"),
        ("gold_articles", "deleted_by"),
        ("benchmark_runs", "deleted_by"),
    ):
        fks = list(added[key].foreign_keys)
        assert len(fks) == 1 and fks[0].target_fullname == "users.id", key
        assert fks[0].ondelete == "SET NULL", key
    assert [c for c in calls if c[0] == "drop_index"] == [
        ("drop_index", "uq_gold_articles_search_article", "gold_articles")
    ]
    created = [c for c in calls if c[0] == "create_index"]
    assert len(created) == 1
    _, name, table, columns, unique, kw = created[0]
    assert (name, table, columns, unique) == (
        "uq_gold_articles_search_article",
        "gold_articles",
        ["search_id", "article_id"],
        True,
    )
    assert str(kw["postgresql_where"]) == "deleted_at IS NULL"

    calls.clear()
    mod.downgrade()
    # Symétrique : index unique COMPLET recréé (sans WHERE) + colonnes droppées.
    # watches.deleted_at appartient à 0050 — il n'est PAS droppé ici.
    assert {(c[1], c[2]) for c in calls if c[0] == "drop_column"} == {
        ("watches", "deleted_by"),
        ("model_registry", "deleted_at"),
        ("model_registry", "deleted_by"),
        ("gold_articles", "deleted_at"),
        ("gold_articles", "deleted_by"),
        ("benchmark_runs", "deleted_at"),
        ("benchmark_runs", "deleted_by"),
    }
    recreated = [c for c in calls if c[0] == "create_index"]
    assert len(recreated) == 1 and recreated[0][4] is True
    assert "postgresql_where" not in recreated[0][5]


# --- GET /api/v1/trash (§3 / R5) ---------------------------------------------


async def _make_project(session, owner: User) -> Project:
    project = Project(title="P", created_by=owner.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id, user_id=owner.id, role_in_project=ProjectMemberRole.LEAD
        )
    )
    await session.commit()
    return project


async def _seed_deleted(session, project, *, deleted_by, when=None) -> dict:
    """Une veille + un gold + un benchmark soft-deletés par projet ; rend leurs ids."""
    when = when or datetime.now(UTC)
    search = await ensure_default_search(session, project)
    article = Article(project_id=project.id, pmid="111", title="A study")
    session.add(article)
    await session.commit()
    w = Watch(
        project_id=project.id,
        search_id=search.id,
        source="pubmed",
        query="q-watch",
        deleted_at=when,
        deleted_by=deleted_by.id,
    )
    g = GoldArticle(
        project_id=project.id,
        search_id=search.id,
        article_id=article.id,
        ground_truth_json={"k": 1},
        deleted_at=when,
        deleted_by=deleted_by.id,
    )
    r = BenchmarkRun(
        project_id=project.id,
        status=BenchmarkStatus.COMPLETED,
        models_tested=["Kev-4B"],
        variants=[{"name": "v1"}],
        deleted_at=when,
        deleted_by=deleted_by.id,
    )
    session.add_all([w, g, r])
    await session.commit()
    return {"watches": str(w.id), "gold": str(g.id), "benchmarks": str(r.id)}


async def test_trash_unauthenticated_401(client):
    assert (await client.get("/api/v1/trash")).status_code == 401


async def test_trash_members_see_only_their_projects(
    client, session, admin_user, researcher_user, do_login
):
    """R5 : un membre voit les items de SES projets, pas ceux d'un autre projet ;
    ADMIN voit tout."""
    p1 = await _make_project(session, researcher_user)
    p2 = await _make_project(session, admin_user)
    ids1 = await _seed_deleted(session, p1, deleted_by=researcher_user)
    ids2 = await _seed_deleted(session, p2, deleted_by=admin_user)
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    got = {i["id"] for i in (await client.get("/api/v1/trash")).json()["items"]}
    assert got == set(ids1.values())
    await do_login("admin@lab.fr", "admin-pass-123")
    got = {i["id"] for i in (await client.get("/api/v1/trash")).json()["items"]}
    assert set(ids1.values()) | set(ids2.values()) <= got


async def test_trash_non_member_sees_nothing(client, session, admin_user, do_login):
    from conftest import _make_user

    await _make_user(session, "out@lab.fr", UserRole.RESEARCHER, "out-pass-123", consent=True)
    p = await _make_project(session, admin_user)
    await _seed_deleted(session, p, deleted_by=admin_user)
    await do_login("out@lab.fr", "out-pass-123", consent=True)
    assert (await client.get("/api/v1/trash")).json()["items"] == []


async def test_trash_item_shape_labels_and_sort(client, session, researcher_user, do_login):
    """§3/R5 : forme {type,id,label,deletedAt,deletedBy,projectId} ; deletedAt décroissant ;
    libellés par type (veille « source — query », gold titre, benchmark « n variantes ·
    date ») ; deletedBy = full_name or email ; projectId = projet d'origine."""
    from app.sources import source_name

    researcher_user.full_name = "Alice Lead"
    await session.commit()
    p = await _make_project(session, researcher_user)
    ids = await _seed_deleted(session, p, deleted_by=researcher_user)
    # horodatages explicites : le tri décroissant doit être déterministe
    now = datetime.now(UTC)
    for model, key, when in (
        (Watch, "watches", now - timedelta(days=3)),
        (BenchmarkRun, "benchmarks", now - timedelta(days=2)),
        (GoldArticle, "gold", now - timedelta(days=1)),
    ):
        row = await session.get(model, uuid.UUID(ids[key]))
        row.deleted_at = when
    await session.commit()
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    items = (await client.get("/api/v1/trash")).json()["items"]
    assert [i["id"] for i in items] == [ids["gold"], ids["benchmarks"], ids["watches"]]
    for i in items:
        assert set(i) == {"type", "id", "label", "deletedAt", "deletedBy", "projectId"}
        assert i["projectId"] == str(p.id)  # le projet d'origine de l'item
        assert i["deletedAt"] and i["deletedBy"] == "Alice Lead"
    by_type = {i["type"]: i for i in items}
    assert set(by_type) == {"watches", "gold", "benchmarks"}
    assert by_type["watches"]["label"] == f"{source_name('pubmed')} — q-watch"
    assert by_type["gold"]["label"] == "A study"
    assert by_type["benchmarks"]["label"].startswith("1 variante")


async def test_trash_models_owner_and_admin_only(
    client, session, admin_user, researcher_user, do_login
):
    """R5 : un modèle supprimé est visible par son OWNER et l'ADMIN, pas par un
    simple shared user (model_shares ne donne pas accès à la corbeille)."""
    from conftest import _make_user
    from sqlalchemy import select

    session.add(
        ModelRegistry(
            name="Ext",
            backend_type="OPENAI_API",
            model_identifier="https://api.x/v1#m",
            owner_id=researcher_user.id,
            deleted_at=datetime.now(UTC),
            deleted_by=researcher_user.id,
        )
    )
    await session.commit()
    mid = (
        await session.execute(select(ModelRegistry.id).where(ModelRegistry.name == "Ext"))
    ).scalar_one()
    shared = await _make_user(
        session, "shared@lab.fr", UserRole.RESEARCHER, "shared-pass-123", consent=True
    )
    session.add(ModelShare(model_id=mid, user_id=shared.id))
    await session.commit()
    await do_login("shared@lab.fr", "shared-pass-123", consent=True)
    assert (await client.get("/api/v1/trash")).json()["items"] == []
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    items = (await client.get("/api/v1/trash")).json()["items"]
    assert [i["id"] for i in items] == [str(mid)]
    assert items[0]["type"] == "models" and items[0]["label"] == "Ext"
    assert items[0]["projectId"] is None  # model_registry n'a pas de projet (restore non projeté)
    await do_login("admin@lab.fr", "admin-pass-123")
    assert str(mid) in {i["id"] for i in (await client.get("/api/v1/trash")).json()["items"]}


async def test_trash_deletedBy_null_when_stamp_missing(client, session, admin_user, do_login):
    """R12 : une ligne estampillée avant deleted_by (ou dont l'user est purgé —
    FK SET NULL) a deletedBy null."""
    p = await _make_project(session, admin_user)
    ids = await _seed_deleted(session, p, deleted_by=admin_user)
    for model, key in ((Watch, "watches"), (GoldArticle, "gold"), (BenchmarkRun, "benchmarks")):
        row = await session.get(model, uuid.UUID(ids[key]))
        row.deleted_by = None
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    items = {i["type"]: i for i in (await client.get("/api/v1/trash")).json()["items"]}
    assert set(items) == {"watches", "gold", "benchmarks"}
    assert all(items[t]["deletedBy"] is None for t in items)


# --- Purges beat (§2 / R4) ----------------------------------------------------


@contextmanager
def _http(handler):
    """Mock du transport httpx global (pattern des tests Ollama de test_models_api)."""
    real = httpx.AsyncClient

    def mock_client(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    setattr(httpx, "AsyncClient", mock_client)  # noqa: B010 — mock httpx (ty refuse l'assignation)
    try:
        yield
    finally:
        httpx.AsyncClient = real


async def _ollama_model(session, name="Q", ident="qwen3:4b", days=31):
    """Un modèle OLLAMA soft-deleté au-delà de la rétention."""
    m = ModelRegistry(
        name=name,
        backend_type="OLLAMA",
        model_identifier=ident,
        deleted_at=datetime.now(UTC) - timedelta(days=days),
    )
    session.add(m)
    await session.commit()
    return m


async def _gone(session, name: str) -> bool:
    found = (
        await session.execute(select(ModelRegistry.id).where(ModelRegistry.name == name))
    ).first()
    return found is None


async def test_purge_models_only_past_retention(session):
    """R4 : la purge hard-delete SEULEMENT les modèles supprimés il y a > 30 j."""
    from app.tasks.trash import RETENTION_DAYS, purge_deleted_models

    now = datetime.now(UTC)
    session.add_all(
        [
            ModelRegistry(
                name="stale",
                backend_type="OPENAI_API",
                model_identifier="https://api.x/v1#s",
                deleted_at=now - timedelta(days=RETENTION_DAYS + 1),
            ),
            ModelRegistry(
                name="recent",
                backend_type="OPENAI_API",
                model_identifier="https://api.x/v1#r",
                deleted_at=now - timedelta(days=1),
            ),
            ModelRegistry(
                name="active",
                backend_type="OPENAI_API",
                model_identifier="https://api.x/v1#a",
            ),
        ]
    )
    await session.commit()
    assert await purge_deleted_models(session, now=now) == 1
    left = {m.name for m in (await session.execute(select(ModelRegistry))).scalars()}
    assert left == {"recent", "active"}


async def test_purge_ollama_model_deletes_weights_then_row(session):
    """R4 : les poids OLLAMA ne partent qu'à la purge — _ollama_delete appelé
    avec l'identifiant, puis la ligne disparaît."""
    from app.tasks.trash import purge_deleted_models

    await _ollama_model(session)
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={})

    with _http(handler):
        assert await purge_deleted_models(session) == 1
    assert len(seen) == 1
    assert b"qwen3:4b" in seen[0].content  # l'identifiant va bien à Ollama
    assert await _gone(session, "Q")


async def test_purge_ollama_model_missing_still_removes_row(session):
    """Idempotence : modèle déjà absent d'Ollama (404) → la ligne part quand même."""
    from app.tasks.trash import purge_deleted_models

    await _ollama_model(session)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "model 'qwen3:4b' not found"})

    with _http(handler):
        assert await purge_deleted_models(session) == 1
    assert await _gone(session, "Q")


async def test_purge_ollama_model_http_error_keeps_row(session):
    """Ollama répond une erreur (>= 400 ≠ 404) → la ligne RESTE (le pass suivant
    réessaie) — jamais de ligne sans poids orphelins ni poids sans ligne."""
    from app.tasks.trash import purge_deleted_models

    await _ollama_model(session)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    with _http(handler):
        assert await purge_deleted_models(session) == 0
    assert not await _gone(session, "Q")


async def test_purge_ollama_model_network_error_keeps_row(session):
    """Ollama injoignable (erreur réseau) → la ligne RESTE."""
    from app.tasks.trash import purge_deleted_models

    await _ollama_model(session)

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    with _http(handler):
        assert await purge_deleted_models(session) == 0
    assert not await _gone(session, "Q")


async def test_purge_ollama_model_same_identifier_other_backend_deletes_weights(session):
    """Une ligne d'un AUTRE backend avec le même identifiant ne partage pas les
    poids Ollama : la purge supprime les poids (pattern du test delete migré)."""
    from app.tasks.trash import purge_deleted_models

    await _ollama_model(session, name="Q", ident="qwen3:4b")
    session.add(
        ModelRegistry(
            name="Q-gguf",
            backend_type="LLAMA_CPP",
            model_identifier="qwen3:4b",
            deleted_at=datetime.now(UTC) - timedelta(days=31),
        )
    )
    await session.commit()
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={})

    with _http(handler):
        assert await purge_deleted_models(session) == 2
    assert len(seen) == 1  # seuls les poids Ollama partent, pas ceux du GGUF
    assert await _gone(session, "Q") and await _gone(session, "Q-gguf")


async def test_purge_gold_only_past_retention(session, admin_user):
    """R4 : la purge gold hard-delete au-delà de 30 j seulement."""
    from app.tasks.trash import RETENTION_DAYS, purge_deleted_gold

    p = await _make_project(session, admin_user)
    now = datetime.now(UTC)
    session.add_all(
        [
            GoldArticle(
                project_id=p.id,
                ground_truth_json={"k": 1},
                deleted_at=now - timedelta(days=RETENTION_DAYS + 1),
            ),
            GoldArticle(
                project_id=p.id, ground_truth_json={"k": 2}, deleted_at=now - timedelta(days=1)
            ),
            GoldArticle(project_id=p.id, ground_truth_json={"k": 3}),
        ]
    )
    await session.commit()
    assert await purge_deleted_gold(session, now=now) == 1
    left = {
        g.ground_truth_json["k"] for g in (await session.execute(select(GoldArticle))).scalars()
    }
    assert left == {2, 3}


async def test_purge_benchmarks_cascades_results(session, admin_user):
    """R9/R4 : le hard-delete d'un run emporte results/predictions (FK CASCADE) ;
    un run dans la rétention et ses résultats restent."""
    from app.tasks.trash import RETENTION_DAYS, purge_deleted_benchmarks

    p = await _make_project(session, admin_user)
    article = Article(project_id=p.id, pmid="222", title="A2")
    session.add(article)
    await session.commit()
    now = datetime.now(UTC)
    stale = BenchmarkRun(
        project_id=p.id,
        status=BenchmarkStatus.COMPLETED,
        models_tested=["K"],
        deleted_at=now - timedelta(days=RETENTION_DAYS + 1),
    )
    recent = BenchmarkRun(
        project_id=p.id,
        status=BenchmarkStatus.COMPLETED,
        models_tested=["K"],
        deleted_at=now - timedelta(days=1),
    )
    session.add_all([stale, recent])
    await session.commit()
    session.add_all(
        [
            BenchmarkResult(benchmark_run_id=stale.id, model_name="K"),
            BenchmarkResult(benchmark_run_id=recent.id, model_name="K"),
            BenchmarkPrediction(benchmark_run_id=stale.id, article_id=article.id, model_name="K"),
        ]
    )
    await session.commit()
    assert await purge_deleted_benchmarks(session, now=now) == 1
    assert {r.model_name for r in (await session.execute(select(BenchmarkResult))).scalars()} == {
        "K"
    }
    results = (await session.execute(select(BenchmarkResult))).scalars().all()
    assert [r.benchmark_run_id for r in results] == [recent.id]  # seul le récent reste
    assert (await session.execute(select(BenchmarkPrediction))).scalars().all() == []


def test_purge_beat_entries_registered():
    """§2/R4 : trois entrées beat quotidiennes (modèles/gold/benchmarks) et le
    module de tâches est déclaré au worker."""
    from celery.schedules import crontab

    from app.celery_app import celery_app

    for key, task in (
        ("purge_deleted_models", "diggypaper.purge_deleted_models"),
        ("purge_deleted_gold", "diggypaper.purge_deleted_gold"),
        ("purge_deleted_benchmarks", "diggypaper.purge_deleted_benchmarks"),
    ):
        entry = celery_app.conf.beat_schedule[key]
        assert entry["task"] == task
        assert isinstance(entry["schedule"], crontab)
    assert "app.tasks.trash" in celery_app.conf.include
