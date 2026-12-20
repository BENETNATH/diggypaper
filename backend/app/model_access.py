"""Who can use which model (and hence spend CPU / API credits).

A model is usable by: an ADMIN; its owner (external model defined by a
user); the users it is shared with; the LEADs of a project it is shared
with. Platform models (``owner_id`` NULL) are usable only by sharing.
"""

from __future__ import annotations

import ipaddress
import socket
import uuid
from collections.abc import AsyncIterable
from typing import cast
from urllib.parse import urlsplit

import httpcore
import httpx
from sqlalchemy import and_, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    ModelRegistry,
    ModelShare,
    ProjectMember,
    ProjectMemberRole,
    User,
    UserRole,
)


def access_filter(user: User, project_id: uuid.UUID | None = None):
    """SQL condition "this model is accessible to me". With ``project_id``: within that project.

    A project share grants the model to the LEADs of the project only — not to
    every member (run-3 finding ``model-access.project-share-lead-role-not-checked``:
    the grant is LEAD in the module docstring, the shares route, the UI text and
    the spec).
    """
    if user.role == UserRole.ADMIN:
        return true()
    my_lead_projects = select(ProjectMember.project_id).where(
        ProjectMember.user_id == user.id,
        ProjectMember.role_in_project == ProjectMemberRole.LEAD,
    )
    if project_id is not None:
        project_scope = and_(
            ModelShare.project_id == project_id,
            ModelShare.project_id.in_(my_lead_projects),
        )
    else:  # overview: shares made to one of my projects
        project_scope = ModelShare.project_id.in_(my_lead_projects)
    shared = select(ModelShare.model_id).where(or_(ModelShare.user_id == user.id, project_scope))
    return or_(ModelRegistry.owner_id == user.id, ModelRegistry.id.in_(shared))


async def usable_models(
    db: AsyncSession, user: User, names: list[str], project_id: uuid.UUID
) -> list[ModelRegistry]:
    """Models from ``names`` that ``user`` can run in this project (the others
    are omitted). Deactivated models (``is_active=false``) are never executable:
    revocation, not display (owner decision 2026-11-19). Soft-deleted models are
    excluded too (spec 2026-12-20-corbeille-commune R8)."""
    rows = await db.execute(
        select(ModelRegistry).where(
            ModelRegistry.name.in_(names),
            ModelRegistry.is_active.is_(True),
            ModelRegistry.deleted_at.is_(None),
            access_filter(user, project_id),
        )
    )
    return list(rows.scalars().all())


def check_public_url(url: str) -> str:
    """Refuses internal URLs (SSRF) for an external model entered by a non-admin.

    Returns the first public IP: the caller connects to that exact IP, so a DNS
    rebind between the check and the connect can no longer reach the internal
    network (the check→connect window is closed — run-3 finding
    ``models.external-model-dns-rebinding-toctou``).
    """
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("base_url must be an http(s) URL")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError("base_url host cannot be resolved") from None
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise ValueError("base_url must be a public address")
    return str(infos[0][4][0])


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Delegates every TCP connection to the validated IP (never re-resolves)."""

    def __init__(self, pinned_ip: str, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        super().__init__()
        self._pinned_ip = pinned_ip
        # ``httpcore.AnyIOBackend`` est un placeholder vide dans ``httpcore/__init__``
        # (ty l'y résout) ; en runtime c'est bien un AsyncNetworkBackend (httpcore 1.0.9).
        self._inner: httpcore.AsyncNetworkBackend = (
            inner
            if inner is not None
            else cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())
        )

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        return await self._inner.connect_tcp(
            self._pinned_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        return await self._inner.connect_unix_socket(
            path, timeout=timeout, socket_options=socket_options
        )

    async def sleep(self, seconds):
        await self._inner.sleep(seconds)


class PinnedTransport(httpx.AsyncBaseTransport):
    """httpx transport whose TCP connections go to a pre-validated IP.

    The hostname stays in the URL (Host header / TLS SNI) — only the connection
    target is replaced, so the resolved IP cannot change between the validation
    and the connect (DNS rebinding, run-3 finding
    ``models.external-model-dns-rebinding-toctou``).
    """

    def __init__(self, pinned_ip: str) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpcore.default_ssl_context(),
            network_backend=_PinnedBackend(pinned_ip),
        )

    async def handle_async_request(self, request):
        from httpx._transports.default import AsyncResponseStream, map_httpcore_exceptions

        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with map_httpcore_exceptions():
            resp = await self._pool.handle_async_request(req)
        stream = resp.stream
        assert isinstance(stream, AsyncIterable)  # pool async httpcore
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=AsyncResponseStream(stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def pinned_client(timeout: httpx.Timeout | float, pinned_ip: str | None) -> httpx.AsyncClient:
    """A default client — or one pinned to the validated IP (SSRF-safe download)."""
    if pinned_ip is not None:
        return httpx.AsyncClient(timeout=timeout, transport=PinnedTransport(pinned_ip))
    return httpx.AsyncClient(timeout=timeout)


def check_url_secrets(url: str) -> None:
    """A base URL never carries a secret: the token goes in ``api_key`` (encrypted).

    Userinfo (``user:pw@``, even user alone), query (even empty) and fragment (our
    URL/model separator) are refused. Fixed messages: the URL is never echoed.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        raise ValueError("base_url is not a valid URL") from None
    if "@" in parts.netloc or "?" in url or "#" in url:
        raise ValueError("base_url must not contain credentials, query or fragment")


def is_internal_url(url: str | None) -> bool:
    """True if the URL points to localhost or a non-global IP (internal network).

    No DNS: a domain name is considered external (consistent with ``check_public_url``,
    which resolves because it refuses; here we do not wait on the network to display a badge).
    """
    if not url:
        return False
    try:
        host = (urlsplit(url.strip()).hostname or "").strip("[]").lower()
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False
