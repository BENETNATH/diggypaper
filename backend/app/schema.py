"""Per-project answer schema: the question posed to the models + its fields.

``Project.fields`` NULL (or empty) = no question fields defined: the analysis asks
the model for the standard keys only (relevance / confidence, evidence, reasoning).
Otherwise: a list of ``{key, label, type, options?}`` fields defined by the project
lead. Types: ``boolean``, ``choice`` (options), ``text``.
The standard keys ``confidence_score``, ``evidence_quotes``, ``reasoning_summary``
are always asked of the model (triage + highlighting).

There is NO hardcoded default schema: a project that defines no fields simply has
none. (The historical MODULE 5 biology schema was a runtime fallback that leaked
into every analysis; it is retired.)
"""

from __future__ import annotations

import json
import re

TYPES = ("boolean", "choice", "multichoice", "integer", "text")
STANDARD_KEYS = ("confidence_score", "field_confidence", "evidence_quotes", "reasoning_summary")

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def project_fields(project) -> list[dict]:
    """The project/search's own answer fields.

    NULL (or empty) = no question fields defined: return ``[]`` — never fall back to a
    hardcoded default. The previous DEFAULT_FIELDS fallback injected a legacy
    biology schema (use_ai_behavior / animal_sex) into every analysis that did not
    define its own fields, which was wrong for a general document-analysis platform.
    """
    return project.fields or []


def check_fields(fields: list[dict]) -> list[dict]:
    """Validates the field definition (project PATCH); raises ValueError."""
    if not fields:
        raise ValueError("at least one field is required")
    seen: set[str] = set()
    out = []
    for f in fields:
        key = str(f.get("key", ""))
        if not _KEY_RE.match(key) or key in STANDARD_KEYS or key.startswith("watch_q_"):
            # "watch_q_" is reserved: the watch engine injects free-question
            # answers under watch_q_<index> — a field with the same key would
            # make the decision ambiguous.
            raise ValueError(f"invalid field key: {key!r}")
        if key in seen:
            raise ValueError(f"duplicate field key: {key}")
        seen.add(key)
        ftype = f.get("type")
        if ftype not in TYPES:
            raise ValueError(f"field {key}: type must be one of {TYPES}")
        item = {"key": key, "label": str(f.get("label") or key)[:200], "type": ftype}
        if ftype in ("choice", "multichoice"):
            opts = [_norm_ws(str(o)) for o in f.get("options") or [] if _norm_ws(str(o))]
            if len(opts) < 2:
                raise ValueError(f"field {key}: at least 2 options required")
            item["options"] = list(dict.fromkeys(opts))
        # integer: aucune option — une `options` fournie est ignorée, pas une erreur.
        if f.get("primary") and ftype in ("boolean", "choice", "multichoice"):
            item["primary"] = True  # benchmark ranking criterion (single)
            if ftype == "multichoice":
                item["metric"] = "accuracy"  # exactitude par ensemble (spec 2026-11-30 R1)
            else:
                metric = f.get("metric")
                item["metric"] = (
                    metric if metric in ("accuracy", "recall", "precision", "f1") else "recall"
                )
        if f.get("badge") is True:
            # colored result cell opt-in (spec 2026-11-09-triage-seuils-fonds-champs R3)
            item["badge"] = True
        # Conditional field (skip logic, spec 2026-12-01-questions-conditionnelles):
        # asked/validated/counted only if the earlier referenced field holds the
        # expected value. Triage criterion (PRISMA exclusion, spec 2026-12-01):
        # an article whose answer equals triage_when is excluded (v1: scalar).
        _validate_condition(key, ftype, f, out, item)
        _validate_triage(key, ftype, f, item)
        out.append(item)
    if sum(1 for i in out if i.get("primary")) > 1:
        raise ValueError("only one field can be the primary criterion")
    return out


#: Triage presets (spec 2026-11-09-triage-seuils-fonds-champs R1) — v1: no free values.
TRIAGE_ACCEPT_PRESETS = (0.7, 0.85, 0.9)
TRIAGE_REJECT_PRESETS = (0.1, 0.15, 0.25)


def normalize_triage_policy(policy: dict | None) -> dict | None:
    """Normalize a project triage policy; raises ValueError.

    ``None`` → ``None`` (no policy: default 0.85/0.15). A dict must hold only
    the preset values or ``null`` (family disabled); a missing key counts as a
    disabled family. Returns the canonical two-key dict.
    """
    if policy is None:
        return None
    if not isinstance(policy, dict):
        raise ValueError("triage_policy must be an object")
    out = {}
    for key, presets in (("accept", TRIAGE_ACCEPT_PRESETS), ("reject", TRIAGE_REJECT_PRESETS)):
        v = policy.get(key)
        if v is None:
            out[key] = None
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"triage_policy.{key}: preset or null expected")
        v = float(v)
        if v not in presets:
            raise ValueError(f"triage_policy.{key}: must be one of {presets} or null")
        out[key] = v
    return out


#: Allowed condition operators per source field type (skip logic v1):
#: boolean eq; choice in (1+ options, disjunction); multichoice contains_any /
#: contains_none; integer lt/eq/gt. Text cannot be a source in v1.
CONDITION_OPS: dict[str, tuple[str, ...]] = {
    "boolean": ("eq",),
    "choice": ("in",),
    "multichoice": ("contains_any", "contains_none"),
    "integer": ("lt", "eq", "gt"),
}


def _validate_condition(key: str, ftype: str, f: dict, earlier: list[dict], item: dict) -> None:
    """Skip logic: validates ``condition: {field, op, value}``; raises ValueError."""
    cond = f.get("condition")
    if cond is None:
        return
    if (
        not isinstance(cond, dict)
        or set(cond) - {"field", "op", "value"}
        or not all(k in cond for k in ("field", "op", "value"))
    ):
        raise ValueError(f"field {key}: condition must be {{field, op, value}}")
    if f.get("primary"):
        raise ValueError(f"field {key}: a conditional field cannot be the primary criterion")
    if f.get("triage"):
        raise ValueError(f"field {key}: a conditional field cannot carry a triage criterion")
    src = next((e for e in earlier if e["key"] == cond["field"]), None)
    if src is None:
        raise ValueError(f"field {key}: condition must reference an earlier field")
    stype = src["type"]
    if stype not in CONDITION_OPS:
        raise ValueError(f"field {key}: condition source type must be one of {CONDITION_OPS}")
    op, value = cond["op"], cond["value"]
    if op not in CONDITION_OPS[stype]:
        raise ValueError(f"field {key}: condition op {op!r} not allowed for a {stype} source")
    opts = src.get("options") or []
    if stype == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"field {key}: condition value must be a boolean")
    elif stype in ("choice", "multichoice"):
        if not isinstance(value, list) or not value or not all(isinstance(x, str) for x in value):
            raise ValueError(f"field {key}: condition value must be a non-empty list of options")
        canonical = {_norm_ws(o) for o in opts}
        for x in value:
            if _norm_ws(x) not in canonical:
                raise ValueError(f"field {key}: condition value must be options of {src['key']}")
    elif stype == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"field {key}: condition value must be an integer")
    item["condition"] = {"field": src["key"], "op": op, "value": value}


def _validate_triage(key: str, ftype: str, f: dict, item: dict) -> None:
    """PRISMA exclusion criterion: ``triage: true`` + ``triage_when`` (scalar,
    MD-2). Only boolean / choice in v1 — an integer criterion is refused."""
    if not f.get("triage"):
        return
    if f.get("condition"):
        raise ValueError(f"field {key}: a conditional field cannot carry a triage criterion")
    if ftype not in ("boolean", "choice"):
        raise ValueError(f"field {key}: a triage criterion requires a boolean or choice field")
    when = f.get("triage_when")
    if ftype == "boolean":
        if not isinstance(when, bool):
            raise ValueError(f"field {key}: triage_when must be a boolean")
    else:  # choice: one of the field's own options (canonical spelling)
        opts = [_norm_ws(o) for o in f.get("options") or []]
        if not isinstance(when, str) or _norm_ws(when) not in opts:
            raise ValueError(f"field {key}: triage_when must be one of {f.get('options')}")
        when = next(o for o in f.get("options") or [] if _norm_ws(o) == _norm_ws(when))
    item["triage"] = True
    item["triage_when"] = when


def condition_holds(src: dict, value, op: str, expected) -> bool:
    """Pure evaluation of one condition against the source field's answer
    (``None``/wrong type → False; whitespace-insensitive option matching,
    same rule as ``validate_decision``)."""
    if value is None:
        return False
    if src["type"] == "boolean":
        return isinstance(value, bool) and value == expected
    if src["type"] == "choice":
        return isinstance(value, str) and _norm_ws(value) in {_norm_ws(o) for o in expected}
    if src["type"] == "multichoice":
        if not isinstance(value, list):
            return False
        have = {_norm_ws(x) for x in value if isinstance(x, str)}
        wanted = {_norm_ws(o) for o in expected}
        return (
            any(x in wanted for x in have)
            if op == "contains_any"
            else not any(x in wanted for x in have)
        )
    if src["type"] == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        return {"lt": value < expected, "eq": value == expected, "gt": value > expected}[op]
    return False


def active_fields(fields: list[dict], answers: dict) -> list[dict]:
    """The fields to ask for, given the answers given so far (skip logic).

    Transitive, in field order: a field without ``condition`` is active; a
    conditional field is active only if its source is itself active AND its
    answer satisfies the condition (no answer → inactive). The single
    evaluation point: ``validate_decision``, ``build_system_prompt``,
    ``compute_metrics`` and the review mask all call THIS."""
    out: list[dict] = []
    by_key: dict[str, dict] = {}
    for f in fields:
        cond = f.get("condition")
        if cond is None:
            out.append(f)
            by_key[f["key"]] = f
            continue
        src = by_key.get(cond["field"])
        if src is None:  # inactive source (or defined after — refused at save)
            continue
        if condition_holds(src, answers.get(src["key"]), cond["op"], cond["value"]):
            out.append(f)
            by_key[f["key"]] = f
    return out


def condition_description(fields: list[dict], cond: dict) -> str:
    """Human-readable condition for the model prompt ("only if …")."""
    src = next(f for f in fields if f["key"] == cond["field"])
    if src["type"] == "boolean":
        return "true" if cond["value"] else "false"
    if src["type"] == "choice":
        opts = ", ".join(f'"{o}"' for o in cond["value"])
        return opts if len(cond["value"]) == 1 else f"one of {opts}"
    if src["type"] == "multichoice":
        opts = ", ".join(f'"{o}"' for o in cond["value"])
        verb = "any of" if cond["op"] == "contains_any" else "none of"
        return f"{verb} {opts}"
    op = {"lt": "<", "eq": "=", "gt": ">"}[cond["op"]]
    return f"{op} {cond['value']}"


def validate_decision(fields: list[dict], data: dict) -> list[str]:
    """Validation errors of a decision (gold / annotation) according to the fields.

    Choice/multichoice values are matched whitespace-insensitively (bug
    2026-12-01): options pasted from a PDF carry doubled spaces and a model —
    or a reviewer confirming the model's answer — answers with the normalized
    wording; exact matching locked confirmation into a 422 red page."""
    errors = []
    for f in active_fields(fields, data):
        v = data.get(f["key"])
        norm_opts: set[str] = set()
        if f["type"] in ("choice", "multichoice"):
            norm_opts = {_norm_ws(o) for o in f["options"]}
        if v is None:
            errors.append(f"missing: {f['key']}")
        elif f["type"] == "boolean" and not isinstance(v, bool):
            errors.append(f"{f['key']}: boolean expected")
        elif f["type"] == "choice" and (not isinstance(v, str) or _norm_ws(v) not in norm_opts):
            errors.append(f"{f['key']}: one of {f['options']}")
        elif f["type"] == "multichoice" and (
            not isinstance(v, list)
            or not all(isinstance(x, str) for x in v)
            or len(set(v)) != len(v)
        ):
            errors.append(f"{f['key']}: list of options, without duplicates")
        elif f["type"] == "multichoice" and any(_norm_ws(x) not in norm_opts for x in v):
            errors.append(f"{f['key']}: one of {f['options']}")
        elif f["type"] == "integer" and (isinstance(v, bool) or not isinstance(v, int)):
            errors.append(f"{f['key']}: integer expected")
        elif f["type"] == "text" and not isinstance(v, str):
            errors.append(f"{f['key']}: text expected")
    c = data.get("confidence_score")
    if c is not None and not (isinstance(c, (int, float)) and 0 <= c <= 1):
        errors.append("confidence_score: number in [0, 1]")
    fc = data.get("field_confidence")
    if fc is not None and not isinstance(fc, dict):
        errors.append("field_confidence: object")
    return errors


def build_system_prompt(question: str | None, fields: list[dict]) -> str:
    """Generated system prompt: optional orientation + exact JSON schema asked of the model.

    spec 2026-11-06-ux-refonte-v4 R1: the orientation is optional — with no
    question, the model is told to answer the items alone."""
    q = (question or "").strip()
    if not q and not fields:
        raise ValueError("question or fields required")
    lines = []
    for f in fields:
        if f["type"] == "boolean":
            t = "boolean"
        elif f["type"] == "choice":
            t = " | ".join(f'"{o}"' for o in f["options"])
        elif f["type"] == "multichoice":
            t = "[" + " | ".join(f'"{o}"' for o in f["options"]) + "]"
        elif f["type"] == "integer":
            t = "integer"
        else:
            t = "string"
        comment = (
            f"{f['label']} (list of options: 0 to n, no duplicates, exactly the values listed)"
            if f["type"] == "multichoice"
            else f["label"]
        )
        if f.get("condition"):
            src = next(x for x in fields if x["key"] == f["condition"]["field"])
            comment = (
                f'{comment} — only if "{src["label"]}" is '
                f"{condition_description(fields, f['condition'])}; otherwise omit this key"
            )
        lines.append(f'  "{f["key"]}": {t},  // {comment}')
    schema = "\n".join(
        [
            "{",
            *lines,
            '  "confidence_score": float (0.0 to 1.0, probability that the article is relevant '
            "to the question),",
            '  "field_confidence": { one float (0.0 to 1.0) per answer above, keyed by the '
            "answer's field name: how certain you are of THAT answer },",
            '  "evidence_quotes": { "<field key>": [ string (up to 3 exact verbatim quotes from '
            "the text supporting THAT answer) ] },  // exact quotes from the text, or nothing for "
            "an unsupported field,",
            '  "reasoning_summary": string',
            "}",
        ]
    )
    if q:
        intro = (
            "You are a scientific literature screening assistant. Read the article text "
            "(in EN, FR, DE or ES) and answer this question:\n"
            f"{q}\n\n"
        )
    else:
        intro = (
            "You are a scientific literature screening assistant. Read the article text "
            "(in EN, FR, DE or ES) and answer the items below.\n\n"
        )
    return (
        intro + f"Return ONLY a valid JSON object matching this schema:\n{schema}\n"
        "No markdown wrappers, no text outside the JSON. If the text does not allow "
        "an answer, lower confidence_score."
    )


def _quotes_set(q) -> set:
    """Evidence quotes as a set: flat list (legacy) or per-field dict (spec 2026-11-23 P-5) —
    the dict is flattened to the union of its values before the P/R/F1."""
    if isinstance(q, dict):
        return {x for v in q.values() if isinstance(v, list) for x in v}
    return set(q or [])


def _quotes_set_active(q, keys: set[str]) -> set:
    """Same as `_quotes_set` but a per-field dict form is restricted to the given
    keys (skip logic: inactive fields' quotes do not count); flat legacy lists
    are kept whole (no per-field information)."""
    if isinstance(q, dict):
        return {x for k, v in q.items() if k in keys and isinstance(v, list) for x in v}
    return set(q or [])


def compute_metrics(fields: list[dict], prediction: dict, truth: dict) -> dict:
    """Accuracy = fraction of exact fields; P/R/F1 on evidence_quotes (as before).

    Skip logic: activity is evaluated on the GOLD (the reviewer) — only the
    keys active on the truth count toward accuracy, and dict-form quotes are
    restricted to those keys (spec B3)."""
    active = active_fields(fields, truth)
    keys = [f["key"] for f in active]
    exact = sum(1 for k in keys if _norm(prediction.get(k)) == _norm(truth.get(k)))
    accuracy = exact / len(keys) if keys else 1.0
    active_keys = set(keys)
    pred_q = _quotes_set_active(prediction.get("evidence_quotes"), active_keys)
    gold_q = _quotes_set_active(truth.get("evidence_quotes"), active_keys)
    if not gold_q:
        precision = recall = f1 = 1.0
    else:
        inter = pred_q & gold_q
        precision = len(inter) / len(pred_q) if pred_q else 0.0
        recall = len(inter) / len(gold_q)
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "accuracy": accuracy,
        "precision_score": precision,
        "recall_score": recall,
        "f1_score": f1,
    }


def _norm_ws(s: str) -> str:
    """Whitespace-insensitive form of an option (runs collapsed, ends trimmed).

    Options pasted from a PDF carry doubled internal spaces (bug 2026-12-01);
    models and reviewers answer with the normalized wording. Used both at
    definition time (canonical options) and for lenient matching."""
    return re.sub(r"\s+", " ", s).strip()


def _option_spelling(options: list[str], v) -> str:
    """Option matching a string exactly or case-insensitively (its spelling wins),
    whitespace runs ignored (bug 2026-12-01); anything else stays as-is (visible
    hallucination, never silently dropped)."""
    if isinstance(v, str):
        if v in options:
            return v
        nv = _norm_ws(v).lower()
        for o in options:
            if _norm_ws(o).lower() == nv:
                return o
    return v


def coerce_prediction(fields: list[dict], prediction: dict | None) -> dict | None:
    """Model output only (NEVER human answers — ``validate_decision`` is the
    police there): just after the JSON parse, before writing ``decision_json``.

    ``integer``: whole float (``5.0``) / numeric string (``"5"``) → ``int``;
    ``bool`` and everything else stay untouched (visible invalidity).
    ``multichoice``: list → case-insensitive re-spelling to the options,
    deduplicated; an option given as a bare string → ``[option]``.
    ``boolean`` / ``choice`` / ``text``: untouched. ``field_confidences`` keys
    unchanged."""
    if not isinstance(prediction, dict):
        return prediction
    for f in fields:
        key, ftype = f["key"], f["type"]
        if key not in prediction:
            continue
        v = prediction[key]
        if ftype == "integer":
            if isinstance(v, bool):
                continue
            if isinstance(v, float) and v.is_integer():
                prediction[key] = int(v)
            elif isinstance(v, str) and re.fullmatch(r"-?\d+", v.strip()):
                prediction[key] = int(v)
        elif ftype == "multichoice":
            options = f.get("options") or []
            if isinstance(v, list):
                seen: set = set()
                out = []
                for x in v:
                    spelled = _option_spelling(options, x)
                    # Clé de dédoublonnage : la valeur si hashable, sinon son texte JSON.
                    k = (
                        spelled
                        if not isinstance(spelled, (dict, list))
                        else json.dumps(spelled, sort_keys=True)
                    )
                    if k in seen:
                        continue
                    seen.add(k)
                    out.append(spelled)
                prediction[key] = out
            elif isinstance(v, str):
                spelled = _option_spelling(options, v)
                if spelled in options:  # a lone option string → a one-element list
                    prediction[key] = [spelled]
    return prediction


def _norm(v):
    if isinstance(v, list):  # set comparison, order-insensitive (spec 2026-11-30 R5)
        return tuple(sorted((_norm(x) for x in v), key=repr))
    return v.strip().lower() if isinstance(v, str) else v
