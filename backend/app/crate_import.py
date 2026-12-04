"""Import of a RO-Crate produced by the Diggypaper export: a project restored from a zip.

Restored: project title, question, items and text parts; articles (identifiers,
bibliography, abstract, sectioned full text, PDF); model answers (confidences, evidence
quotes) and final human answers. The crate holds a single search (the exported one): it
becomes the new project's initial search. Re-reads are attributed to the importing
person (the crate carries no identities), with no relevance note.

The zip is untrusted input: only the expected files are read, with bounded sizes;
nothing is extracted to disk or executed.
"""

from __future__ import annotations

import json
import re
import zipfile
import zlib
from pathlib import Path

from app.article_text import classify_title
from app.fulltext import MAX_PDF_BYTES, safe_fulltext_url
from app.inference import clean_meta
from app.schema import check_fields

MAX_JSON = 5 * 1024 * 1024
MAX_TEXT = 10 * 1024 * 1024
MAX_ARTICLES = 5_000  # aligned with IMPORT_MAX_ARTICLES
MAX_TOTAL = 1 * 1024**3  # 1 GiB uncompressed (was 8 GiB: amplification guard)
_KEY = re.compile(r"^[A-Za-z0-9._-]{1,120}$")


class CrateError(ValueError):
    """Crate illisible ou non conforme (message court, affichable)."""


class _ReadBudget:
    """Bytes actually decompressed for a crate (a counter, not the announced size).

    ``open_crate`` already refuses a declared size sum > ``MAX_TOTAL``; this counter
    is the belt: it tracks what ``zipfile`` actually produces, so it depends
    neither on the headers nor on ``zipfile`` behavior (defense in depth, untrusted
    input). ``BadZipFile``/CRC: see ``_read``.
    """

    __slots__ = ("left",)

    def __init__(self, limit: int) -> None:
        self.left = limit

    def check(self) -> None:
        """Refused before any new decompression once the budget is exhausted."""
        if self.left <= 0:
            raise CrateError("too_large")

    def charge(self, size: int) -> None:
        self.left -= size
        if self.left < 0:
            raise CrateError("too_large")


def _budget(zf: zipfile.ZipFile) -> _ReadBudget:
    """Budget of a crate, held on the ``ZipFile`` object (created by ``open_crate``)."""
    budget = getattr(zf, "_crate_budget", None)
    if budget is None:
        budget = _ReadBudget(MAX_TOTAL)
        # setattr: private attribute held on the ZipFile (no public signature to change)
        setattr(zf, "_crate_budget", budget)  # noqa: B010 — l'assignment directe est signalée par ty (missing-attribute)
    return budget


def _read(zf: zipfile.ZipFile, name: str, limit: int) -> bytes:
    budget = _budget(zf)
    budget.check()  # budget exhausted: immediate rejection, no more decompression
    try:
        info = zf.getinfo(name)
    except KeyError:
        raise CrateError(f"missing:{name}") from None
    if info.file_size > limit:
        raise CrateError(f"too_large:{name}")
    try:
        with zf.open(info) as fh:
            data = fh.read(limit + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as exc:
        # lying header (bad CRC), encrypted zip, exotic compression: unreadable input.
        # Without this, a forged archive raised a raw BadZipFile (500 on the API, broken task).
        raise CrateError(f"invalid_zip:{name}") from exc
    if len(data) > limit:
        raise CrateError(f"too_large:{name}")
    budget.charge(len(data))  # actually decompressed bytes, all files combined
    return data


def _json(zf: zipfile.ZipFile, name: str) -> dict:
    try:
        obj = json.loads(_read(zf, name, MAX_JSON).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise CrateError(f"invalid_json:{name}") from None
    if not isinstance(obj, dict):
        raise CrateError(f"invalid_json:{name}")
    return obj


def open_crate(path: str | Path) -> tuple[zipfile.ZipFile, dict]:
    """Opens the zip and returns ``project.json`` after the conformance checks."""
    if not zipfile.is_zipfile(path):
        raise CrateError("not_a_zip")
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as exc:
        # corrupt central directory / exotic zip64: clean refusal, no 500
        raise CrateError("not_a_zip") from exc
    try:
        names = zf.namelist()
        if len(names) > MAX_ARTICLES * 5 or sum(i.file_size for i in zf.infolist()) > MAX_TOTAL:
            raise CrateError("too_large")
        if any(n.startswith(("/", "\\")) or ".." in n.split("/") for n in names):
            raise CrateError("unsafe_path")
        meta = _json(zf, "ro-crate-metadata.json")
        if "ro/crate" not in json.dumps(meta.get("@graph", [])[:1]):
            raise CrateError("not_an_ro_crate")
        info = _json(zf, "project.json")
        if not str(info.get("title") or "").strip():
            raise CrateError("no_title")
    except BaseException:
        zf.close()  # rejected crate: no descriptor left open (repeated uploads)
        raise
    return zf, info


def article_keys(zf: zipfile.ZipFile) -> list[str]:
    """Keys of the ``articles/<key>/`` folders that have a ``metadata.json``."""
    keys = []
    for n in zf.namelist():
        m = re.fullmatch(r"articles/([^/]+)/metadata\.json", n)
        if m and _KEY.fullmatch(m.group(1)):
            keys.append(m.group(1))
    if len(keys) > MAX_ARTICLES:
        raise CrateError("too_many_articles")
    return keys


def _clean(value, limit: int = 100_000) -> str | None:
    if not isinstance(value, str):
        return None
    return value.replace("\x00", "").strip()[:limit] or None


def _strings(value) -> list[str] | None:
    if not isinstance(value, list):
        return None
    out = [s for s in (_clean(v, 500) for v in value) if s]
    return out or None


def sections_from_markdown(md: str) -> list[dict]:
    """``fulltext.md`` ("## title" + text) → sections; the abstract is read from the metadata."""
    sections, title, buf = [], None, []

    def flush() -> None:
        text = re.sub(r"\s+", " ", " ".join(buf)).strip()
        if title is not None and text and title.strip().lower() != "abstract":
            sections.append({"title": title, "kind": classify_title(title), "text": text})

    for line in md.replace("\x00", "").splitlines():
        if line.startswith("## "):
            flush()
            title, buf = line[3:].strip(), []
        elif title is not None:
            buf.append(line)
    flush()
    return sections


def _pdf_member(zf: zipfile.ZipFile, key: str) -> str | None:
    """Member of the article's PDF (readable name, or legacy ``fulltext.pdf``);
    the folder→member index is built once on the ``ZipFile`` (a per-article scan would
    be quadratic on a 5 000-article crate)."""
    index = getattr(zf, "_crate_pdfs", None)
    if index is None:
        index = {}
        for n in zf.namelist():
            m = re.fullmatch(r"articles/([^/]+)/[^/]+\.pdf", n)
            if m:
                index.setdefault(m.group(1), n)
        # setattr: private attribute held on the ZipFile (index built once)
        setattr(zf, "_crate_pdfs", index)  # noqa: B010 — l'assignment directe est signalée par ty (missing-attribute)
    return index.get(key)


def read_article(zf: zipfile.ZipFile, key: str) -> dict:
    """One article from the crate: validated metadata, sections, optional PDF."""
    meta = _json(zf, f"articles/{key}/metadata.json")
    base = f"articles/{key}/"
    sections: list[dict] = []
    try:
        sections = sections_from_markdown(_read(zf, base + "fulltext.md", MAX_TEXT).decode("utf-8"))
    except (CrateError, UnicodeDecodeError):
        pass
    pdf = None
    pdf_name = _pdf_member(zf, key)
    if pdf_name:
        try:
            data = _read(zf, pdf_name, MAX_PDF_BYTES)
            pdf = data if data.startswith(b"%PDF") else None
        except CrateError:
            pass
    date = _clean(meta.get("pub_date"), 20)
    pmid = _clean(meta.get("pmid"), 20)
    source = clean_meta(meta.get("source"), 50)  # no control characters (RIS export)
    native_id = clean_meta(meta.get("native_id"), 200)
    # Old crate: only the PubMed search had a PMID. Identity is a (source, native_id) pair.
    source = source or ("pubmed" if pmid else None)
    native_id = (native_id or (pmid if source == "pubmed" else None)) if source else None
    return {
        "source": source,
        "native_id": native_id,
        "pmid": pmid,
        "pmcid": _clean(meta.get("pmcid"), 20),
        "doi": _clean(meta.get("doi"), 200),
        "title": _clean(meta.get("title"), 2000),
        "abstract": _clean(meta.get("abstract")),
        "journal": _clean(meta.get("journal"), 500),
        "pub_date": date,
        "pub_year": int(date[:4]) if date and date[:4].isdigit() else None,
        "authors": _strings(meta.get("authors")),
        "pub_types": _strings(meta.get("pub_types")),
        "original_language": _clean(meta.get("language"), 30) or "en",
        "fulltext_source": _clean(meta.get("fulltext_source"), 50),
        "fulltext_url": safe_fulltext_url(_clean(meta.get("fulltext_url"), 1000)),
        "sections": sections or None,
        "methods_text": " ".join(s["text"] for s in sections if s["kind"] == "methods") or None,
        "pdf": pdf,
        "ai": meta.get("ai") if isinstance(meta.get("ai"), dict) else None,
        "human": [h for h in meta.get("human") or [] if isinstance(h, dict)],
    }


def project_definition(info: dict) -> dict:
    """Project question, items and text parts (items validated as at entry)."""
    fields = info.get("fields")
    try:
        fields = check_fields(fields) if fields else None
    except ValueError:
        raise CrateError("invalid_fields") from None
    sections = info.get("text_sections")
    return {
        "question": _clean(info.get("question"), 2000),
        "fields": fields,
        "text_sections": _strings(sections),
    }
