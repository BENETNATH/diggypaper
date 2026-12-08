"""File-based import connectors: one module per external source.

A connector turns an uploaded data file into corpus articles (1 record = 1
article). Each module of this package exposes exactly two things:

- ``MANIFEST``: dict describing the source for the UI and the registry —
  ``code`` (stable, becomes ``Article.source`` / ``ImportJob.source``),
  ``label``, ``description``, ``extensions`` (accepted file extensions),
  ``accept`` (the HTML ``accept=`` attribute), ``help``.
- ``iter_records(path) -> Iterator[dict]``: streams the file and yields
  normalized article records. Recognized keys (all optional except
  ``native_id`` and ``title``): ``native_id``, ``title``, ``abstract``,
  ``journal``, ``pub_date`` (ISO ``YYYY-MM-DD``), ``pub_year``,
  ``original_language``, ``doi``/``pmid``/``pmcid`` (cross-source DOI
  attachment + columns), ``authors`` (``[str]``), ``fulltext_url``,
  ``sections`` (``[{"title", "kind", "text"}]``, cf. app.fulltext.text_to_sections),
  ``methods_text``.

The generic pipeline (``app.tasks.connector_import``) owns everything else:
dedup on ``(source, native_id)``, ``ImportJob`` progress, project statuses,
vectorization. Adding a source = adding one module to ``CONNECTOR_MODULES``:
no migration, no new Celery task, no new route.

Deliberately NOT here: dynamic loading, user-uploadable scripts, configurable
transformations — connectors are code, versioned and tested with the app.
"""

from __future__ import annotations

from collections.abc import Iterator
from importlib import import_module
from typing import Any

#: Module names of this package that are active connectors, in UI order.
CONNECTOR_MODULES: list[str] = ["alures", "istex"]


class ConnectorError(ValueError):
    """Unreadable or non-conforming file (short message, displayable)."""


def get_connector(code: str) -> Any:
    """The connector module for ``code``; raises ``ConnectorError`` if unknown."""
    for name in CONNECTOR_MODULES:
        module = import_module(f"app.connectors.{name}")
        if module.MANIFEST["code"] == code:
            return module
    raise ConnectorError(f"unknown_connector:{code}")


def iter_records(code: str, path: str) -> Iterator[dict]:
    """``iter_records`` of the connector ``code`` (streaming)."""
    return get_connector(code).iter_records(path)


def list_connectors() -> list[dict]:
    """The manifests, in registry order (GET /connectors)."""
    return [import_module(f"app.connectors.{name}").MANIFEST for name in CONNECTOR_MODULES]


def connector_codes() -> set[str]:
    """The registered connector codes (``Article.source`` / ``ImportJob.source``)."""
    return {import_module(f"app.connectors.{name}").MANIFEST["code"] for name in CONNECTOR_MODULES}
