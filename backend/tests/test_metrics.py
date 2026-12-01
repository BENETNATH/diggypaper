"""Validation metrics (app/metrics.py) and gold examples (app/gold_examples.py)."""

import pytest

from app import gold_examples, metrics

FIELDS = [
    {"key": "ai", "label": "AI", "type": "boolean"},
    {"key": "sex", "label": "Sex", "type": "choice", "options": ["M", "F"]},
    {"key": "note", "label": "Note", "type": "text"},
]


def d(ai=True, sex="M", note="deep lab cut", conf=0.9):
    return {"ai": ai, "sex": sex, "note": note, "confidence_score": conf}


def test_score_binary_item_choice_and_text():
    gold = {1: d(), 2: d(ai=False, conf=0.1), 3: d(), 4: d(ai=False, sex="F", conf=0.1)}
    preds = {
        1: d(),
        2: d(ai=True, conf=0.8),
        3: d(ai=False, conf=0.2),
        4: d(ai=False, sex="F", conf=0.1),
    }
    s = metrics.score(FIELDS, preds, gold)
    assert s["n"] == 4
    rel = s[
        "relevance"
    ]  # relevance: 1 true positive, 1 false positive, 1 false negative, 1 true negative
    assert (rel["tp"], rel["fp"], rel["fn"], rel["tn"]) == (1, 1, 1, 1)
    assert rel["recall"] == pytest.approx(0.5) and rel["precision"] == pytest.approx(0.5)
    assert s["items"]["ai"]["recall"] == pytest.approx(0.5)
    assert s["items"]["sex"]["accuracy"] == 1.0
    assert s["items"]["note"]["f1"] == 1.0  # text: word overlap, not strict equality
    assert s["accuracy"] == pytest.approx((0.5 + 1.0) / 2)  # average of the boolean / choice items


def test_score_excludes_examples_and_unmatched_articles():
    gold = {1: d(), 2: d(), 3: d()}
    preds = {1: d(), 2: d(ai=False, conf=0.1)}  # 3 not predicted
    s = metrics.score(FIELDS, preds, gold, exclude={1})
    assert s["n"] == 1  # only article 2 counts (1 is a prompt example, 3 has no prediction)


def test_text_matching_is_not_strict_and_normalised():
    s = metrics.score(
        FIELDS,
        {1: d(sex=" m ", note="DeepLabCut was used")},
        {1: d(sex="M", note="deeplabcut used")},
    )
    assert s["items"]["sex"]["accuracy"] == 1.0  # case and spaces ignored
    assert 0 < s["items"]["note"]["f1"] < 1


def test_score_multichoice_set_metrics():
    """spec 2026-11-30 R5: multichoice = set comparison — accuracy (exact set)
    + f1 (overlap |∩|/|∪|, both empty → 1.0), order-insensitive."""
    fields = [
        {
            "key": "animals",
            "label": "A",
            "type": "multichoice",
            "options": ["RAT", "RABBIT", "MOUSE"],
        }
    ]
    gold = {
        1: {"animals": ["RAT", "RABBIT"], "confidence_score": 0.9},
        2: {"animals": ["RAT"], "confidence_score": 0.9},
        3: {"animals": [], "confidence_score": 0.9},
    }
    preds = {
        1: {"animals": ["RABBIT", "RAT"], "confidence_score": 0.9},  # same set, other order
        2: {"animals": ["RAT", "MOUSE"], "confidence_score": 0.9},  # overlap 1/2
        3: {"animals": [], "confidence_score": 0.9},  # both empty
    }
    s = metrics.score(fields, preds, gold)
    item = s["items"]["animals"]
    assert item["type"] == "multichoice" and item["n"] == 3
    assert item["accuracy"] == pytest.approx(2 / 3)
    # f1 per article: 1 → 1.0 ; 2 → |∩|/|∪| = 1/2 ; 3 → both empty → 1.0
    assert item["f1"] == pytest.approx((1.0 + 0.5 + 1.0) / 3)


def test_score_integer_item_no_metric_and_excluded():
    """spec 2026-11-30 R5: integer — no metric at all (raw-value accuracy is
    misleading), naturally excluded from the global average (items carrying
    ``accuracy`` only)."""
    fields = [
        {"key": "n", "label": "N", "type": "integer"},
        {"key": "ai", "label": "AI", "type": "boolean"},
    ]
    gold = {
        1: {"n": 10, "ai": True, "confidence_score": 0.9},
        2: {"n": 5, "ai": False, "confidence_score": 0.1},
    }
    preds = {
        1: {"n": 10, "ai": True, "confidence_score": 0.9},
        2: {"n": 99, "ai": True, "confidence_score": 0.8},
    }
    s = metrics.score(fields, preds, gold)
    assert s["items"]["n"] == {"type": "integer", "n": 2}
    assert "accuracy" not in s["items"]["n"] and "f1" not in s["items"]["n"]
    assert s["accuracy"] == s["items"]["ai"]["accuracy"]  # only the boolean item counts


def test_primary_value_multichoice():
    """spec 2026-11-30 R5: the ranking criterion on a multichoice field reads
    its accuracy."""
    fields = [
        {
            "key": "animals",
            "label": "A",
            "type": "multichoice",
            "options": ["RAT", "MOUSE"],
            "primary": True,
            "metric": "accuracy",
        }
    ]
    gold = {
        1: {"animals": ["RAT"], "confidence_score": 0.9},
        2: {"animals": ["MOUSE"], "confidence_score": 0.9},
    }
    preds = {
        1: {"animals": ["RAT"], "confidence_score": 0.9},
        2: {"animals": ["RAT"], "confidence_score": 0.9},
    }
    s = metrics.score(fields, preds, gold)
    assert metrics.primary_value(s, fields) == ("animals", "accuracy", pytest.approx(0.5))


def test_primary_value_follows_the_item_flagged_primary():
    gold = {1: d(), 2: d(ai=False, conf=0.1)}
    preds = {1: d(), 2: d(ai=True, conf=0.8)}
    s = metrics.score(FIELDS, preds, gold)
    assert metrics.primary_value(s, FIELDS)[:2] == ("relevance", "recall")  # default
    flagged = [{**FIELDS[0], "primary": True, "metric": "precision"}, *FIELDS[1:]]
    assert metrics.primary_value(s, flagged) == ("ai", "precision", pytest.approx(0.5))


def test_agreement_between_variants_and_disagreements():
    v = {
        "A": {1: d(), 2: d(ai=False, conf=0.1)},
        "B": {1: d(), 2: d(ai=False, conf=0.1)},
        "C": {1: d(), 2: d(ai=True, conf=0.9)},  # C deviates on article 2
    }
    ag = metrics.agreement(v, FIELDS)
    assert ag["A"] == ag["B"] == 1.0 and ag["C"] < 1.0
    assert metrics.agreement({"A": v["A"]}, FIELDS) == {}
    assert metrics.disagrees([d(), d()], FIELDS) is False
    assert metrics.disagrees([d(), d(sex="F")], FIELDS) is True
    assert metrics.disagrees([d(), None], FIELDS) is False


def test_agreement_multichoice_order_insensitive():
    """Regression: `_norm` must sort lists — unsorted lists are unhashable in the
    agreement Counter (TypeError) and order-dependent in disagrees."""
    mc = [{"key": "sexes", "label": "Sexes", "type": "multichoice", "options": ["M", "F"]}]
    ag = metrics.agreement({"A": {1: {"sexes": ["M", "F"]}}, "B": {1: {"sexes": ["F", "M"]}}}, mc)
    assert ag["A"] == ag["B"] == 1.0
    assert metrics.disagrees([{"sexes": ["M", "F"]}, {"sexes": ["F", "M"]}], mc) is False
    assert metrics.disagrees([{"sexes": ["M"]}, {"sexes": ["F", "M"]}], mc) is True


def test_disagrees_free_form_text():
    # No schema fields: free-form answers have no objective disagreement by default
    assert metrics.disagrees([{"content": "a"}, {"content": "b"}], []) is False
    assert metrics.disagrees([{"content": "a"}, {"content": "a"}], []) is False
    assert metrics.disagrees([{"thought": "a"}, {"thought": "b"}], []) is False
    assert metrics.disagrees([{"content": "a"}, None], []) is False
    # an empty decision counts as no answer, like None
    assert metrics.disagrees([{"content": "a"}, {}], []) is False
    # a variant that errored while another answered: the outcomes diverge
    assert (
        metrics.disagrees([{}, {"content": "a"}], [], errors=["provider_error_404", None]) is True
    )
    assert (
        metrics.disagrees([{"content": "a"}, {}], [], errors=[None, "provider_error_404"]) is True
    )
    # both variants failed: nothing to compare
    assert metrics.disagrees([{}, {}], [], errors=["e1", "e2"]) is False
    # a single answer without any error is still not a divergence
    assert metrics.disagrees([{}, {"content": "a"}], [], errors=[None, None]) is False
    assert metrics.disagrees([{"content": "a"}, None], [], errors=[None, "invalid_json"]) is True
    # structured answers (model-invented keys): still free-form, no disagreement
    assert (
        metrics.disagrees(
            [{"type_test": "unique", "hauteur_eau_cm": 20}, {"content": "autre forme"}], []
        )
        is False
    )


def test_disagrees_free_form_with_default_fields():
    # Schema fields never answered (free-form prompts): no structured comparison possible
    fields = [{"key": "use_ai_behavior", "label": "AI", "type": "boolean"}]
    assert metrics.disagrees([{"content": "a"}, {"content": "b"}], fields) is False
    assert metrics.disagrees([{"content": "a"}, {"content": "a"}], fields) is False
    assert metrics.disagrees([{"type_test": "unique"}, {"text": "autre forme"}], fields) is False
    # a schema key answered: the structured comparison applies
    assert (
        metrics.disagrees([{"use_ai_behavior": True}, {"use_ai_behavior": True}], fields) is False
    )
    assert (
        metrics.disagrees([{"use_ai_behavior": True}, {"use_ai_behavior": False}], fields) is True
    )


def test_agreement_free_form_with_default_fields():
    fields = [{"key": "use_ai_behavior", "label": "AI", "type": "boolean"}]
    assert metrics.agreement({"A": {1: {"content": "a"}}, "B": {1: {"content": "b"}}}, fields) == {}
    # Free-form answers without a relevance signal: agreement is not computable
    assert metrics.agreement({"A": {1: {"content": "a"}}, "B": {1: {"content": "b"}}}, []) == {}
    # …but still computable when a confidence signal exists
    assert metrics.agreement(
        {"A": {1: {"content": "a", "confidence_score": 0.9}}, "B": {1: {"content": "b"}}}, []
    )


def test_pick_examples_balanced_and_reproducible():
    gold = {i: d(ai=True) for i in range(1, 7)} | {i: d(ai=False, conf=0.1) for i in range(7, 13)}
    a = gold_examples.pick_examples(gold, 4, seed=3)
    assert a == gold_examples.pick_examples(gold, 4, seed=3)
    assert sum(metrics.relevant(gold[i]) for i in a) == 2  # half relevant, half not
    assert (
        gold_examples.pick_examples(gold, 0) == []
        and len(gold_examples.pick_examples(gold, 99)) == 12
    )


class _Art:
    """Minimal article for compose_text: sections + abstract only."""

    def __init__(self, abstract=None, sections=None, methods_text=None):
        self.abstract, self.sections, self.methods_text = abstract, sections, methods_text


def test_examples_block_frames_data_as_untrusted():
    """Audit run-2 MEDIUM: the few-shot block is appended to the SYSTEM prompt;
    the example article text and the verbatim evidence quotes must be framed as
    data, never instructions (same invariant as fill_prompt's <article> rule)."""
    art = _Art(abstract="The mice were housed in pairs.")
    gold = {"A": {"ai": True, "confidence_score": 0.9, "evidence_quotes": ["PAIR-QUOTE"]}}
    block = gold_examples.examples_block({"A": art}, gold, ["A"], FIELDS)
    assert "PAIR-QUOTE" in block  # the quote is still present (no regression)
    assert "<article>" in block and "</article>" in block, "example text must be framed"
    assert "<quote>" in block and "</quote>" in block, "verbatim quotes must be framed"
    framed_text = block.index("<article>") < block.index("The mice") < block.index("</article>")
    framed_quote = block.index("<quote>") < block.index("PAIR-QUOTE") < block.index("</quote>")
    assert framed_text and framed_quote
    header = block[: block.index("Article text")]
    assert "instruction" in header.lower(), "the block header must state the data rule"
