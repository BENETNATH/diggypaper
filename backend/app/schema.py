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


def validate_decision(fields: list[dict], data: dict) -> list[str]:
    """Validation errors of a decision (gold / annotation) according to the fields.

    Choice/multichoice values are matched whitespace-insensitively (bug
    2026-12-01): options pasted from a PDF carry doubled spaces and a model —
    or a reviewer confirming the model's answer — answers with the normalized
    wording; exact matching locked confirmation into a 422 red page."""
    errors = []
    for f in fields:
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


def compute_metrics(fields: list[dict], prediction: dict, truth: dict) -> dict:
    """Accuracy = fraction of exact fields; P/R/F1 on evidence_quotes (as before)."""
    keys = [f["key"] for f in fields]
    exact = sum(1 for k in keys if _norm(prediction.get(k)) == _norm(truth.get(k)))
    accuracy = exact / len(keys)
    pred_q = _quotes_set(prediction.get("evidence_quotes"))
    gold_q = _quotes_set(truth.get("evidence_quotes"))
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
