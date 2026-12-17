"""Team invitation by email + XLSX export of the project."""

import asyncio
import io

import pytest
from conftest import LEGACY_FIELDS
from openpyxl import load_workbook
from sqlalchemy import select

from app.core.security import decode_invite_token
from app.db.models import (
    Article,
    ArticlePrediction,
    HumanAnnotation,
    PredictionStatus,
    Project,
    ProjectMember,
    ProjectMemberRole,
)
from app.inference import OpenAICompatibleService
from app.searches import ensure_default_search


@pytest.fixture
async def lead_project(session, researcher_user, client, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(
        title="Revue test",
        created_by=researcher_user.id,
        question="Q ?",
        fields=LEGACY_FIELDS,
    )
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
def with_mailer(monkeypatch, mock_mailer):
    async def fake(db):
        return mock_mailer

    monkeypatch.setattr("app.api.v1.team.mailer_from_db", fake)
    return mock_mailer


async def test_invite_unknown_email_sends_register_link_then_joins(
    client, lead_project, with_mailer
):
    resp = await client.post(
        f"/api/v1/projects/{lead_project.id}/members/invite",
        json={"email": "new@lab.fr", "role": "ANNOTATOR", "language": "fr"},
    )
    assert resp.status_code == 201
    assert resp.json() == {"status": "invited", "email_sent": True, "link": None}
    body = with_mailer.sent[-1]["body"]
    token = body.split("token=")[1].split()[0]
    claims = decode_invite_token(token)
    assert claims["project_id"] == str(lead_project.id) and claims["role"] == "ANNOTATOR"
    client.cookies.clear()
    reg = await client.post(
        "/api/v1/auth/register", json={"token": token, "password": "new-pass-1234"}
    )
    assert reg.status_code == 201
    await client.post(
        "/api/v1/auth/login",
        json={"email": "new@lab.fr", "password": "new-pass-1234", "consent": True},
    )
    members = (await client.get(f"/api/v1/projects/{lead_project.id}/members")).json()["items"]
    assert {m["email"]: m["role"] for m in members}["new@lab.fr"] == "ANNOTATOR"


async def test_invite_existing_user_added_directly(client, session, lead_project, with_mailer):
    from app.db.models import UserRole
    from tests.conftest import _make_user

    await _make_user(session, "old@lab.fr", UserRole.RESEARCHER, "old-pass-1234")
    resp = await client.post(
        f"/api/v1/projects/{lead_project.id}/members/invite", json={"email": "OLD@lab.fr"}
    )
    assert resp.json()["status"] == "invited"  # uniform response (no enumeration)
    again = await client.post(
        f"/api/v1/projects/{lead_project.id}/members/invite", json={"email": "old@lab.fr"}
    )
    assert again.status_code == 409


async def test_invite_without_smtp_returns_link(client, lead_project, monkeypatch):
    async def none(db):
        return None

    monkeypatch.setattr("app.api.v1.team.mailer_from_db", none)
    resp = await client.post(
        f"/api/v1/projects/{lead_project.id}/members/invite", json={"email": "x@lab.fr"}
    )
    assert resp.json()["email_sent"] is False and "/register?token=" in resp.json()["link"]


async def test_cannot_remove_last_lead(client, lead_project, researcher_user):
    resp = await client.delete(f"/api/v1/projects/{lead_project.id}/members/{researcher_user.id}")
    assert resp.status_code == 409


async def test_export_xlsx_contains_results(client, session, lead_project):
    # R9: no auto-created default search — the export resolves it explicitly
    await ensure_default_search(session, lead_project)
    art = Article(
        project_id=lead_project.id,
        pmid="42",
        title="Mice",
        abstract="abs",
        doi="10/x",
        journal="Nature",
        pub_date="2025-03",
        authors=["Doe J", "Roe R", "Poe P"],
        fulltext_url="https://repo.org/a.pdf",
    )
    session.add(art)
    await session.commit()
    session.add(
        ArticlePrediction(
            article_id=art.id,
            model_used="coder",
            decision_json={
                "use_ai_behavior": True,
                "reasoning_summary": "because",
                "field_confidence": {"use_ai_behavior": 0.81},
            },
            confidence_score=0.93,
            evidence_quotes=["quote one", "quote two"],
            status=PredictionStatus.AUTO_ACCEPTED,
        )
    )
    await session.commit()
    resp = await client.get(f"/api/v1/projects/{lead_project.id}/export.xlsx")
    assert resp.status_code == 200 and "spreadsheetml" in resp.headers["content-type"]
    wb = load_workbook(io.BytesIO(resp.content))
    assert wb.sheetnames == ["Results", "Summary", "Project"]
    rows = list(wb["Results"].values)
    head, first = rows[0], rows[1]
    assert first[head.index("PMID")] == "42"
    assert first[head.index("AI status")] == "AUTO_ACCEPTED"
    assert first[head.index("AI relevance")] == 0.93
    assert "quote one\nquote two" == first[head.index("Extracts (AI)")]
    assert first[head.index("Reasoning (AI)")] == "because"
    assert first[head.index("Confidence · Uses AI behavior analysis")] == 0.81
    assert first[head.index("First author")] == "Doe J"
    assert first[head.index("Last author")] == "Poe P"
    assert first[head.index("Journal")] == "Nature"
    assert (await session.execute(select(Article))).scalars().first() is not None
    assert first[head.index("DOI link")] == "https://doi.org/10/x"
    assert first[head.index("Full text / PDF link")] == "https://repo.org/a.pdf"


async def test_export_xlsx_lot_filter_not_materialized(
    client, session, lead_project, researcher_user
):
    """Le filtre lot des prédictions/annotations est une sous-requête serveur, pas une
    liste ``IN`` matérialisée (spec 2026-12-17 §2) : le nombre de paramètres bind doit
    rester constant quel que soit la taille du lot — asyncpg plafonne à 32 767 et un
    lot de 62 085 articles faisait planter l'export en 500. Non-régression R1 : les
    mêmes lignes sortent (prédiction + annotation toujours exportées)."""
    from sqlalchemy import event

    await ensure_default_search(session, lead_project)
    arts = [Article(project_id=lead_project.id, pmid=f"100{i}", title=f"A{i}") for i in range(40)]
    session.add_all(arts)
    await session.commit()
    session.add(
        ArticlePrediction(
            article_id=arts[0].id,
            model_used="coder",
            decision_json={"use_ai_behavior": True},
            status=PredictionStatus.NEEDS_HUMAN_REVIEW,
        )
    )
    session.add(
        HumanAnnotation(
            article_id=arts[1].id,
            user_id=researcher_user.id,
            decision_json={"use_ai_behavior": False},
        )
    )
    await session.commit()

    queries = []

    @event.listens_for(session.bind.sync_engine, "before_cursor_execute")
    def _rec(conn, cursor, statement, parameters, context, executemany):
        queries.append((statement, parameters))

    resp = await client.get(f"/api/v1/projects/{lead_project.id}/export.xlsx")
    assert resp.status_code == 200

    for table in ("article_predictions", "human_annotations"):
        hits = [
            (s, p) for s, p in queries if table in s and s.lstrip().upper().startswith("SELECT")
        ]
        assert hits, f"aucune requête SELECT sur {table}"
        for s, p in hits:
            assert "IN (SELECT" in s, f"{table} : filtre lot matérialisé (IN), pas une sous-requête"
            assert len(p) < 25, f"{table} : {len(p)} paramètres bind — lot de 40 matérialisé"

    # R1 : les mêmes lignes qu'aujourd'hui (prédiction, annotation, article vierge).
    rows = list(load_workbook(io.BytesIO(resp.content))["Results"].values)
    head = rows[0]
    by_pmid = {r[head.index("PMID")]: r for r in rows[1:]}
    assert by_pmid["1000"][head.index("AI status")] == "NEEDS_HUMAN_REVIEW"
    assert by_pmid["1001"][head.index("Final status")] == "ANNOTATED"
    assert by_pmid["1002"][head.index("Final status")] == "NOT TRIAGED"


async def test_list_articles_filters_by_answers(client, session, lead_project):
    import json

    lead_project.fields = [
        {"key": "ai", "label": "AI", "type": "boolean"},
        {"key": "sex", "label": "Sex", "type": "choice", "options": ["MALE", "FEMALE"]},
        {"key": "note", "label": "Note", "type": "text"},
    ]
    session.add(lead_project)
    # R9: the default search is made from the (mutated) fields
    await ensure_default_search(session, lead_project)
    arts = []
    for pmid, dec in (
        ("1", {"ai": True, "sex": "MALE", "note": "Deep_Lab Cut"}),
        ("2", {"ai": False, "sex": "FEMALE", "note": "manual"}),
    ):
        a = Article(project_id=lead_project.id, pmid=pmid, doi=f"10/{pmid}")
        session.add(a)
        await session.flush()
        session.add(
            ArticlePrediction(
                article_id=a.id,
                model_used="m",
                decision_json=dec,
                confidence_score=0.9,
                status=PredictionStatus.AUTO_ACCEPTED,
            )
        )
        arts.append(a)
    await session.commit()

    async def pmids(**flt):
        r = await client.get(
            f"/api/v1/projects/{lead_project.id}/articles", params={"answers": json.dumps(flt)}
        )
        assert r.status_code == 200, r.text
        return sorted(i["pmid"] for i in r.json()["items"])

    assert await pmids(ai=True) == ["1"]
    assert await pmids(ai=False) == ["2"]
    assert await pmids(sex="FEMALE") == ["2"]
    assert await pmids(note="deep_lab") == ["1"]
    assert await pmids(note="deep%") == []  # % literal, not a wildcard
    assert await pmids(ai=True, sex="FEMALE") == []
    assert await pmids(ai="") == ["1", "2"]
    bad = await client.get(
        f"/api/v1/projects/{lead_project.id}/articles", params={"answers": '{"zzz": 1}'}
    )
    assert bad.status_code == 422
    item = (await client.get(f"/api/v1/projects/{lead_project.id}/articles")).json()["items"][0]
    assert item["doi_url"].startswith("https://doi.org/10/")
    assert "fulltext_source" in item  # P-3 : le lien PDF de la fiche en a besoin


async def test_list_articles_filters_multichoice_and_integer(client, session, lead_project):
    """spec 2026-11-30 R7: multichoice = « contient l'option » (ordre du stock
    sans effet, human-wins conservé) ; integer = égalité exacte."""
    import json

    lead_project.fields = [
        {"key": "animals", "label": "Animals", "type": "multichoice", "options": ["RAT", "RABBIT"]},
        {"key": "days", "label": "Days", "type": "integer"},
    ]
    session.add(lead_project)
    await ensure_default_search(session, lead_project)
    arts = {}
    for pmid, dec in (
        ("1", {"animals": ["RAT", "RABBIT"], "days": 5}),
        ("2", {"animals": ["RABBIT"], "days": 5}),
        ("3", {"animals": ["RAT"], "days": 7}),
    ):
        a = Article(project_id=lead_project.id, pmid=pmid, doi=f"10/{pmid}")
        session.add(a)
        await session.flush()
        session.add(
            ArticlePrediction(
                article_id=a.id,
                model_used="m",
                decision_json=dec,
                confidence_score=0.9,
                status=PredictionStatus.AUTO_ACCEPTED,
            )
        )
        arts[pmid] = a
    await session.commit()

    base = f"/api/v1/projects/{lead_project.id}/articles"

    async def pmids(**flt):
        r = await client.get(base, params={"answers": json.dumps(flt)})
        assert r.status_code == 200, r.text
        return sorted(i["pmid"] for i in r.json()["items"])

    assert await pmids(animals="RAT") == ["1", "3"]
    assert await pmids(animals="RABBIT") == ["1", "2"]
    assert await pmids(animals="MOUSE") == []
    assert await pmids(animals="RA") == []  # sous-option = pas de faux positif
    assert await pmids(days=5) == ["1", "2"]
    assert await pmids(days=7) == ["3"]
    assert await pmids(days="5") == ["1", "2"]
    # human-wins : la réannotation remplace la prédiction
    r = await client.post(f"{base}/{arts['3'].id}/annotation", json={"animals": ["RAT"], "days": 9})
    assert r.status_code == 201
    assert await pmids(days=9) == ["3"]
    assert await pmids(days=7) == []
    assert await pmids(animals="RABBIT") == ["1", "2"]


async def test_list_articles_filter_multichoice_special_chars(client, session, lead_project):
    """spec 2026-11-30 R7: option contenant ``%`` et ``"`` — échappée pour le
    motif SQL (ni injection du motif LIKE, ni faux positif)."""
    import json

    opt = 'RAT%""'  # % et guillemets JSON dans la valeur stockée
    lead_project.fields = [
        {"key": "species", "label": "Species", "type": "multichoice", "options": [opt, "LAB"]},
    ]
    session.add(lead_project)
    await ensure_default_search(session, lead_project)
    for pmid, dec in (
        ("1", {"species": [opt]}),
        ("2", {"species": ["LAB"]}),
        ("3", {"species": [opt, "LAB"]}),
    ):
        a = Article(project_id=lead_project.id, pmid=pmid, doi=f"10/{pmid}")
        session.add(a)
        await session.flush()
        session.add(
            ArticlePrediction(
                article_id=a.id,
                model_used="m",
                decision_json=dec,
                confidence_score=0.9,
                status=PredictionStatus.AUTO_ACCEPTED,
            )
        )
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}/articles"

    async def pmids(**flt):
        r = await client.get(base, params={"answers": json.dumps(flt)})
        assert r.status_code == 200, r.text
        return sorted(i["pmid"] for i in r.json()["items"])

    assert await pmids(species=opt) == ["1", "3"]  # match exact, % et " échappés
    assert await pmids(species="LAB") == ["2", "3"]
    assert await pmids(species="%") == []  # % seul = mot, pas wildcard
    assert await pmids(species="RAT") == []  # sous-chaine = pas de faux positif


async def test_export_ro_crate_async(
    client, engine, session, lead_project, mock_mailer, monkeypatch, tmp_path
):
    import json
    import zipfile

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.db.models import ArticleFile, InferenceJob, ModelRegistry
    from app.tasks import export as texport
    from app.tasks import inference as tinf

    # R9: no auto-created default search — the export resolves it explicitly
    await ensure_default_search(session, lead_project)
    a1 = Article(
        project_id=lead_project.id,
        pmid="42",
        title="Mice",
        abstract="abs",
        doi="10.1/x",
        journal="Nature",
        pub_date="2025-03",
        authors=["Doe J", "Roe R"],
        sections=[{"title": "Methods", "kind": "methods", "text": "mice were housed"}],
        fulltext_source="pdf:upload",
    )
    a2 = Article(project_id=lead_project.id, pmid="43", title="Rats", abstract="only abstract")
    session.add_all([a1, a2, ModelRegistry(name="Laya", model_identifier="http://l#ckpt")])
    await session.commit()
    session.add_all(
        [
            ArticleFile(article_id=a1.id, data=b"%PDF-1.4 fake"),
            ArticlePrediction(
                article_id=a1.id,
                model_used="Laya",
                decision_json={
                    "use_ai_behavior": True,
                    "field_confidence": {"use_ai_behavior": 0.9},
                },
                confidence_score=0.95,
                status=PredictionStatus.AUTO_ACCEPTED,
            ),
            InferenceJob(project_id=lead_project.id, model_used="Laya", result_json={"total": 2}),
        ]
    )
    await session.commit()

    queued = []
    monkeypatch.setattr(texport.export_task, "delay", lambda jid: queued.append(jid))
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    base = f"/api/v1/projects/{lead_project.id}/export/crate"
    assert (await client.get(base)).json() is None
    r = await client.post(base)
    assert r.status_code == 202 and r.json()["status"] == "PENDING" and len(queued) == 1
    assert (await client.post(base)).json()["id"] == r.json()["id"]  # one at a time
    assert len(queued) == 1
    assert (await client.get(f"{base}/{r.json()['id']}/download")).status_code == 404

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    stats = await texport._run_export(queued[0], session_factory=factory)
    assert stats["articles"] == 2 and stats["pdf"] == 1 and stats["size"] > 0
    assert mock_mailer.sent and "RO-Crate" in mock_mailer.sent[0]["body"]

    status = (await client.get(base)).json()
    assert status["status"] == "COMPLETED" and status["download"] is True
    resp = await client.get(f"{base}/{status['id']}/download")
    assert resp.status_code == 200 and resp.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(resp.content))
    names = set(z.namelist())
    assert {"ro-crate-metadata.json", "project.json", "extraction.csv", "results.xlsx"} <= names
    # le PDF porte le nom lisible partagé avec l'export ZIP (2 auteurs, sans année)
    assert "articles/pmid-42/doe et al. Mice.pdf" in names
    assert "articles/pmid-42/fulltext.md" in names
    assert "articles/pmid-43/abstract.md" in names and "articles/pmid-43/fulltext.pdf" not in names
    assert z.read("articles/pmid-42/doe et al. Mice.pdf") == b"%PDF-1.4 fake"
    rec = json.loads(z.read("articles/pmid-42/metadata.json"))
    assert rec["ai"]["certainty"]["use_ai_behavior"] == 0.9 and rec["last_author"] == "Roe R"
    graph = json.loads(z.read("ro-crate-metadata.json"))["@graph"]
    ids = {e["@id"] for e in graph}
    assert {
        "./",
        "https://doi.org/10.1/x",
        "articles/pmid-42/doe et al. Mice.pdf",
        "#analysis",
    } <= ids
    root = next(e for e in graph if e["@id"] == "./")
    assert all(p["@id"] in ids for p in root["hasPart"])  # no orphan reference
    assert root["license"]["@id"] == "https://creativecommons.org/licenses/by/4.0/"
    assert "https://creativecommons.org/licenses/by/4.0/" in ids  # license described in the graph
    info = json.loads(z.read("project.json"))
    assert info["analysis"]["stage_2_model"]["config_sha256"]
    assert z.read("extraction.csv").decode("utf-8-sig").splitlines()[0].startswith("key,pmid")


async def test_crate_export_of_blind_search_hides_other_reviewers(
    client, engine, session, lead_project, mock_mailer, monkeypatch, tmp_path, do_login
):
    """Audit run-2 HIGH: the RO-Crate path must apply the same per-caller blind mask
    as the xlsx route (write_crate used to call _load without the principal)."""
    import json
    import zipfile

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.db.models import ProjectMember, ProjectMemberRole, UserRole
    from app.tasks import export as texport
    from app.tasks import inference as tinf
    from tests.conftest import _make_user

    lead_project.fields = [{"key": "ai", "label": "AI", "type": "boolean"}]
    session.add(lead_project)
    await session.commit()
    a1 = Article(project_id=lead_project.id, pmid="b1", title="one", abstract="abs one")
    a2 = Article(project_id=lead_project.id, pmid="b2", title="two", abstract="abs two")
    session.add_all([a1, a2])
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}"
    s = (
        await client.post(
            f"{base}/searches",
            json={"name": "blind", "kind": "blind", "selection": {"sample_n": 2, "seed": 1}},
        )
    ).json()
    # the LEAD re-reads a1; an annotator re-reads a2
    r = await client.post(
        f"{base}/articles/{a1.id}/annotation", params={"search": s["id"]}, json={"ai": False}
    )
    assert r.status_code == 201, r.text
    ann = await _make_user(
        session, "ann-blind@lab.fr", UserRole.RESEARCHER, "member-pass-123", True
    )
    session.add(
        ProjectMember(
            project_id=lead_project.id, user_id=ann.id, role_in_project=ProjectMemberRole.ANNOTATOR
        )
    )
    await session.commit()
    await do_login("ann-blind@lab.fr", "member-pass-123", consent=True)
    r = await client.post(
        f"{base}/articles/{a2.id}/annotation", params={"search": s["id"]}, json={"ai": True}
    )
    assert r.status_code == 201, r.text

    # the LEAD starts the crate export of the blind search
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    queued = []
    monkeypatch.setattr(texport.export_task, "delay", lambda jid: queued.append(jid))
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    r = await client.post(f"{base}/export/crate", params={"search": s["id"]})
    assert r.status_code == 202 and len(queued) == 1
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    stats = await texport._run_export(queued[0], session_factory=factory)
    assert stats["articles"] == 2 and stats["size"] > 0

    # the annotator downloads the crate: no other reviewer's blind content or identity
    await do_login("ann-blind@lab.fr", "member-pass-123", consent=True)
    resp = await client.get(f"{base}/export/crate/{r.json()['id']}/download")
    assert resp.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(resp.content))
    rec2 = json.loads(z.read("articles/pmid-b2/metadata.json"))
    assert not rec2.get("human"), "another reviewer's blind review leaked in the crate"
    rec1 = json.loads(z.read("articles/pmid-b1/metadata.json"))
    assert rec1.get("human"), "the job creator's own blind review must stay in their crate"
    blob = b"".join(z.read(n) for n in z.namelist() if n.endswith((".json", ".csv", ".md")))
    assert b"ann-blind@lab.fr" not in blob, "another reviewer's identity leaked in the crate"

    # PRISMA blind counts are per-caller, not the whole lot
    c = (await client.get(f"{base}/prisma", params={"search": s["id"]})).json()
    assert c["screened"] == 1, "blind PRISMA counts must be per-caller"


async def test_crate_export_of_blind_search_orphan_masks_all_reviews(
    client,
    engine,
    session,
    lead_project,
    researcher_user,
    mock_mailer,
    monkeypatch,
    tmp_path,
    do_login,
):
    """Audit run-4 HIGH export.crate-blind-orphan-leak: requester purged before the job
    runs (ExportJob.user_id SET NULL) -> the blind mask must hold: no review leaves."""
    import json
    import zipfile

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.db.models import ExportJob, ProjectMember, ProjectMemberRole, UserRole
    from app.tasks import export as texport
    from app.tasks import inference as tinf
    from tests.conftest import _make_user

    lead_project.fields = [{"key": "ai", "label": "AI", "type": "boolean"}]
    session.add(lead_project)
    await session.commit()
    a1 = Article(project_id=lead_project.id, pmid="b1", title="one", abstract="abs one")
    a2 = Article(project_id=lead_project.id, pmid="b2", title="two", abstract="abs two")
    session.add_all([a1, a2])
    await session.commit()
    for a in (a1, a2):
        session.add(
            ArticlePrediction(
                article_id=a.id,
                model_used="m",
                decision_json={"ai": True},
                confidence_score=0.9,
                status=PredictionStatus.AUTO_ACCEPTED,
            )
        )
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}"
    s = (
        await client.post(
            f"{base}/searches",
            json={"name": "blind", "kind": "blind", "selection": {"sample_n": 2, "seed": 1}},
        )
    ).json()
    # the LEAD re-reads a1; an annotator re-reads a2
    r = await client.post(
        f"{base}/articles/{a1.id}/annotation", params={"search": s["id"]}, json={"ai": False}
    )
    assert r.status_code == 201, r.text
    ann = await _make_user(
        session, "ann-orphan@lab.fr", UserRole.RESEARCHER, "member-pass-123", True
    )
    session.add(
        ProjectMember(
            project_id=lead_project.id, user_id=ann.id, role_in_project=ProjectMemberRole.ANNOTATOR
        )
    )
    await session.commit()
    await do_login("ann-orphan@lab.fr", "member-pass-123", consent=True)
    r = await client.post(
        f"{base}/articles/{a2.id}/annotation", params={"search": s["id"]}, json={"ai": True}
    )
    assert r.status_code == 201, r.text

    # the LEAD starts the crate export of the blind search, then gets removed
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    queued = []
    monkeypatch.setattr(texport.export_task, "delay", lambda jid: queued.append(jid))
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))

    async def fake_mailer(_session):
        return mock_mailer

    monkeypatch.setattr(tinf, "_make_mailer", fake_mailer)
    r = await client.post(f"{base}/export/crate", params={"search": s["id"]})
    assert r.status_code == 202 and r.json()["status"] == "PENDING" and len(queued) == 1
    job_id = r.json()["id"]
    # the requester is an invited (non-creator) account: the purge may delete it
    researcher_user.can_create_projects = False
    await session.commit()
    lead2 = await _make_user(
        session, "lead2-orphan@lab.fr", UserRole.RESEARCHER, "lead2-pass-123", True
    )
    session.add(
        ProjectMember(
            project_id=lead_project.id, user_id=lead2.id, role_in_project=ProjectMemberRole.LEAD
        )
    )
    await session.commit()
    await do_login("lead2-orphan@lab.fr", "lead2-pass-123", consent=True)
    resp = await client.delete(f"{base}/members/{researcher_user.id}")
    assert resp.status_code == 204, resp.text
    job = (await session.execute(select(ExportJob))).scalars().one()
    assert str(job.id) == job_id and job.user_id is None, "orphan job must keep user_id NULL"

    # the real task core, on the shared in-memory engine
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    stats = await texport._run_export(queued[0], session_factory=factory)
    assert stats["articles"] == 2 and stats["size"] > 0
    session.expire_all()  # the job was updated by the task session: drop stale state
    status = (await client.get(f"{base}/export/crate", params={"search": s["id"]})).json()
    assert status["status"] == "COMPLETED" and status["download"] is True

    # the annotator downloads the zip: no human review leaves the project
    await do_login("ann-orphan@lab.fr", "member-pass-123", consent=True)
    resp = await client.get(f"{base}/export/crate/{job_id}/download")
    assert resp.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(resp.content))
    for pmid in ("b1", "b2"):
        rec = json.loads(z.read(f"articles/pmid-{pmid}/metadata.json"))
        assert rec["human"] == [], f"human review leaked in the orphaned crate ({pmid})"
        assert rec["ai"] is None, "blind AI prediction leaked in the orphaned crate"
    ws = load_workbook(io.BytesIO(z.read("results.xlsx")))["Results"]
    head = [c.value for c in ws[1]]
    col = head.index("Reviewed by")
    assert all(
        row[0].value is None for row in ws.iter_rows(min_row=2, min_col=col + 1, max_col=col + 1)
    ), "reviewer identity leaked in results.xlsx"
    assert b"ann-orphan@lab.fr" not in z.read("extraction.csv")
    blob = b"".join(z.read(n) for n in z.namelist() if n.endswith((".json", ".csv", ".md")))
    assert b"ann-orphan@lab.fr" not in blob and b"researcher@lab.fr" not in blob


async def test_crate_download_expired_410(client, session, lead_project, monkeypatch, tmp_path):
    from app.db.models import ExportJob

    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    job = ExportJob(project_id=lead_project.id, status="COMPLETED", filename="gone.zip")
    session.add(job)
    await session.commit()
    r = await client.get(f"/api/v1/projects/{lead_project.id}/export/crate/{job.id}/download")
    assert r.status_code == 410


async def test_export_references_ris_bibtex_follow_filters(client, session, lead_project):
    # R9: no auto-created default search — the export resolves it explicitly
    await ensure_default_search(session, lead_project)
    arts = []
    for pmid, status, title in (
        ("1", PredictionStatus.AUTO_ACCEPTED, "Deep learning & mice_100%"),
        ("2", PredictionStatus.AUTO_REJECTED, "Off topic"),
    ):
        a = Article(
            project_id=lead_project.id,
            pmid=pmid,
            title=title,
            abstract="abs",
            doi=f"10.1/{pmid}",
            journal="Nature",
            pub_date="2025-03-12",
            authors=["van der Berg JA", "Roe R"],
        )
        session.add(a)
        await session.flush()
        session.add(
            ArticlePrediction(article_id=a.id, model_used="m", confidence_score=0.9, status=status)
        )
        arts.append(a)
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}"

    ris = await client.get(f"{base}/export.ris")
    assert ris.status_code == 200 and "research-info-systems" in ris.headers["content-type"]
    assert ris.text.count("TY  - JOUR") == 2 and ris.text.count("ER  - ") == 2
    assert "AU  - van der Berg, JA" in ris.text and "DA  - 2025/03/12" in ris.text
    assert "DO  - 10.1/1" in ris.text and "AN  - PMID:1" in ris.text

    only = await client.get(f"{base}/export.ris", params={"status": "AUTO_ACCEPTED"})
    assert only.text.count("TY  - JOUR") == 1 and "Off topic" not in only.text

    bib = await client.get(f"{base}/export.bib", params={"status": "AUTO_ACCEPTED"})
    assert "@article{pmid1," in bib.text and "pmid2" not in bib.text
    assert r"Deep learning \& mice\_100\%" in bib.text
    assert "author = {van der Berg, JA and Roe, R}" in bib.text and "year = {2025}" in bib.text
    assert (await client.get(f"{base}/export.ris", params={"status": "X"})).status_code == 422


async def test_prisma_counts_and_svg(client, session, lead_project):
    from app.db.models import HumanAnnotation, ImportJob, ImportJobStatus

    # R9: no auto-created default search — the export resolves it explicitly
    await ensure_default_search(session, lead_project)

    def art(pmid, sections=None):
        a = Article(project_id=lead_project.id, pmid=pmid, title=pmid, sections=sections)
        session.add(a)
        return a

    acc, rej, pend, human_no, _untriaged = (
        art("1", [{"title": "m", "kind": "methods", "text": "x"}]),
        art("2"),
        art("3"),
        art("4"),
        art("5"),
    )
    await session.flush()
    for a, st in (
        (acc, PredictionStatus.AUTO_ACCEPTED),
        (rej, PredictionStatus.AUTO_REJECTED),
        (pend, PredictionStatus.NEEDS_HUMAN_REVIEW),
        (human_no, PredictionStatus.NEEDS_HUMAN_REVIEW),
    ):
        session.add(ArticlePrediction(article_id=a.id, model_used="m", status=st))
    session.add(HumanAnnotation(article_id=human_no.id, decision_json={"confidence_score": 0.0}))
    session.add(
        ImportJob(
            project_id=lead_project.id,
            query="q",
            status=ImportJobStatus.COMPLETED,
            result_json={"imported": 5, "failed": 2},
        )
    )
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}"
    c = (await client.get(f"{base}/prisma")).json()
    assert c == {
        "identified": 7,
        "failed": 2,
        "duplicates": 0,
        "by_criteria": 0,
        "via_citations": 0,
        "via_watch": 0,
        "origin": None,
        "not_screened": 1,
        "screened": 4,
        "excluded": 2,
        "excluded_ai": 1,
        "excluded_human": 1,
        "sought": 2,
        "not_retrieved": 1,
        "assessed": 1,
        "pending": 1,
        "included": 1,
    }
    svg = await client.get(f"{base}/prisma.svg", params={"lang": "en"})
    assert svg.headers["content-type"].startswith("image/svg+xml")
    assert "Records identified (PubMed, imported lists)" in svg.text and "n = 7" in svg.text
    pdf = await client.get(f"{base}/prisma.pdf", params={"lang": "fr"})
    assert pdf.headers["content-type"] == "application/pdf" and pdf.content.startswith(b"%PDF")
    from pypdf import PdfReader

    text = PdfReader(io.BytesIO(pdf.content)).pages[0].extract_text()
    assert "Références identifiées" in text and "n = 7" in text  # accents preserved

    # Derived search: the starting point is the original search, the criteria are
    # stated, and the excluded articles are not "duplicates".
    r = await client.post(
        f"{base}/searches", json={"name": "Retenus", "selection": {"status": "AUTO_ACCEPTED"}}
    )
    assert r.status_code == 201, r.text
    d = (await client.get(f"{base}/prisma", params={"search": r.json()["id"]})).json()
    assert (d["identified"], d["duplicates"], d["failed"], d["by_criteria"]) == (5, 0, 0, 4)
    assert d["origin"]["criteria"] == {"status": "AUTO_ACCEPTED"}
    svg = await client.get(f"{base}/prisma.svg", params={"search": r.json()["id"], "lang": "fr"})
    assert "Hors critères de sélection (n = 4)" in svg.text and "statut IA : accepté" in svg.text
    assert "Doublons" not in svg.text


async def test_resume_inference_skips_done_articles(engine, session, fake_redis):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.db.models import (
        InferenceJob,
        InferenceJobStatus,
        ModelRegistry,
        Project,
        ProjectStatus,
        PromptTemplate,
    )
    from app.tasks.inference import _run_inference

    project = Project(title="P", status=ProjectStatus.FROZEN)
    session.add(project)
    await session.commit()
    await ensure_default_search(session, project)
    prompt = PromptTemplate(project_id=project.id, version_number="v1", system_prompt="S")
    done = Article(project_id=project.id, pmid="1", title="done", abstract="a")
    todo = Article(project_id=project.id, pmid="2", title="todo", abstract="a")
    session.add_all([prompt, done, todo, ModelRegistry(name="Kev", model_identifier="kev:q4")])
    await session.commit()
    before = datetime.now(UTC) - timedelta(minutes=5)
    session.add(
        ArticlePrediction(
            article_id=done.id,
            prompt_template_id=prompt.id,
            model_used="Kev",
            confidence_score=0.9,
            status=PredictionStatus.AUTO_ACCEPTED,
            created_at=datetime.now(UTC),
        )
    )
    job = InferenceJob(
        project_id=project.id,
        prompt_template_id=prompt.id,
        model_used="Kev",
        status=InferenceJobStatus.PENDING,
        resume_after=before,
    )
    session.add(job)
    await session.commit()

    class Chat(OpenAICompatibleService):
        def __init__(self):
            self.calls = 0

        async def infer(self, model, system_prompt, user_prompt):
            self.calls += 1
            return {"confidence_score": 0.05, "evidence_quotes": [], "reasoning_summary": ""}

    chat = Chat()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    stats = await _run_inference(
        str(job.id), session_factory=factory, inference=chat, redis=fake_redis
    )
    assert chat.calls == 2  # 1 warm-up + only the remaining article is analyzed
    assert stats["processed"] == 2 and stats["auto_accepted"] == 1 and stats["auto_rejected"] == 1


async def test_trigger_inference_resume(client, session, lead_project, monkeypatch):
    from datetime import UTC, datetime

    from sqlalchemy import select

    from app.db.models import (
        InferenceJob,
        InferenceJobStatus,
        ModelRegistry,
        ModelShare,
        ProjectStatus,
    )
    from app.tasks import inference as tinf

    # R9: no auto-created default search — the trigger resolves it explicitly
    await ensure_default_search(session, lead_project)
    monkeypatch.setattr(
        tinf.inference_task, "delay", lambda jid: type("R", (), {"state": "PENDING"})()
    )
    lead_project.status = ProjectStatus.FROZEN
    kev = ModelRegistry(name="Kev", model_identifier="kev:q4")
    session.add_all([lead_project, kev])
    await session.commit()
    session.add(ModelShare(model_id=kev.id, project_id=lead_project.id))
    await session.commit()
    url = f"/api/v1/projects/{lead_project.id}/inference"
    body = {"model": "Kev", "resume": True}
    assert (await client.post(url, json=body)).status_code == 409  # nothing to resume

    first = await client.post(url, json={"model": "Kev"})
    assert first.status_code == 202
    job = (await session.execute(select(InferenceJob))).scalars().one()
    job.status, job.created_at = InferenceJobStatus.FAILED, datetime(2026, 1, 1, tzinfo=UTC)
    await session.commit()

    again = await client.post(url, json=body)
    assert again.status_code == 202
    jobs = (await session.execute(select(InferenceJob).order_by(InferenceJob.created_at))).scalars()
    new = [j for j in jobs if str(j.id) == again.json()["job_id"]][0]
    assert new.resume_after is not None and new.resume_after.year == 2026
    assert new.prompt_template_id == job.prompt_template_id


async def test_review_status_reviewer_and_prefill(client, session, lead_project):
    lead_project.fields = [{"key": "ai", "label": "AI", "type": "boolean"}]
    session.add(lead_project)
    # R9: the default search is made from the (mutated) fields
    await ensure_default_search(session, lead_project)
    a = Article(project_id=lead_project.id, pmid="1")
    session.add(a)
    await session.flush()
    session.add(
        ArticlePrediction(
            article_id=a.id,
            model_used="m",
            decision_json={"ai": True},
            confidence_score=0.4,
            status=PredictionStatus.NEEDS_HUMAN_REVIEW,
        )
    )
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}/articles"
    assert (await client.get(f"{base}/{a.id}/annotation")).json() is None
    assert (await client.get(base)).json()["items"][0]["review"] is None

    r = await client.post(f"{base}/{a.id}/annotation", json={"ai": True})
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "VALIDATED"
    item = (await client.get(base)).json()["items"][0]
    assert item["annotated"] and item["review"]["status"] == "VALIDATED"
    assert item["review"]["by"]  # nom ou e-mail du relecteur

    # correction: the last re-read wins, pre-filled on reload
    await asyncio.sleep(1.1)  # SQLite: created_at to the second; otherwise the tie is random
    r = await client.post(f"{base}/{a.id}/annotation", json={"ai": False})
    assert r.json()["status"] == "CORRECTED"
    got = (await client.get(f"{base}/{a.id}/annotation")).json()
    assert got["status"] == "CORRECTED" and got["decision_json"]["ai"] is False
    assert (await client.get(base)).json()["items"][0]["review"]["status"] == "CORRECTED"
    # the list shows the re-read answers (not the model's) and filters on them
    item = (await client.get(base)).json()["items"][0]
    assert item["answers"] == [
        {"key": "ai", "label": "AI", "value": False, "confidence": None, "source": "human"}
    ]
    assert len((await client.get(base, params={"answers": '{"ai": false}'})).json()["items"]) == 1
    assert (await client.get(base, params={"answers": '{"ai": true}'})).json()["items"] == []

    x = await client.get(f"/api/v1/projects/{lead_project.id}/export.xlsx")
    ws = load_workbook(io.BytesIO(x.content))["Results"]
    head = [c.value for c in ws[1]]
    row = [c.value for c in ws[2]]
    assert row[head.index("Review status")] == "CORRECTED"
    assert row[head.index("Reviewed by")]


# --- model traceability + version (spec 2026-10-29-tracabilite-modele-version §5) ---

DIGEST_BIG = "2" * 12 + "b" * 52
DIGEST_SMALL = "1" * 12 + "a" * 52
SNAPSHOT = {
    "main": {
        "name": "Big",
        "backend": "OLLAMA",
        "identifier": "qwen3:8b",
        "version": DIGEST_BIG,
        "parameter_size": "8.2B",
        "quantization": "Q4_K_M",
    },
    "prefilter": {
        "name": "Small",
        "backend": "OLLAMA",
        "identifier": "qwen3:1.7b",
        "version": DIGEST_SMALL,
    },
}


def _projet_rows(wb) -> dict:
    return {r[0]: r[1] for r in wb["Project"].values if r and r[0]}


async def test_export_xlsx_traces_model_identifier_and_version(client, session, lead_project):
    """Results: model identifier + version per article; Project: model, identifier,
    version and details of both stages, read from the job snapshot (registry not required)."""
    from app.db.models import InferenceJob, InferenceJobStatus

    # R9: no auto-created default search — the export resolves it explicitly
    await ensure_default_search(session, lead_project)
    art = Article(project_id=lead_project.id, pmid="42", title="Mice")
    session.add(art)
    await session.commit()
    session.add_all(
        [
            ArticlePrediction(
                article_id=art.id,
                model_used="Big",
                model_identifier="qwen3:8b",
                model_version=DIGEST_BIG,
                decision_json={"use_ai_behavior": True},
                confidence_score=0.93,
                status=PredictionStatus.AUTO_ACCEPTED,
            ),
            InferenceJob(
                project_id=lead_project.id,
                model_used="Big",
                prefilter_model="Small",
                status=InferenceJobStatus.COMPLETED,
                model_info=SNAPSHOT,
            ),
        ]
    )
    await session.commit()
    resp = await client.get(f"/api/v1/projects/{lead_project.id}/export.xlsx")
    wb = load_workbook(io.BytesIO(resp.content))
    head, first = list(wb["Results"].values)[:2]
    i = head.index("Model")
    assert head[i + 1 : i + 3] == ("Model identifier", "Model version")
    assert first[i : i + 3] == ("Big", "qwen3:8b", DIGEST_BIG)
    info = _projet_rows(wb)
    assert info["Model (stage 2)"] == "Big"
    assert info["Model (stage 2) · identifier"] == "qwen3:8b"
    assert info["Model (stage 2) · version"] == DIGEST_BIG
    assert "Q4_K_M" in info["Model (stage 2) · details"]
    assert "8.2B" in info["Model (stage 2) · details"]
    assert info["Prefilter (stage 1)"] == "Small"
    assert info["Prefilter (stage 1) · identifier"] == "qwen3:1.7b"
    assert info["Prefilter (stage 1) · version"] == DIGEST_SMALL


async def test_export_xlsx_without_recorded_version_says_so(client, session, lead_project):
    """Old data (no version per prediction, no snapshot): empty cells and the
    explicit "not recorded" mention in Project — no error."""
    from app.db.models import InferenceJob, InferenceJobStatus

    # R9: no auto-created default search — the export resolves it explicitly
    await ensure_default_search(session, lead_project)
    art = Article(project_id=lead_project.id, pmid="42", title="Mice")
    session.add(art)
    await session.commit()
    session.add_all(
        [
            ArticlePrediction(
                article_id=art.id,
                model_used="coder",
                confidence_score=0.93,
                status=PredictionStatus.AUTO_ACCEPTED,
            ),
            InferenceJob(
                project_id=lead_project.id, model_used="coder", status=InferenceJobStatus.COMPLETED
            ),
        ]
    )
    await session.commit()
    resp = await client.get(f"/api/v1/projects/{lead_project.id}/export.xlsx")
    assert resp.status_code == 200
    wb = load_workbook(io.BytesIO(resp.content))
    head, first = list(wb["Results"].values)[:2]
    assert first[head.index("Model")] == "coder"
    assert first[head.index("Model identifier")] is None
    assert first[head.index("Model version")] is None
    info = _projet_rows(wb)
    assert info["Model (stage 2)"] == "coder"
    assert info["Model (stage 2) · version"] == "not recorded"
    assert "Prefilter (stage 1) · version" not in info  # no prefilter


async def test_export_ris_bib_notes_mention_model_and_version(client, session, lead_project):
    """The RIS / BibTeX note of each article cites the model, its identifier and its version."""
    # R9: no auto-created default search — the export resolves it explicitly
    await ensure_default_search(session, lead_project)
    rows = (("1", "qwen3:8b", DIGEST_BIG), ("2", None, None))
    for pmid, ident, version in rows:
        a = Article(project_id=lead_project.id, pmid=pmid, title=f"T{pmid}", doi=f"10.1/{pmid}")
        session.add(a)
        await session.flush()
        session.add(
            ArticlePrediction(
                article_id=a.id,
                model_used="Big",
                model_identifier=ident,
                model_version=version,
                confidence_score=0.9,
                status=PredictionStatus.AUTO_ACCEPTED,
            )
        )
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}"
    ris = (await client.get(f"{base}/export.ris")).text
    n1 = [line for line in ris.splitlines() if line.startswith("N1  - ")]
    assert len(n1) == 2
    assert any("Big (qwen3:8b)" in n and DIGEST_BIG in n for n in n1)
    assert any("version not recorded" in n for n in n1)
    bib = (await client.get(f"{base}/export.bib")).text
    assert DIGEST_BIG in bib and "qwen3:8b" in bib


async def test_export_notes_render_multichoice_list(client, session, lead_project):
    """spec 2026-11-30 R8: notes PRISMA — liste affichée « A, B » (même helper
    que render_response, pas de repr Python dans l'export)."""
    lead_project.fields = [
        {"key": "animals", "label": "Animals", "type": "multichoice", "options": ["RAT", "RABBIT"]},
        {"key": "days", "label": "Days", "type": "integer"},
    ]
    session.add(lead_project)
    await ensure_default_search(session, lead_project)
    a = Article(project_id=lead_project.id, pmid="1", doi="10.1/1")
    session.add(a)
    await session.flush()
    session.add(
        ArticlePrediction(
            article_id=a.id,
            model_used="Big",
            decision_json={"animals": ["RAT", "RABBIT"], "days": 5},
            confidence_score=0.9,
            status=PredictionStatus.AUTO_ACCEPTED,
        )
    )
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}"
    ris = (await client.get(f"{base}/export.ris")).text
    n1 = [line for line in ris.splitlines() if line.startswith("N1  - ")]
    assert len(n1) == 1
    assert "Animals: RAT, RABBIT" in n1[0] and "Days: 5" in n1[0]
    assert "['RAT'" not in n1[0]  # pas de repr Python
    wb = load_workbook(io.BytesIO((await client.get(f"{base}/export.xlsx")).content))
    rows = list(wb["Results"].values)
    head, first = rows[0], rows[1]
    assert first[head.index("AI · Animals")] == "RAT\nRABBIT"  # _cell inchangé (\n join)


async def test_export_neutralizes_formula_in_model_version_columns(client, session, lead_project):
    """Third-party "version" value (imported crate) starting with "=": prefixed with an
    apostrophe in the new XLSX columns (Results) and in the snapshot (Project)."""
    from app.db.models import InferenceJob, InferenceJobStatus

    # R9: no auto-created default search — the export resolves it explicitly
    await ensure_default_search(session, lead_project)
    evil = '=HYPERLINK("http://evil.test","x")'
    art = Article(project_id=lead_project.id, pmid="42", title="Mice")
    session.add(art)
    await session.commit()
    session.add_all(
        [
            ArticlePrediction(
                article_id=art.id,
                model_used="Big",
                model_identifier="=cmd|' /C calc'!A0",
                model_version=evil,
                confidence_score=0.9,
                status=PredictionStatus.AUTO_ACCEPTED,
            ),
            InferenceJob(
                project_id=lead_project.id,
                model_used="Big",
                status=InferenceJobStatus.COMPLETED,
                model_info={"main": {"name": "Big", "identifier": "x", "version": evil}},
            ),
        ]
    )
    await session.commit()
    resp = await client.get(f"/api/v1/projects/{lead_project.id}/export.xlsx")
    wb = load_workbook(io.BytesIO(resp.content))
    head, first = list(wb["Results"].values)[:2]
    assert first[head.index("Model version")] == "'" + evil
    assert first[head.index("Model identifier")].startswith("'=")
    assert _projet_rows(wb)["Model (stage 2) · version"] == "'" + evil


async def test_export_ris_bib_model_version_cannot_inject_fields(client, session, lead_project):
    r"""Third-party version `}\r\nTY  - JOUR` (imported crate): a single N1 line in RIS (no
    false record), balanced BibTeX braces; same with a trailing `\`."""
    # R9: no auto-created default search — the export resolves it explicitly
    await ensure_default_search(session, lead_project)
    evil = "}\r\nTY  - JOUR"
    for pmid, model, version in (("1", "Big", evil), ("2", "Big\\", "v\\")):
        a = Article(project_id=lead_project.id, pmid=pmid, title=f"T{pmid}", doi=f"10.1/{pmid}")
        session.add(a)
        await session.flush()
        session.add(
            ArticlePrediction(
                article_id=a.id,
                model_used=model,
                model_identifier=version,
                model_version=version,
                confidence_score=0.9,
                status=PredictionStatus.AUTO_ACCEPTED,
            )
        )
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}"
    ris = (await client.get(f"{base}/export.ris")).text
    lines = ris.split("\r\n")
    assert sum(line.startswith("TY  - ") for line in lines) == 2
    assert sum(line.startswith("N1  - ") for line in lines) == 2
    assert sum(line.startswith("ER  -") for line in lines) == 2
    bib = (await client.get(f"{base}/export.bib")).text
    assert bib.count("{") == bib.count("}")
    assert "\\}" not in bib and "\\\n" not in bib


def test_bibtex_note_ending_with_backslash_stays_balanced():
    r"""A trailing `\` in a note would escape the closing brace: backslashes are removed."""
    import uuid
    from types import SimpleNamespace

    from app.references import to_bibtex

    a = SimpleNamespace(
        id=uuid.uuid4(), pmid="1", doi=None, pmcid=None, title="T", authors=[], journal=None,
        pub_date="2024", abstract=None, original_language=None, pub_types=[], fulltext_url=None,
        source=None, native_id=None,
    )  # fmt: skip
    bib = to_bibtex([a], {a.id: "Modèle : m\\"})
    assert "\\" not in bib.split("note", 1)[1]
    assert bib.count("{") == bib.count("}")
