"""Rendered text of a search's answers (spec 2026-11-09-sous-analyse-criteres R4).

The unit indexed per (article, search) — "Modèle rongeur : Oui (92 %) ·
Durée (jours) : 120 j (88 %)" — is a pure function of the latest prediction's
``decision_json`` + ``field_confidences`` and the search's field labels.
"""

from __future__ import annotations

_SEP = " · "


def display_value(value) -> str:
    """Display of a field value (spec 2026-11-30 R8): list → elements joined
    « , » (never the Python repr), booleans → Oui / Non, else ``str``."""
    if value is True:
        return "Oui"
    if value is False:
        return "Non"
    if isinstance(value, list):
        return ", ".join(display_value(x) for x in value)
    return str(value)


def render_response(
    decision: dict | None,
    field_confidences: dict | None,
    fields: list[dict] | None,
) -> str | None:
    """One line per field that HAS a value, in the search's field order:
    ``{label} : {value} (conf %)``. ``None`` when nothing is renderable
    (no fields defined, no answer for any field — e.g. an ERROR prediction)."""
    if not fields:
        return None
    confs = field_confidences or {}
    decision = decision or {}
    parts: list[str] = []
    for field in fields:
        value = decision.get(field.get("key"))
        if value is None:
            continue
        part = f"{field.get('label') or field.get('key')} : {display_value(value)}"
        conf = confs.get(field.get("key"))
        if isinstance(conf, (int, float)) and not isinstance(conf, bool):
            part += f" ({int(round(conf * 100))} %)"
        parts.append(part)
    return _SEP.join(parts) if parts else None
