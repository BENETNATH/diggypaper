"""ALURES connector: the EU non-technical summaries (NTS) of animal projects.

One CSV row = one NTS = one corpus article. The free-text columns become
IMRaD sections (recognized headings of ``fulltext.text_to_sections``), so the
project's "parts of text read by the models" and the per-section RAG
vectorization both work out of the box.

Quirks of the ALURES export handled here (observed on a 420 Mo extract):

- zero-width spaces (U+200B) prefix almost every free-text field;
- dates are ``DD-MM-YYYY`` (``pub_year`` is read as ``int(date[:4])``: the
  date MUST be normalized to ISO, else the year is ``31``);
- numbers are floats-in-text (``2023.0``);
- structured codes (``[PT33]``, ``[Mild: 24]``) are kept verbatim: they are
  what triage questions target.
"""

from __future__ import annotations

import csv
import re
import sys
from collections.abc import Iterator

from app.fulltext import text_to_sections

MANIFEST: dict = {
    "code": "alures",
    "label": "ALURES (NTS)",
    "description": "EU non-technical summaries of animal-use projects (ALURES export, CSV)",
    "extensions": [".csv"],
    "accept": ".csv,text/csv",
    "help": "One row = one NTS. One article = one complete NTS; re-import is safe "
    "(deduplicated on the NTS identifier). Split files over 5 000 rows.",
}

#: Section layout: CSV column -> (heading recognized by text_to_sections, label).
LAYOUT: list[tuple[str, list[tuple[str, str]]]] = [
    (
        "Abstract",
        [
            ("Purposes", "purposes"),
            ("Expected benefits", "potential_benefits"),
            ("Keywords", "keywords"),
            ("Translated keywords", "translated_keywords"),
        ],
    ),
    (
        "Introduction",
        [
            ("Project objectives", "project_objectives"),
        ],
    ),
    (
        "Methods",
        [
            ("Procedures", "procedures"),
            ("Replacement", "replacement"),
            ("Reduction", "reduction"),
            ("Refinement", "refinement"),
        ],
    ),
    (
        "Results",
        [
            ("Expected impacts", "expected_impacts"),
        ],
    ),
    (
        "Discussion",
        [
            ("Expected harms", "expected_harms"),
            ("Animals and severity", "total_number_of_animals"),
            ("Animals reuse", "animals_fate"),
            ("Animals fate", "fate_reasons"),
            ("Severe procedure", "severe_procedure"),
            ("NHP use", "nhp_use"),
            ("Species choice", "species_choice_explanation"),
            ("Other reason", "other_reason_explanation"),
        ],
    ),
]

#: Columns carried by the metadata line / the Article columns, not by a section.
_META_COLS = {
    "identifier",
    "title",
    "country",
    "publication_year",
    "publication_date",
    "project_duration",
    "eu_submission",
    "version",
    "url",
    "nts_id",
    "translated_title",
    "country_code",
    "language_code",
    "language",
    "nts_ra_reference",
    "previous_version_external_link",
}


def _clean(value) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value).replace("\u200b", "")).strip()
    return text or None


def _num(value) -> str | None:
    text = _clean(value)
    if text is None:
        return None
    try:
        return str(int(float(text)))
    except ValueError:
        return text


def _iso_date(value) -> str | None:
    text = _clean(value)
    m = re.match(r"(\d{1,2})-(\d{1,2})-(\d{4})$", text or "")
    return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}" if m else text


def nts_text(row: dict) -> str:
    """The complete NTS, laid out in sections recognized by ``text_to_sections``."""
    ident = _clean(row.get("identifier")) or f"NTS-{_num(row.get('nts_id'))}"
    title = _clean(row.get("title")) or ident
    lines = [f"{ident} - {title}", ""]
    parts = []
    if c := _clean(row.get("country")):
        parts.append(f"Country: {c}")
    if y := _num(row.get("publication_year")):
        parts.append(f"Year: {y}")
    if d := _iso_date(row.get("publication_date")):
        parts.append(f"Submission date: {d}")
    if n := _num(row.get("project_duration")):
        parts.append(f"Duration: {n} months")
    if e := _clean(row.get("eu_submission")):
        parts.append(f"EU submission: {e}")
    if v := _num(row.get("version")):
        parts.append(f"Version: {v}")
    if u := _clean(row.get("url")):
        parts.append(f"Source: {u}")
    meta = " | ".join(parts)
    for heading, fields in LAYOUT:
        body = []
        for label, col in fields:
            value = _num(row.get(col)) if col == "total_number_of_animals" else _clean(row.get(col))
            if value:
                body.append(f"{label}: {value}")
        if heading == "Abstract" and meta:
            body.append(meta)
        if body:
            lines += [heading, ""] + body + [""]
    # Residual rarely-filled columns: nothing is lost.
    seen = _META_COLS | {col for _, fields in LAYOUT for _, col in fields}
    extra = [f"{k}: {v}" for k, v in ((k, _clean(row.get(k))) for k in row) if v and k not in seen]
    if extra:
        lines += ["Conclusion", ""] + extra + [""]
    return "\n".join(lines)


def article_record(row: dict) -> dict:
    """CSV row -> normalized article record (the connector contract)."""
    ident = _clean(row.get("identifier"))
    title = _clean(row.get("title")) or ident
    date = _iso_date(row.get("publication_date"))
    sections = text_to_sections(nts_text(row).splitlines())
    return {
        "native_id": ident,
        "title": title,
        "abstract": _clean(row.get("purposes")),
        "journal": _clean(row.get("country")),
        "pub_date": date,
        "pub_year": int(date[:4]) if date and date[:4].isdigit() else None,
        "original_language": _clean(row.get("language_code")) or "en",
        "fulltext_url": _clean(row.get("url")),
        "sections": sections or None,
        "methods_text": " ".join(s["text"] for s in sections if s["kind"] == "methods") or None,
    }


def iter_records(path: str) -> Iterator[dict]:
    """Streams the ALURES CSV; raises ``ConnectorError`` on a non-conforming file."""
    from app.connectors import ConnectorError

    # NTS free-text fields routinely exceed the csv module's 131 072-char default
    # limit (a "Procedures" column over ~128 KiB is common in big extracts);
    # raise it before reading or DictReader aborts with a field-limit error.
    csv.field_size_limit(sys.maxsize)

    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        missing = {"identifier", "title"} - set(fieldnames)
        if missing:
            raise ConnectorError(f"missing_columns:{','.join(sorted(missing))}")
        for row in reader:
            record = article_record(row)
            if record["native_id"]:
                yield record


def validate_head(head: str) -> None:
    """Early check of the uploaded file: the header must carry the identity columns."""
    from app.connectors import ConnectorError

    first = head.splitlines()[0] if head.splitlines() else ""
    columns = {c.strip().strip('"').lower() for c in first.split(",")}
    missing = {"identifier", "title"} - columns
    if missing:
        raise ConnectorError(f"missing_columns:{','.join(sorted(missing))}")
