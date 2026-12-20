"""SQLAlchemy 2.0 ORM models — the 12 tables of the spec (section 3)."""

import enum
import uuid
from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB as _PG_JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.schema import DefaultClause
from sqlalchemy.sql.elements import ClauseElement

from app.db.base import Base

# Portable JSON: generic JSON (SQLite/tests), JSONB on PostgreSQL.
JSONB = JSON().with_variant(_PG_JSONB, "postgresql")


class UserRole(enum.StrEnum):
    ADMIN = "ADMIN"
    RESEARCHER = "RESEARCHER"


class LanguageCode(enum.StrEnum):
    FR = "fr"
    EN = "en"
    DE = "de"
    ES = "es"


class ProjectStatus(enum.StrEnum):
    DRAFT = "DRAFT"
    FROZEN = "FROZEN"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"


class ImportJobStatus(enum.StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    # Mis en pause par le LEAD (spec 2026-12-08-pause-reprise-jobs) : reprise
    # depuis le checkpoint via resume_json ; ni « en cours » ni terminal.
    PAUSED = "PAUSED"


class ProjectMemberRole(enum.StrEnum):
    LEAD = "LEAD"
    ANNOTATOR = "ANNOTATOR"


class BackendType(enum.StrEnum):
    OLLAMA = "OLLAMA"
    LLAMA_CPP = "LLAMA_CPP"
    TRANSFORMERS = "TRANSFORMERS"
    ONNX_LOCAL = "ONNX_LOCAL"
    SYSTEMONE = "SYSTEMONE"
    OPENAI_API = "OPENAI_API"  # external OpenAI-compatible API (URL + key + model)


class BenchmarkStatus(enum.StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    # Mis en pause par le LEAD (spec 2026-12-08-pause-reprise-jobs) : les
    # prédictions déjà calculées sont sautées à la reprise.
    PAUSED = "PAUSED"


class PromptType(enum.StrEnum):
    INCLUSION = "INCLUSION"
    EXTRACTION = "EXTRACTION"


class PromptStatus(enum.StrEnum):
    DRAFT = "DRAFT"
    TESTED = "TESTED"
    PRODUCTION = "PRODUCTION"


class PredictionStatus(enum.StrEnum):
    AUTO_ACCEPTED = "AUTO_ACCEPTED"
    AUTO_REJECTED = "AUTO_REJECTED"
    NEEDS_HUMAN_REVIEW = "NEEDS_HUMAN_REVIEW"
    # Processing failed (invalid JSON / provider error): the article has no
    # usable prediction, but the failure is visible per-article (badge) instead
    # of a silent skip (the job keeps running, only the counter increments).
    ERROR = "ERROR"


class SettingScope(enum.StrEnum):
    GLOBAL = "GLOBAL"
    PROJECT = "PROJECT"
    USER = "USER"


def _enum(e: type[enum.Enum]) -> Enum:
    """Enum stored in a lengthless VARCHAR + CHECK (portable SQLite/PG), values = .value."""
    return Enum(
        e,
        native_enum=False,
        create_constraint=True,
        length=None,
        values_callable=lambda m: [x.value for x in m],
    )


class _UuidGenExpr(ClauseElement):
    """Database-side default: gen_random_uuid() on PG, NULL on SQLite (which rejects it)."""

    __visit_name__ = "uuid_gen_expr"


@compiles(_UuidGenExpr, "postgresql")
def _uuid_gen_pg(element, compiler, **kw):
    return "gen_random_uuid()"


@compiles(_UuidGenExpr, "sqlite")
def _uuid_gen_sqlite(element, compiler, **kw):
    return "NULL"


def _uuid_pk() -> dict:
    """UUID PK kwargs: Python default (uuid4) + database-side default (gen_random_uuid() on PG)."""
    return dict(
        primary_key=True,
        default=uuid.uuid4,
        server_default=DefaultClause(_UuidGenExpr()),
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    email: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String, nullable=False)
    full_name: Mapped[str | None] = mapped_column(String)
    role: Mapped[UserRole | None] = mapped_column(_enum(UserRole), server_default="RESEARCHER")
    language_preference: Mapped[LanguageCode | None] = mapped_column(
        _enum(LanguageCode), server_default="fr"
    )
    data_consent_given: Mapped[bool | None] = mapped_column(Boolean, server_default=text("false"))
    anonymized_hash: Mapped[str | None] = mapped_column(String)
    # Account disabled by an admin: no more login, data kept.
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    # Creator: can create projects. Otherwise an "invitee": exists only through the
    # projects they were invited to and is deleted when losing the last one
    # (cf. cleanup.purge_orphans).
    can_create_projects: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    # Incremented on password change / logout: revokes JWTs issued before.
    token_version: Mapped[int] = mapped_column(Integer, server_default=text("0"), default=0)
    # Personal API key (spec 2026-11-21 R1): sha256 hex digest only — the plaintext
    # key is returned once at generation and never stored or read back.
    api_key_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    api_key_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    @property
    def may_create_projects(self) -> bool:
        return self.role == UserRole.ADMIN or bool(self.can_create_projects)

    @property
    def api_key_set(self) -> bool:
        return self.api_key_hash is not None

    created_projects: Mapped[list["Project"]] = relationship(
        back_populates="creator", passive_deletes=True
    )
    memberships: Mapped[list["ProjectMember"]] = relationship(
        back_populates="user", passive_deletes=True
    )
    annotations: Mapped[list["HumanAnnotation"]] = relationship(
        back_populates="user", passive_deletes=True
    )
    settings: Mapped[list["SystemSettings"]] = relationship(
        back_populates="user", passive_deletes=True
    )


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    title: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    status: Mapped[ProjectStatus | None] = mapped_column(
        _enum(ProjectStatus), server_default="DRAFT"
    )
    default_language: Mapped[LanguageCode | None] = mapped_column(
        _enum(LanguageCode), server_default="en"
    )
    # Article parts fed to the models (kinds, cf. app.article_text); NULL = ["methods"].
    text_sections: Mapped[list[str] | None] = mapped_column(JSONB)
    # Question posed to the models + answer fields (cf. app.schema); NULL = historical schema.
    question: Mapped[str | None] = mapped_column(Text)
    # Text windows read per article by the decision models (NULL = default).
    read_windows: Mapped[int | None] = mapped_column(Integer)
    fields: Mapped[list[dict] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Retention: "Keep" (counts as activity) and date of the inactivity deletion
    # warning (cf. app.maintenance).
    kept_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retention_warned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Triage thresholds (spec 2026-11-09-triage-seuils-fonds-champs R1):
    # {"accept": 0.7|0.85|0.9|null, "reject": 0.1|0.15|0.25|null}; NULL = default 0.85/0.15.
    triage_policy: Mapped[dict | None] = mapped_column(JSONB)

    creator: Mapped["User | None"] = relationship(back_populates="created_projects")
    members: Mapped[list["ProjectMember"]] = relationship(
        back_populates="project", passive_deletes=True
    )
    articles: Mapped[list["Article"]] = relationship(back_populates="project", passive_deletes=True)
    benchmark_runs: Mapped[list["BenchmarkRun"]] = relationship(
        back_populates="project", passive_deletes=True
    )
    prompt_templates: Mapped[list["PromptTemplate"]] = relationship(
        back_populates="project", passive_deletes=True
    )
    gold_articles: Mapped[list["GoldArticle"]] = relationship(
        back_populates="project", passive_deletes=True
    )
    settings: Mapped[list["SystemSettings"]] = relationship(
        back_populates="project", passive_deletes=True
    )
    import_jobs: Mapped[list["ImportJob"]] = relationship(
        back_populates="project", passive_deletes=True
    )
    inference_jobs: Mapped[list["InferenceJob"]] = relationship(
        back_populates="project", passive_deletes=True
    )
    watches: Mapped[list["Watch"]] = relationship(back_populates="project", passive_deletes=True)


class ProjectMember(Base):
    __tablename__ = "project_members"

    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role_in_project: Mapped[ProjectMemberRole | None] = mapped_column(
        _enum(ProjectMemberRole), server_default="ANNOTATOR"
    )

    project: Mapped["Project"] = relationship(back_populates="members")
    user: Mapped["User"] = relationship(back_populates="memberships")


class Article(Base):
    __tablename__ = "articles"
    __table_args__ = (
        Index("ix_articles_project_id", "project_id"),
        # M2: deduplication on re-import — one article per (project_id, pmid).
        # Partial (pmid non-NULL): articles without a pmid are not affected.
        Index(
            "uq_articles_project_pmid",
            "project_id",
            "pmid",
            unique=True,
            postgresql_where=text("pmid IS NOT NULL"),
            sqlite_where=text("pmid IS NOT NULL"),
        ),
        # Phase 2 multi-sources: general identity (project_id, source, native_id); the PMID
        # uniqueness is kept (universal identifier that other sources provide).
        Index(
            "uq_articles_project_source_native",
            "project_id",
            "source",
            "native_id",
            unique=True,
            postgresql_where=text("native_id IS NOT NULL"),
            sqlite_where=text("native_id IS NOT NULL"),
        ),
        # Upload dedup (migration 0035): same file (sha256) in one project → one article.
        # PARTIAL on origin='upload': for import origins origin_ref is the import job id,
        # shared by every article of the job (a global unique constraint broke staging).
        Index(
            "uq_article_project_origin_ref",
            "project_id",
            "origin",
            "origin_ref",
            unique=True,
            postgresql_where=text("origin = 'upload' AND origin_ref IS NOT NULL"),
            sqlite_where=text("origin = 'upload' AND origin_ref IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE")
    )
    # Database that provided the record (pubmed | crossref | file…) and its native identifier (PMID,
    # normalized DOI…). NULL: old data without a PMID whose source was never noted.
    source: Mapped[str | None] = mapped_column(String)
    native_id: Mapped[str | None] = mapped_column(String)
    pmid: Mapped[str | None] = mapped_column(String)
    pmcid: Mapped[str | None] = mapped_column(String)
    doi: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(Text)
    abstract: Mapped[str | None] = mapped_column(Text)
    methods_text: Mapped[str | None] = mapped_column(Text)
    # PMC full text split by section: [{"title", "kind", "text"}] (kind: cf. app.article_text).
    sections: Mapped[list[dict] | None] = mapped_column(JSONB)
    # Why there is no full text (e.g. "preprint_not_archived": the author's license
    # forbidding PMC archiving); erased as soon as a text is found.
    fulltext_note: Mapped[str | None] = mapped_column(String)
    fulltext_source: Mapped[str | None] = mapped_column(String)  # pmc | europepmc | pdf[:version]
    fulltext_url: Mapped[str | None] = mapped_column(String)  # public link to the text / PDF
    journal: Mapped[str | None] = mapped_column(String)
    pub_date: Mapped[str | None] = mapped_column(String)  # ISO partiel : 2024, 2024-05, 2024-05-12
    pub_year: Mapped[int | None] = mapped_column(Integer)
    authors: Mapped[list[str] | None] = mapped_column(
        JSONB
    )  # « Nom Initiales », ordre de l'article
    pub_types: Mapped[list[str] | None] = mapped_column(JSONB)  # Review, Journal Article…
    # m3: free-form VARCHAR (not an enum) — languages outside en/fr/de/es keep their
    # raw PubMed label (e.g. "Italian"); no forced 'en' (spec §3: VARCHAR).
    original_language: Mapped[str | None] = mapped_column(String, server_default="en")
    # Where the article comes from: <source> (search: pubmed…) | references
    # (imported list) | citation
    # (citation chaining). NULL: earlier import. ``origin_seeds``: number of seed
    # articles that cite it or that it cites; ``origin_ref``: id of the import job.
    origin: Mapped[str | None] = mapped_column(String)
    origin_seeds: Mapped[int | None] = mapped_column(Integer)
    origin_ref: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    project: Mapped["Project | None"] = relationship(back_populates="articles")
    gold_articles: Mapped[list["GoldArticle"]] = relationship(
        back_populates="article", passive_deletes=True
    )
    predictions: Mapped[list["ArticlePrediction"]] = relationship(
        back_populates="article", passive_deletes=True
    )
    annotations: Mapped[list["HumanAnnotation"]] = relationship(
        back_populates="article", passive_deletes=True
    )


class ArticleFile(Base):
    """Kept PDF of an article (manual upload or open copy found): RO-Crate material."""

    __tablename__ = "article_files"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("articles.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ExportJob(Base):
    """Background export (RO-Crate zip or Excel xlsx): the file is written to
    EXPORT_DIR (shared volume)."""

    __tablename__ = "export_jobs"
    __table_args__ = (Index("ix_export_jobs_project_id", "project_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )  # destinataire de l'e-mail de fin
    # Exported search (NULL = the project's initial search).
    search_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="CASCADE")
    )
    # crate | xlsx — family of the generated file (migration 0049).
    kind: Mapped[str] = mapped_column(String, nullable=False, server_default="crate")
    # PENDING | RUNNING | COMPLETED | FAILED
    status: Mapped[str] = mapped_column(String, server_default="PENDING")
    # {done, total} while RUNNING, then {size, articles, pdf, text}
    result_json: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    filename: Mapped[str | None] = mapped_column(String)  # zip name in EXPORT_DIR
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ModelRegistry(Base):
    __tablename__ = "model_registry"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    backend_type: Mapped[BackendType | None] = mapped_column(
        _enum(BackendType), server_default="OLLAMA"
    )
    model_identifier: Mapped[str] = mapped_column(String, nullable=False)
    ram_usage_mb: Mapped[int | None] = mapped_column(Integer)
    is_active: Mapped[bool | None] = mapped_column(Boolean, server_default=text("true"))
    api_key_enc: Mapped[bytes | None] = mapped_column(LargeBinary)  # OPENAI_API: encrypted key
    # Lock identity (spec 2026-12-01-parallelisme-par-lead): sha256 hex of the
    # plaintext key. NOT unique: one key can serve several model entries. NULL =
    # no key (public endpoint — every caller of the entry shares one stream).
    api_key_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    # Owner (external model defined by a user); NULL = platform model.
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE")
    )
    # Soft delete (spec 2026-12-20-corbeille-commune R1/R8): DELETE stamps this, the
    # trash keeps the row 30 days. OLLAMA weights are removed AT THE PURGE only (R4)
    # — a soft-deleted model stays restorable with its weights.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )


class ModelShare(Base):
    """Usage right of a model for a user, or for all LEADs of a project."""

    __tablename__ = "model_shares"
    __table_args__ = (
        Index("ix_model_shares_model_id", "model_id"),
        Index("ix_model_shares_user_id", "user_id"),
        Index("ix_model_shares_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    model_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("model_registry.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE")
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Invitation(Base):
    """Pending registration invitation (admin list, resend, revocation)."""

    __tablename__ = "invitations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    email: Mapped[str] = mapped_column(String, nullable=False, index=True)
    language: Mapped[str] = mapped_column(String, server_default="fr")
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE")
    )
    role: Mapped[str | None] = mapped_column(String)
    # Account created by this invitation: project creator (admin invite) or invitee.
    can_create_projects: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PasswordReset(Base):
    """Password reset request: only the SHA-256 hash of the token is stored
    (the raw token goes in the email only)."""

    __tablename__ = "password_resets"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BenchmarkRun(Base):
    __tablename__ = "benchmark_runs"
    __table_args__ = (Index("ix_benchmark_runs_project_id", "project_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE")
    )
    prompt_template_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # Search whose lot serves as the test bench (NULL = initial search).
    search_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="CASCADE")
    )
    # Compared variants: [{name, prompt_template_id | system_prompt | None (= generated)}].
    variants: Mapped[list[dict] | None] = mapped_column(JSONB)
    # {use_gold: validate against the gold, gold_examples: k gold examples in the prompt}
    options: Mapped[dict | None] = mapped_column(JSONB)
    models_tested: Mapped[list[str] | None] = mapped_column(JSONB)
    progress: Mapped[dict | None] = mapped_column(JSONB)  # {done, total} while RUNNING
    status: Mapped[BenchmarkStatus | None] = mapped_column(
        _enum(BenchmarkStatus), server_default="PENDING"
    )
    # Launcher (activity log, spec 2026-11-03); NULL: jobs predating the feature.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Soft delete (spec 2026-12-20-corbeille-commune R1/R9): a finished run's DELETE
    # stamps this; the trash keeps results/predictions (FK CASCADE fires at the purge).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )

    project: Mapped["Project | None"] = relationship(back_populates="benchmark_runs")
    results: Mapped[list["BenchmarkResult"]] = relationship(
        back_populates="benchmark_run", passive_deletes=True
    )


class BenchmarkResult(Base):
    __tablename__ = "benchmark_results"
    __table_args__ = (Index("ix_benchmark_results_benchmark_run_id", "benchmark_run_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    benchmark_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("benchmark_runs.id", ondelete="CASCADE")
    )
    model_name: Mapped[str] = mapped_column(String, nullable=False)
    variant: Mapped[str | None] = mapped_column(String)  # variante de prompt (NULL = unique)
    n_scored: Mapped[int | None] = mapped_column(Integer)  # scored articles (gold without examples)
    # Metrics per item, confusion matrix, agreement between variants…
    details: Mapped[dict | None] = mapped_column(JSONB)
    execution_time_seconds: Mapped[float | None] = mapped_column(Float)
    accuracy: Mapped[float | None] = mapped_column(Float)
    precision_score: Mapped[float | None] = mapped_column(Float)
    recall_score: Mapped[float | None] = mapped_column(Float)
    f1_score: Mapped[float | None] = mapped_column(Float)

    benchmark_run: Mapped["BenchmarkRun | None"] = relationship(back_populates="results")


class BenchmarkPrediction(Base):
    """Answer of a variant (model × prompt) for an article of the test bench: side-by-side
    comparison, disagreements, metric recompute without re-running the models."""

    __tablename__ = "benchmark_predictions"
    __table_args__ = (Index("ix_benchmark_predictions_run_id", "benchmark_run_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    benchmark_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("benchmark_runs.id", ondelete="CASCADE"), nullable=False
    )
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    model_name: Mapped[str] = mapped_column(String, nullable=False)
    variant: Mapped[str | None] = mapped_column(String)
    decision_json: Mapped[dict | None] = mapped_column(JSONB)
    confidence_score: Mapped[float | None] = mapped_column(Float)
    error: Mapped[str | None] = mapped_column(String)  # ex. invalid_json
    seconds: Mapped[float | None] = mapped_column(Float)


class BenchmarkVote(Base):
    """Human preference vote on a benchmark article: which variant (model × prompt)
    does this member prefer? One vote per member per article, modifiable."""

    __tablename__ = "benchmark_votes"
    __table_args__ = (
        Index("ix_benchmark_votes_run_id", "benchmark_run_id"),
        UniqueConstraint(
            "benchmark_run_id", "article_id", "user_id", name="uq_benchmark_votes_run_article_user"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    benchmark_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("benchmark_runs.id", ondelete="CASCADE"), nullable=False
    )
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    model_name: Mapped[str] = mapped_column(String, nullable=False)
    variant: Mapped[str | None] = mapped_column(String)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PromptTemplate(Base):
    __tablename__ = "prompt_templates"
    __table_args__ = (Index("ix_prompt_templates_project_id", "project_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE")
    )
    version_number: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str | None] = mapped_column(String)
    system_prompt: Mapped[str | None] = mapped_column(Text)
    user_prompt_schema: Mapped[str | None] = mapped_column(Text)
    prompt_type: Mapped[PromptType | None] = mapped_column(
        _enum(PromptType), server_default="EXTRACTION"
    )
    status: Mapped[PromptStatus | None] = mapped_column(_enum(PromptStatus), server_default="DRAFT")

    project: Mapped["Project | None"] = relationship(back_populates="prompt_templates")


class Search(Base):
    """A search: one (or several) questions posed to a lot of the project's articles.

    It carries its own question, its answer items and its text parts read; its
    predictions, re-reads, analyses and references (gold) are attached to it. The lot is either
    the whole corpus (``lot_all``, dynamic) or a frozen list (``search_articles``), for
    example "the articles where search X answered yes" (``parent_id`` + ``parent_spec``).
    """

    __tablename__ = "searches"
    __table_args__ = (Index("ix_searches_project_id", "project_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    question: Mapped[str | None] = mapped_column(Text)
    fields: Mapped[list[dict] | None] = mapped_column(JSONB)
    text_sections: Mapped[list[str] | None] = mapped_column(JSONB)
    read_windows: Mapped[int | None] = mapped_column(Integer)
    # Fingerprint of (question, items): same fingerprint = same question, shared references.
    definition_hash: Mapped[str | None] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String, server_default="standard", default="standard")
    is_default: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    lot_all: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="SET NULL")
    )
    parent_spec: Mapped[dict | None] = mapped_column(JSONB)
    # Scheduled analysis: {model, prefilter_model, instructions, selection, error?}. The lot
    # does not exist yet: computed when the origin search has finished (cf. app.scheduler).
    schedule: Mapped[dict | None] = mapped_column(JSONB)
    schedule_state: Mapped[str | None] = mapped_column(String)  # waiting | started | failed
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    watches: Mapped[list["Watch"]] = relationship(back_populates="search", passive_deletes=True)


class SearchArticle(Base):
    """Frozen lot of a search (absent when ``Search.lot_all``)."""

    __tablename__ = "search_articles"

    search_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="CASCADE"), primary_key=True
    )
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class GoldArticle(Base):
    __tablename__ = "gold_articles"
    __table_args__ = (
        Index("ix_gold_articles_project_id", "project_id"),
        Index("ix_gold_articles_article_id", "article_id"),
        # One gold per (search, article) — PARTIAL (spec 2026-12-20-corbeille-commune
        # R7): a soft-deleted reference no longer occupies the constraint, so the same
        # pair can be re-added; restoring over an active twin is refused (409).
        Index(
            "uq_gold_articles_search_article",
            "search_id",
            "article_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE")
    )
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("articles.id", ondelete="CASCADE")
    )
    ground_truth_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # Search (hence question) this is the reference of; NULL = the project's default search.
    search_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="CASCADE"), index=True
    )
    # Origin re-read (back link to the card) and re-reader; frozen copy of the answers.
    source_annotation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("human_annotations.id", ondelete="SET NULL")
    )
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    # Soft delete (spec 2026-12-20-corbeille-commune R1/R7): DELETE stamps this, the
    # trash keeps the row 30 days; the partial unique index above frees the pair.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )

    project: Mapped["Project | None"] = relationship(back_populates="gold_articles")
    article: Mapped["Article | None"] = relationship(back_populates="gold_articles")


class ArticlePrediction(Base):
    __tablename__ = "article_predictions"
    __table_args__ = (
        Index("ix_article_predictions_article_id", "article_id"),
        Index("ix_article_predictions_prompt_template_id", "prompt_template_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("articles.id", ondelete="CASCADE")
    )
    prompt_template_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("prompt_templates.id")
    )
    model_used: Mapped[str] = mapped_column(String, nullable=False)
    # Frozen at prediction time (registry renamable/deletable, tag re-pullable);
    # NULL = old data or version not recorded.
    model_identifier: Mapped[str | None] = mapped_column(String)
    model_version: Mapped[str | None] = mapped_column(String)
    decision_json: Mapped[dict | None] = mapped_column(JSONB)
    confidence_score: Mapped[float | None] = mapped_column(Float)
    evidence_quotes: Mapped[list[str] | None] = mapped_column(JSONB)
    # Per-field confidences {field_key: float} (spec 2026-11-09-triage-seuils
    # §2); NULL = old predictions (R2, no retroactivity).
    field_confidences: Mapped[dict | None] = mapped_column(JSONB)
    # Search that produced it; NULL = the project's default search (old data).
    search_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="CASCADE"), index=True
    )
    # Job that produced it (re-run comparison, spec 2026-11-07); NULL = legacy /
    # predictions created outside a job.
    inference_job_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("inference_jobs.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[PredictionStatus | None] = mapped_column(
        _enum(PredictionStatus), server_default="NEEDS_HUMAN_REVIEW"
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    article: Mapped["Article | None"] = relationship(back_populates="predictions")


class HumanAnnotation(Base):
    __tablename__ = "human_annotations"
    __table_args__ = (
        Index("ix_human_annotations_article_id", "article_id"),
        Index("ix_human_annotations_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("articles.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    annotator_hash: Mapped[str | None] = mapped_column(String)
    # Search (question) this re-read answers; NULL = default search.
    search_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="CASCADE"), index=True
    )
    # Blind re-read: done without seeing the model's prediction.
    blind: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    decision_json: Mapped[dict | None] = mapped_column(JSONB)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    article: Mapped["Article | None"] = relationship(back_populates="annotations")
    user: Mapped["User | None"] = relationship(back_populates="annotations")


class SystemSettings(Base):
    __tablename__ = "system_settings"
    __table_args__ = (
        UniqueConstraint("scope", "project_id", "user_id", "key_name"),
        # The UNIQUE constraint above has NULL holes (SQLite/PG: NULL != NULL in
        # UNIQUE): a GLOBAL duplicate (project_id=NULL, user_id=NULL) would pass. The
        # partial unique indexes below close these holes, scope by scope.
        Index(
            "uq_settings_global",
            "key_name",
            unique=True,
            postgresql_where=text("scope = 'GLOBAL' AND project_id IS NULL AND user_id IS NULL"),
            sqlite_where=text("scope = 'GLOBAL' AND project_id IS NULL AND user_id IS NULL"),
        ),
        Index(
            "uq_settings_project",
            "project_id",
            "key_name",
            unique=True,
            postgresql_where=text("scope = 'PROJECT' AND user_id IS NULL"),
            sqlite_where=text("scope = 'PROJECT' AND user_id IS NULL"),
        ),
        Index(
            "uq_settings_user",
            "user_id",
            "key_name",
            unique=True,
            postgresql_where=text("scope = 'USER' AND project_id IS NULL"),
            sqlite_where=text("scope = 'USER' AND project_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    scope: Mapped[SettingScope] = mapped_column(_enum(SettingScope), server_default="GLOBAL")
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE")
    )
    key_name: Mapped[str] = mapped_column(String, nullable=False)
    value_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    is_secret: Mapped[bool | None] = mapped_column(Boolean, server_default=text("false"))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    project: Mapped["Project | None"] = relationship(back_populates="settings")
    user: Mapped["User | None"] = relationship(back_populates="settings")


class ImportJob(Base):
    """PubMed import job (lot 4A): persists the query + status + result.

    MODULE 6 (reproducibility): the exact PubMed query is kept here.
    """

    __tablename__ = "import_jobs"
    __table_args__ = (Index("ix_import_jobs_project_id", "project_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE")
    )
    query: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str | None] = mapped_column(String, server_default="import")  # import | fulltext
    # Database queried (pubmed…); NULL: references (mixed sources), crate, full text.
    source: Mapped[str | None] = mapped_column(String)
    job_id: Mapped[str | None] = mapped_column(String)  # id Celery du task
    status: Mapped[ImportJobStatus | None] = mapped_column(
        _enum(ImportJobStatus), server_default="PENDING"
    )
    result_json: Mapped[dict | None] = mapped_column(JSONB)
    # Re-queue parameters for pause/resume (spec 2026-12-08-pause-reprise-jobs R4):
    # exact task arguments, written when the row is created. NULL = not re-runnable
    # (crate/connector jobs, legacy rows) — pause stays possible, resume is refused.
    resume_json: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    # Launcher (activity log, spec 2026-11-03); NULL: jobs predating the feature.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Bumped by every progress commit: the stuck-import sweep reads "no progress since".
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    project: Mapped["Project | None"] = relationship(back_populates="import_jobs")


class InferenceJobStatus(enum.StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    # Mis en pause par le LEAD (spec 2026-12-08-pause-reprise-jobs) : reprise
    # via resume_after (les prédictions déjà faites sont sautées).
    PAUSED = "PAUSED"


class InferenceJob(Base):
    """Mass inference job (MODULE 4, lot 5): status + key statistics.

    MODULE 6 (reproducibility): the prompt + model used are kept.
    In-app notifications: the frontend polls ``GET /projects/{id}/inference``.
    """

    __tablename__ = "inference_jobs"
    __table_args__ = (Index("ix_inference_jobs_project_id", "project_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE")
    )
    prompt_template_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("prompt_templates.id")
    )
    model_used: Mapped[str] = mapped_column(String, nullable=False)
    # Optional stage 1 (ONNX encoder on abstracts); NULL = no prefilter.
    prefilter_model: Mapped[str | None] = mapped_column(String)
    # Frozen snapshot at start: {"main": snap, "prefilter": snap | None} with
    # snap = {name, backend, identifier, version, ...}; NULL = old job.
    model_info: Mapped[dict | None] = mapped_column(JSONB)
    search_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="CASCADE"), index=True
    )
    # {gold_examples: k gold examples in the prompt, validate_with_gold: bool}
    options: Mapped[dict | None] = mapped_column(JSONB)
    # Run name (stripped, ≤ 100 chars); NULL = run predating the feature (legacy).
    # Uniqueness per search is enforced at the API level only (no DB constraint).
    name: Mapped[str | None] = mapped_column(String(100))
    # Frozen copy of Search.definition_hash at creation (the corpus definition
    # analyzed); NULL when the search has no hash. Never recomputed after the fact.
    definition_hash: Mapped[str | None] = mapped_column(String(32))
    # Resuming an interrupted job: articles already predicted since this date are skipped.
    resume_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[InferenceJobStatus | None] = mapped_column(
        _enum(InferenceJobStatus), server_default="PENDING"
    )
    result_json: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    # Launcher (activity log, spec 2026-11-03); NULL: jobs predating the feature.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    project: Mapped["Project | None"] = relationship(back_populates="inference_jobs")


class WatchStatus(enum.StrEnum):
    """Corpus watch (spec 2026-11-07-veille-automatisee): active / paused."""

    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"


class Watch(Base):
    """Corpus watch: re-run a source query, import + analyze the new articles
    against a search's criteria, and alert the lead when some match.

    The human review is unchanged: imported articles (``origin="watch"``) enter
    the project and follow the existing review flow. The watch is an alert, not
    a silent acceptance. ``inference_job_id`` links the watch to the inference
    job it launched so the post-inference hook can evaluate matches + e-mail.
    """

    __tablename__ = "watches"
    __table_args__ = (Index("ix_watches_project_id", "project_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    search_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[str] = mapped_column(
        String, nullable=False
    )  # pubmed | europepmc | openalex | hal
    query: Mapped[str] = mapped_column(Text, nullable=False)  # the unbounded query
    date_from: Mapped[date | None] = mapped_column(Date)
    match_threshold: Mapped[float | None] = mapped_column(
        Float
    )  # None = project default (legacy watches only)
    notify_all: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    # Configurable alert criteria (spec 2026-11-08-criteres-veille). None =
    # legacy rule (primary field positive OR confidence >= match_threshold).
    criteria: Mapped[list | None] = mapped_column(JSONB)
    combine: Mapped[str | None] = mapped_column(String)  # "AND" (default) | "OR"
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_matched: Mapped[dict | None] = mapped_column(JSONB)
    inference_job_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("inference_jobs.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[WatchStatus] = mapped_column(
        _enum(WatchStatus), server_default="ACTIVE", default=WatchStatus.ACTIVE
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Soft delete (spec 2026-12-20-veille-suppression-annulable): DELETE stamps this,
    # the trash keeps the row 30 days, the daily beat hard-deletes it past retention.
    # Nullable without server_default — existing watches stay active, no backfill (R7).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Who stamped the delete (spec 2026-12-20-corbeille-commune R1): « Supprimé par X ».
    # SET NULL: an admin purge of the user leaves the trace, anonymized.
    deleted_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )

    project: Mapped["Project"] = relationship(back_populates="watches")
    search: Mapped["Search"] = relationship(back_populates="watches")


#: RAG: embedding dimension of the default local model
#: (paraphrase-multilingual-MiniLM-L12-v2, 384-dim).
#: Changing the embedding model to a different dimension requires a new migration.
EMBEDDING_DIM = 384


class SectionEmbedding(Base):
    """RAG (spec 2026-11-07): one vector per corpus section.

    ``content_hash`` (sha256 of the section text) + ``embedding_model`` are the
    idempotency keys of the vectorization pipeline: a section is (re)vectorized
    only when its text or the model changed. The HNSW index lives in the
    migration (PostgreSQL-only), not in the model metadata.
    """

    __tablename__ = "section_embeddings"
    __table_args__ = (
        Index("ix_section_embeddings_article_id", "article_id"),
        # One vector per (article, section, analysis) (spec 2026-11-09-sous-analyse-
        # criteres, migration 0042 cumulative). Corpus rows (search_id NULL) are
        # guarded by the partial index below: NULLs are not equal in the 3-column
        # unique index, and the partial index keeps the vectorize concurrency guard
        # for the corpus on both PostgreSQL and SQLite.
        UniqueConstraint(
            "article_id", "section_index", "search_id", name="uq_section_embeddings_article_idx"
        ),
        Index(
            "uq_section_embeddings_corpus",
            "article_id",
            "section_index",
            unique=True,
            postgresql_where=text("search_id IS NULL"),
            sqlite_where=text("search_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, **_uuid_pk())
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    section_index: Mapped[int] = mapped_column(Integer, nullable=False)
    section_title: Mapped[str | None] = mapped_column(String)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIM).with_variant(JSON(), "sqlite")
    )
    embedding_model: Mapped[str] = mapped_column(String, nullable=False)
    # Analysis owning this vector (spec 2026-11-09-sous-analyse-criteres);
    # NULL = corpus embedding (convention unchanged).
    search_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("searches.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class VectorizeProgress(Base):
    """Live progress of a corpus (re)indexing run (« indexation visible »).

    One row per project, upserted by the vectorize task: RUNNING with
    ``total`` = sections to (re)embed at start, ``done`` incremented per batch,
    then DONE/ERROR. ``indexed`` is NOT derived from this row — it is the
    cheap ``exists(SectionEmbedding)`` read, so a legacy corpus (embedded
    before this table existed) still reports indexed.
    """

    __tablename__ = "vectorize_progress"

    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String, nullable=False, default="IDLE")
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    model: Mapped[str | None] = mapped_column(String)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
