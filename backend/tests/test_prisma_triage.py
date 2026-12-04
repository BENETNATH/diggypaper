"""PRISMA triage criteria (spec 2026-12-01-prisma-criteres-exclusion): unit tests
of ``triage_spec`` and the ``triage`` parameter of ``prisma_counts`` + the SVG
reason lines (A2/A3)."""

from types import SimpleNamespace

from app import prisma
from app.schema import check_fields


def _fields():
    return check_fields(
        [
            {
                "key": "study_type",
                "label": "Study type",
                "type": "choice",
                "options": ["in vivo", "in vitro"],
                "triage": True,
                "triage_when": "in vitro",
            },
            {"key": "animal", "label": "Animal", "type": "boolean"},
        ]
    )


def _job():
    return SimpleNamespace(
        status=SimpleNamespace(value="COMPLETED"),
        result_json={"imported": 4, "failed": 0},
    )


def _pred(status, answers=None):
    return SimpleNamespace(status=SimpleNamespace(value=status), decision_json=answers)


def _art(i, sections=None, abstract=None, answers=None):
    return SimpleNamespace(
        id=i, sections=sections, abstract=abstract, origin="pubmed", answers=answers or {}
    )


SECTIONS = [{"title": "m", "kind": "methods", "text": "x"}]


def test_triage_spec():
    fields = _fields()
    spec = prisma.triage_spec(fields, ["methods"])
    assert spec == {
        "criteria": [
            {"key": "study_type", "label": "Study type", "type": "choice", "when": "in vitro"}
        ],
        "text_sections": ["methods"],
    }
    # no criterion -> None
    assert prisma.triage_spec(fields[1:], None) is None
    # NULL text_sections = ["methods"] (fulltext exclusion, same numbers as today)
    spec = prisma.triage_spec(fields, None)
    assert spec is not None and spec["text_sections"] == ["methods"]


def test_prisma_counts_triage_exclusion():
    """An included/pending article whose answer matches the criterion leaves
    included/pending/assessed; an article with no answer is neither excluded
    nor counted (Review Focus 1/5)."""
    spec = prisma.triage_spec(_fields(), ["methods"])
    articles = [
        # in vitro, accepted by the model -> excluded by the criterion
        _art(1, SECTIONS, answers={"study_type": "in vitro"}),
        # in vivo, accepted -> included
        _art(2, SECTIONS, answers={"study_type": "in vivo"}),
        # in vitro, pending -> excluded by the criterion
        _art(3, SECTIONS, answers={"study_type": "in vitro"}),
        # no answer yet (analysis not run on the new field) -> untouched
        _art(4, SECTIONS, answers={}),
    ]
    preds = {
        1: _pred("AUTO_ACCEPTED"),
        2: _pred("AUTO_ACCEPTED"),
        3: _pred("NEEDS_HUMAN_REVIEW"),
        4: _pred("NEEDS_HUMAN_REVIEW"),
    }
    for a in articles:
        preds[a.id].decision_json = a.answers
    c = prisma.prisma_counts(articles, preds, {}, [_job()], triage=spec)
    assert c["triage_excluded"] == 2
    assert c["triage_reasons"] == [
        {"key": "study_type", "label": "Study type", "when": "in vitro", "n": 2}
    ]
    assert c["included"] == 1  # the in vitro accepted one left the box
    assert c["sought"] == 2  # 4 accepted/pending - 2 criterion-excluded
    assert c["assessed"] == 2  # both remaining have full text
    assert c["not_retrieved"] == 0
    assert c["screened"] == 4  # they were screened nonetheless

    # removing the criterion -> exact historical numbers (backward compat)
    plain = prisma.prisma_counts(articles, preds, {}, [_job()])
    assert "triage_excluded" not in plain and "triage_reasons" not in plain
    assert plain["included"] == 2 and plain["sought"] == 4


def test_prisma_counts_triage_fulltext_rule():
    """Fulltext exclusion derived from the sections read: without abstract/all,
    an abstract-only article is not retrieved; with "abstract", it is."""
    spec = prisma.triage_spec(_fields(), ["methods"])
    articles = [
        _art(1, SECTIONS, answers={"study_type": "in vivo"}),
        _art(2, None, abstract="abs", answers={"study_type": "in vivo"}),
    ]
    preds = {1: _pred("AUTO_ACCEPTED"), 2: _pred("AUTO_ACCEPTED")}
    for a in articles:
        preds[a.id].decision_json = a.answers
    c = prisma.prisma_counts(articles, preds, {}, [_job()], triage=spec)
    assert (c["sought"], c["not_retrieved"], c["assessed"]) == (2, 1, 1)
    # corpus reads the abstract: the abstract-only article is assessed now
    spec_abs = prisma.triage_spec(_fields(), ["abstract"])
    c = prisma.prisma_counts(articles, preds, {}, [_job()], triage=spec_abs)
    assert (c["sought"], c["not_retrieved"], c["assessed"]) == (2, 0, 2)


def test_prisma_counts_triage_human_answer_wins():
    """The criterion matches the latest human annotation if there is one, else
    the model's answer (the reviewer decides)."""
    spec = prisma.triage_spec(_fields(), ["methods"])
    articles = [_art(1, SECTIONS)]
    preds = {1: _pred("AUTO_ACCEPTED", {"study_type": "in vitro"})}
    annos = {1: [SimpleNamespace(decision_json={"confidence_score": 0.9, "study_type": "in vivo"})]}
    c = prisma.prisma_counts(articles, preds, annos, [_job()], triage=spec)
    assert c["triage_excluded"] == 0 and c["included"] == 1
    # boolean criterion + whitespace-insensitive choice matching
    fields = check_fields(
        [
            {
                "key": "animal",
                "label": "Animal",
                "type": "boolean",
                "triage": True,
                "triage_when": False,
            },
            {
                "key": "kind",
                "label": "Kind",
                "type": "choice",
                "options": ["a", "b"],
                "triage": True,
                "triage_when": "b",
            },
        ]
    )
    spec = prisma.triage_spec(fields, None)
    articles = [
        _art(1, SECTIONS, answers={"animal": False, "kind": " b "}),
        _art(2, SECTIONS, answers={"animal": True, "kind": "a"}),
    ]
    preds = {i: _pred("AUTO_ACCEPTED") for i in (1, 2)}
    for a in articles:
        preds[a.id].decision_json = a.answers
    c = prisma.prisma_counts(articles, preds, {}, [_job()], triage=spec)
    assert c["triage_excluded"] == 1
    assert {r["key"]: r["n"] for r in c["triage_reasons"]} == {"animal": 1, "kind": 0}


def test_render_svg_triage_reason_lines():
    """A3: the "not retrieved" box carries the fulltext line + one line per
    criterion; more than 5 reason lines are truncated with an ellipsis."""
    fields = check_fields(
        [
            {
                "key": "study_type",
                "label": "Study type",
                "type": "choice",
                "options": ["in vivo", "in vitro"],
                "triage": True,
                "triage_when": "in vitro",
            },
            {"key": "animal", "label": "Animal", "type": "boolean"},
        ]
    )
    spec = prisma.triage_spec(fields, ["methods"])
    articles = [
        _art(1, SECTIONS, answers={"study_type": "in vitro"}),
        _art(2, SECTIONS, answers={"study_type": "in vivo"}),
        _art(3, None, abstract="abs", answers={"study_type": "in vivo"}),
    ]
    preds = {i: _pred("AUTO_ACCEPTED") for i in (1, 2, 3)}
    for a in articles:
        preds[a.id].decision_json = a.answers
    c = prisma.prisma_counts(articles, preds, {}, [_job()], triage=spec)
    svg = prisma.render_svg(c, lang="en")
    assert "Full text not available (abstract only) (n = 1)" in svg
    assert "Study type = in vitro (n = 1)" in svg
    # and the PDF renders (no crash on the taller box)
    assert prisma.svg_to_pdf(svg).startswith(b"%PDF")
    # > 5 reason lines -> truncated
    many = {
        **c,
        "triage_reasons": [
            {"key": f"k{i}", "label": f"L{i}", "when": "x", "n": i} for i in range(7)
        ],
        "not_retrieved": 9,
    }
    svg = prisma.render_svg(many, lang="en")
    assert "L6 (n = 6)" not in svg and svg.count("…") >= 1


async def test_prisma_triage_api(client, session, researcher_user, do_login):
    """A4: the endpoints pass the triage only on the main search; the review
    queue filters out the criterion-excluded AND fulltext-excluded articles;
    each item carries its exclusion reason (badge)."""
    from app.db.models import (
        Article,
        ArticlePrediction,
        PredictionStatus,
        Project,
        ProjectMember,
        ProjectMemberRole,
    )
    from app.searches import ensure_default_search

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    lead_project = Project(title="Revue tri", created_by=researcher_user.id)
    session.add(lead_project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=lead_project.id,
            user_id=researcher_user.id,
            role_in_project=ProjectMemberRole.LEAD,
        )
    )

    lead_project.fields = check_fields(
        [
            {
                "key": "study_type",
                "label": "Study type",
                "type": "choice",
                "options": ["in vivo", "in vitro"],
                "triage": True,
                "triage_when": "in vitro",
            },
            {"key": "animal", "label": "Animal", "type": "boolean"},
        ]
    )
    await session.commit()
    await ensure_default_search(session, lead_project)
    SECTIONS = [{"title": "m", "kind": "methods", "text": "x"}]

    def art(n, sections, answers, status):
        a = Article(project_id=lead_project.id, pmid=n, title=n, sections=sections)
        session.add(a)
        return a, answers, status

    specs = [
        art("1", SECTIONS, {"study_type": "in vitro"}, PredictionStatus.AUTO_ACCEPTED),
        art("2", SECTIONS, {"study_type": "in vitro"}, PredictionStatus.NEEDS_HUMAN_REVIEW),
        art("3", SECTIONS, {"study_type": "in vivo"}, PredictionStatus.NEEDS_HUMAN_REVIEW),
        art("4", None, {"study_type": "in vivo"}, PredictionStatus.NEEDS_HUMAN_REVIEW),
    ]
    specs[3][0].abstract = "abs"
    await session.flush()
    for a, answers, status in specs:
        session.add(
            ArticlePrediction(article_id=a.id, model_used="m", status=status, decision_json=answers)
        )
    await session.commit()
    base = f"/api/v1/projects/{lead_project.id}"

    # diagram: the criteria are counted only on the main search
    c = (await client.get(f"{base}/prisma")).json()
    assert c["triage_excluded"] == 2
    assert c["triage_reasons"] == [
        {"key": "study_type", "label": "Study type", "when": "in vitro", "n": 2}
    ]
    assert c["included"] == 0 and c["sought"] == 2  # art 3 + art 4
    assert c["not_retrieved"] == 1  # art 4: abstract only, sections = methods
    assert c["assessed"] == 1

    # review queue: only the in vivo article with full text
    queue = (await client.get(f"{base}/articles", params={"status": "TO_REVIEW"})).json()
    assert [i["pmid"] for i in queue["items"]] == ["3"]
    # every article carries its criterion exclusion reason
    lst = (await client.get(f"{base}/articles", params={"per_page": 10})).json()
    by_pmid = {i["pmid"]: i for i in lst["items"]}
    assert by_pmid["1"]["triage_excluded"] == {
        "key": "study_type",
        "label": "Study type",
        "when": "in vitro",
    }
    assert by_pmid["2"]["triage_excluded"]["key"] == "study_type"
    assert by_pmid["3"]["triage_excluded"] is None
    assert by_pmid["4"]["triage_excluded"] is None

    # a derived search keeps its historical behaviour (no criteria)
    r = await client.post(
        f"{base}/searches", json={"name": "Retenus", "selection": {"status": "AUTO_ACCEPTED"}}
    )
    d = (await client.get(f"{base}/prisma", params={"search": r.json()["id"]})).json()
    assert "triage_excluded" not in d
