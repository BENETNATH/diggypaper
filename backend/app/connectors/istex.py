"""iSTEX connector: a « Corpus IStex .tar.gz » (LODEX export) from IStex Search.

One `.json` member per notice = one corpus article. The archive is streamed
(``tarfile.extractfile``, no extraction on disk): ``manifest.json`` and the
non-`.json` members are ignored; a notice without ``arkIstex`` (no dedup
identity) or an invalid `.json` member is skipped with a warning, never fatal.

Schema frozen on the example corpus ``istex-50notices.tar.gz`` (spec
2026-12-04-istex-connector §1): one folder per notice named after its
``_id`` hash (40 hex) containing the homonymous ``.json``; ``doi``/``pmid``/
``language`` are LISTS of strings, ``author`` a list of ``{name, affiliations}``,
``publicationDate`` year-only in the example corpus.

Zero network: stdlib only (``tarfile``/``json``/``logging``/``re``) — the
iSTEX API channel is out of scope, this connector imports archives the
user downloaded from IStex Search.
"""

from __future__ import annotations

import json
import logging
import re
import tarfile
from collections.abc import Iterator

logger = logging.getLogger(__name__)

MANIFEST: dict = {
    "code": "istex",
    "label": "ISTEX (IStex Search)",
    "description": "Scientific corpus exported from IStex Search (tar.gz archive of JSON notices)",
    "extensions": [".tar.gz"],
    "accept": ".tar.gz",
    "help": "Archive téléchargée depuis https://search.istex.fr/ (format d'archive .tar.gz, "
    "usage LODEX : métadonnées JSON, résumés si cochés). Ré-import sans danger "
    "(dédup sur l'ARK).",
}


#: A notice is a few kilobytes; the bound keeps a crafted member (a gzip bomb
#: expands ~1000:1) from being decompressed into memory by json.load.
MAX_NOTICE_BYTES = 5 * 1024 * 1024

#: ISO 639-2 (bibliographic and terminology forms) → the ISO 639-1 code the other
#: sources store; any other code is kept as-is, like an unknown PubMed label.
_LANGUAGES = {"eng": "en", "fre": "fr", "fra": "fr", "ger": "de", "deu": "de", "spa": "es"}


def _clean(value) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def _first_of_list(value) -> str | None:
    """The first element of an iSTEX list field (``doi``, ``pmid``, ``language``);
    None when absent or empty (the export carries lists, not scalars)."""
    if isinstance(value, list) and value:
        return _clean(value[0])
    return None


def _language(code: str | None) -> str:
    if not code:
        return "en"
    return _LANGUAGES.get(code.lower(), code)


def _pub_date(value) -> tuple[str | None, int | None]:
    """``publicationDate`` → (pub_date, pub_year): the first 10 chars when the
    value is ``YYYY-MM-DD``, else the first 4 (year only in the example corpus)."""
    text = _clean(value)
    if not text:
        return None, None
    date = text[:10] if re.match(r"\d{4}-\d{2}-\d{2}", text) else text[:4]
    return date, int(date[:4]) if date[:4].isdigit() else None


def article_record(notice: dict) -> dict | None:
    """iSTEX notice → normalized article record (the connector contract);
    ``None`` when the notice carries no ``arkIstex`` (no dedup identity)."""
    ark = _clean(notice.get("arkIstex"))
    if not ark:
        return None
    authors = notice.get("author")
    names = (
        [_clean(a.get("name")) for a in authors if isinstance(a, dict)]
        if isinstance(authors, list)
        else []
    )
    host = notice.get("host")
    pub_date, pub_year = _pub_date(notice.get("publicationDate"))
    return {
        "native_id": ark,
        "title": _clean(notice.get("title")) or ark,  # no orphan article without label
        "abstract": _clean(notice.get("abstract")),  # 10/50 absent in the example corpus
        "authors": [n for n in names if n] or None,
        "journal": _clean(host.get("title")) if isinstance(host, dict) else None,
        "pub_date": pub_date,
        "pub_year": pub_year,
        "original_language": _language(_first_of_list(notice.get("language"))),
        "doi": _first_of_list(notice.get("doi")),
        "pmid": _first_of_list(notice.get("pmid")),
        "pmcid": _first_of_list(notice.get("pmcid")),  # optional (absent from the example corpus)
    }


def iter_records(path: str) -> Iterator[dict]:
    """Streams the `.json` members of the tar.gz; raises ``ConnectorError`` on
    an unreadable archive (not a tar / corrupt gzip — job FAILED, short error)."""
    from app.connectors import ConnectorError

    try:
        tar = tarfile.open(path, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise ConnectorError(f"unreadable_archive:{exc}") from exc
    with tar:
        try:
            for member in tar:
                if not member.isfile() or not member.name.endswith(".json"):
                    continue
                if member.name == "manifest.json":  # the archive's description, not a notice
                    continue
                if member.size > MAX_NOTICE_BYTES:
                    logger.warning(
                        "istex: member %s too large (%d bytes) — skipped", member.name, member.size
                    )
                    continue
                stream = tar.extractfile(member)
                if stream is None:  # member vanished between listing and read
                    continue
                try:
                    notice = json.load(stream)
                except ValueError as exc:  # invalid JSON, incl. decoding errors
                    logger.warning("istex: invalid member %s (%s) — skipped", member.name, exc)
                    continue
                if not isinstance(notice, dict):
                    logger.warning("istex: member %s is not a JSON object — skipped", member.name)
                    continue
                record = article_record(notice)
                if record is None:
                    logger.warning("istex: notice without arkIstex (%s) — skipped", member.name)
                    continue
                yield record
        except tarfile.TarError as exc:  # truncated archive, read mid-iteration
            raise ConnectorError(f"unreadable_archive:{exc}") from exc
