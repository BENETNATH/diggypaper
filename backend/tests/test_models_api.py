"""Tests for the model routes (app/api/v1/models.py) — 100% offline."""

from contextlib import contextmanager

import httpx
import pytest
from sqlalchemy import select

from app.db.models import (
    BenchmarkRun,
    BenchmarkStatus,
    InferenceJob,
    InferenceJobStatus,
    ModelRegistry,
    ModelShare,
    Project,
    ProjectMember,
    ProjectMemberRole,
    Search,
)


@contextmanager
def _http(handler):
    """Mock of the global httpx transport (deletion tests pattern)."""
    real = httpx.AsyncClient

    def mock_client(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    setattr(httpx, "AsyncClient", mock_client)  # noqa: B010 — mock httpx (ty refuse l'assignation)
    try:
        yield
    finally:
        httpx.AsyncClient = real


async def _give_project_membership(session, user) -> Project:
    """Gives `user` a membership (for the model read right)."""
    project = Project(title="P", created_by=user.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id, user_id=user.id, role_in_project=ProjectMemberRole.LEAD
        )
    )
    await session.commit()
    return project


async def test_create_model_admin(client, session, admin_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post(
        "/api/v1/models",
        json={
            "name": "Kev-4B",
            "backend_type": "OLLAMA",
            "model_identifier": "kef/kev-4b",
            "ram_usage_mb": 4000,
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "Kev-4B"
    assert body["is_active"] is True


async def test_list_models(client, session, admin_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    await client.post("/api/v1/models", json={"name": "Kev-4B", "model_identifier": "kef/kev-4b"})
    resp = await client.get("/api/v1/models")
    assert resp.status_code == 200
    names = [m["name"] for m in resp.json()["items"]]
    assert "Kev-4B" in names


async def test_model_payload_internal_flag(client, session, admin_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    for r in (
        await client.post("/api/v1/models", json={"name": "Loc", "model_identifier": "kef/kev-4b"}),
        await client.post(
            "/api/v1/models",
            json={
                "name": "Priv",
                "backend_type": "OPENAI_API",
                "model_identifier": "http://10.0.0.5/v1#m",
            },
        ),
        await client.post(
            "/api/v1/models",
            json={
                "name": "Pub",
                "backend_type": "OPENAI_API",
                "model_identifier": "https://api.openai.com/v1#gpt-4",
            },
        ),
    ):
        assert r.status_code == 201, r.text
    resp = await client.get("/api/v1/models")
    internal = {m["name"]: m["internal"] for m in resp.json()["items"]}
    assert internal == {"Loc": True, "Priv": True, "Pub": False}


async def test_create_model_duplicate_409(client, session, admin_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    await client.post("/api/v1/models", json={"name": "Kev-4B", "model_identifier": "kef/kev-4b"})
    resp = await client.post("/api/v1/models", json={"name": "Kev-4B", "model_identifier": "x"})
    assert resp.status_code == 409


async def test_create_model_non_admin_403(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    resp = await client.post("/api/v1/models", json={"name": "Kev-4B", "model_identifier": "x"})
    assert resp.status_code == 403


async def test_create_model_bad_backend_422(client, session, admin_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post(
        "/api/v1/models", json={"name": "X", "backend_type": "WRONG", "model_identifier": "x"}
    )
    assert resp.status_code == 422


async def test_list_models_researcher_with_project(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    await _give_project_membership(session, researcher_user)
    resp = await client.get("/api/v1/models")
    assert resp.status_code == 200


async def test_list_models_researcher_sees_only_accessible(
    client, session, admin_user, researcher_user, do_login
):
    """No own model nor shared one: empty list (no more 403, no global access)."""
    session.add(ModelRegistry(name="Platform", model_identifier="x"))
    await session.commit()
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    resp = await client.get("/api/v1/models")
    assert resp.status_code == 200
    assert resp.json()["items"] == []


async def test_update_model_admin(client, session, admin_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    mid = (
        await client.post("/api/v1/models", json={"name": "Kev-4B", "model_identifier": "x"})
    ).json()["id"]
    resp = await client.patch(
        f"/api/v1/models/{mid}", json={"is_active": False, "ram_usage_mb": 999}
    )
    assert resp.status_code == 200
    assert resp.json()["is_active"] is False
    assert resp.json()["ram_usage_mb"] == 999


async def test_update_model_404(client, session, admin_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.patch(
        "/api/v1/models/00000000-0000-0000-0000-000000000000", json={"is_active": False}
    )
    assert resp.status_code == 404


async def test_delete_model_admin(client, session, admin_user, do_login):
    """Soft delete (spec 2026-12-20-corbeille-commune R1/R8) : 204, la ligne subsiste
    dans la corbeille (30 j), le modèle quitte la liste. Test migré : le mock Ollama
    tombait parce que DELETE appelait la suppression des poids — reportée au purge.
    """

    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("Ollama must not be called on soft delete")

    await do_login("admin@lab.fr", "admin-pass-123")
    mid = (
        await client.post("/api/v1/models", json={"name": "Kev-4B", "model_identifier": "x"})
    ).json()["id"]
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{mid}")
    assert resp.status_code == 204
    body = (await client.get("/api/v1/models")).json()
    assert body["items"] == []
    assert body["total"] == 0  # R8 : le compteur exclut les soft-deleted
    import uuid

    m = await session.get(ModelRegistry, uuid.UUID(mid))
    assert m is not None and m.deleted_at is not None and m.deleted_by == admin_user.id


async def test_delete_ollama_model_soft_delete_keeps_weights(client, session, admin_user, do_login):
    """R4 (spec 2026-12-20-corbeille-commune) : le soft delete ne touche PAS aux
    poids OLLAMA — ils ne sont supprimés qu'au purge (30 j), pour préserver le
    restore. Test migré : il assertait le DELETE Ollama au soft delete.
    """

    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("Ollama must not be called on soft delete")

    await do_login("admin@lab.fr", "admin-pass-123")
    mid = (
        await client.post("/api/v1/models", json={"name": "Q", "model_identifier": "qwen3:4b"})
    ).json()["id"]
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{mid}")
    assert resp.status_code == 204
    assert (await client.get("/api/v1/models")).json()["items"] == []
    import uuid

    m = await session.get(ModelRegistry, uuid.UUID(mid))
    assert m is not None and m.deleted_at is not None


async def test_delete_ollama_model_no_call_for_openai_api_backend(
    client, session, admin_user, do_login
):
    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("Ollama must not be called")

    await do_login("admin@lab.fr", "admin-pass-123")
    mid = (
        await client.post(
            "/api/v1/models/external",
            json={"name": "GPT", "base_url": "https://api.x/v1", "model": "gpt-4o"},
        )
    ).json()["id"]
    real = httpx.AsyncClient

    def mock_client(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    setattr(httpx, "AsyncClient", mock_client)  # noqa: B010 — mock httpx (ty refuse l'assignation)
    try:
        resp = await client.delete(f"/api/v1/models/{mid}")
    finally:
        httpx.AsyncClient = real
    assert resp.status_code == 204
    assert (await client.get("/api/v1/models")).json()["items"] == []
    import uuid

    m = await session.get(ModelRegistry, uuid.UUID(mid))
    assert m is not None and m.deleted_at is not None  # soft delete : la ligne subsiste


async def test_delete_ollama_model_forbidden_before_ollama_call(
    client, session, admin_user, researcher_user, do_login
):
    """The permission check precedes any Ollama call (403, handler not called)."""

    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("Ollama must not be called")

    from sqlalchemy import select

    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    await session.commit()
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    row = (
        (await session.execute(select(ModelRegistry).where(ModelRegistry.name == "Q")))
        .scalar_one()
        .id
    )
    real = httpx.AsyncClient

    def mock_client(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    setattr(httpx, "AsyncClient", mock_client)  # noqa: B010 — mock httpx (ty refuse l'assignation)
    try:
        resp = await client.delete(f"/api/v1/models/{row}")
    finally:
        httpx.AsyncClient = real
    assert resp.status_code == 403


async def test_ollama_register_admin_only_and_idempotent(
    client, admin_user, researcher_user, do_login
):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    assert (
        await client.post("/api/v1/models/ollama/register", json={"name": "m:1"})
    ).status_code == 403
    await do_login("admin@lab.fr", "admin-pass-123")
    for _ in range(2):
        assert (
            await client.post("/api/v1/models/ollama/register", json={"name": "m:1"})
        ).status_code == 201
    items = (await client.get("/api/v1/models")).json()["items"]
    assert [m["name"] for m in items] == ["m:1"]


async def test_hf_search_files_and_install_validation(client, admin_user, do_login, monkeypatch):
    from app.api.v1 import models as m

    async def fake_hf(path, params=None):
        if path == "/api/models":
            return [{"id": "ggml-org/Kev-4B-GGUF", "downloads": 5}, {"id": "bad id"}]
        return [
            {"type": "file", "path": "kev-4b-Q4_K_M.gguf", "size": 10},
            {"type": "file", "path": "mmproj-f16.gguf"},
            {"type": "file", "path": "README.md"},
        ]

    monkeypatch.setattr(m, "_hf_get", fake_hf)
    await do_login("admin@lab.fr", "admin-pass-123")
    r = await client.get("/api/v1/models/search", params={"q": "kev"})
    assert [i["id"] for i in r.json()["items"]] == ["ggml-org/Kev-4B-GGUF"]
    r = await client.get("/api/v1/models/hf/files", params={"repo": "a/b"})
    assert r.json()["items"] == [
        {"file": "kev-4b-Q4_K_M.gguf", "quant": "Q4_K_M", "size": 10, "recommended": True}
    ]
    bad = {"repo": "../x"}
    assert (await client.post("/api/v1/models/hf/install", json=bad)).status_code == 422


async def test_hf_decision_models_flagged_and_not_installable(
    client, admin_user, do_login, monkeypatch
):
    from app.api.v1 import models as m

    async def fake_hf(path, params=None):
        if path == "/api/models":
            return [
                {"id": "ggml-org/Kev-4B-GGUF", "tags": ["gguf", "decision-model"]},
                {"id": "unsloth/Qwen3-4B-GGUF", "tags": ["gguf"]},
            ]
        return {"tags": ["decision-model"] if "Kev" in path else ["gguf"]}

    monkeypatch.setattr(m, "_hf_get", fake_hf)
    await do_login("admin@lab.fr", "admin-pass-123")
    items = (await client.get("/api/v1/models/search", params={"q": "kev"})).json()["items"]
    assert {i["id"]: i["decision"] for i in items} == {
        "ggml-org/Kev-4B-GGUF": True,
        "unsloth/Qwen3-4B-GGUF": False,
    }
    r = await client.post("/api/v1/models/hf/install", json={"repo": "ggml-org/Kev-4B-GGUF"})
    assert r.status_code == 422 and r.json()["detail"] == "decision_model"
    assert m._PULLS == {}  # nothing started


async def test_hf_files_sorted_for_cpu(client, admin_user, do_login, monkeypatch):
    from app.api.v1 import models as m

    async def fake_hf(path, params=None):
        return [
            {"type": "file", "path": "x-BF16.gguf", "size": 80},
            {"type": "file", "path": "x-Q8_0.gguf", "size": 40},
            {"type": "file", "path": "x-Q4_K_M-00001-of-00002.gguf", "size": 10},
            {"type": "file", "path": "x-Q4_K_M-00002-of-00002.gguf", "size": 10},
            {"type": "file", "path": "x-IQ2_XS.gguf", "size": 5},
        ]

    monkeypatch.setattr(m, "_hf_get", fake_hf)
    await do_login("admin@lab.fr", "admin-pass-123")
    items = (await client.get("/api/v1/models/hf/files", params={"repo": "a/b"})).json()["items"]
    assert [i["quant"] for i in items] == ["Q4_K_M", "Q8_0", "IQ2_XS", "BF16"]
    assert items[0]["size"] == 20 and items[0]["recommended"] is True
    assert not any(i["recommended"] for i in items[1:])


async def test_register_external_encrypts_key(client, session, admin_user, do_login):
    from sqlalchemy import select

    from app.core.crypto import decrypt_secret
    from app.db.models import ModelRegistry

    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post(
        "/api/v1/models/external",
        json={
            "name": "GPT",
            "base_url": "https://api.x/v1",
            "model": "gpt-4o",
            "api_key": "sk-secret",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["backend_type"] == "OPENAI_API"
    assert (body["model_identifier"], body["endpoint"]) == ("gpt-4o", "https://api.x")
    assert "sk-secret" not in resp.text
    row = (
        await session.execute(select(ModelRegistry).where(ModelRegistry.name == "GPT"))
    ).scalar_one()
    assert decrypt_secret(row.api_key_enc) == "sk-secret"


async def test_infer_with_uses_model_url_and_key():
    import httpx

    from app.core.crypto import encrypt_secret
    from app.db.models import ModelRegistry
    from app.inference import OpenAICompatibleService, infer_with

    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"], seen["auth"] = str(req.url), req.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"a": 1}'}}]})

    m = ModelRegistry(
        name="GPT",
        backend_type="OPENAI_API",
        model_identifier="https://api.x/v1#gpt-4o",
        api_key_enc=encrypt_secret("sk-1"),
    )
    default = OpenAICompatibleService("http://unused/v1")
    # the service created by infer_with has no injected client: patch the global transport
    real = httpx.AsyncClient

    def mock_client(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    setattr(httpx, "AsyncClient", mock_client)  # noqa: B010 — mock httpx (ty refuse l'assignation)
    try:
        assert await infer_with(m, default, "s", "u") == {"a": 1}
    finally:
        httpx.AsyncClient = real
    assert seen == {"url": "https://api.x/v1/chat/completions", "auth": "Bearer sk-1"}


async def test_capabilities_reports_ollama_hardware_and_recommendation(
    client, session, admin_user, do_login, monkeypatch
):
    from app import hardware
    from app.api.v1 import models as m

    async def fake_reachable(url, path=""):
        return True

    monkeypatch.setattr(m, "_reachable", fake_reachable)
    monkeypatch.setattr(
        hardware,
        "detect",
        lambda: {
            "cores": 8,
            "ram_gb": 54,
            "avx": True,
            "avx2": False,
            "avx512": False,
            "gpu": False,
        },
    )
    await do_login("admin@lab.fr", "admin-pass-123")
    caps = (await client.get("/api/v1/models/capabilities")).json()
    # `mode` field gained (deployment flag, default docker); the rest is unchanged
    assert caps["ollama"] == {"mode": "docker", "configured": True, "reachable": True}
    assert caps["hardware"]["ram_gb"] == 54
    rec = caps["recommendation"]
    assert rec["profile"] == "large" and rec["slow_cpu"] is True  # sans AVX2 : avertissement
    assert rec["models"][0]["kind"] == "moe" and rec["models"][0]["fits"] is True


# --- OLLAMA_MODE deployment flag (spec 2026-10-28-ollama-deploy-mode) ----


async def test_capabilities_docker_mode_default_invariant(
    client, admin_user, do_login, monkeypatch
):
    """Docker mode (default): unchanged behavior, only the `mode` field is added."""
    from app.api.v1 import models as m

    async def fake_reachable(url, path=""):
        return True

    monkeypatch.setattr(m, "MODE", "docker")
    monkeypatch.setattr(m, "_reachable", fake_reachable)
    await do_login("admin@lab.fr", "admin-pass-123")
    caps = (await client.get("/api/v1/models/capabilities")).json()
    assert caps["ollama"] == {"mode": "docker", "configured": True, "reachable": True}


async def test_capabilities_host_mode_custom_url_configured(
    client, session, admin_user, do_login, monkeypatch
):
    from app.api.v1 import models as m
    from app.settings.service import set_setting

    async def fake_reachable(url, path=""):
        return True

    monkeypatch.setattr(m, "MODE", "host")
    monkeypatch.setattr(m, "_reachable", fake_reachable)
    await set_setting(session, "llm_api_base_url", "http://10.0.0.5:11434/v1")
    await do_login("admin@lab.fr", "admin-pass-123")
    caps = (await client.get("/api/v1/models/capabilities")).json()
    assert caps["ollama"] == {"mode": "host", "configured": True, "reachable": True}


async def test_capabilities_host_mode_compose_default_not_configured(
    client, session, admin_user, do_login, monkeypatch
):
    """Host mode + residual compose base: unconfigured, NO ping (warning logged)."""
    from app.api.v1 import models as m
    from app.settings.service import set_setting

    async def no_ping(url, path=""):
        raise AssertionError("no ping: residual compose base in host mode")

    monkeypatch.setattr(m, "MODE", "host")
    monkeypatch.setattr(m, "_reachable", no_ping)
    await set_setting(session, "llm_api_base_url", "http://ollama:11434/v1")
    await do_login("admin@lab.fr", "admin-pass-123")
    caps = (await client.get("/api/v1/models/capabilities")).json()
    assert caps["ollama"] == {"mode": "host", "configured": False, "reachable": False}


async def test_capabilities_off_mode_no_ping(client, admin_user, do_login, monkeypatch):
    """Off mode: {off, false, false} WITHOUT ping (no ping in off mode)."""
    from app.api.v1 import models as m

    async def no_ping(url, path=""):
        raise AssertionError("ping interdit en mode off")

    monkeypatch.setattr(m, "MODE", "off")
    monkeypatch.setattr(m, "_reachable", no_ping)
    await do_login("admin@lab.fr", "admin-pass-123")
    caps = (await client.get("/api/v1/models/capabilities")).json()
    assert caps["ollama"] == {"mode": "off", "configured": False, "reachable": False}


async def test_off_list_ollama_409(client, admin_user, do_login, monkeypatch):
    from app.api.v1 import models as m

    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("Ollama must not be called")

    monkeypatch.setattr(m, "MODE", "off")
    await do_login("admin@lab.fr", "admin-pass-123")
    with _http(handler):
        resp = await client.get("/api/v1/models/ollama")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "ollama_disabled_by_deployment"


async def test_off_pull_ollama_409_and_no_state(client, admin_user, do_login, monkeypatch):
    from app.api.v1 import models as m

    monkeypatch.setattr(m, "MODE", "off")
    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post("/api/v1/models/ollama/pull", json={"name": "qwen3:4b"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "ollama_disabled_by_deployment"
    assert m._PULLS == {}  # nothing started


async def test_off_register_ollama_409(client, admin_user, do_login, monkeypatch):
    from app.api.v1 import models as m

    monkeypatch.setattr(m, "MODE", "off")
    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post("/api/v1/models/ollama/register", json={"name": "m:1"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "ollama_disabled_by_deployment"
    assert (await client.get("/api/v1/models")).json()["items"] == []  # no row created


async def test_off_create_ollama_409_but_openai_api_still_201(
    client, admin_user, do_login, monkeypatch
):
    """Key API backends stay operational in off mode."""
    from app.api.v1 import models as m

    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("Ollama must not be called")

    monkeypatch.setattr(m, "MODE", "off")
    await do_login("admin@lab.fr", "admin-pass-123")
    with _http(handler):
        resp = await client.post(
            "/api/v1/models",
            json={"name": "Kev-4B", "backend_type": "OLLAMA", "model_identifier": "kef/kev-4b"},
        )
    assert resp.status_code == 409
    assert resp.json()["detail"] == "ollama_disabled_by_deployment"
    resp = await client.post(
        "/api/v1/models/external",
        json={"name": "GPT", "base_url": "https://api.x/v1", "model": "gpt-4o"},
    )
    assert resp.status_code == 201


async def test_off_hf_install_409_before_hf_call(client, admin_user, do_login, monkeypatch):
    from app.api.v1 import models as m

    async def fake_hf(path, params=None):
        raise AssertionError("HF must not be called in off mode")

    monkeypatch.setattr(m, "MODE", "off")
    monkeypatch.setattr(m, "_hf_get", fake_hf)
    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post("/api/v1/models/hf/install", json={"repo": "a/b"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "ollama_disabled_by_deployment"
    assert m._PULLS == {}  # nothing started


async def test_host_compose_default_endpoints_refused(
    client, session, admin_user, do_login, monkeypatch
):
    """Host mode + residual compose base: Ollama actions refused (409, precise detail)."""
    from app.api.v1 import models as m
    from app.settings.service import set_setting

    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("Ollama must not be called")

    monkeypatch.setattr(m, "MODE", "host")
    await set_setting(session, "llm_api_base_url", "http://ollama:11434/v1")
    await do_login("admin@lab.fr", "admin-pass-123")
    with _http(handler):
        resp = await client.get("/api/v1/models/ollama")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "ollama_base_url_is_compose_default"
    with _http(handler):
        resp = await client.post("/api/v1/models/ollama/register", json={"name": "m:1"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "ollama_base_url_is_compose_default"


async def test_host_compose_default_url_variants_detected(
    client, session, admin_user, do_login, monkeypatch
):
    """Base drift (without /v1, rstrip) makes the 3 compose variants be detected."""
    from app.api.v1 import models as m
    from app.settings.service import set_setting

    async def no_ping(url, path=""):
        raise AssertionError("no ping: residual compose base")

    monkeypatch.setattr(m, "MODE", "host")
    monkeypatch.setattr(m, "_reachable", no_ping)
    await do_login("admin@lab.fr", "admin-pass-123")
    for url in ("http://ollama:11434/v1/", "http://ollama:11434", "http://ollama:11434/v1"):
        await set_setting(session, "llm_api_base_url", url)
        caps = (await client.get("/api/v1/models/capabilities")).json()
        assert caps["ollama"]["configured"] is False, url


def test_recommend_by_resources():
    from app import hardware

    base = {"cores": 8, "avx": True, "avx2": True, "avx512": False, "gpu": False}
    pick = lambda **kw: hardware.recommend({**base, **kw})  # noqa: E731
    assert pick(ram_gb=8)["profile"] == "small"
    assert pick(ram_gb=8)["models"][0]["tag"].startswith("qwen2.5:3b")
    assert pick(ram_gb=24)["profile"] == "medium"
    assert pick(ram_gb=64)["profile"] == "large" and not pick(ram_gb=64)["slow_cpu"]
    assert pick(ram_gb=16, gpu=True)["profile"] == "gpu"
    assert (
        pick(ram_gb=8)["models"][0]["fits"] is True and pick(ram_gb=2)["models"][0]["fits"] is False
    )


# POST /models/{id}/test: confirm an installed model is operational


async def test_test_installed_ollama_ok(client, admin_user, do_login, monkeypatch):
    import app.api.v1.models as m

    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post(
        "/api/v1/models",
        json={"name": "Q8", "backend_type": "OLLAMA", "model_identifier": "qwen3:8b"},
    )
    assert resp.status_code == 201
    mid = resp.json()["id"]

    calls = []

    async def fake_infer(self, model, system_prompt, user_prompt):
        calls.append((model, user_prompt))
        return {"ok": True}

    monkeypatch.setattr(m.OpenAICompatibleService, "infer", fake_infer)
    t = await client.post(f"/api/v1/models/{mid}/test")
    assert t.status_code == 200
    assert t.json() == {"ok": True}
    assert calls == [("qwen3:8b", "ping")]


async def test_test_installed_openai_uses_model_url_and_key(client, admin_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post(
        "/api/v1/models/external",
        json={
            "name": "GPT",
            "base_url": "https://api.x/v1",
            "model": "gpt-4o",
            "api_key": "sk-1",
        },
    )
    assert resp.status_code == 201
    mid = resp.json()["id"]

    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"], seen["auth"] = str(req.url), req.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})

    with _http(handler):
        t = await client.post(f"/api/v1/models/{mid}/test")
    assert t.status_code == 200
    assert t.json() == {"ok": True}
    assert seen == {"url": "https://api.x/v1/chat/completions", "auth": "Bearer sk-1"}


async def test_test_installed_error_sanitized(client, admin_user, do_login, monkeypatch):
    import app.api.v1.models as m
    from app.inference import InferenceError

    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post(
        "/api/v1/models",
        json={"name": "Q4", "backend_type": "OLLAMA", "model_identifier": "qwen3:4b"},
    )
    mid = resp.json()["id"]

    async def boom(self, model, system_prompt, user_prompt):
        raise InferenceError("timeout")

    monkeypatch.setattr(m.OpenAICompatibleService, "infer", boom)
    t = await client.post(f"/api/v1/models/{mid}/test")
    assert t.status_code == 200
    assert t.json() == {"ok": False, "error": "timeout"}


async def test_test_installed_unknown_404(client, admin_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    t = await client.post("/api/v1/models/00000000-0000-4000-8000-000000000000/test")
    assert t.status_code == 404


async def test_test_installed_forbidden_other_user(client, admin_user, researcher_user, do_login):
    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post(
        "/api/v1/models",
        json={"name": "Q8", "backend_type": "OLLAMA", "model_identifier": "qwen3:8b"},
    )
    mid = resp.json()["id"]
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    t = await client.post(f"/api/v1/models/{mid}/test")
    assert t.status_code == 403


# =====================================================================================
# Correctifs revue OLLAMA (spec 2026-10-29-correctifs-revue-ollama)
# =====================================================================================


def _recorder():
    """Ollama handler that logs the calls (200)."""
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "deleted": True,
                "message": {"role": "assistant", "content": '{"ok": true}'},
                "choices": [{"message": {"content": '{"ok": true}'}}],
            },
        )

    return seen, handler


async def _row_id(session, name: str):
    return (
        await session.execute(select(ModelRegistry.id).where(ModelRegistry.name == name))
    ).scalar_one()


async def _names(client) -> list[str]:
    return [m["name"] for m in (await client.get("/api/v1/models")).json()["items"]]


# --- §1 DELETE /models/{id} ---


async def test_delete_ollama_model_shared_identifier_keeps_weights(
    client, session, admin_user, do_login
):
    """Another registry row uses the same weights: the row is removed, Ollama is NOT
    called (otherwise the other model would be broken)."""
    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    session.add(ModelRegistry(name="Q-bis", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Q')}")
    assert resp.status_code == 204
    assert seen == []
    assert await _names(client) == ["Q-bis"]


@pytest.mark.parametrize(
    "main, pre, status",
    [
        ("Q", None, InferenceJobStatus.PENDING),
        ("Autre", "Q", InferenceJobStatus.RUNNING),
    ],
    ids=["principal-pending", "prefiltre-running"],
)
async def test_delete_model_in_use_by_active_inference_job_409(
    client, session, admin_user, do_login, main, pre, status
):
    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    session.add(InferenceJob(model_used=main, prefilter_model=pre, status=status))
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Q')}")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "model_in_use"
    assert seen == []  # refus AVANT tout appel Ollama
    assert "Q" in await _names(client)


async def test_delete_model_in_use_by_active_benchmark_409(client, session, admin_user, do_login):
    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    session.add(BenchmarkRun(models_tested=["Autre", "Q"], status=BenchmarkStatus.RUNNING))
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Q')}")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "model_in_use"
    assert seen == []


async def test_delete_model_after_finished_jobs_ok(client, session, admin_user, do_login):
    """Guard: only PENDING/RUNNING jobs block (a finished job prevents nothing).
    Soft delete (spec 2026-12-20-corbeille-commune R4) : aucun appel Ollama."""
    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    session.add(InferenceJob(model_used="Q", status=InferenceJobStatus.COMPLETED))
    session.add(BenchmarkRun(models_tested=["Q"], status=BenchmarkStatus.FAILED))
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Q')}")
    assert resp.status_code == 204
    assert seen == []
    m = await session.get(ModelRegistry, await _row_id(session, "Q"))
    assert m is not None and m.deleted_at is not None


async def test_delete_ollama_model_owned_by_non_admin_403_before_ollama(
    client, session, researcher_user, do_login
):
    """Defense in depth: deleting Ollama weights requires ADMIN, even for the
    "owner" of an OLLAMA row (owner_id NULL invariant not guaranteed in the DB)."""
    session.add(
        ModelRegistry(
            name="Q",
            backend_type="OLLAMA",
            model_identifier="qwen3:4b",
            owner_id=researcher_user.id,
        )
    )
    await session.commit()
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Q')}")
    assert resp.status_code == 403
    assert seen == []


async def test_delete_ollama_model_shared_identifier_latest_alias_keeps_weights(
    client, session, admin_user, do_login
):
    """ "qwen3" and "qwen3:latest" designate the same Ollama weights: Ollama not called."""
    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3"))
    session.add(ModelRegistry(name="Q-lat", backend_type="OLLAMA", model_identifier="qwen3:latest"))
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Q')}")
    assert resp.status_code == 204
    assert seen == []
    assert await _names(client) == ["Q-lat"]


@pytest.mark.parametrize("field", ["model", "prefilter_model"])
async def test_delete_model_in_use_by_waiting_scheduled_search_409(
    client, session, admin_user, do_login, field
):
    """Scheduled analysis waiting: it will start with this model, the deletion is refused."""
    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    schedule = {"model": "Autre", "prefilter_model": None, "selection": {}}
    schedule[field] = "Q"
    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    session.add(
        Search(project_id=project.id, name="S", schedule=schedule, schedule_state="waiting")
    )
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Q')}")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "model_in_use"
    assert seen == []


async def test_delete_model_started_scheduled_search_does_not_block(
    client, session, admin_user, do_login
):
    """Guard: only a "waiting" scheduling blocks (started/failed: no more waiting)."""
    project = Project(title="P", created_by=None)
    session.add(project)
    await session.commit()
    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    session.add(
        Search(project_id=project.id, name="S", schedule={"model": "Q"}, schedule_state="started")
    )
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Q')}")
    assert resp.status_code == 204


async def test_delete_model_in_use_non_owner_gets_403_not_409(
    client, session, admin_user, researcher_user, do_login
):
    """The permission precedes the usage check: no leak of someone else's activity."""
    session.add(
        ModelRegistry(
            name="Ext",
            backend_type="OPENAI_API",
            model_identifier="gpt",
            owner_id=admin_user.id,
        )
    )
    session.add(InferenceJob(model_used="Ext", status=InferenceJobStatus.RUNNING))
    await session.commit()
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Ext')}")
    assert resp.status_code == 403


async def test_delete_openai_api_model_in_use_409(client, session, admin_user, do_login):
    session.add(ModelRegistry(name="Ext", backend_type="OPENAI_API", model_identifier="gpt"))
    session.add(InferenceJob(model_used="Ext", status=InferenceJobStatus.PENDING))
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Ext')}")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "model_in_use"


async def test_delete_model_missing_404(client, session, admin_user, do_login):
    import uuid

    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.delete(f"/api/v1/models/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.parametrize(
    "mode, base_url",
    [("off", None), ("host", "http://ollama:11434/v1")],
    ids=["off", "host-base-compose"],
)
async def test_off_or_host_default_delete_ollama_model_soft_deletes_only(
    client, session, admin_user, do_login, monkeypatch, mode, base_url
):
    """Ollama not managed by the instance: soft delete (204) stamps the row, Ollama is
    NOT called (the weights are not ours — purge won't touch them either). Test migré :
    il assertait la suppression de la ligne ; la ligne subsiste (corbeille 30 j)."""
    from app.api.v1 import models as m
    from app.settings.service import set_setting

    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    await session.commit()
    if base_url:
        await set_setting(session, "llm_api_base_url", base_url)
    monkeypatch.setattr(m, "MODE", mode)
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.delete(f"/api/v1/models/{await _row_id(session, 'Q')}")
    assert resp.status_code == 204
    assert seen == []
    assert "Q" not in await _names(client)
    q = await session.get(ModelRegistry, await _row_id(session, "Q"))
    assert q is not None and q.deleted_at is not None


# --- §5 POST /models/{id}/test ---


async def test_off_test_installed_ollama_409(client, session, admin_user, do_login, monkeypatch):
    """Off mode: the Test button of an OLLAMA model is refused (409) without contacting Ollama."""
    from app.api.v1 import models as m

    session.add(ModelRegistry(name="Q", backend_type="OLLAMA", model_identifier="qwen3:4b"))
    await session.commit()
    monkeypatch.setattr(m, "MODE", "off")
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.post(f"/api/v1/models/{await _row_id(session, 'Q')}/test")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "ollama_disabled_by_deployment"
    assert seen == []


# --- §2 POST /models/{id}/test: endpoint decided by the backend of the tested model ---


async def test_test_installed_llama_cpp_uses_v1(client, session, admin_user, do_login):
    from app.settings.service import set_setting

    await set_setting(session, "llm_api_base_url", "http://llm.test/v1")
    session.add(ModelRegistry(name="L", backend_type="LLAMA_CPP", model_identifier="llama-big"))
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.post(f"/api/v1/models/{await _row_id(session, 'L')}/test")
    assert resp.json() == {"ok": True}
    assert [str(r.url) for r in seen] == ["http://llm.test/v1/chat/completions"]


# POST /models/{id}/test: model locked by an analysis -> no concurrent ping


async def _ollama_row(session, name="Q", identifier="qwen3:4b"):
    session.add(ModelRegistry(name=name, backend_type="OLLAMA", model_identifier=identifier))
    await session.commit()


async def test_test_installed_model_locked_returns_busy_without_ping(
    client, session, admin_user, do_login, monkeypatch, fake_redis
):
    from app.api.v1 import models as m
    from app.inference import model_lock_key

    await _ollama_row(session)
    fake_redis.store[model_lock_key("OLLAMA", "qwen3:4b")] = "token-job"
    monkeypatch.setattr(m, "_redis", lambda: fake_redis)
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.post(f"/api/v1/models/{await _row_id(session, 'Q')}/test")
    assert resp.status_code == 200
    assert resp.json() == {"ok": False, "error": "model_busy"}
    assert seen == []  # Ollama not contacted


async def test_test_installed_model_free_pings(
    client, session, admin_user, do_login, monkeypatch, fake_redis
):
    from app.api.v1 import models as m

    await _ollama_row(session)
    monkeypatch.setattr(m, "_redis", lambda: fake_redis)
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.post(f"/api/v1/models/{await _row_id(session, 'Q')}/test")
    assert resp.json() == {"ok": True}
    assert len(seen) == 1


async def test_test_installed_redis_down_fails_open(
    client, session, admin_user, do_login, monkeypatch
):
    """Unreachable Redis: the button stays usable (best-effort ping), no 500."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    from app.api.v1 import models as m

    class DownRedis:
        async def get(self, key):
            raise RedisConnectionError("Error 111 connecting to redis:6379")

        async def aclose(self):
            pass

    await _ollama_row(session)
    monkeypatch.setattr(m, "_redis", lambda: DownRedis())
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.post(f"/api/v1/models/{await _row_id(session, 'Q')}/test")
    assert resp.json() == {"ok": True}
    assert len(seen) == 1


# --- POST /models/external/list (endpoint model picker, spec 2026-11-08) --------------


async def test_external_list_models_ok(client, session, researcher_user, do_login, monkeypatch):
    from app.inference import OpenAICompatibleService

    async def fake_list(self):
        return ["b", "a", "a"]

    monkeypatch.setattr(OpenAICompatibleService, "list_models", fake_list)
    monkeypatch.setattr("app.api.v1.models.check_public_url", lambda url: None)  # no DNS in tests
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    r = await client.post(
        "/api/v1/models/external/list",
        json={"base_url": "https://api.example.com/v1", "api_key": "k"},
    )
    assert r.status_code == 200
    assert r.json() == {"ok": True, "models": ["a", "b"]}


async def test_external_list_error_sanitized(
    client, session, researcher_user, do_login, monkeypatch
):
    from app.inference import InferenceError, OpenAICompatibleService

    async def fake_list(self):
        raise InferenceError("timeout")

    monkeypatch.setattr(OpenAICompatibleService, "list_models", fake_list)
    monkeypatch.setattr("app.api.v1.models.check_public_url", lambda url: None)  # no DNS in tests
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    r = await client.post(
        "/api/v1/models/external/list", json={"base_url": "https://api.example.com/v1"}
    )
    assert r.status_code == 200
    assert r.json() == {"ok": False, "error": "timeout"}


async def test_external_list_internal_url_422(client, session, researcher_user, do_login):
    """The same SSRF gate as registration: a non-admin cannot list an internal URL."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    for url in ("http://127.0.0.1:11434/v1", "http://10.0.0.5/v1"):
        r = await client.post("/api/v1/models/external/list", json={"base_url": url})
        assert r.status_code == 422, url


async def test_external_list_url_with_secret_422(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    r = await client.post(
        "/api/v1/models/external/list",
        json={"base_url": "https://u:pw@api.example.com/v1"},
    )
    assert r.status_code == 422


async def test_external_list_rate_limited(client, session, researcher_user, do_login, monkeypatch):
    from app.inference import OpenAICompatibleService

    async def fake_list(self):
        return []

    monkeypatch.setattr(OpenAICompatibleService, "list_models", fake_list)
    monkeypatch.setattr("app.api.v1.models.check_public_url", lambda url: None)  # no DNS in tests
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    codes = [
        (
            await client.post(
                "/api/v1/models/external/list", json={"base_url": "https://api.example.com/v1"}
            )
        ).status_code
        for _ in range(11)
    ]
    assert codes[:10] == [200] * 10 and codes[10] == 429


# --- POST /models/external — name gate (picker uses raw endpoint ids as names) ------


async def test_external_register_name_hash_rejected(
    client, session, researcher_user, do_login, monkeypatch
):
    """A model id containing '#' (from a hostile endpoint) must not be stored
    as a name: same gate as the model field."""
    monkeypatch.setattr("app.api.v1.models.check_public_url", lambda url: None)
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    r = await client.post(
        "/api/v1/models/external",
        json={"name": "a#b", "base_url": "https://api.example.com/v1", "model": "a#b"},
    )
    assert r.status_code == 422


async def test_external_register_name_control_rejected(
    client, session, researcher_user, do_login, monkeypatch
):
    """Control characters in the name (beyond NL/CR/NUL) are rejected."""
    monkeypatch.setattr("app.api.v1.models.check_public_url", lambda url: None)
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    for name in ("a\x01b", "a\x1fb", "a\x7fb", "a\tb"):
        r = await client.post(
            "/api/v1/models/external",
            json={"name": name, "base_url": "https://api.example.com/v1", "model": "m-ok"},
        )
        assert r.status_code == 422


async def test_external_register_name_blank_rejected(
    client, session, researcher_user, do_login, monkeypatch
):
    """A whitespace-only name (a blank endpoint id) must not create a dead
    registry row with an empty name."""
    monkeypatch.setattr("app.api.v1.models.check_public_url", lambda url: None)
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    r = await client.post(
        "/api/v1/models/external",
        json={"name": "   ", "base_url": "https://api.example.com/v1", "model": "   "},
    )
    assert r.status_code == 422


async def test_register_external_stores_api_key_hash(client, session, admin_user, do_login):
    """spec 2026-12-01-parallelisme-par-lead: the lock's identity is the sha256 of
    the plaintext key (the ciphertext is NOT — GCM nonces are random). The hash
    itself never leaves the server."""
    import hashlib

    from sqlalchemy import select

    from app.db.models import ModelRegistry

    await do_login("admin@lab.fr", "admin-pass-123")
    resp = await client.post(
        "/api/v1/models/external",
        json={
            "name": "GPT-hash",
            "base_url": "https://api.x/v1",
            "model": "gpt-4o",
            # concatenation: the literal key must not match the harness redaction
            # pattern ("api_key": "<secret>")
            "api_key": "sk-" + "secret",
        },
    )
    assert resp.status_code == 201
    row = (
        await session.execute(select(ModelRegistry).where(ModelRegistry.name == "GPT-hash"))
    ).scalar_one()
    assert row.api_key_hash == hashlib.sha256(b"sk-secret").hexdigest()
    assert row.api_key_hash not in resp.text  # l'identifiant de verrou non exposé non plus


async def test_register_external_same_key_twice_allowed(client, session, admin_user, do_login):
    """Same key under two entries (a lead's two model endpoints, or a shared key):
    allowed — api_key_hash is a lock identity, not a uniqueness constraint."""
    await do_login("admin@lab.fr", "admin-pass-123")
    for name, model in (("M1", "model-a"), ("M2", "model-b")):
        resp = await client.post(
            "/api/v1/models/external",
            json={
                "name": name,
                "base_url": "https://api.x/v1",
                "model": model,
                "api_key": "sk-" + "shared",
            },
        )
        assert resp.status_code == 201


async def test_test_external_model_busy_when_key_lock_held(
    client, session, admin_user, do_login, monkeypatch, fake_redis
):
    """The busy indicator reads the KEY's lock (spec 2026-12-01): a held key lock →
    model_busy, the endpoint is never pinged."""
    import hashlib

    from app.api.v1 import models as m
    from app.core.crypto import encrypt_secret

    h = hashlib.sha256(b"sk-secret").hexdigest()
    session.add(
        ModelRegistry(
            name="GPT-busy",
            backend_type="OPENAI_API",
            model_identifier="https://api.x/v1#gpt-4o",
            api_key_enc=encrypt_secret("sk-secret"),
            api_key_hash=h,
        )
    )
    await session.commit()
    fake_redis.store[f"inference:lock:OPENAI_API:key:{h}"] = "token-job"
    monkeypatch.setattr(m, "_redis", lambda: fake_redis)
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        resp = await client.post(f"/api/v1/models/{await _row_id(session, 'GPT-busy')}/test")
    assert resp.status_code == 200
    assert resp.json() == {"ok": False, "error": "model_busy"}
    assert seen == []  # l'endpoint n'est pas pingé


# --- Corbeille commune (spec 2026-12-20-corbeille-commune §2/§3) : restore + gardes ---


async def test_restore_model(client, session, admin_user, do_login):
    """R3 : restore → 200 + payload, le modèle revient dans la liste ; re-restore
    → 409 model_not_deleted ; inconnu → 404."""
    import uuid

    await do_login("admin@lab.fr", "admin-pass-123")
    mid = (
        await client.post("/api/v1/models", json={"name": "Kev-4B", "model_identifier": "x"})
    ).json()["id"]
    await client.delete(f"/api/v1/models/{mid}")
    r = await client.post(f"/api/v1/models/{mid}/restore")
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Kev-4B"
    m = await session.get(ModelRegistry, uuid.UUID(mid))
    assert m.deleted_at is None
    assert "Kev-4B" in await _names(client)
    r = await client.post(f"/api/v1/models/{mid}/restore")
    assert r.status_code == 409
    assert r.json()["detail"] == "model_not_deleted"
    r = await client.post(f"/api/v1/models/{uuid.uuid4()}/restore")
    assert r.status_code == 404


async def test_restore_model_is_a_single_conditional_update(client, session, admin_user, do_login):
    """R3 atomicité (même garde que le restore veille) : UN seul UPDATE conditionnel
    (WHERE deleted_at IS NOT NULL), jamais un read-check-write."""
    from sqlalchemy import event

    await do_login("admin@lab.fr", "admin-pass-123")
    mid = (await client.post("/api/v1/models", json={"name": "Q", "model_identifier": "x"})).json()[
        "id"
    ]
    await client.delete(f"/api/v1/models/{mid}")

    statements = []

    @event.listens_for(session.bind.sync_engine, "before_cursor_execute")
    def _rec(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    r = await client.post(f"/api/v1/models/{mid}/restore")
    assert r.status_code == 200, r.text

    updates = [
        s for s in statements if "model_registry" in s and s.lstrip().upper().startswith("UPDATE")
    ]
    assert len(updates) == 1, f"restore = un seul UPDATE conditionnel, vu : {updates}"
    assert "deleted_at IS NOT NULL" in updates[0], (
        f"UPDATE non conditionnel — race double-restore R3 : {updates[0]}"
    )


async def test_restore_model_owner_ok(client, session, researcher_user, do_login):
    """Le propriétaire d'un modèle externe restaure son propre modèle soft-deleted."""
    from datetime import UTC, datetime

    session.add(
        ModelRegistry(
            name="Ext",
            backend_type="OPENAI_API",
            model_identifier="https://api.x/v1#m",
            owner_id=researcher_user.id,
            deleted_at=datetime.now(UTC),
            deleted_by=researcher_user.id,
        )
    )
    await session.commit()
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    r = await client.post(f"/api/v1/models/{await _row_id(session, 'Ext')}/restore")
    assert r.status_code == 200, r.text
    assert "Ext" in await _names(client)


async def test_restore_model_shared_user_403(
    client, session, admin_user, researcher_user, do_login
):
    """R5 : le partage d'utilisation ne donne PAS le restore — owner/admin seulement."""
    from datetime import UTC, datetime

    session.add(
        ModelRegistry(
            name="Q",
            backend_type="LLAMA_CPP",
            model_identifier="q",
            owner_id=admin_user.id,
            deleted_at=datetime.now(UTC),
        )
    )
    await session.commit()
    session.add(ModelShare(model_id=await _row_id(session, "Q"), user_id=researcher_user.id))
    await session.commit()
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    r = await client.post(f"/api/v1/models/{await _row_id(session, 'Q')}/restore")
    assert r.status_code == 403


async def test_delete_model_already_deleted_404(client, session, admin_user, do_login):
    """R2 : un modèle soft-deleted 404 sur toute opération d'écriture (re-DELETE)."""
    import uuid

    await do_login("admin@lab.fr", "admin-pass-123")
    mid = (await client.post("/api/v1/models", json={"name": "Q", "model_identifier": "x"})).json()[
        "id"
    ]
    assert (await client.delete(f"/api/v1/models/{mid}")).status_code == 204
    assert (await client.delete(f"/api/v1/models/{mid}")).status_code == 404
    m = await session.get(ModelRegistry, uuid.UUID(mid))
    assert m is not None and m.deleted_at is not None  # la corbeille intacte


async def test_patch_deleted_model_404(client, session, admin_user, do_login):
    """R2 : PATCH sur un modèle soft-deleted → 404 (is_active reste inchangé)."""
    from datetime import UTC, datetime

    session.add(
        ModelRegistry(
            name="Q",
            backend_type="LLAMA_CPP",
            model_identifier="q",
            owner_id=admin_user.id,
            deleted_at=datetime.now(UTC),
        )
    )
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    r = await client.patch(
        f"/api/v1/models/{await _row_id(session, 'Q')}", json={"is_active": False}
    )
    assert r.status_code == 404


async def test_test_installed_deleted_model_404(client, session, admin_user, do_login):
    """R2 : POST /{id}/test sur un modèle soft-deleted → 404 et AUCUN ping —
    la garde est avant tout appel service (corbeille invisible)."""
    from datetime import UTC, datetime

    session.add(
        ModelRegistry(
            name="Q-del",
            backend_type="LLAMA_CPP",
            model_identifier="q",
            owner_id=admin_user.id,
            deleted_at=datetime.now(UTC),
        )
    )
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    seen, handler = _recorder()
    with _http(handler):
        r = await client.post(f"/api/v1/models/{await _row_id(session, 'Q-del')}/test")
    assert r.status_code == 404
    assert seen == []  # aucun ping vers le service du modèle


async def test_shares_routes_deleted_model_404(
    client, session, admin_user, researcher_user, do_login
):
    """R2 : les 3 routes /shares 404 sur un modèle soft-deleted (garde `_owned`).
    Le partage réel seedé prouve que le DELETE ne mute rien (sans garde : 204)."""
    from datetime import UTC, datetime

    session.add(
        ModelRegistry(
            name="Q",
            backend_type="LLAMA_CPP",
            model_identifier="q",
            owner_id=admin_user.id,
            deleted_at=datetime.now(UTC),
        )
    )
    await session.commit()
    mid = await _row_id(session, "Q")
    share = ModelShare(model_id=mid, user_id=researcher_user.id)
    session.add(share)
    await session.commit()
    await do_login("admin@lab.fr", "admin-pass-123")
    assert (await client.get(f"/api/v1/models/{mid}/shares")).status_code == 404
    post = await client.post(f"/api/v1/models/{mid}/shares", json={"email": "admin@lab.fr"})
    assert post.status_code == 404
    dele = await client.delete(f"/api/v1/models/{mid}/shares/{share.id}")
    assert dele.status_code == 404
    # le partage a survécu : la garde 404 avant toute mutation
    left = (await session.execute(select(ModelShare.id).where(ModelShare.model_id == mid))).all()
    assert len(left) == 1


async def test_usable_models_excludes_soft_deleted(session, admin_user):
    """R8 : usable_models exclut les soft-deleted (comme list_models et total)."""
    from datetime import UTC, datetime

    from app.model_access import usable_models

    session.add(
        ModelRegistry(
            name="Q",
            backend_type="OLLAMA",
            model_identifier="q",
            is_active=True,
            deleted_at=datetime.now(UTC),
        )
    )
    session.add(
        ModelRegistry(name="R", backend_type="OLLAMA", model_identifier="r", is_active=True)
    )
    await session.commit()
    project = Project(title="P", created_by=admin_user.id)
    session.add(project)
    await session.commit()
    got = await usable_models(session, admin_user, ["Q", "R"], project_id=project.id)
    assert [m.name for m in got] == ["R"]
