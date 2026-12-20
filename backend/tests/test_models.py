"""Tests for the 12 ORM models (spec section 3) — metadata + behavior on async SQLite."""

import uuid

import pytest
from sqlalchemy import (
    JSON,
    Boolean,
    ColumnElement,
    DateTime,
    Enum,
    Float,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    select,
)
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable

from app.db.base import Base
from app.db.models import (
    Article,
    ArticlePrediction,
    BackendType,
    BenchmarkResult,
    BenchmarkRun,
    BenchmarkStatus,
    GoldArticle,
    HumanAnnotation,
    ImportJob,
    ImportJobStatus,
    InferenceJob,
    LanguageCode,
    ModelRegistry,
    PredictionStatus,
    Project,
    ProjectMember,
    ProjectMemberRole,
    ProjectStatus,
    PromptStatus,
    PromptTemplate,
    PromptType,
    Search,
    SectionEmbedding,
    SettingScope,
    SystemSettings,
    User,
    UserRole,
)


def _enums(col: ColumnElement) -> list[str] | None:
    t = col.type
    assert isinstance(t, Enum)  # la colonne est déclarée Enum dans le modèle
    return t.enums


def _table(model: type[Base]) -> Table:
    tbl = model.__table__
    assert isinstance(tbl, Table)  # modèle déclaratif
    return tbl


EXPECTED_TABLES = {
    "users",
    "projects",
    "project_members",
    "articles",
    "model_registry",
    "benchmark_runs",
    "benchmark_results",
    "prompt_templates",
    "gold_articles",
    "article_predictions",
    "human_annotations",
    "system_settings",
    "import_jobs",  # batch 4A: PubMed import jobs (query + status + result/error)
    "inference_jobs",  # batch 5: bulk inference jobs (status + statistics)
    "article_files",  # kept PDFs (RO-Crate)
    "export_jobs",  # export RO-Crate asynchrone
    "model_shares",  # model usage rights
    "invitations",  # invitations en attente
    "searches",  # recherches : question + lot d'articles
    "search_articles",  # frozen batch of a search
    "benchmark_predictions",  # answers of each benchmark variant
    "benchmark_votes",  # human preference votes per variant
    "password_resets",  # password reset tokens (hashed)
    "watches",  # corpus watch (veille) — spec 2026-11-07-veille-automatisee
    "section_embeddings",  # RAG: one vector per section — spec 2026-11-07-recherche-semantique-rag
    "vectorize_progress",  # RAG: live progress of a corpus (re)indexing run
}


def fk(col):
    return next(iter(col.foreign_keys))


def test_all_tables_registered():
    assert set(Base.metadata.tables) == EXPECTED_TABLES


# --- users ---


def test_users_columns():
    c = User.__table__.columns
    assert set(c.keys()) == {
        "id",
        "email",
        "hashed_password",
        "full_name",
        "role",
        "language_preference",
        "data_consent_given",
        "anonymized_hash",
        "is_active",
        "can_create_projects",
        "token_version",
        "created_at",
        "api_key_hash",
        "api_key_created_at",
    }
    assert c["id"].primary_key
    assert isinstance(c["id"].type, Uuid)
    assert c["id"].default is not None
    assert isinstance(c["email"].type, String)
    assert not c["email"].nullable
    assert c["email"].unique
    assert isinstance(c["hashed_password"].type, String)
    assert not c["hashed_password"].nullable
    assert c["full_name"].nullable
    assert _enums(c["role"]) == ["ADMIN", "RESEARCHER"]
    assert c["role"].server_default.arg == "RESEARCHER"
    assert _enums(c["language_preference"]) == ["fr", "en", "de", "es"]
    assert c["language_preference"].server_default.arg == "fr"
    assert isinstance(c["data_consent_given"].type, Boolean)
    assert c["data_consent_given"].server_default is not None
    assert c["anonymized_hash"].nullable
    assert isinstance(c["created_at"].type, DateTime)
    assert c["created_at"].type.timezone
    assert c["created_at"].server_default is not None
    # Personal API key (spec 2026-11-21 R1): sha256 hex, unique index, nullable
    assert c["api_key_hash"].nullable
    assert isinstance(c["api_key_hash"].type, String)
    assert c["api_key_hash"].type.length == 64
    assert c["api_key_hash"].unique
    assert isinstance(c["api_key_created_at"].type, DateTime)
    assert c["api_key_created_at"].type.timezone
    assert c["api_key_created_at"].nullable


async def test_users_email_unique(session):
    session.add(User(email="a@b.c", hashed_password="h"))
    await session.commit()
    session.add(User(email="a@b.c", hashed_password="h2"))
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_user_role_and_language_enum(session):
    session.add(
        User(
            email="ok@b.c",
            hashed_password="h",
            role=UserRole.ADMIN,
            language_preference=LanguageCode.ES,
        )
    )
    await session.commit()
    u = (await session.execute(select(User))).scalar_one()
    assert u.role == UserRole.ADMIN
    assert u.language_preference == LanguageCode.ES

    session.add(User(email="bad@b.c", hashed_password="h", role="SUPERUSER"))
    with pytest.raises(IntegrityError):
        await session.commit()


# --- projects ---


def test_projects_columns():
    c = Project.__table__.columns
    assert set(c.keys()) == {
        "id",
        "title",
        "description",
        "created_by",
        "status",
        "default_language",
        "text_sections",
        "read_windows",
        "question",
        "fields",
        "created_at",
        "kept_at",
        "retention_warned_at",
        "triage_policy",  # spec 2026-11-09-triage-seuils-fonds-champs R1
    }
    assert c["id"].primary_key
    assert isinstance(c["id"].type, Uuid)
    assert not c["title"].nullable
    assert c["description"].nullable
    assert fk(c["created_by"]).column is User.__table__.c.id
    assert fk(c["created_by"]).ondelete == "SET NULL"
    assert _enums(c["status"]) == ["DRAFT", "FROZEN", "PROCESSING", "COMPLETED"]
    assert c["status"].server_default.arg == "DRAFT"
    assert _enums(c["default_language"]) == ["fr", "en", "de", "es"]
    assert c["default_language"].server_default.arg == "en"
    assert isinstance(c["created_at"].type, DateTime)
    assert c["created_at"].server_default is not None
    # NULL = projet sans politique (défaut 0.85/0.15)
    assert c["triage_policy"].nullable
    assert isinstance(c["triage_policy"].type, JSON)


# --- project_members ---


def test_project_members_composite_pk_and_fks():
    c = ProjectMember.__table__.columns
    assert set(c.keys()) == {"project_id", "user_id", "role_in_project"}
    assert c["project_id"].primary_key and c["user_id"].primary_key
    assert len(list(ProjectMember.__table__.primary_key)) == 2
    assert fk(c["project_id"]).column is Project.__table__.c.id
    assert fk(c["project_id"]).ondelete == "CASCADE"
    assert fk(c["user_id"]).column is User.__table__.c.id
    assert fk(c["user_id"]).ondelete == "CASCADE"
    assert _enums(c["role_in_project"]) == ["LEAD", "ANNOTATOR"]
    assert c["role_in_project"].server_default.arg == "ANNOTATOR"


async def test_project_members_composite_pk_unique(session):
    user = User(email="a@b.c", hashed_password="h")
    session.add(user)
    await session.flush()
    project = Project(title="p")
    session.add(project)
    await session.flush()
    session.add(ProjectMember(project_id=project.id, user_id=user.id))
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id, user_id=user.id, role_in_project=ProjectMemberRole.LEAD
        )
    )
    with pytest.raises(IntegrityError):
        await session.commit()


# --- articles ---


def test_articles_columns():
    c = Article.__table__.columns
    assert set(c.keys()) == {
        "id",
        "project_id",
        "source",
        "native_id",
        "pmid",
        "pmcid",
        "doi",
        "title",
        "abstract",
        "methods_text",
        "sections",
        "fulltext_source",
        "fulltext_note",
        "journal",
        "fulltext_url",
        "pub_date",
        "pub_year",
        "authors",
        "pub_types",
        "original_language",
        "origin",
        "origin_seeds",
        "origin_ref",
        "created_at",
    }
    assert c["id"].primary_key
    assert fk(c["project_id"]).column is Project.__table__.c.id
    assert fk(c["project_id"]).ondelete == "CASCADE"
    for name in ("pmid", "pmcid", "doi"):
        assert isinstance(c[name].type, String) and c[name].nullable
    for name in ("title", "abstract", "methods_text"):
        assert isinstance(c[name].type, Text) and c[name].nullable
    # m3: free-form VARCHAR (not an enum) — languages outside en/fr/de/es keep
    # their raw PubMed label (no forced 'en').
    assert isinstance(c["original_language"].type, String) and c["original_language"].nullable
    assert c["original_language"].server_default.arg == "en"
    assert c["created_at"].server_default is not None


def test_articles_pmid_partial_unique_index():
    """M2 : index unique partiel (project_id, pmid) WHERE pmid IS NOT NULL."""
    indexes: dict[str | None, Index] = {ix.name: ix for ix in _table(Article).indexes}
    assert "uq_articles_project_pmid" in indexes
    ix = indexes["uq_articles_project_pmid"]
    assert ix.unique
    assert [col.name for col in ix.columns] == ["project_id", "pmid"]
    assert ix.dialect_options["sqlite"]["where"] is not None
    assert ix.dialect_options["postgresql"]["where"] is not None


async def test_articles_pmid_unique_enforced(session):
    """M2 : (project_id, pmid) en double → IntegrityError ; pmid NULL ×2 → OK."""
    project = Project(title="p")
    session.add(project)
    await session.flush()
    session.add_all(
        [
            Article(project_id=project.id, pmid="111"),
            Article(project_id=project.id, pmid=None),
            Article(project_id=project.id, pmid=None),
        ]
    )
    await session.commit()
    session.add(Article(project_id=project.id, pmid="111"))
    with pytest.raises(IntegrityError):
        await session.commit()


# --- import_jobs (lot 4A) ---


def test_import_job_columns():
    c = ImportJob.__table__.columns
    assert set(c.keys()) == {
        "id",
        "project_id",
        "query",
        "job_id",
        "kind",
        "source",
        "status",
        "result_json",
        "error",
        "created_at",
        "completed_at",
        "updated_at",
        "created_by",
        "resume_json",
    }
    assert c["id"].primary_key
    assert isinstance(c["id"].type, Uuid)
    assert fk(c["project_id"]).column is Project.__table__.c.id
    assert fk(c["project_id"]).ondelete == "CASCADE"
    assert isinstance(c["created_by"].type, Uuid) and c["created_by"].nullable
    assert fk(c["created_by"]).column is User.__table__.c.id
    assert fk(c["created_by"]).ondelete == "SET NULL"
    assert isinstance(c["query"].type, Text) and not c["query"].nullable
    assert isinstance(c["job_id"].type, String) and c["job_id"].nullable
    assert _enums(c["status"]) == ["PENDING", "RUNNING", "COMPLETED", "FAILED", "PAUSED"]
    assert c["status"].server_default.arg == "PENDING"
    assert isinstance(c["result_json"].type, JSON)
    # Rejouabilité du resume (spec 2026-12-08-pause-reprise-jobs R4) : paramètres
    # exacts du task d'origine ; NULL = job non rejouable (crate/connector/legacy).
    assert isinstance(c["resume_json"].type, JSON) and c["resume_json"].nullable
    assert isinstance(c["error"].type, Text) and c["error"].nullable
    assert isinstance(c["created_at"].type, DateTime) and c["created_at"].type.timezone
    assert c["created_at"].server_default is not None
    assert isinstance(c["completed_at"].type, DateTime) and c["completed_at"].nullable


async def test_import_job_defaults(session):
    project = Project(title="p")
    session.add(project)
    await session.flush()
    session.add(ImportJob(project_id=project.id, query="cancer", job_id="job-1"))
    await session.commit()
    job = (await session.execute(select(ImportJob))).scalar_one()
    assert job.status == ImportJobStatus.PENDING
    assert job.result_json is None
    assert job.error is None
    assert job.created_at is not None
    assert job.completed_at is None


# --- model_registry ---


def test_model_registry_columns():
    c = ModelRegistry.__table__.columns
    assert set(c.keys()) == {
        "id",
        "name",
        "backend_type",
        "model_identifier",
        "ram_usage_mb",
        "is_active",
        "api_key_enc",
        "api_key_hash",
        "owner_id",
        # soft delete (spec 2026-12-20-corbeille-commune §1)
        "deleted_at",
        "deleted_by",
    }
    assert c["id"].primary_key
    assert c["name"].unique
    assert not c["name"].nullable
    # R12 : nullable sans server_default — les modèles existants restent actifs
    assert c["deleted_at"].nullable and c["deleted_at"].server_default is None
    assert c["deleted_by"].nullable
    assert fk(c["deleted_by"]).column is User.__table__.c.id
    assert fk(c["deleted_by"]).ondelete == "SET NULL"
    assert _enums(c["backend_type"]) == [
        "OLLAMA",
        "LLAMA_CPP",
        "TRANSFORMERS",
        "ONNX_LOCAL",
        "SYSTEMONE",
        "OPENAI_API",
    ]
    assert c["backend_type"].server_default.arg == "OLLAMA"
    assert not c["model_identifier"].nullable
    assert isinstance(c["ram_usage_mb"].type, Integer) and c["ram_usage_mb"].nullable
    assert isinstance(c["is_active"].type, Boolean)
    assert c["is_active"].server_default is not None


async def test_model_registry_name_unique(session):
    session.add(ModelRegistry(name="Laya-400M", model_identifier="laya:400m"))
    await session.commit()
    session.add(ModelRegistry(name="Laya-400M", model_identifier="laya:400m-v2"))
    with pytest.raises(IntegrityError):
        await session.commit()


# --- benchmark_runs ---


def test_benchmark_runs_columns():
    c = BenchmarkRun.__table__.columns
    assert set(c.keys()) == {
        "id",
        "project_id",
        "prompt_template_id",
        "search_id",
        "variants",
        "options",
        "progress",
        "models_tested",
        "status",
        "created_at",
        "created_by",
        # soft delete (spec 2026-12-20-corbeille-commune §1)
        "deleted_at",
        "deleted_by",
    }
    assert c["id"].primary_key
    assert fk(c["project_id"]).column is Project.__table__.c.id
    assert fk(c["project_id"]).ondelete == "CASCADE"
    assert isinstance(c["created_by"].type, Uuid) and c["created_by"].nullable
    assert fk(c["created_by"]).column is User.__table__.c.id
    assert fk(c["created_by"]).ondelete == "SET NULL"
    assert c["deleted_at"].nullable and c["deleted_at"].server_default is None
    assert c["deleted_by"].nullable
    assert fk(c["deleted_by"]).column is User.__table__.c.id
    assert fk(c["deleted_by"]).ondelete == "SET NULL"
    assert not c["prompt_template_id"].foreign_keys  # spec : UUID simple, pas de FK
    assert isinstance(c["models_tested"].type, JSON)
    assert _enums(c["status"]) == ["PENDING", "RUNNING", "COMPLETED", "FAILED", "PAUSED"]
    assert c["status"].server_default.arg == "PENDING"
    assert c["created_at"].server_default is not None


# --- benchmark_results ---


def test_benchmark_results_columns():
    c = BenchmarkResult.__table__.columns
    assert set(c.keys()) == {
        "id",
        "benchmark_run_id",
        "model_name",
        "variant",
        "n_scored",
        "details",
        "execution_time_seconds",
        "accuracy",
        "precision_score",
        "recall_score",
        "f1_score",
    }
    assert c["id"].primary_key
    assert fk(c["benchmark_run_id"]).column is BenchmarkRun.__table__.c.id
    assert fk(c["benchmark_run_id"]).ondelete == "CASCADE"
    assert not c["model_name"].nullable
    for name in (
        "execution_time_seconds",
        "accuracy",
        "precision_score",
        "recall_score",
        "f1_score",
    ):
        assert isinstance(c[name].type, Float) and c[name].nullable


# --- prompt_templates ---


def test_prompt_templates_columns():
    c = PromptTemplate.__table__.columns
    assert set(c.keys()) == {
        "id",
        "project_id",
        "version_number",
        "title",
        "system_prompt",
        "user_prompt_schema",
        "prompt_type",
        "status",
    }
    assert c["id"].primary_key
    assert fk(c["project_id"]).column is Project.__table__.c.id
    assert fk(c["project_id"]).ondelete == "CASCADE"
    assert not c["version_number"].nullable
    assert c["title"].nullable
    assert isinstance(c["system_prompt"].type, Text)
    assert isinstance(c["user_prompt_schema"].type, Text)
    assert _enums(c["prompt_type"]) == ["INCLUSION", "EXTRACTION"]
    assert c["prompt_type"].server_default.arg == "EXTRACTION"
    assert _enums(c["status"]) == ["DRAFT", "TESTED", "PRODUCTION"]
    assert c["status"].server_default.arg == "DRAFT"


# --- gold_articles ---


def test_gold_articles_columns():
    c = GoldArticle.__table__.columns
    assert set(c.keys()) == {
        "id",
        "project_id",
        "article_id",
        "ground_truth_json",
        "search_id",
        "source_annotation_id",
        "added_by",
        # soft delete (spec 2026-12-20-corbeille-commune §1)
        "deleted_at",
        "deleted_by",
    }
    assert c["id"].primary_key
    assert fk(c["project_id"]).column is Project.__table__.c.id
    assert fk(c["project_id"]).ondelete == "CASCADE"
    assert fk(c["article_id"]).column is Article.__table__.c.id
    assert fk(c["article_id"]).ondelete == "CASCADE"
    assert isinstance(c["ground_truth_json"].type, JSON)
    assert not c["ground_truth_json"].nullable
    assert c["deleted_at"].nullable and c["deleted_at"].server_default is None
    assert c["deleted_by"].nullable
    assert fk(c["deleted_by"]).column is User.__table__.c.id
    assert fk(c["deleted_by"]).ondelete == "SET NULL"
    # R7 : l'unicité (search_id, article_id) est un index PARTIEL — un gold
    # soft-deleted n'occupe plus la contrainte (probe comportementale côté API)
    idx = {i.name: i for i in GoldArticle.__table__.indexes}[  # ty: ignore[missing-attribute] — Table.indexes absent des stubs ty
        "uq_gold_articles_search_article"
    ]
    assert idx.unique
    assert str(idx.dialect_options["postgresql"]["where"]) == "deleted_at IS NULL"
    assert str(idx.dialect_options["sqlite"]["where"]) == "deleted_at IS NULL"


# --- article_predictions ---


def test_article_predictions_columns():
    c = ArticlePrediction.__table__.columns
    assert set(c.keys()) == {
        "id",
        "article_id",
        "prompt_template_id",
        "model_used",
        "decision_json",
        "confidence_score",
        "evidence_quotes",
        "search_id",
        "status",
        "created_at",
        # traceability (spec 2026-10-29-tracabilite-modele-version): frozen at prediction
        "model_identifier",
        "model_version",
        # re-run & comparison (spec 2026-11-07): the job that produced it
        "inference_job_id",
        # confiance par champ (spec 2026-11-09-triage-seuils-fonds-champs §2)
        "field_confidences",
    }
    assert c["id"].primary_key
    for col in ("model_identifier", "model_version"):
        assert isinstance(c[col].type, String) and c[col].nullable  # NULL = old data
    assert fk(c["article_id"]).column is Article.__table__.c.id
    assert fk(c["article_id"]).ondelete == "CASCADE"
    assert fk(c["prompt_template_id"]).column is PromptTemplate.__table__.c.id
    assert fk(c["prompt_template_id"]).ondelete is None  # spec : pas de clause ON DELETE
    assert not c["model_used"].nullable
    assert isinstance(c["decision_json"].type, JSON)
    assert isinstance(c["confidence_score"].type, Float)
    assert isinstance(c["evidence_quotes"].type, JSON)
    assert _enums(c["status"]) == [
        "AUTO_ACCEPTED",
        "AUTO_REJECTED",
        "NEEDS_HUMAN_REVIEW",
        "ERROR",
    ]
    assert c["status"].server_default.arg == "NEEDS_HUMAN_REVIEW"
    assert c["inference_job_id"].nullable  # NULL = legacy / outside a job
    assert fk(c["inference_job_id"]).column is InferenceJob.__table__.c.id
    assert fk(c["inference_job_id"]).ondelete == "SET NULL"
    # NULL = prédictions anciennes (R2, pas de rétroactivité)
    assert c["field_confidences"].nullable
    assert isinstance(c["field_confidences"].type, JSON)


# --- section_embeddings ---


def test_section_embeddings_columns():
    c = SectionEmbedding.__table__.columns
    assert set(c.keys()) == {
        "id",
        "article_id",
        "section_index",
        "section_title",
        "content_hash",
        "embedding",
        "embedding_model",
        "search_id",  # spec 2026-11-09-sous-analyse-criteres (migration 0042 cumulée)
        "created_at",
    }
    assert c["id"].primary_key
    assert isinstance(c["search_id"].type, Uuid)
    assert c["search_id"].nullable  # NULL = corpus (convention inchangée)
    assert fk(c["search_id"]).column is Search.__table__.c.id
    assert fk(c["search_id"]).ondelete == "CASCADE"
    # unique étendu : corpus (search_id NULL) et sous-analyses coexistent
    unique_sets = {
        frozenset(con.columns.keys())
        for con in _table(SectionEmbedding).constraints
        if isinstance(con, UniqueConstraint)
    }
    assert frozenset(("article_id", "section_index", "search_id")) in unique_sets
    # garde du corpus : unique partiel (article_id, section_index) WHERE search_id IS NULL
    corpus = [
        i for i in _table(SectionEmbedding).indexes if i.name == "uq_section_embeddings_corpus"
    ]
    assert len(corpus) == 1
    assert corpus[0].unique
    assert frozenset(c.name for c in corpus[0].columns) == {"article_id", "section_index"}


# --- human_annotations ---


def test_human_annotations_columns():
    c = HumanAnnotation.__table__.columns
    assert set(c.keys()) == {
        "id",
        "article_id",
        "user_id",
        "annotator_hash",
        "search_id",
        "blind",
        "decision_json",
        "notes",
        "created_at",
    }
    assert c["id"].primary_key
    assert fk(c["article_id"]).column is Article.__table__.c.id
    assert fk(c["article_id"]).ondelete == "CASCADE"
    assert fk(c["user_id"]).column is User.__table__.c.id
    assert fk(c["user_id"]).ondelete == "SET NULL"
    assert c["annotator_hash"].nullable
    assert isinstance(c["decision_json"].type, JSON)
    assert isinstance(c["notes"].type, Text)
    assert c["created_at"].server_default is not None


# --- system_settings ---


def test_system_settings_columns():
    c = SystemSettings.__table__.columns
    assert set(c.keys()) == {
        "id",
        "scope",
        "project_id",
        "user_id",
        "key_name",
        "value_encrypted",
        "is_secret",
        "updated_at",
    }
    assert c["id"].primary_key
    assert isinstance(c["id"].type, Uuid)
    assert c["id"].default is not None
    assert _enums(c["scope"]) == ["GLOBAL", "PROJECT", "USER"]
    assert not c["scope"].nullable
    assert c["scope"].server_default.arg == "GLOBAL"
    assert fk(c["project_id"]).column is Project.__table__.c.id
    assert fk(c["project_id"]).ondelete == "CASCADE"
    assert fk(c["user_id"]).column is User.__table__.c.id
    assert fk(c["user_id"]).ondelete == "CASCADE"
    assert not c["key_name"].nullable
    assert isinstance(c["value_encrypted"].type, LargeBinary)
    assert c["value_encrypted"].nullable
    assert isinstance(c["is_secret"].type, Boolean)
    assert c["is_secret"].server_default is not None
    assert isinstance(c["updated_at"].type, DateTime)
    assert c["updated_at"].server_default is not None


def test_system_settings_unique_constraint():
    uq = [c for c in _table(SystemSettings).constraints if isinstance(c, UniqueConstraint)]
    assert len(uq) == 1
    assert [col.name for col in uq[0].columns] == ["scope", "project_id", "user_id", "key_name"]


async def test_system_settings_defaults(session):
    session.add(SystemSettings(key_name="k"))
    await session.commit()
    s = (await session.execute(select(SystemSettings))).scalar_one()
    assert s.scope == SettingScope.GLOBAL
    assert s.is_secret is False
    assert s.updated_at is not None
    assert s.value_encrypted is None


async def test_system_settings_unique(session):
    project = Project(title="p")
    session.add(project)
    await session.flush()
    user = User(email="a@b.c", hashed_password="h")
    session.add(user)
    await session.flush()
    session.add(
        SystemSettings(
            scope=SettingScope.PROJECT,
            project_id=project.id,
            user_id=user.id,
            key_name="smtp_password",
        )
    )
    await session.commit()
    session.add(
        SystemSettings(
            scope=SettingScope.PROJECT,
            project_id=project.id,
            user_id=user.id,
            key_name="smtp_password",
        )
    )
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_settings_global_scope_unique(session):
    """Two GLOBAL settings, same key_name → IntegrityError (partial index)."""
    session.add(SystemSettings(scope=SettingScope.GLOBAL, key_name="smtp_host"))
    await session.commit()
    session.add(SystemSettings(scope=SettingScope.GLOBAL, key_name="smtp_host"))
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_settings_project_scope_unique(session):
    """Two PROJECT settings with the same (project_id, key_name) -> IntegrityError."""
    project = Project(title="p")
    session.add(project)
    await session.flush()
    session.add(
        SystemSettings(scope=SettingScope.PROJECT, project_id=project.id, key_name="smtp_host")
    )
    await session.commit()
    session.add(
        SystemSettings(scope=SettingScope.PROJECT, project_id=project.id, key_name="smtp_host")
    )
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_settings_user_scope_unique(session):
    """Two USER settings with the same (user_id, key_name) -> IntegrityError."""
    user = User(email="a@b.c", hashed_password="h")
    session.add(user)
    await session.flush()
    session.add(SystemSettings(scope=SettingScope.USER, user_id=user.id, key_name="smtp_host"))
    await session.commit()
    session.add(SystemSettings(scope=SettingScope.USER, user_id=user.id, key_name="smtp_host"))
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_settings_same_key_different_scopes_ok(session):
    """Same key_name in different scopes (GLOBAL vs PROJECT) -> no error."""
    project = Project(title="p")
    session.add(project)
    await session.flush()
    session.add_all(
        [
            SystemSettings(scope=SettingScope.GLOBAL, key_name="smtp_host"),
            SystemSettings(scope=SettingScope.PROJECT, project_id=project.id, key_name="smtp_host"),
        ]
    )
    await session.commit()
    assert len((await session.execute(select(SystemSettings))).scalars().all()) == 2


async def test_system_settings_cascade_delete(session):
    project = Project(title="p")
    session.add(project)
    await session.flush()
    user = User(email="a@b.c", hashed_password="h")
    session.add(user)
    await session.flush()
    user_id = user.id
    session.add_all(
        [
            SystemSettings(scope=SettingScope.PROJECT, project_id=project.id, key_name="k1"),
            SystemSettings(scope=SettingScope.USER, user_id=user_id, key_name="k2"),
        ]
    )
    await session.commit()

    await session.delete(project)
    await session.commit()
    session.expire_all()
    remaining = (await session.execute(select(SystemSettings))).scalars().all()
    assert len(remaining) == 1
    assert remaining[0].user_id == user_id

    await session.delete(user)
    await session.commit()
    session.expire_all()
    assert (await session.execute(select(SystemSettings))).first() is None


# default values on insertion


async def test_defaults_on_insert(session):
    user = User(email="a@b.c", hashed_password="h")
    session.add(user)
    await session.flush()
    project = Project(title="p", created_by=user.id)
    session.add(project)
    await session.flush()
    article = Article(project_id=project.id)
    session.add_all(
        [
            ProjectMember(project_id=project.id, user_id=user.id),
            article,
            ModelRegistry(name="Laya-400M", model_identifier="laya:400m"),
            BenchmarkRun(project_id=project.id),
            PromptTemplate(project_id=project.id, version_number="v1.0"),
            ArticlePrediction(article_id=article.id, model_used="Laya-400M"),
        ]
    )
    await session.commit()

    u = (await session.execute(select(User))).scalar_one()
    assert isinstance(u.id, uuid.UUID)
    assert u.id.version == 4  # gen_random_uuid() = v4
    assert u.role == UserRole.RESEARCHER
    assert u.language_preference == LanguageCode.FR
    assert u.data_consent_given is False
    assert u.created_at is not None

    p = (await session.execute(select(Project))).scalar_one()
    assert p.status == ProjectStatus.DRAFT
    assert p.default_language == LanguageCode.EN
    assert p.created_at is not None

    m = (await session.execute(select(ProjectMember))).scalar_one()
    assert m.role_in_project == ProjectMemberRole.ANNOTATOR

    a = (await session.execute(select(Article))).scalar_one()
    assert a.original_language == LanguageCode.EN
    assert a.created_at is not None

    mr = (await session.execute(select(ModelRegistry))).scalar_one()
    assert mr.backend_type == BackendType.OLLAMA
    assert mr.is_active is True

    r = (await session.execute(select(BenchmarkRun))).scalar_one()
    assert r.status == BenchmarkStatus.PENDING
    assert r.created_at is not None

    t = (await session.execute(select(PromptTemplate))).scalar_one()
    assert t.prompt_type == PromptType.EXTRACTION
    assert t.status == PromptStatus.DRAFT

    pred = (await session.execute(select(ArticlePrediction))).scalar_one()
    assert pred.status == PredictionStatus.NEEDS_HUMAN_REVIEW


# FK behavior (CASCADE / SET NULL)


async def test_cascade_delete_project(session):
    user = User(email="a@b.c", hashed_password="h")
    session.add(user)
    await session.flush()
    project = Project(title="p", created_by=user.id)
    session.add(project)
    await session.flush()
    session.add_all(
        [
            ProjectMember(project_id=project.id, user_id=user.id),
            Article(project_id=project.id),
            BenchmarkRun(project_id=project.id),
            PromptTemplate(project_id=project.id, version_number="v1.0"),
        ]
    )
    await session.commit()

    await session.delete(project)
    await session.commit()
    session.expire_all()

    assert (await session.execute(select(ProjectMember))).first() is None
    assert (await session.execute(select(Article))).first() is None
    assert (await session.execute(select(BenchmarkRun))).first() is None
    assert (await session.execute(select(PromptTemplate))).first() is None
    assert (await session.execute(select(User))).scalar_one() is not None


async def test_cascade_delete_article(session):
    project = Project(title="p")
    session.add(project)
    await session.flush()
    article = Article(project_id=project.id)
    session.add(article)
    await session.flush()
    session.add_all(
        [
            GoldArticle(project_id=project.id, article_id=article.id, ground_truth_json={"k": 1}),
            ArticlePrediction(article_id=article.id, model_used="m"),
            HumanAnnotation(article_id=article.id, annotator_hash="h1"),
        ]
    )
    await session.commit()

    await session.delete(article)
    await session.commit()
    session.expire_all()

    assert (await session.execute(select(GoldArticle))).first() is None
    assert (await session.execute(select(ArticlePrediction))).first() is None
    assert (await session.execute(select(HumanAnnotation))).first() is None
    assert (await session.execute(select(Project))).scalar_one() is not None


async def test_cascade_delete_benchmark_run(session):
    project = Project(title="p")
    session.add(project)
    await session.flush()
    run = BenchmarkRun(project_id=project.id)
    session.add(run)
    await session.flush()
    session.add(BenchmarkResult(benchmark_run_id=run.id, model_name="Laya-400M", f1_score=0.9))
    await session.commit()

    await session.delete(run)
    await session.commit()
    session.expire_all()

    assert (await session.execute(select(BenchmarkResult))).first() is None
    assert (await session.execute(select(Project))).scalar_one() is not None


# --- GDPR flow: user deletion ---


async def test_rgpd_user_deletion(session):
    user = User(email="u@x.y", hashed_password="h")
    session.add(user)
    await session.flush()
    project = Project(title="p", created_by=user.id)
    session.add(project)
    await session.flush()
    session.add_all(
        [
            ProjectMember(project_id=project.id, user_id=user.id),
            Article(project_id=project.id),
        ]
    )
    await session.flush()
    article = (await session.execute(select(Article))).scalar_one()
    session.add(
        HumanAnnotation(article_id=article.id, user_id=user.id, annotator_hash="sha256-abc")
    )
    await session.commit()

    await session.delete(user)
    await session.commit()
    session.expire_all()

    ann = (await session.execute(select(HumanAnnotation))).scalar_one()
    assert ann.user_id is None
    assert ann.annotator_hash == "sha256-abc"

    proj = (await session.execute(select(Project))).scalar_one()
    assert proj.created_by is None

    assert (await session.execute(select(ProjectMember))).first() is None


# indexes on FK columns (security finding MINOR)


def test_fk_indexes_exist():
    expected = {
        "articles": {"ix_articles_project_id"},
        "benchmark_runs": {"ix_benchmark_runs_project_id"},
        "benchmark_results": {"ix_benchmark_results_benchmark_run_id"},
        "prompt_templates": {"ix_prompt_templates_project_id"},
        "gold_articles": {"ix_gold_articles_project_id", "ix_gold_articles_article_id"},
        "article_predictions": {
            "ix_article_predictions_article_id",
            "ix_article_predictions_prompt_template_id",
        },
        "human_annotations": {
            "ix_human_annotations_article_id",
            "ix_human_annotations_user_id",
        },
        "import_jobs": {"ix_import_jobs_project_id"},
    }
    for table_name, index_names in expected.items():
        indexes = {ix.name for ix in Base.metadata.tables[table_name].indexes}
        assert index_names <= indexes, f"{table_name}: index manquants {index_names - indexes}"


# PostgreSQL DDL: DB-side default UUID + lengthless VARCHAR


def test_pg_ddl_uuid_default_and_varchar():
    tables_with_uuid_pk = [
        User,
        Project,
        Article,
        ModelRegistry,
        BenchmarkRun,
        BenchmarkResult,
        PromptTemplate,
        GoldArticle,
        ArticlePrediction,
        HumanAnnotation,
        SystemSettings,
        ImportJob,
    ]
    for model in tables_with_uuid_pk:
        ddl = str(CreateTable(_table(model)).compile(dialect=postgresql.dialect()))
        assert "DEFAULT gen_random_uuid()" in ddl, model.__tablename__

    users_ddl = str(CreateTable(_table(User)).compile(dialect=postgresql.dialect()))
    assert "role VARCHAR" in users_ddl  # sans longueur
    assert "VARCHAR(10)" not in users_ddl

    # SQLite: the DB-side default compiles to NULL (gen_random_uuid() unknown).
    sqlite_ddl = str(CreateTable(_table(User)).compile(dialect=sqlite.dialect()))
    assert "DEFAULT NULL" in sqlite_ddl


# --- JSONB : round-trip ---


async def test_jsonb_roundtrip(session):
    project = Project(title="p")
    session.add(project)
    await session.flush()
    article = Article(project_id=project.id)
    session.add(article)
    await session.flush()
    template = PromptTemplate(project_id=project.id, version_number="v1.0")
    session.add(template)
    await session.flush()

    session.add_all(
        [
            GoldArticle(
                project_id=project.id,
                article_id=article.id,
                ground_truth_json={
                    "use_ai_behavior": True,
                    "animal_sex": "BOTH_SEXES",
                    "n": [1, 2],
                },
            ),
            ArticlePrediction(
                article_id=article.id,
                prompt_template_id=template.id,
                model_used="Laya-400M",
                decision_json={"use_ai_behavior": False, "confidence_score": 0.42},
                evidence_quotes=["rats were housed in pairs", "n=12"],
            ),
            BenchmarkRun(project_id=project.id, models_tested=["Laya-400M", "Kev-0.8B"]),
        ]
    )
    await session.commit()

    g = (await session.execute(select(GoldArticle))).scalar_one()
    assert g.ground_truth_json == {"use_ai_behavior": True, "animal_sex": "BOTH_SEXES", "n": [1, 2]}

    p = (await session.execute(select(ArticlePrediction))).scalar_one()
    assert p.decision_json == {"use_ai_behavior": False, "confidence_score": 0.42}
    assert p.evidence_quotes == ["rats were housed in pairs", "n=12"]

    r = (await session.execute(select(BenchmarkRun))).scalar_one()
    assert r.models_tested == ["Laya-400M", "Kev-0.8B"]


# model traceability + version (spec 2026-10-29-tracabilite-modele-version §3)


def test_inference_jobs_model_info_column():
    """Snapshot of the job's models (main + pre-filter): JSONB, NULL for old ones."""
    from app.db.models import InferenceJob

    c = InferenceJob.__table__.columns
    assert isinstance(c["model_info"].type, JSON) and c["model_info"].nullable


def test_inference_jobs_columns():
    c = InferenceJob.__table__.columns
    assert set(c.keys()) == {
        "id",
        "project_id",
        "prompt_template_id",
        "model_used",
        "prefilter_model",
        "model_info",
        "search_id",
        "options",
        "resume_after",
        "status",
        "result_json",
        "error",
        "created_by",
        "created_at",
        "completed_at",
        "name",
        "definition_hash",
    }
    assert c["id"].primary_key
    assert isinstance(c["id"].type, Uuid)
    assert fk(c["project_id"]).column is Project.__table__.c.id
    assert fk(c["project_id"]).ondelete == "CASCADE"
    assert isinstance(c["model_used"].type, String) and not c["model_used"].nullable
    assert fk(c["search_id"]).column is Search.__table__.c.id
    assert fk(c["search_id"]).ondelete == "CASCADE"
    assert isinstance(c["options"].type, JSON)
    assert _enums(c["status"]) == ["PENDING", "RUNNING", "COMPLETED", "FAILED", "PAUSED"]
    assert c["status"].server_default.arg == "PENDING"
    assert isinstance(c["result_json"].type, JSON)
    assert isinstance(c["error"].type, Text) and c["error"].nullable
    assert isinstance(c["created_by"].type, Uuid) and c["created_by"].nullable
    assert fk(c["created_by"]).column is User.__table__.c.id
    assert fk(c["created_by"]).ondelete == "SET NULL"
    assert isinstance(c["created_at"].type, DateTime) and c["created_at"].type.timezone
    assert c["created_at"].server_default is not None
    assert isinstance(c["completed_at"].type, DateTime) and c["completed_at"].nullable
    # Run name + frozen corpus definition (spec 2026-11-20-analyses-runs §1);
    # NULL = run predating the feature. Uniqueness: API level only, no DB constraint.
    assert isinstance(c["name"].type, String) and c["name"].type.length == 100
    assert c["name"].nullable
    assert isinstance(c["definition_hash"].type, String) and c["definition_hash"].type.length == 32
    assert c["definition_hash"].nullable


def test_migration_0029_adds_traceability_columns(monkeypatch):
    """Migration 0029 (after 0028) adds the 3 columns; the downgrade removes them."""
    import importlib.util
    from pathlib import Path

    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    found = sorted(versions.glob("0029_*.py"))
    assert len(found) == 1, "migration 0029 attendue"
    spec = importlib.util.spec_from_file_location("migration_0029", found[0])
    assert spec is not None  # fichier trouvé plus haut
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0029" and mod.down_revision == "0028"

    added, dropped = [], []

    class Op:
        def add_column(self, table, column):
            added.append((table, column.name, column.nullable))

        def drop_column(self, table, name):
            dropped.append((table, name))

    monkeypatch.setattr(mod, "op", Op())
    mod.upgrade()
    assert sorted(added) == [
        ("article_predictions", "model_identifier", True),
        ("article_predictions", "model_version", True),
        ("inference_jobs", "model_info", True),
    ]
    mod.downgrade()
    assert sorted(dropped) == [
        ("article_predictions", "model_identifier"),
        ("article_predictions", "model_version"),
        ("inference_jobs", "model_info"),
    ]


def test_migration_0042_triage_policy_field_confidences(monkeypatch):
    """0042 (after 0041): projects.triage_policy + article_predictions.field_confidences
    + section_embeddings.search_id (spec sous-analyse cumulée).

    L'unique de 0039 est un INDEX unique nommé ``uq_section_embeddings_article_idx``
    sur Postgres (create_index) mais une CONTRAINTE de table sur les bases créées
    depuis la métadonnée (SQLite) : upgrade/downgrade doivent passer par le bon
    objet selon le dialecte.
    """
    import importlib.util
    from pathlib import Path

    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    found = sorted(versions.glob("0042_*.py"))
    assert len(found) == 1, "migration 0042 attendue"
    spec = importlib.util.spec_from_file_location("migration_0042", found[0])
    assert spec is not None  # fichier trouvé plus haut
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0042" and mod.down_revision == "0041"

    def run(dialect_name):
        calls = []

        class _Dialect:
            name = dialect_name

        class _Bind:
            dialect = _Dialect()

        class Op:
            def get_bind(self):
                return _Bind()

            def add_column(self, table, column):
                calls.append(("add_column", table, column.name))

            def drop_column(self, table, name):
                calls.append(("drop_column", table, name))

            def create_index(self, index_name, table_name, columns, **kw):
                calls.append(
                    (
                        "create_index",
                        index_name,
                        tuple(columns),
                        kw.get("unique", False),
                        str(kw.get("sqlite_where", "")),
                    )
                )

            def drop_index(self, index_name, table_name=None):
                calls.append(("drop_index", index_name, table_name))

            def create_foreign_key(
                self, constraint, table, referenced_table, local_cols, remote_cols, ondelete=None
            ):
                calls.append(
                    ("create_foreign_key", table, referenced_table, tuple(local_cols), ondelete)
                )

            def drop_constraint(self, constraint_name, table_name, type_=None):
                calls.append(("drop_constraint", constraint_name, table_name, type_))

            def create_unique_constraint(self, constraint_name, table_name, columns):
                calls.append(("create_unique_constraint", table_name, tuple(columns)))

        monkeypatch.setattr(mod, "op", Op())
        mod.upgrade()
        upgrade_calls = list(calls)
        calls.clear()
        mod.downgrade()
        return upgrade_calls, list(calls)

    UPGRADE_COMMON = [
        ("add_column", "projects", "triage_policy"),
        ("add_column", "article_predictions", "field_confidences"),
        ("add_column", "section_embeddings", "search_id"),
        ("create_index", "ix_section_embeddings_search_id", ("search_id",), False, ""),
        ("create_foreign_key", "section_embeddings", "searches", ("search_id",), "CASCADE"),
    ]
    # garde du corpus (search_id NULL) — NULLs non égaux dans l'unique 3 colonnes
    CORPUS = (
        "create_index",
        "uq_section_embeddings_corpus",
        ("article_id", "section_index"),
        True,
        "search_id IS NULL",
    )
    DOWNGRADE_TAIL = [
        ("drop_constraint", "fk_section_embeddings_search_id", "section_embeddings", "foreignkey"),
        ("drop_index", "ix_section_embeddings_search_id", "section_embeddings"),
        ("drop_column", "section_embeddings", "search_id"),
        ("drop_column", "article_predictions", "field_confidences"),
        ("drop_column", "projects", "triage_policy"),
    ]

    # Postgres : l'unique de 0039 est un index unique
    up, down = run("postgresql")
    assert up == UPGRADE_COMMON + [
        ("drop_index", "uq_section_embeddings_article_idx", "section_embeddings"),
        (
            "create_index",
            "uq_section_embeddings_article_idx",
            ("article_id", "section_index", "search_id"),
            True,
            "",
        ),
        CORPUS,
    ]
    assert (
        down
        == [
            ("drop_index", "uq_section_embeddings_corpus", "section_embeddings"),
            ("drop_index", "uq_section_embeddings_article_idx", "section_embeddings"),
            (
                "create_index",
                "uq_section_embeddings_article_idx",
                ("article_id", "section_index"),
                True,
                "",
            ),
        ]
        + DOWNGRADE_TAIL
    )

    # SQLite (base depuis la métadonnée) : l'unique est une contrainte de table
    up, down = run("sqlite")
    assert up == UPGRADE_COMMON + [
        ("drop_constraint", "uq_section_embeddings_article_idx", "section_embeddings", "unique"),
        (
            "create_unique_constraint",
            "section_embeddings",
            ("article_id", "section_index", "search_id"),
        ),
        CORPUS,
    ]
    assert (
        down
        == [
            ("drop_index", "uq_section_embeddings_corpus", "section_embeddings"),
            (
                "drop_constraint",
                "uq_section_embeddings_article_idx",
                "section_embeddings",
                "unique",
            ),
            ("create_unique_constraint", "section_embeddings", ("article_id", "section_index")),
        ]
        + DOWNGRADE_TAIL
    )


def test_migration_0043_run_name_and_definition_hash(monkeypatch):
    """0043 (after 0042): inference_jobs.name + inference_jobs.definition_hash
    (spec 2026-11-20-analyses-runs §1 — run name + frozen corpus definition)."""
    import importlib.util
    from pathlib import Path

    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    found = sorted(versions.glob("0043_*.py"))
    assert len(found) == 1, "migration 0043 attendue"
    spec = importlib.util.spec_from_file_location("migration_0043", found[0])
    assert spec is not None  # fichier trouvé plus haut
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0043" and mod.down_revision == "0042"

    added, dropped = [], []

    class Op:
        def add_column(self, table, column):
            added.append((table, column.name, column.nullable))

        def drop_column(self, table, name):
            dropped.append((table, name))

    monkeypatch.setattr(mod, "op", Op())
    mod.upgrade()
    assert sorted(added) == [
        ("inference_jobs", "definition_hash", True),
        ("inference_jobs", "name", True),
    ]
    mod.downgrade()
    assert sorted(dropped) == [
        ("inference_jobs", "definition_hash"),
        ("inference_jobs", "name"),
    ]


def test_migration_0046_model_api_key_hash(monkeypatch):
    """0046 (after 0045): model_registry.api_key_hash — String(64), nullable,
    NON-unique index (one key can serve several models) + backfill of the existing
    OPENAI_API rows (spec 2026-12-01-parallelisme-par-lead)."""
    import hashlib
    import importlib.util
    import uuid
    from pathlib import Path

    from app.core.crypto import encrypt_secret

    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    found = sorted(versions.glob("0046_*.py"))
    assert len(found) == 1, "migration 0046 attendue"
    spec = importlib.util.spec_from_file_location("migration_0046", found[0])
    assert spec is not None  # fichier trouvé plus haut
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0046" and mod.down_revision == "0045"

    added, indexes = [], []

    row_id = uuid.uuid4()
    enc = encrypt_secret("sk-backfill")
    updates = []

    class FakeConn:
        def execute(self, stmt, params=None):
            if str(stmt).lstrip().upper().startswith("SELECT"):

                class Rows:
                    def fetchall(self):
                        return [(row_id, enc)]

                return Rows()
            updates.append(params)
            return None

    conn = FakeConn()

    class Op:
        def add_column(self, table, column):
            added.append((table, column.name, column.nullable, column.type.length))

        def create_index(self, name, table, columns, unique=False, **kw):
            indexes.append((name, table, tuple(columns), unique))

        def drop_column(self, table, name):
            pass

        def drop_index(self, name, table):
            pass

        def get_context(self):
            class Ctx:
                connection = conn

            return Ctx()

    monkeypatch.setattr(mod, "op", Op())
    mod.upgrade()
    assert ("model_registry", "api_key_hash", True, 64) in added
    assert ("ix_model_registry_api_key_hash", "model_registry", ("api_key_hash",), False) in indexes
    # backfill: la clé chiffrée existante est déchiffrée puis hachée
    assert len(updates) == 1
    assert updates[0]["h"] == hashlib.sha256(b"sk-backfill").hexdigest()
    assert updates[0]["id"] == row_id


def test_migration_0047_pause_jobs_status(monkeypatch):
    """0047 (after 0046) : CHECK de statut ×3 recréés avec 'PAUSED' +
    import_jobs.resume_json (spec 2026-12-08-pause-reprise-jobs §5.2).
    Les deux dialectes : contrainte de table sur PG, batch (recreate) sur SQLite."""
    import importlib.util
    from pathlib import Path

    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    found = sorted(versions.glob("0047_*.py"))
    assert len(found) == 1, "migration 0047 attendue"
    spec = importlib.util.spec_from_file_location("migration_0047", found[0])
    assert spec is not None  # fichier trouvé plus haut
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0047" and mod.down_revision == "0046"

    def run(dialect_name):
        calls = []

        class _Dialect:
            name = dialect_name

        class _Bind:
            dialect = _Dialect()

        class Batch:
            def __init__(self, table):
                self._table = table

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def drop_constraint(self, constraint_name, type_=None):
                calls.append(("drop_constraint", constraint_name, self._table, type_))

            def create_check_constraint(self, constraint_name, condition, **kw):
                calls.append(("create_check", constraint_name, self._table, condition))

        class Op:
            def get_bind(self):
                return _Bind()

            def add_column(self, table, column):
                calls.append(("add_column", table, column.name, column.nullable))

            def drop_column(self, table, name):
                calls.append(("drop_column", table, name))

            def drop_constraint(self, constraint_name, table_name, type_=None):
                calls.append(("drop_constraint", constraint_name, table_name, type_))

            def create_check_constraint(self, constraint_name, table_name, condition, **kw):
                calls.append(("create_check", constraint_name, table_name, condition))

            def batch_alter_table(self, table_name, **kw):
                return Batch(table_name)

        monkeypatch.setattr(mod, "op", Op())
        mod.upgrade()
        up = list(calls)
        calls.clear()
        mod.downgrade()
        return up, list(calls)

    CONSTRAINTS = {"importjobstatus", "inferencejobstatus", "benchmarkstatus"}
    for dialect in ("postgresql", "sqlite"):
        up, down = run(dialect)
        # upgrade : resume_json + les 3 CHECK recréés AVEC PAUSED
        assert ("add_column", "import_jobs", "resume_json", True) in up
        checks = [c for c in up if c[0] == "create_check"]
        assert {c[1] for c in checks} == CONSTRAINTS
        assert all("'PAUSED'" in c[3] for c in checks)
        drops = [c for c in up if c[0] == "drop_constraint"]
        assert {c[1] for c in drops} == CONSTRAINTS
        # downgrade : colonne droppée + les 3 CHECK SANS PAUSED
        assert ("drop_column", "import_jobs", "resume_json") in down
        down_checks = [c for c in down if c[0] == "create_check"]
        assert {c[1] for c in down_checks} == CONSTRAINTS
        assert all("'PAUSED'" not in c[3] for c in down_checks)
        down_drops = [c for c in down if c[0] == "drop_constraint"]
        assert {c[1] for c in down_drops} == CONSTRAINTS


def test_migration_0048_predictionstatus_error(monkeypatch):
    """0048 (after 0047) : CHECK ``predictionstatus`` recréée avec la 4e valeur
    ``ERROR`` du modèle (spec 2026-12-17-fix-export-32k-et-statut-erreur §1) — sans
    elle, écrire une prédiction ERROR (article au JSON invalide) lève une
    CheckViolationError qui tue la tâche Celery (job zombie RUNNING).
    Fake-op : forme des appels seulement, aucune base n'est ouverte ; la CHECK
    Postgres n'est pas exercée en SQLite (tests créés depuis les métadonnées)."""
    import importlib.util
    from pathlib import Path

    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    found = sorted(versions.glob("0048_*.py"))
    assert len(found) == 1, "migration 0048 attendue"
    spec = importlib.util.spec_from_file_location("migration_0048", found[0])
    assert spec is not None  # fichier trouvé plus haut
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0048" and mod.down_revision == "0047"

    calls = []

    class Op:
        def drop_constraint(self, constraint_name, table_name, type_=None):
            calls.append(("drop_constraint", constraint_name, table_name, type_))

        def create_check_constraint(self, constraint_name, table_name, condition, **kw):
            calls.append(("create_check", constraint_name, table_name, condition))

    monkeypatch.setattr(mod, "op", Op())
    mod.upgrade()
    assert calls == [
        ("drop_constraint", "predictionstatus", "article_predictions", "check"),
        (
            "create_check",
            "predictionstatus",
            "article_predictions",
            "status IN ('AUTO_ACCEPTED', 'AUTO_REJECTED', 'NEEDS_HUMAN_REVIEW', 'ERROR')",
        ),
    ]
    calls.clear()
    mod.downgrade()
    assert calls == [
        ("drop_constraint", "predictionstatus", "article_predictions", "check"),
        (
            "create_check",
            "predictionstatus",
            "article_predictions",
            "status IN ('AUTO_ACCEPTED', 'AUTO_REJECTED', 'NEEDS_HUMAN_REVIEW')",
        ),
    ]
