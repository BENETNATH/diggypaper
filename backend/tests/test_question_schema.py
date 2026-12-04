"""Question + project-specific fields (app/schema.py) — offline."""

import pytest

from app.schema import (
    active_fields,
    build_system_prompt,
    check_fields,
    coerce_prediction,
    compute_metrics,
    condition_description,
    condition_holds,
    validate_decision,
)
from app.searches import ensure_default_search
from tests.test_gold_api import _make_project_with_article


def _coerced(fields, prediction) -> dict:
    """coerce_prediction avec le narrowing dict (entrée dict → sortie dict)."""
    p = coerce_prediction(fields, prediction)
    assert p is not None
    return p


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
    assert p is not None  # entrée dict → sortie dict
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
    assert _coerced(it, {"days": 5})["days"] == 5
    assert _coerced(it, {"days": 5.0})["days"] == 5
    assert _coerced(it, {"days": "5"})["days"] == 5
    assert _coerced(it, {"days": "-7"})["days"] == -7
    assert _coerced(it, {"days": True})["days"] is True
    assert _coerced(it, {"days": 5.5})["days"] == 5.5
    assert _coerced(it, {"days": "abc"})["days"] == "abc"
    assert coerce_prediction(it, {}) == {}


def test_coerce_prediction_multichoice():
    """R3: insensible à la casse → orthographe de l'option ; hallucination
    conservée ; doublons dédoublonnés ; chaîne option unique → [option]."""
    mc = [{"key": "model", "type": "multichoice", "options": ["RAT", "RABBIT"]}]
    assert _coerced(mc, {"model": ["rat", "Rabbit"]})["model"] == ["RAT", "RABBIT"]
    assert _coerced(mc, {"model": ["RAT", "MOUSE"]})["model"] == ["RAT", "MOUSE"]
    assert _coerced(mc, {"model": ["RAT", "rat"]})["model"] == ["RAT"]
    assert _coerced(mc, {"model": "RAT"})["model"] == ["RAT"]
    assert _coerced(mc, {"model": "rabbit"})["model"] == ["RABBIT"]
    assert _coerced(mc, {"model": "nope"})["model"] == "nope"
    assert _coerced(mc, {"model": []})["model"] == []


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


# ---------------------------------------------------------------------------
# Skip logic (spec 2026-12-01-questions-conditionnelles) + PRISMA triage
# (spec 2026-12-01-prisma-criteres-exclusion) — validation matrix.
# ---------------------------------------------------------------------------


def _fields(*items):
    return [dict(f) for f in items]


BASE = {"key": "animal", "label": "Animal", "type": "boolean"}
DEP = {
    "key": "group_size",
    "label": "Group size",
    "type": "integer",
    "condition": {"field": "animal", "op": "eq", "value": True},
}


def test_condition_validation_matrix():
    # boolean eq true/false — ok
    check_fields(_fields(BASE, DEP))
    check_fields(
        _fields(BASE, {**DEP, "condition": {"field": "animal", "op": "eq", "value": False}})
    )
    # `in` on a boolean source — refused
    with pytest.raises(ValueError):
        check_fields(
            _fields(BASE, {**DEP, "condition": {"field": "animal", "op": "in", "value": [True]}})
        )
    # choice `in` with 1 and 2 options — ok, disjunction kept
    choice = {
        "key": "study_type",
        "label": "Study",
        "type": "choice",
        "options": ["in vivo", "in vitro"],
    }
    f = check_fields(
        _fields(
            choice,
            {
                "key": "detail",
                "label": "Detail",
                "type": "text",
                "condition": {"field": "study_type", "op": "in", "value": ["in vivo"]},
            },
        )
    )
    assert f[1]["condition"] == {"field": "study_type", "op": "in", "value": ["in vivo"]}
    check_fields(
        _fields(
            choice,
            {
                "key": "detail",
                "label": "Detail",
                "type": "text",
                "condition": {
                    "field": "study_type",
                    "op": "in",
                    "value": ["in vivo", "in vitro"],
                },
            },
        )
    )
    # unknown option / empty list / `eq` on a choice source — refused
    for value in (["ex vivo"], []):
        with pytest.raises(ValueError):
            check_fields(
                _fields(
                    choice,
                    {
                        "key": "detail",
                        "label": "D",
                        "type": "text",
                        "condition": {"field": "study_type", "op": "in", "value": value},
                    },
                )
            )
    with pytest.raises(ValueError):
        check_fields(
            _fields(
                choice,
                {
                    "key": "detail",
                    "label": "D",
                    "type": "text",
                    "condition": {"field": "study_type", "op": "eq", "value": "in vivo"},
                },
            )
        )
    # multichoice source: contains_any / contains_none — ok; value must be options
    multi = {
        "key": "species",
        "label": "Species",
        "type": "multichoice",
        "options": ["mice", "rats", "cats"],
    }
    check_fields(
        _fields(
            multi,
            {
                "key": "dose",
                "label": "Dose",
                "type": "integer",
                "condition": {"field": "species", "op": "contains_any", "value": ["mice"]},
            },
        )
    )
    check_fields(
        _fields(
            multi,
            {
                "key": "dose",
                "label": "Dose",
                "type": "integer",
                "condition": {"field": "species", "op": "contains_none", "value": ["rats", "cats"]},
            },
        )
    )
    with pytest.raises(ValueError):
        check_fields(
            _fields(
                multi,
                {
                    "key": "dose",
                    "label": "Dose",
                    "type": "integer",
                    "condition": {"field": "species", "op": "contains_any", "value": ["dogs"]},
                },
            )
        )
    # integer source: lt/eq/gt ok; `ne` / non-int value refused
    n = {"key": "n_groups", "label": "N groups", "type": "integer"}
    for op in ("lt", "eq", "gt"):
        check_fields(
            _fields(
                n,
                {
                    "key": "s",
                    "label": "S",
                    "type": "text",
                    "condition": {"field": "n_groups", "op": op, "value": 3},
                },
            )
        )
    with pytest.raises(ValueError):
        check_fields(
            _fields(
                n,
                {
                    "key": "s",
                    "label": "S",
                    "type": "text",
                    "condition": {"field": "n_groups", "op": "ne", "value": 3},
                },
            )
        )
    with pytest.raises(ValueError):
        check_fields(
            _fields(
                n,
                {
                    "key": "s",
                    "label": "S",
                    "type": "text",
                    "condition": {"field": "n_groups", "op": "gt", "value": "3"},
                },
            )
        )
    # unknown reference, later reference, text source — refused
    with pytest.raises(ValueError):
        check_fields(
            _fields(BASE, {**DEP, "condition": {"field": "ghost", "op": "eq", "value": True}})
        )
    with pytest.raises(ValueError):
        check_fields(_fields(DEP, BASE))
    with pytest.raises(ValueError):
        check_fields(
            _fields(
                {"key": "note", "label": "Note", "type": "text"},
                {
                    "key": "s",
                    "label": "S",
                    "type": "text",
                    "condition": {"field": "note", "op": "eq", "value": "x"},
                },
            )
        )
    # condition + primary — refused
    with pytest.raises(ValueError):
        check_fields(_fields(BASE, {**DEP, "primary": True}))
    # condition + triage — refused (both orders)
    with pytest.raises(ValueError):
        check_fields(_fields(BASE, {**DEP, "triage": True, "triage_when": False}))


def test_triage_validation_matrix():
    # boolean criterion
    out = check_fields(_fields({**BASE, "triage": True, "triage_when": False}))
    assert out[0]["triage"] is True and out[0]["triage_when"] is False
    # choice criterion: triage_when canonicalized to the option spelling
    choice = {
        "key": "study_type",
        "label": "Study",
        "type": "choice",
        "options": ["in vivo", "in vitro"],
    }
    out = check_fields(_fields({**choice, "triage": True, "triage_when": " in vitro "}))
    assert out[0]["triage_when"] == "in vitro"
    # boolean triage_when non-boolean — refused
    with pytest.raises(ValueError):
        check_fields(_fields({**BASE, "triage": True, "triage_when": "yes"}))
    # integer triage — refused (E2E: control absent, 400 if forced)
    with pytest.raises(ValueError):
        check_fields(
            _fields({"key": "n", "label": "N", "type": "integer", "triage": True, "triage_when": 3})
        )
    # triage_when referencing a removed option — refused
    with pytest.raises(ValueError):
        check_fields(_fields({**choice, "triage": True, "triage_when": "ex vivo"}))
    # a triage field referenced by another field's condition — permitted
    out = check_fields(
        _fields(
            {**choice, "triage": True, "triage_when": "in vitro"},
            {
                "key": "detail",
                "label": "Detail",
                "type": "text",
                "condition": {"field": "study_type", "op": "in", "value": ["in vivo"]},
            },
        )
    )
    assert out[1]["condition"]["field"] == "study_type"


def test_active_fields_cascade():
    fields = check_fields(
        _fields(
            BASE,
            DEP,
            {
                "key": "subgroup",
                "label": "Subgroup",
                "type": "text",
                "condition": {"field": "group_size", "op": "gt", "value": 3},
            },
        )
    )
    # nothing answered: only the source is active
    assert [f["key"] for f in active_fields(fields, {})] == ["animal"]
    # source false: transitive chain A->B->C inactive, B/C values kept
    assert [f["key"] for f in active_fields(fields, {"animal": False, "group_size": 4})] == [
        "animal"
    ]
    # source true, group_size > 3: all three
    keys = [f["key"] for f in active_fields(fields, {"animal": True, "group_size": 4})]
    assert keys == ["animal", "group_size", "subgroup"]
    # source true, group_size = 3: subgroup inactive
    keys = [f["key"] for f in active_fields(fields, {"animal": True, "group_size": 3})]
    assert keys == ["animal", "group_size"]
    # two fields on the same source
    fields = check_fields(
        _fields(
            {
                "key": "study_type",
                "label": "Study",
                "type": "choice",
                "options": ["in vivo", "in vitro"],
            },
            {
                "key": "a",
                "label": "A",
                "type": "text",
                "condition": {"field": "study_type", "op": "in", "value": ["in vivo"]},
            },
            {
                "key": "b",
                "label": "B",
                "type": "text",
                "condition": {"field": "study_type", "op": "in", "value": ["in vitro"]},
            },
        )
    )
    assert [f["key"] for f in active_fields(fields, {"study_type": "in vivo"})] == [
        "study_type",
        "a",
    ]
    assert [f["key"] for f in active_fields(fields, {"study_type": "in vitro"})] == [
        "study_type",
        "b",
    ]
    # wrong-type value on the source: dependent inactive (never crashed)
    assert [f["key"] for f in active_fields(fields, {"study_type": 42})] == ["study_type"]


def test_condition_holds_operators():
    b = {"key": "b", "label": "B", "type": "boolean"}
    assert condition_holds(b, True, "eq", True) is True
    assert condition_holds(b, False, "eq", True) is False
    assert condition_holds(b, None, "eq", True) is False
    assert condition_holds(b, "true", "eq", True) is False
    c = {"key": "c", "label": "C", "type": "choice", "options": ["x", "y"]}
    assert condition_holds(c, "x", "in", ["x", "y"]) is True
    assert condition_holds(c, " x ", "in", ["x"]) is True  # whitespace-insensitive
    m = {"key": "m", "label": "M", "type": "multichoice", "options": ["a", "b"]}
    assert condition_holds(m, ["a"], "contains_any", ["a"]) is True
    assert condition_holds(m, ["c"], "contains_any", ["a"]) is False
    assert condition_holds(m, ["c"], "contains_none", ["a"]) is True
    assert condition_holds(m, ["a", "c"], "contains_none", ["a"]) is False
    assert condition_holds(m, None, "contains_any", ["a"]) is False
    i = {"key": "i", "label": "I", "type": "integer"}
    assert condition_holds(i, 4, "lt", 5) is True
    assert condition_holds(i, 5, "eq", 5) is True
    assert condition_holds(i, 4, "gt", 5) is False
    assert condition_holds(i, True, "gt", 0) is False  # bool is not an int answer
    assert condition_holds(i, "4", "lt", 5) is False


def test_condition_description_wording():
    fields = check_fields(
        _fields(
            BASE,
            DEP,
            {"key": "kind", "label": "Kind", "type": "choice", "options": ["a", "b"]},
            {
                "key": "k2",
                "label": "K2",
                "type": "text",
                "condition": {"field": "kind", "op": "in", "value": ["a", "b"]},
            },
            {"key": "sp", "label": "Sp", "type": "multichoice", "options": ["m", "r"]},
            {
                "key": "s2",
                "label": "S2",
                "type": "text",
                "condition": {"field": "sp", "op": "contains_none", "value": ["r"]},
            },
            {"key": "n", "label": "N", "type": "integer"},
            {
                "key": "s3",
                "label": "S3",
                "type": "text",
                "condition": {"field": "n", "op": "lt", "value": 5},
            },
        )
    )
    by = {f["key"]: f for f in fields}
    assert condition_description(fields, by["group_size"]["condition"]) == "true"
    assert condition_description(fields, by["k2"]["condition"]) == 'one of "a", "b"'
    assert condition_description(fields, by["s2"]["condition"]) == 'none of "r"'
    assert condition_description(fields, by["s3"]["condition"]) == "< 5"


def test_validate_decision_inactive_fields():
    """B2: a field inactive given the answers present is ignored (its value is
    kept, never invalidated); an active field left missing is an error."""
    fields = check_fields(_fields(BASE, DEP))
    # animal=false: group_size inactive — a stale value is tolerated
    assert validate_decision(fields, {"animal": False, "group_size": "not an int"}) == []
    # animal=true: group_size active — missing is an error, bad type too
    assert validate_decision(fields, {"animal": True}) == ["missing: group_size"]
    assert "group_size: integer expected" in validate_decision(
        fields, {"animal": True, "group_size": "3"}
    )
    # no answer on the source: dependent inactive, no missing error
    assert validate_decision(fields, {}) == ["missing: animal"]
    # standard keys still validated, on every branch
    assert validate_decision(fields, {"animal": False, "confidence_score": 9}) == [
        "confidence_score: number in [0, 1]"
    ]


def test_prompt_conditional_comment_line():
    """B3: a conditional field changes ONLY its comment line; the type line
    and the rest of the prompt are unchanged."""
    fields = check_fields(_fields(BASE, DEP))
    plain = check_fields(
        _fields(BASE, {"key": "group_size", "label": "Group size", "type": "integer"})
    )
    with_cond = build_system_prompt("Q", fields)
    without = build_system_prompt("Q", plain)
    base_line = '  "group_size": integer,  // Group size'
    assert base_line in without
    assert f'{base_line} — only if "Animal" is true; otherwise omit this key' in with_cond
    assert build_system_prompt("Q", fields).replace(base_line, "") == with_cond.replace(
        base_line, ""
    )
    # choice condition wording
    fields = check_fields(
        _fields(
            {"key": "kind", "label": "Kind", "type": "choice", "options": ["a", "b"]},
            {
                "key": "d",
                "label": "D",
                "type": "text",
                "condition": {"field": "kind", "op": "in", "value": ["a", "b"]},
            },
        )
    )
    assert (
        '  "d": string,  // D — only if "Kind" is one of "a", "b"; otherwise omit this key'
        in build_system_prompt(None, fields)
    )


def test_compute_metrics_activity_on_gold():
    """B3: accuracy counts only keys active on the gold (truth); quotes are
    restricted to the active keys (dict form), flat legacy lists kept."""
    fields = check_fields(_fields(BASE, DEP))
    # gold says animal=true (group_size active) and the model matches
    m = compute_metrics(
        fields, {"animal": True, "group_size": 4}, {"animal": True, "group_size": 4}
    )
    assert m["accuracy"] == 1.0
    # gold animal=false: group_size inactive — even a wrong model value does not count
    m = compute_metrics(
        fields, {"animal": False, "group_size": 99}, {"animal": False, "group_size": 4}
    )
    assert m["accuracy"] == 1.0
    # gold unanswered: animal active and missing on both sides — missing==missing
    # counts as exact (pre-existing semantics, unchanged)
    m = compute_metrics(fields, {}, {})
    assert m["accuracy"] == 1.0
    m = compute_metrics(fields, {"animal": True}, {})
    assert m["accuracy"] == 0.0
    # dict quotes restricted to active keys: the group_size quote on an inactive
    # gold does not count in the gold set
    truth = {
        "animal": False,
        "evidence_quotes": {"group_size": ["quote about groups"], "animal": ["animal quote"]},
    }
    pred = {"animal": False, "evidence_quotes": {"animal": ["animal quote"]}}
    m = compute_metrics(fields, pred, truth)
    assert m["recall_score"] == 1.0 and m["precision_score"] == 1.0
    # same answers but gold animal=true: the group_size quote counts now
    truth["animal"] = True
    m = compute_metrics(fields, pred, truth)
    assert m["recall_score"] == 0.5


def test_definition_hash_covers_conditions():
    """B4: adding / removing / changing a condition changes the hash; a badge
    edit does not (pre-existing rule, kept)."""
    from app.searches import definition_hash

    base = check_fields(
        _fields(BASE, {"key": "group_size", "label": "Group size", "type": "integer"})
    )
    cond = check_fields(_fields(BASE, DEP))
    other = check_fields(
        _fields(BASE, {**DEP, "condition": {"field": "animal", "op": "eq", "value": False}})
    )
    h_base = definition_hash("Q", base)
    assert definition_hash("Q", cond) != h_base != definition_hash("Q", other)
    assert definition_hash("Q", cond) != definition_hash("Q", other)
    # badge toggle: unchanged
    assert definition_hash("Q", cond) == definition_hash("Q", [{**f, "badge": True} for f in cond])
