"""Question + project-specific fields (app/schema.py) — offline."""

import pytest

from app.schema import (
    build_system_prompt,
    check_fields,
    coerce_prediction,
    compute_metrics,
    validate_decision,
)
from app.searches import ensure_default_search
from tests.test_gold_api import _make_project_with_article

FIELDS = [
    {"key": "design", "label": "Design", "type": "choice", "options": ["RCT", "COHORT"]},
    {"key": "blinded", "label": "Blinded", "type": "boolean"},
]


def test_check_fields_rejects_bad_input():
    assert check_fields(FIELDS) == FIELDS
    for bad in (
        [],
        [{"key": "Bad Key", "type": "text"}],
        [{"key": "confidence_score", "type": "text"}],
        [{"key": "watch_q_0", "type": "boolean"}],
        [{"key": "a", "type": "choice", "options": ["x"]}],
        [{"key": "a", "type": "text"}, {"key": "a", "type": "text"}],
    ):
        with pytest.raises(ValueError):
            check_fields(bad)


def test_build_system_prompt_requires_question_or_fields():
    """spec 2026-11-06-ux-refonte-v4 R1: nothing to answer at all → refused."""
    with pytest.raises(ValueError, match="question or fields required"):
        build_system_prompt(None, [])
    with pytest.raises(ValueError, match="question or fields required"):
        build_system_prompt("   ", [])


def test_build_system_prompt_neutral_without_question():
    """spec 2026-11-06-ux-refonte-v4 R1: an empty orientation is fine — the
    prompt is built from the answer items alone (no question line)."""
    prompt = build_system_prompt(None, FIELDS)
    assert "answer this question" not in prompt
    assert '"design": "RCT" | "COHORT"' in prompt
    assert build_system_prompt("   ", FIELDS) == prompt  # blank == absent


def test_prompt_evidence_quotes_per_field():
    """spec 2026-11-23 P-5: the model answers evidence_quotes as a dict, one
    list per field (up to 3 verbatim quotes, nothing for an unsupported field)."""
    prompt = build_system_prompt("Blinding?", FIELDS)
    assert '"evidence_quotes": { "<field key>": [ string' in prompt
    assert "up to 3" in prompt
    assert "or nothing" in prompt


def test_compute_metrics_flattens_dict_evidence_quotes():
    """spec 2026-11-23 P-5: dict (per field) and flat list (legacy) give the
    same P/R/F1 — no migration of existing predictions."""
    truth = {"design": "RCT", "blinded": True, "evidence_quotes": ["q1"]}
    flat = {"design": "RCT", "blinded": True, "evidence_quotes": ["q1", "q2"]}
    m_flat = compute_metrics(FIELDS, flat, truth)
    m_dict = compute_metrics(
        FIELDS,
        {
            "design": "RCT",
            "blinded": True,
            "evidence_quotes": {"design": ["q1", "q2"], "blinded": []},
        },
        truth,
    )
    assert m_dict == m_flat


def test_validate_metrics_prompt():
    ok = {"design": "RCT", "blinded": True, "confidence_score": 0.5}
    assert validate_decision(FIELDS, ok) == []
    assert validate_decision(FIELDS, {"design": "X", "blinded": "yes"})
    m = compute_metrics(FIELDS, ok, {"design": "rct", "blinded": False})
    assert m["accuracy"] == 0.5
    prompt = build_system_prompt("Is it blinded?", FIELDS)
    assert "Is it blinded?" in prompt and '"design": "RCT" | "COHORT"' in prompt


def test_option_spelling_ignores_whitespace_runs():
    """Bug 2026-12-01 (corpus « test d1 ») : des options collées d'un PDF
    portent des espaces doubles ; une réponse du modèle avec l'espacement
    normalisé doit être ré-orthographiée vers l'option canonique (et ne pas
    rester « hallucination » bloquant la confirmation humaine ensuite)."""
    from app.schema import _option_spelling

    options = ["no  interaction of organs", "lack of immune system"]
    assert _option_spelling(options, "no interaction of organs") == "no  interaction of organs"
    assert _option_spelling(options, "LACK OF IMMUNE SYSTEM") == "lack of immune system"
    assert _option_spelling(options, "not an option") == "not an option"


def test_coerce_prediction_multichoice_whitespace():
    """Les valeurs multichoice du modèle sont ré-orthographiées vers l'option
    canonique, espaces indifférents (bug 2026-12-01)."""
    fields = [
        {
            "key": "reasons",
            "label": "R",
            "type": "multichoice",
            "options": ["no  interaction of organs", "lack of immune system"],
        },
    ]
    p = coerce_prediction(
        fields, {"reasons": ["no interaction of organs", "Lack of Immune System"]}
    )
    assert p["reasons"] == ["no  interaction of organs", "lack of immune system"]


def test_validate_decision_whitespace_tolerant():
    """Validation humaine (confirmation de réponse) : la comparaison ignore les
    séquences d'espaces — les prédictions stockées avant le fix
    d'« re-spelling » doivent rester confirmables (bug 2026-12-01)."""
    fields = [
        {
            "key": "reasons",
            "label": "R",
            "type": "multichoice",
            "options": ["no  interaction of organs"],
        },
        {"key": "design", "label": "D", "type": "choice", "options": ["RCT", "COHORT"]},
    ]
    assert (
        validate_decision(fields, {"reasons": ["no interaction of organs"], "design": "RCT"}) == []
    )
    assert validate_decision(fields, {"reasons": ["no interaction of organs"], "design": "X"})
    # la casse reste stricte pour les réponses humaines (re-spelling côté modèle)
    assert validate_decision(fields, {"reasons": ["No  Interaction Of Organs"], "design": "RCT"})


def test_check_fields_normalizes_option_whitespace():
    """Les options sont normalisées à la définition (espaces multiples
    aplanis, extrémités coupées) — collage PDF (bug 2026-12-01)."""
    out = check_fields(
        [
            {
                "key": "reasons",
                "label": "R",
                "type": "multichoice",
                "options": [
                    "  no  interaction  ",
                    "lack of immune system",
                    "lack of immune system",
                ],
            }
        ]
    )
    assert out[0]["options"] == ["no interaction", "lack of immune system"]


async def test_custom_schema_flow(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project, article = await _make_project_with_article(session, researcher_user)
    await ensure_default_search(session, project)
    base = f"/api/v1/projects/{project.id}"
    r = await client.patch(base, json={"question": "Blinding?", "fields": FIELDS})
    assert r.status_code == 200 and r.json()["custom_schema"] is True
    assert (
        await client.patch(base, json={"fields": [{"key": "x", "type": "nope"}]})
    ).status_code == 422
    gt = {"design": "RCT", "blinded": True}
    r = await client.post(
        f"{base}/gold", json={"article_id": str(article.id), "ground_truth_json": gt}
    )
    assert r.status_code == 201
    r = await client.post(
        f"{base}/gold", json={"article_id": str(article.id), "ground_truth_json": {"design": "?"}}
    )
    assert r.status_code == 422
    r = await client.post(f"{base}/articles/{article.id}/annotation", json=gt)
    assert r.status_code == 201 and r.json()["decision_json"]["design"] == "RCT"
    r = await client.post(f"{base}/prompts/generate")
    assert r.status_code == 201
    assert "Blinding?" in r.json()["system_prompt"] and r.json()["version_number"] == "v1.0"


# --- spec 2026-11-30-types-multichoice-integer ---------------------------------

MC_FIELDS = [
    {"key": "model", "label": "Modèle animal", "type": "multichoice", "options": ["RAT", "RABBIT"]},
    {"key": "days", "label": "Durée (jours)", "type": "integer"},
]


def test_check_fields_multichoice_and_integer():
    """R1: multichoice = choice with options (strip + dedup, >= 2); integer has
    no options (options given are ignored, not an error)."""
    out = check_fields(MC_FIELDS)
    assert out[0]["options"] == ["RAT", "RABBIT"]
    assert "options" not in out[1]
    deduped = check_fields(
        [{"key": "m", "label": "M", "type": "multichoice", "options": [" A ", "A", "b"]}]
    )
    assert deduped[0]["options"] == ["A", "b"]
    assert (
        check_fields([{"key": "d", "label": "D", "type": "integer", "options": ["1", "2"]}])[0][
            "type"
        ]
        == "integer"
    )
    for bad in (
        [{"key": "m", "label": "M", "type": "multichoice", "options": ["A"]}],  # < 2 options
        [{"key": "x", "type": "nope"}],  # unknown type
    ):
        with pytest.raises(ValueError):
            check_fields(bad)


def test_check_fields_primary_eligibility():
    """R1: multichoice is eligible (metric forced to accuracy); integer / text
    are not (primary silently ignored, as today)."""
    out = check_fields(
        [
            {
                "key": "m",
                "label": "M",
                "type": "multichoice",
                "options": ["A", "B"],
                "primary": True,
                "metric": "recall",
            },
            {"key": "b", "label": "B", "type": "boolean"},
        ]
    )
    assert out[0]["primary"] is True and out[0]["metric"] == "accuracy"
    assert (
        check_fields([{"key": "n", "label": "N", "type": "integer", "primary": True}])[0].get(
            "primary"
        )
        is None
    )
    assert (
        check_fields([{"key": "t", "label": "T", "type": "text", "primary": True}])[0].get(
            "primary"
        )
        is None
    )


def test_validate_decision_multichoice_and_integer():
    """R2: multichoice = list of option strings without duplicates (empty list
    valid); integer = strict int (bool excluded, float / str / null rejected)."""
    mc = [{"key": "model", "type": "multichoice", "options": ["RAT", "RABBIT"]}]
    assert validate_decision(mc, {"model": ["RAT", "RABBIT"]}) == []
    assert validate_decision(mc, {"model": []}) == []  # « aucune option choisie »
    assert validate_decision(mc, {"model": ["RAT", "RAT"]})  # doublon
    assert validate_decision(mc, {"model": "RAT"})  # pas une liste
    assert validate_decision(mc, {"model": ["RAT", "MOUSE"]})  # option inconnue
    assert validate_decision(mc, {"model": ["RAT", 1]})  # élément non chaîne
    it = [{"key": "days", "type": "integer"}]
    assert validate_decision(it, {"days": 42}) == []
    assert validate_decision(it, {"days": -3}) == []  # bornes: aucune
    assert validate_decision(it, {"days": True})  # bool n'est pas un entier
    assert validate_decision(it, {"days": 5.0})
    assert validate_decision(it, {"days": "5"})
    assert validate_decision(it, {}) == ["missing: days"]  # null = champ manquant


def test_prompt_multichoice_and_integer_shapes():
    """R4: multichoice = array of the exact options; integer = bare integer."""
    prompt = build_system_prompt("Q ?", MC_FIELDS)
    assert '"model": ["RAT" | "RABBIT"]' in prompt
    assert '"days": integer' in prompt
    assert "0 to n" in prompt  # commentaire : tableau d'options, sans doublon


def test_coerce_prediction_integer():
    """R3: int / float entier / chaîne numérique → int ; bool et tout le reste
    passent tels quels (invalidité visible, jamais d'effacement)."""
    it = [{"key": "days", "type": "integer"}]
    assert coerce_prediction(it, {"days": 5})["days"] == 5
    assert coerce_prediction(it, {"days": 5.0})["days"] == 5
    assert coerce_prediction(it, {"days": "5"})["days"] == 5
    assert coerce_prediction(it, {"days": "-7"})["days"] == -7
    assert coerce_prediction(it, {"days": True})["days"] is True
    assert coerce_prediction(it, {"days": 5.5})["days"] == 5.5
    assert coerce_prediction(it, {"days": "abc"})["days"] == "abc"
    assert coerce_prediction(it, {}) == {}


def test_coerce_prediction_multichoice():
    """R3: insensible à la casse → orthographe de l'option ; hallucination
    conservée ; doublons dédoublonnés ; chaîne option unique → [option]."""
    mc = [{"key": "model", "type": "multichoice", "options": ["RAT", "RABBIT"]}]
    assert coerce_prediction(mc, {"model": ["rat", "Rabbit"]})["model"] == ["RAT", "RABBIT"]
    assert coerce_prediction(mc, {"model": ["RAT", "MOUSE"]})["model"] == ["RAT", "MOUSE"]
    assert coerce_prediction(mc, {"model": ["RAT", "rat"]})["model"] == ["RAT"]
    assert coerce_prediction(mc, {"model": "RAT"})["model"] == ["RAT"]
    assert coerce_prediction(mc, {"model": "rabbit"})["model"] == ["RABBIT"]
    assert coerce_prediction(mc, {"model": "nope"})["model"] == "nope"
    assert coerce_prediction(mc, {"model": []})["model"] == []


def test_coerce_prediction_untouched_types():
    """R3: boolean / choice / text — aucune coercion, régression."""
    f = [
        {"key": "design", "type": "choice", "options": ["RCT", "COHORT"]},
        {"key": "blinded", "type": "boolean"},
        {"key": "note", "type": "text"},
    ]
    pred = {"design": "RCT", "blinded": True, "note": "x", "field_confidence": {"design": 0.9}}
    assert coerce_prediction(f, pred) == pred


def test_compute_metrics_multichoice_and_integer():
    """R5: _norm — liste → tuple trié (ordre insensible) ; entiers en égalité exacte."""
    f = [
        {"key": "model", "type": "multichoice", "options": ["RAT", "RABBIT"]},
        {"key": "days", "type": "integer"},
    ]
    assert (
        compute_metrics(
            f, {"model": ["RAT", "RABBIT"], "days": 5}, {"model": ["RABBIT", "RAT"], "days": 5}
        )["accuracy"]
        == 1.0
    )
    assert (
        compute_metrics(f, {"model": ["RAT"], "days": 5}, {"model": ["RAT", "RABBIT"], "days": 6})[
            "accuracy"
        ]
        == 0.0
    )


async def test_multichoice_integer_annotation_and_gold(client, session, researcher_user, do_login):
    """Endpoints : un projet multichoice + integer — payload valide 201, invalide 422."""
    fields = MC_FIELDS
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project, article = await _make_project_with_article(session, researcher_user, fields)
    base = f"/api/v1/projects/{project.id}"
    assert (await client.patch(base, json={"fields": fields})).status_code == 200
    good = {"model": ["RAT"], "days": 3}
    r = await client.post(
        f"{base}/gold", json={"article_id": str(article.id), "ground_truth_json": good}
    )
    assert r.status_code == 201
    for bad in (
        {"model": "RAT", "days": 3},  # pas une liste
        {"model": ["RAT", "RAT"], "days": 3},  # doublon
        {"model": ["RAT"], "days": "3"},  # entier en chaîne
        {"model": ["RAT"], "days": True},  # bool
    ):
        r = await client.post(
            f"{base}/gold", json={"article_id": str(article.id), "ground_truth_json": bad}
        )
        assert r.status_code == 422, (bad, r.text)
    r = await client.post(f"{base}/articles/{article.id}/annotation", json=good)
    assert r.status_code == 201 and r.json()["decision_json"]["model"] == ["RAT"]
    for bad in (
        {"model": "RAT", "days": 3},
        {"model": ["RAT"], "days": 5.0},
    ):
        r = await client.post(f"{base}/articles/{article.id}/annotation", json=bad)
        assert r.status_code == 422, (bad, r.text)


async def test_articles_prediction_status_and_auto_prompt(
    client, session, researcher_user, do_login
):
    from app.db.models import ArticlePrediction, PredictionStatus

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project, article = await _make_project_with_article(session, researcher_user)
    search = await ensure_default_search(session, project)
    search.question = "Which design?"  # a prompt needs a real question (no legacy fallback)
    await session.commit()
    base = f"/api/v1/projects/{project.id}"
    r = (await client.get(f"{base}/articles")).json()
    assert r["items"][0]["prediction_status"] is None and r["stats"] == {"NONE": 1, "TO_REVIEW": 0}
    session.add(
        ArticlePrediction(
            article_id=article.id,
            model_used="m",
            confidence_score=0.5,
            status=PredictionStatus.NEEDS_HUMAN_REVIEW,
        )
    )
    await session.commit()
    r = (await client.get(f"{base}/articles", params={"status": "TO_REVIEW"})).json()
    assert r["total"] == 1 and r["items"][0]["confidence"] == 0.5
    assert (await client.get(f"{base}/articles", params={"status": "NONE"})).json()["total"] == 0
    # the auto prompt is reused as long as the question does not change
    p1 = (await client.post(f"{base}/prompts/generate")).json()
    assert (await client.post(f"{base}/prompts/generate")).json()["id"] == p1["id"]
