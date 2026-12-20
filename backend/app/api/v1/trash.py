"""Corbeille commune (spec 2026-12-20-corbeille-commune-generalisation §3).

``GET /api/v1/trash`` : agrège les éléments soft-deletés ACCESSIBLES à l'appelant
(R5) — veilles/gold/benchmarks par membership projet (ADMIN : tout), modèles par
``owner_id`` (ADMIN : tout ; un partage d'utilisation ne donne pas accès à la
corbeille). Tri par ``deletedAt`` décroissant, sans pagination (corbeille 30 j,
volume borné) ; le filtre de recherche est client-side (R6). Les endpoints
per-projet existants (``/projects/{id}/watches/deleted`` …) restent inchangés.
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.db.models import (
    Article,
    BenchmarkRun,
    GoldArticle,
    ModelRegistry,
    ProjectMember,
    User,
    UserRole,
    Watch,
)
from app.sources import source_name

router = APIRouter(prefix="/trash", tags=["trash"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_user)]


async def _deleter_names(db: AsyncSession, rows: list) -> dict:
    """``deleted_by`` → nom affiché (``full_name or email``). Une ligne estampillée
    avant la colonne (R12) ou dont l'utilisateur est purgé (FK SET NULL) → absent."""
    ids = {r.deleted_by for r in rows if r.deleted_by is not None}
    if not ids:
        return {}
    users = (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()
    return {u.id: (u.full_name or u.email) for u in users}


def _item(kind: str, row, label: str, names: dict) -> dict:
    # model_registry n'a pas de project_id → getattr par défaut None : son restore
    # n'est pas projeté (R5 owner/admin) ; watches/gold/benchmarks portent le leur.
    pid = getattr(row, "project_id", None)
    return {
        "type": kind,
        "id": str(row.id),
        "label": label,
        "deletedAt": row.deleted_at.isoformat() if row.deleted_at else None,
        "deletedBy": names.get(row.deleted_by),
        "projectId": str(pid) if pid is not None else None,
    }


def _benchmark_label(run: BenchmarkRun) -> str:
    """Description du run, même convention que la liste frontend : « n variante(s)
    · date » (le nombre de variantes vaut 1 quand le run en a aucune)."""
    n = max(1, len(run.variants or []))
    when = f" · {run.created_at:%Y-%m-%d}" if run.created_at else ""
    return f"{n} variante{'s' if n > 1 else ''}{when}"


@router.get("")
async def list_trash(db: DbDep, user: UserDep) -> dict:
    admin = user.role == UserRole.ADMIN
    # Construit même pour l'admin (jamais exécuté : le filtre projet n'est alors
    # pas référencé) — un select paresseux ne coûte rien.
    my_projects = select(ProjectMember.project_id).where(ProjectMember.user_id == user.id)

    watches = (
        (
            await db.execute(
                select(Watch).where(
                    Watch.deleted_at.is_not(None),
                    *([] if admin else [Watch.project_id.in_(my_projects)]),
                )
            )
        )
        .scalars()
        .all()
    )
    golds = (
        await db.execute(
            select(GoldArticle, Article.title, Article.pmid)
            .join(Article, GoldArticle.article_id == Article.id)
            .where(
                GoldArticle.deleted_at.is_not(None),
                *([] if admin else [GoldArticle.project_id.in_(my_projects)]),
            )
        )
    ).all()
    runs = (
        (
            await db.execute(
                select(BenchmarkRun).where(
                    BenchmarkRun.deleted_at.is_not(None),
                    *([] if admin else [BenchmarkRun.project_id.in_(my_projects)]),
                )
            )
        )
        .scalars()
        .all()
    )
    # R5 : les modèles passent par owner_id — un ModelShare ne donne PAS la corbeille.
    models = (
        (
            await db.execute(
                select(ModelRegistry).where(
                    ModelRegistry.deleted_at.is_not(None),
                    *(() if admin else (ModelRegistry.owner_id == user.id,)),
                )
            )
        )
        .scalars()
        .all()
    )

    gold_rows = [g for g, _title, _pmid in golds]
    names = await _deleter_names(db, [*watches, *gold_rows, *runs, *models])

    # Tri par deleted_at décroissant côté Python (4 requêtes hétérogènes).
    # deleted_at est non NULL (filtré) ; le garde None ne rattrape jamais — il
    # garde le tri typé. SQLite stocke sans offset (naive = UTC), PostgreSQL
    # rend aware : on normalise avant de comparer.
    def _utc(when: datetime | None) -> datetime:
        if when is None:
            return datetime.min.replace(tzinfo=UTC)
        return when if when.tzinfo is not None else when.replace(tzinfo=UTC)

    items: list[tuple[datetime | None, dict]] = []
    for w in watches:
        label = f"{source_name(w.source) or w.source} — {w.query}"
        items.append((w.deleted_at, _item("watches", w, label, names)))
    for g, title, pmid in golds:
        items.append((g.deleted_at, _item("gold", g, title or pmid or "", names)))
    for r in runs:
        items.append((r.deleted_at, _item("benchmarks", r, _benchmark_label(r), names)))
    for m in models:
        items.append((m.deleted_at, _item("models", m, m.name, names)))

    items.sort(key=lambda pair: _utc(pair[0]), reverse=True)
    return {"items": [item for _when, item in items]}
