"""Chat on the corpus (Chat RAG, spec 2026-11-07-chat-rag).

§1 core (pure), §2 service streaming, §3 endpoint (SSE) — 100% offline:
fake embedder for the corpus, mocked LLM transport, monkeypatched stream.
"""

import asyncio
import json
import uuid
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from test_vectorize import FakeEmbedder

from app import embeddings as embeddings_mod
from app.core.security import hash_password
from app.db.models import (
    Article,
    ArticlePrediction,
    InferenceJob,
    InferenceJobStatus,
    ModelRegistry,
    ModelShare,
    PredictionStatus,
    Project,
    ProjectMember,
    ProjectMemberRole,
    Search,
    SearchArticle,
    User,
    UserRole,
)
from app.inference import InferenceError, OpenAICompatibleService
from app.semantic_search import semantic_search
from app.tasks.vectorize import vectorize_project

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fake_embedder():
    emb = FakeEmbedder()
    embeddings_mod._embedder = emb
    yield emb
    embeddings_mod._embedder = None


async def _make_user(session, email: str, role: UserRole, password: str) -> User:
    user = User(
        email=email,
        hashed_password=hash_password(password),
        role=role,
        data_consent_given=True,
    )
    session.add(user)
    await session.commit()
    return user


@pytest.fixture
async def outsider(client, session) -> User:
    """A user with no project membership at all."""
    return await _make_user(session, "outsider@lab.fr", UserRole.RESEARCHER, "outsider-pass-123")


async def _chat_project(session, researcher_user, *, vectorize=True) -> str:
    """Project (LEAD: researcher) with 2 articles / 4 sections; vectorized."""
    project = Project(title="Chat P", created_by=researcher_user.id)
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id,
            user_id=researcher_user.id,
            role_in_project=ProjectMemberRole.LEAD,
        )
    )
    session.add_all(
        [
            Article(
                project_id=project.id,
                title="Zebrafish regeneration",
                pmid="91",
                sections=[
                    {
                        "title": "Methods",
                        "kind": "methods",
                        "text": "Cryoinjury was performed on adult zebrafish hearts.",
                    },
                    {
                        "title": "Results",
                        "kind": "results",
                        "text": "Phlda2 cells drive myocardial regeneration.",
                    },
                ],
            ),
            Article(
                project_id=project.id,
                title="Rat ventricle",
                pmid="92",
                sections=[
                    {
                        "title": "Methods",
                        "kind": "methods",
                        "text": "Rat ventricular tissue was sectioned and stained.",
                    },
                    {
                        "title": "Results",
                        "kind": "results",
                        "text": "Fibrosis limited the regenerative scar.",
                    },
                ],
            ),
        ]
    )
    await session.commit()
    if vectorize:
        await vectorize_project(session, project.id)
    session.add(ModelRegistry(name="Kev-4B", model_identifier="kef/kev-4b"))
    await session.flush()
    model = (
        await session.execute(select(ModelRegistry).where(ModelRegistry.name == "Kev-4B"))
    ).scalar_one()
    session.add(ModelShare(model_id=model.id, project_id=project.id))
    await session.commit()
    return str(project.id)


# ---------------------------------------------------------------------------
# §1 core — app/rag_chat
# ---------------------------------------------------------------------------


def test_build_context_numbers_sections_in_order():
    from app.rag_chat import build_context

    sections = [
        {
            "article": {"id": "a1", "title": "A"},
            "section_title": "Methods",
            "excerpt": "t1",
            "score": 0.9,
        },
        {
            "article": {"id": "a2", "title": "B"},
            "section_title": "Results",
            "excerpt": "t2",
            "score": 0.8,
        },
    ]
    block, included = build_context(sections)
    assert "[1]" in block and "[2]" in block
    assert "Methods" in block and "Results" in block
    assert [s["n"] for s in included] == [1, 2]
    assert included[0]["section_title"] == "Methods"


def test_build_context_budget_excludes_whole_sections():
    from app.rag_chat import build_context

    sections = [
        {
            "article": {"id": "a1", "title": "A"},
            "section_title": "Long",
            "excerpt": "x" * 500,
            "score": 0.9,
        },
        {
            "article": {"id": "a2", "title": "B"},
            "section_title": "Short",
            "excerpt": "y",
            "score": 0.8,
        },
        {
            "article": {"id": "a3", "title": "C"},
            "section_title": "Shorter",
            "excerpt": "z",
            "score": 0.7,
        },
    ]
    block, included = build_context(sections, budget_chars=300)
    # The 500-char section must be EXCLUDED (never cut in the middle).
    assert "Long" not in block
    assert all(len(s["excerpt"]) < 300 for s in included)
    # What fits keeps its original numbering order (excluded = [1]).
    assert [s["n"] for s in included] in ([1, 2], [2], [2, 3])
    assert block == "" or "[2]" in block


def test_build_context_empty_and_none_fit():
    from app.rag_chat import build_context

    assert build_context([]) == ("", [])
    block, included = build_context(
        [
            {
                "article": {"id": "a1", "title": "A"},
                "section_title": "Huge",
                "excerpt": "x" * 9999,
                "score": 0.9,
            }
        ],
        budget_chars=100,
    )
    assert (block, included) == ("", [])


def test_build_chat_messages_order_and_context():
    from app.rag_chat import build_chat_messages

    history = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "r1"}]
    messages = build_chat_messages("SYS", history, "question?", "[1] T — ctx")
    assert messages[0] == {"role": "system", "content": "SYS"}
    assert messages[1] == {"role": "user", "content": "q1"}
    assert messages[2] == {"role": "assistant", "content": "r1"}
    last = messages[-1]
    assert last["role"] == "user"
    assert "[1] T — ctx" in last["content"] and "question?" in last["content"]


def test_build_chat_messages_history_bounded_to_last_6_pairs():
    from app.rag_chat import build_chat_messages

    history = []
    for i in range(10):
        history.append({"role": "user", "content": f"q{i}"})
        history.append({"role": "assistant", "content": f"r{i}"})
    messages = build_chat_messages("SYS", history, "final?", "CTX")
    # system + 12 messages (6 pairs) + final user
    assert len(messages) == 1 + 12 + 1
    joined = "".join(m["content"] for m in messages[1:-1])
    assert "q0" not in joined and "r0" not in joined
    assert "q7" in joined and "q9" in joined  # last 6 pairs kept


def test_build_chat_messages_drops_unknown_roles():
    from app.rag_chat import build_chat_messages

    history = [
        {"role": "user", "content": "ok"},
        {"role": "tool", "content": "drop me"},
        {"role": "assistant", "content": "fine"},
    ]
    messages = build_chat_messages("SYS", history, "q?", "CTX")
    assert all(m["role"] in ("user", "assistant") for m in messages[1:-1])
    assert all("drop me" not in m["content"] for m in messages)


def test_extract_citations():
    from app.rag_chat import extract_citations

    assert extract_citations("Selon [1] et [3], oui.", n_sections=4) == [1, 3]
    assert extract_citations("[2][2][1]", n_sections=3) == [1, 2]  # dedup + sorted
    assert extract_citations("[1] et [9] hors périmètre", n_sections=3) == [1]
    assert extract_citations("aucun marqueur", n_sections=3) == []


# ---------------------------------------------------------------------------
# §2 service streaming — OpenAICompatibleService.chat_stream
# ---------------------------------------------------------------------------


def _ndjson(*lines: dict) -> httpx.Response:
    body = "\n".join(json.dumps(ln) for ln in lines)
    return httpx.Response(
        200, content=body.encode(), headers={"content-type": "application/x-ndjson"}
    )


def _sse(*data: str) -> httpx.Response:
    body = "\n".join(f"data: {d}" for d in data) + "\n"
    return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


async def test_chat_stream_ollama_ndjson():
    captured: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return _ndjson(
            {
                "model": "kef/kev-4b",
                "message": {"role": "assistant", "content": "Salut "},
                "done": False,
            },
            {
                "model": "kef/kev-4b",
                "message": {"role": "assistant", "content": "[1] monde"},
                "done": True,
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc = OpenAICompatibleService("http://llm.test/v1", native_ollama=True, http=client)
    chunks = [
        c
        async for c in svc.chat_stream(
            "kef/kev-4b", [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
        )
    ]
    assert "".join(chunks) == "Salut [1] monde"
    # The request must hit the NATIVE /api/chat, stream=true, no json format.
    body = json.loads(captured["req"].content)
    assert str(captured["req"].url) == "http://llm.test/api/chat"
    assert body["stream"] is True
    assert "format" not in body and "response_format" not in body


async def test_chat_stream_openai_sse():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: _sse(
                '{"choices": [{"delta": {"content": "Salut "}}]}',
                '{"choices": [{"delta": {"content": "[1] ok"}}]}',
            )
        )
    )
    svc = OpenAICompatibleService("http://llm.test/v1", http=client)
    chunks = [c async for c in svc.chat_stream("m", [{"role": "user", "content": "q"}])]
    assert "".join(chunks) == "Salut [1] ok"


async def test_chat_stream_http_error_raises():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(400, content=b"bad"))
    )
    svc = OpenAICompatibleService("http://llm.test/v1", http=client)
    with pytest.raises(InferenceError):
        async for _ in svc.chat_stream("m", [{"role": "user", "content": "q"}]):
            pass


async def test_chat_stream_invalid_line_raises():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200, content=b"not-json\n", headers={"content-type": "application/x-ndjson"}
            )
        )
    )
    svc = OpenAICompatibleService("http://llm.test/v1", native_ollama=True, http=client)
    with pytest.raises(InferenceError):
        async for _ in svc.chat_stream("m", [{"role": "user", "content": "q"}]):
            pass


async def test_chat_stream_openai_malformed_delta_raises():
    """A non-dict ``delta`` (malformed provider line) raises InferenceError —
    previously the AttributeError propagated: silent truncation after the 200."""
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=b'data: {"choices":[{"delta":"oops"}]}\n')
        )
    )
    svc = OpenAICompatibleService("http://llm.test/v1", http=client)
    with pytest.raises(InferenceError):
        async for _ in svc.chat_stream("m", [{"role": "user", "content": "q"}]):
            pass


async def test_chat_stream_char_cap_raises(monkeypatch):
    """Total char cap: beyond MAX_CHAT_STREAM_CHARS the stream is cut with the
    sanitized ``stream_limit`` code; the chunks before the cap were delivered."""
    monkeypatch.setattr("app.inference.MAX_CHAT_STREAM_CHARS", 100)
    payload = json.dumps({"choices": [{"delta": {"content": "x" * 30}}]})
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: _sse(*[payload] * 5)))
    svc = OpenAICompatibleService("http://llm.test/v1", http=client)
    chunks: list[str] = []
    with pytest.raises(InferenceError, match="stream_limit"):
        async for chunk in svc.chat_stream("m", [{"role": "user", "content": "q"}]):
            chunks.append(chunk)
    # 3 × 30 = 90 chars delivered; the 4th (total 120 > 100) was cut.
    assert "".join(chunks) == "x" * 90


async def test_chat_stream_duration_cap_raises(monkeypatch):
    """Total duration cap, independent of the per-read timeout: small chunks,
    slow drip (inter-chunk far below the per-read 120 s) -> stream_limit."""
    monkeypatch.setattr("app.inference.MAX_CHAT_STREAM_SECONDS", 0.15)

    class _SlowResponse:
        status_code = 200

        def __init__(self, lines: list[str], delay: float) -> None:
            self._lines, self._delay = lines, delay

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        def aiter_lines(self):
            async def gen():
                for i, line in enumerate(self._lines):
                    if i:
                        await asyncio.sleep(self._delay)
                    yield line

            return gen()

    class _SlowClient(httpx.AsyncClient):
        def __init__(self, lines: list[str], delay: float) -> None:
            self._resp = _SlowResponse(lines, delay)

        def stream(self, *args, **kwargs):
            return self._resp

        async def aclose(self) -> None:
            pass

    payload = json.dumps({"choices": [{"delta": {"content": "x" * 10}}]})
    lines = [f"data: {payload}"] * 6
    svc = OpenAICompatibleService("http://llm.test/v1", http=_SlowClient(lines, 0.1))
    chunks: list[str] = []
    with pytest.raises(InferenceError, match="stream_limit"):
        async for chunk in svc.chat_stream("m", [{"role": "user", "content": "q"}]):
            chunks.append(chunk)
    # Two chunks (~0.1 s apart) under the 0.15 s cap; cut before the third.
    assert "".join(chunks) == "x" * 20


async def test_chat_stream_within_cap_ok(monkeypatch):
    """Under both caps: every chunk is delivered, no error (control)."""
    monkeypatch.setattr("app.inference.MAX_CHAT_STREAM_CHARS", 100)
    monkeypatch.setattr("app.inference.MAX_CHAT_STREAM_SECONDS", 600.0)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: _sse(
                json.dumps({"choices": [{"delta": {"content": "a" * 40}}]}),
                json.dumps({"choices": [{"delta": {"content": "b" * 40}}]}),
            )
        )
    )
    svc = OpenAICompatibleService("http://llm.test/v1", http=client)
    chunks = [c async for c in svc.chat_stream("m", [{"role": "user", "content": "q"}])]
    assert "".join(chunks) == "a" * 40 + "b" * 40


# ---------------------------------------------------------------------------
# §3 endpoint — POST /projects/{id}/chat (SSE)
# ---------------------------------------------------------------------------


def _sse_events(lines: list[str]) -> dict[str, list[dict]]:
    """Parses raw SSE lines into {event: [data dicts]}."""
    events: dict[str, list[dict]] = {}
    current: str | None = None
    for line in lines:
        if line.startswith("event: "):
            current = line[len("event: ") :].strip()
            events.setdefault(current, [])
        elif line.startswith("data: ") and current is not None:
            events[current].append(json.loads(line[len("data: ") :]))
    return events


async def _read_sse(client, project_id: str, body: dict):
    async with client.stream("POST", f"/api/v1/projects/{project_id}/chat", json=body) as resp:
        lines = [line async for line in resp.aiter_lines()]
        return resp.status_code, _sse_events(lines)


async def test_chat_non_member_403(client, session, researcher_user, do_login, outsider):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    await do_login("outsider@lab.fr", "outsider-pass-123", consent=True)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "comment ?", "model": "Kev-4B"},
    )
    assert resp.status_code == 403


async def test_chat_unknown_model_400(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "comment ?", "model": "Nope-9B"},
    )
    assert resp.status_code == 400
    assert "unknown_model" in resp.text


async def test_chat_deactivated_model_400(client, session, researcher_user, do_login):
    """Deactivated model (is_active=false) -> 400 unknown_model (revocation, not
    corpus_empty)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    model = (
        await session.execute(select(ModelRegistry).where(ModelRegistry.name == "Kev-4B"))
    ).scalar_one()
    model.is_active = False
    await session.commit()
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "comment ?", "model": "Kev-4B"},
    )
    assert resp.status_code == 400
    assert "unknown_model" in resp.text


async def test_chat_empty_corpus_400(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user, vectorize=False)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "comment ?", "model": "Kev-4B"},
    )
    assert resp.status_code == 400
    assert "corpus_empty" in resp.text


async def test_chat_model_busy_409(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    job = InferenceJob(
        project_id=uuid.UUID(project_id),
        model_used="Kev-4B",
        status=InferenceJobStatus.RUNNING,
    )
    session.add(job)
    await session.commit()
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "comment ?", "model": "Kev-4B"},
    )
    assert resp.status_code == 409
    assert "model_busy" in resp.text


async def test_chat_happy_path_sse(client, session, researcher_user, do_login, monkeypatch):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)

    async def fake_stream(self, model, messages):
        # Contract: messages end with the user turn carrying the context.
        assert messages[0]["role"] == "system"
        assert "[1]" in messages[-1]["content"]
        yield "D'après "
        yield "[1] la cryolésion "
        yield "et [2] la fibrose."

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    status, events = await _read_sse(client, project_id, {"question": "Quoi ?", "model": "Kev-4B"})
    assert status == 200
    tokens = "".join(e["t"] for e in events.get("token", []))
    assert tokens == "D'après [1] la cryolésion et [2] la fibrose."
    done = events["done"][0]
    assert done["full_text"] == tokens
    assert done["model"] == "Kev-4B"
    assert done["n_citations"] == 2
    citations = events["citations"][0]
    # The cited sections carry their real corpus refs (article + title + excerpt).
    keys = {c["n"]: c for c in citations}
    assert set(keys) == {1, 2}
    assert all("title" in c and "excerpt" in c and "article_id" in c for c in citations)


async def test_chat_sse_headers_no_proxy_buffering(
    client, session, researcher_user, do_login, monkeypatch
):
    """Audit prod: nginx must not buffer the SSE (tokens arrive live)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)

    async def fake_stream(self, model, messages):
        yield "ok [1]"

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)
    body = {"question": "Quoi ?", "model": "Kev-4B"}
    async with client.stream("POST", f"/api/v1/projects/{project_id}/chat", json=body) as resp:
        assert resp.status_code == 200
        assert resp.headers["x-accel-buffering"] == "no"
        assert resp.headers["cache-control"] == "no-cache"
        _ = [line async for line in resp.aiter_lines()]


async def test_chat_stream_limit_sse_error_no_done(
    client, session, researcher_user, do_login, monkeypatch
):
    """Spec 2026-11-19-fix-chat-stream-total-cap: chat_stream cut by a total cap
    raises stream_limit midstream -> the SSE stream ends with a sanitized
    error event (the fixed code, no exception text); partial tokens survive,
    no done event."""

    async def fake_stream(self, model, messages):
        yield "Partie "
        yield "livrée avant la coupure."
        raise InferenceError("stream_limit")

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    status, events = await _read_sse(client, project_id, {"question": "Quoi ?", "model": "Kev-4B"})
    assert status == 200
    assert "".join(e["t"] for e in events.get("token", [])) == "Partie livrée avant la coupure."
    assert events["error"][0]["detail"] == "stream_limit"
    assert "done" not in events


async def test_chat_citations_survive_non_contiguous_included(
    client, session, researcher_user, do_login, monkeypatch
):
    """audit 2026-11-10: a section dropped by the char budget leaves a GAP in the
    numbering — a citation on the HIGHER n (here [3]) must survive (max_n, not
    len(included); with len(included) == 2 the [3] citation was dropped)."""
    from app.api.v1 import rag_chat as rag_chat_endpoint

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)

    async def fake_search(db, project_id_, question, limit=None, article_ids=None):
        # n=2 is excluded by the char budget (entry > DEFAULT_CONTEXT_BUDGET),
        # so `included` is [1, 3] — non-contiguous.
        return {
            "results": [
                {
                    "article": {"id": "a1", "title": "A"},
                    "section_title": "Methods",
                    "excerpt": "ex1",
                    "score": 0.9,
                },
                {
                    "article": {"id": "a1", "title": "A"},
                    "section_title": "Huge",
                    "excerpt": "x" * 7000,
                    "score": 0.8,
                },
                {
                    "article": {"id": "a2", "title": "B"},
                    "section_title": "Results",
                    "excerpt": "ex3",
                    "score": 0.7,
                },
            ]
        }

    monkeypatch.setattr(rag_chat_endpoint, "semantic_search", fake_search)

    async def fake_stream(self, model, messages):
        yield "voir [1] et [3]."

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    status, events = await _read_sse(client, project_id, {"question": "Quoi ?", "model": "Kev-4B"})
    assert status == 200
    citations = {c["n"]: c for c in events["citations"][0]}
    assert set(citations) == {1, 3}  # [3] survives the gap
    assert citations[3]["title"] == "B"
    assert events["done"][0]["n_citations"] == 2


async def test_chat_happy_path_with_history(
    client, session, researcher_user, do_login, monkeypatch
):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    seen = {}

    async def fake_stream(self, model, messages):
        seen["n"] = len(messages)
        seen["hist"] = [m["content"] for m in messages if m["role"] in ("user", "assistant")][-3:]
        yield "ok [1]"

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)
    status, events = await _read_sse(
        client,
        project_id,
        {
            "question": "et donc ?",
            "model": "Kev-4B",
            "history": [
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "r1"},
            ],
        },
    )
    assert status == 200
    # system + q1 + r1 + final = 4 messages
    assert seen["n"] == 4
    assert seen["hist"][:2] == ["q1", "r1"]
    # The final user turn carries the context + the question (spec §1).
    assert seen["hist"][-1].startswith("CONTEXTE:")
    assert seen["hist"][-1].endswith("QUESTION:\net donc ?")


async def test_chat_rate_limit_21st_429(client, session, researcher_user, do_login, monkeypatch):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)

    async def fake_stream(self, model, messages):
        yield "x"

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)
    last = None
    for i in range(21):
        resp = await client.post(
            f"/api/v1/projects/{project_id}/chat",
            json={"question": f"q{i}", "model": "Kev-4B"},
        )
        last = resp
    assert last.status_code == 429


# --- run-3: midstream exceptions — sanitized error event, never silent truncation ----


async def test_chat_midstream_unhandled_exception_error_event(
    client, session, researcher_user, do_login, monkeypatch
):
    """A non-InferenceError exception after the 200 (a provider/decrypt crash):
    the stream ends with a sanitized ``error`` event — no partial-silent answer,
    no exception detail in the response."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)

    async def broken_stream(model, service, messages):
        yield "partie "
        raise RuntimeError("boom internal detail")

    monkeypatch.setattr("app.api.v1.rag_chat.stream_with", broken_stream)
    status, events = await _read_sse(client, project_id, {"question": "Q ?", "model": "Kev-4B"})
    assert status == 200
    assert "".join(e["t"] for e in events.get("token", [])) == "partie "
    assert events["error"][0]["detail"] == "provider_error"
    assert "done" not in events
    assert "boom" not in str(events)  # the exception message never leaks


async def test_chat_decrypt_failure_error_event(client, session, researcher_user, do_login):
    """A corrupted ``api_key_enc`` (the decrypt crashes inside stream_with) ends
    the stream with a sanitized ``error`` event."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    m = ModelRegistry(
        name="Ext-4B",
        backend_type="OPENAI_API",
        model_identifier="http://ext.example/v1#m",
        api_key_enc=b"\x00\x01",
    )
    session.add(m)
    await session.flush()
    session.add(ModelShare(model_id=m.id, project_id=uuid.UUID(project_id)))
    await session.commit()

    status, events = await _read_sse(client, project_id, {"question": "Q ?", "model": "Ext-4B"})
    assert status == 200
    assert events["error"][0]["detail"] == "invalid_response"
    assert "done" not in events


async def test_chat_http_error_sse_fixed_code(
    client, session, researcher_user, do_login, monkeypatch
):
    """The SSE error event carries a fixed code only: the provider status
    (HTTP 401) would tell a project member that the owner's key is rejected."""
    import app.api.v1.rag_chat as rc

    async def fake_stream(model, service, messages):
        raise InferenceError("HTTP 401")
        yield ""  # pragma: no cover

    monkeypatch.setattr(rc, "stream_with", fake_stream)
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    status, events = await _read_sse(client, project_id, {"question": "Q ?", "model": "Kev-4B"})
    assert status == 200
    assert events["error"][0]["detail"] == "http_error"
    assert "401" not in json.dumps(events)


async def test_chat_project_shared_model_annotator_gate(
    client, session, researcher_user, do_login, outsider
):
    """A project share grants the model to the LEADs only: an ANNOTATOR member
    no longer passes the model gate (unknown_model, not corpus_empty)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    session.add(
        ProjectMember(
            project_id=uuid.UUID(project_id),
            user_id=outsider.id,
            role_in_project=ProjectMemberRole.ANNOTATOR,
        )
    )
    await session.commit()
    await do_login("outsider@lab.fr", "outsider-pass-123", consent=True)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat", json={"question": "q", "model": "Kev-4B"}
    )
    assert resp.status_code == 400
    assert "unknown_model" in resp.text


# ---------------------------------------------------------------------------
# Chat par recherche (spec 2026-11-08-ui-concordance-chat-recherche)
# ---------------------------------------------------------------------------
async def _project(session, project_id: str) -> Project:
    return (
        (await session.execute(select(Project).where(Project.id == uuid.UUID(project_id))))
        .scalars()
        .first()
    )


async def _lot_search(session, project, article_ids, name="Lot test"):
    """A standard search with a FROZEN lot (lot_all=False)."""
    s = Search(
        project_id=project.id,
        name=name,
        question="Question du lot ?",
        fields=[{"key": "ai", "label": "AI", "type": "boolean"}],
        kind="standard",
        lot_all=False,
    )
    session.add(s)
    await session.flush()
    for aid in article_ids:
        session.add(SearchArticle(search_id=s.id, article_id=aid))
    await session.commit()
    await session.refresh(s)
    return s


async def test_chat_scoped_to_search_lot(client, session, researcher_user, do_login, monkeypatch):
    """search_id → the context is limited to the search's frozen lot."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    project = await _project(session, project_id)
    article = (
        (
            await session.execute(
                select(Article).where(Article.project_id == project.id, Article.pmid == "91")
            )
        )
        .scalars()
        .first()
    )
    lot = await _lot_search(session, project, [article.id])
    seen = {}

    async def fake_stream(self, model, messages):
        seen["ctx"] = messages[-1]["content"]
        yield "[1] cryolésion."

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    status, events = await _read_sse(
        client, project_id, {"question": "Quoi ?", "model": "Kev-4B", "search_id": str(lot.id)}
    )
    assert status == 200
    # Only the Zebrafish sections (pmid 91) may appear in the context.
    assert "Zebrafish regeneration" in seen["ctx"]
    assert "Rat ventricle" not in seen["ctx"]
    citations = events["citations"][0]
    assert len(citations) == 1
    assert citations[0]["n"] == 1


async def test_chat_scoped_lot_all_search_unfiltered(
    client, session, researcher_user, do_login, monkeypatch, default_search
):
    """A lot_all search (e.g. the default one) covers the whole corpus."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    project = await _project(session, project_id)
    s = await default_search(project)
    assert s.lot_all is True

    async def fake_stream(self, model, messages):
        yield "[1] x"
        yield "[2] y"

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    status, events = await _read_sse(
        client, project_id, {"question": "Quoi ?", "model": "Kev-4B", "search_id": str(s.id)}
    )
    assert status == 200
    assert events["done"][0]["n_citations"] == 2


async def test_chat_unknown_search_id_404(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "Quoi ?", "model": "Kev-4B", "search_id": str(uuid4())},
    )
    assert resp.status_code == 404
    assert "search_not_found" in resp.text


async def test_chat_empty_scope_400(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    project = await _project(session, project_id)
    lot = await _lot_search(session, project, [])
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "Quoi ?", "model": "Kev-4B", "search_id": str(lot.id)},
    )
    assert resp.status_code == 400
    assert "chat_scope_empty" in resp.text


async def test_chat_scoped_small_lot_recall(
    client, session, researcher_user, do_login, monkeypatch
):
    """The scope must filter the RANKING, not only the results (audit finding
    chat-scope-post-filter-recall): a lot whose sections never reach the
    whole-corpus top-N must still be answerable from its own sections."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    project = await _project(session, project_id)
    zebrafish = (
        (
            await session.execute(
                select(Article).where(Article.project_id == project.id, Article.pmid == "91")
            )
        )
        .scalars()
        .first()
    )

    # Seven noise articles whose sections dominate the whole-corpus ranking
    # for "cryoinjury" (repeated tokens -> top lexical and dense scores).
    for i in range(7):
        session.add(
            Article(
                project_id=project.id,
                title=f"Noise {i}",
                pmid=str(100 + i),
                sections=[
                    {
                        "title": "Methods",
                        "kind": "methods",
                        "text": "cryoinjury cryoinjury cryoinjury cryoinjury regeneration",
                    }
                ],
            )
        )
    await session.commit()
    await vectorize_project(session, project.id)

    # Test invariant: on the whole corpus the lot's sections rank outside
    # the top-6, so a post-filter on the unscoped top-N would be empty.
    corpus = await semantic_search(session, project.id, "cryoinjury", limit=6)
    assert all(r["article"]["id"] != str(zebrafish.id) for r in corpus["results"])

    lot = await _lot_search(session, project, [zebrafish.id])

    async def fake_stream(self, model, messages):
        yield "[1] cryoinjury."
        yield "[2] phlda2."

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    status, events = await _read_sse(
        client,
        project_id,
        {"question": "cryoinjury", "model": "Kev-4B", "search_id": str(lot.id)},
    )
    assert status == 200
    citations = events["citations"][0]
    assert len(citations) == 2
    assert all(c["title"] == "Zebrafish regeneration" for c in citations)


async def test_chat_foreign_project_search_id_404(
    client, session, researcher_user, do_login, monkeypatch
):
    """A search belonging to another project is a 404 (same body as an unknown
    search — no existence oracle), and the LLM must never run (audit finding
    idor-branch-not-in-tests)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)

    second = Project(title="Foreign P", created_by=researcher_user.id)
    session.add(second)
    await session.flush()
    session.add(
        ProjectMember(
            project_id=second.id,
            user_id=researcher_user.id,
            role_in_project=ProjectMemberRole.LEAD,
        )
    )
    foreign_article = Article(
        project_id=second.id,
        title="Foreign paper",
        pmid="77",
        sections=[{"title": "Methods", "kind": "methods", "text": "nothing to see"}],
    )
    session.add(foreign_article)
    await session.flush()
    lot = await _lot_search(session, second, [foreign_article.id])

    calls = []

    async def fake_stream(self, model, messages):
        calls.append(model)
        yield "[1] x"

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "Quoi ?", "model": "Kev-4B", "search_id": str(lot.id)},
    )
    assert resp.status_code == 404
    assert "search_not_found" in resp.text
    assert calls == []


# ---------------------------------------------------------------------------
# Mode résultats (spec 2026-11-09-sous-analyse-criteres R5/R6)
# ---------------------------------------------------------------------------

RESULTS_FIELDS = [{"key": "moteur", "label": "Moteur ?", "type": "boolean"}]


async def _results_search(session, project, articles, kind="standard"):
    """A standard search (frozen lot) + one AUTO_ACCEPTED prediction per article
    + the results index (vectorize_project, search scope)."""
    s = Search(
        project_id=project.id,
        name="Résultats",
        question="Q ?",
        fields=RESULTS_FIELDS,
        kind=kind,
        lot_all=False,
    )
    session.add(s)
    await session.flush()
    for a in articles:
        session.add(SearchArticle(search_id=s.id, article_id=a.id))
        session.add(
            ArticlePrediction(
                article_id=a.id,
                search_id=s.id,
                model_used="m",
                decision_json={"moteur": True},
                confidence_score=0.92,
                field_confidences={"moteur": 0.92},
                status=PredictionStatus.AUTO_ACCEPTED,
            )
        )
    await session.commit()
    await vectorize_project(session, project.id, search_id=s.id)
    return s


async def _articles_of(session, project) -> list[Article]:
    return list(
        (
            await session.execute(
                select(Article).where(Article.project_id == project.id).order_by(Article.id)
            )
        ).scalars()
    )


def test_build_results_context_triple_block():
    """The results context = rendered responses (NOT citable) + the lot stats
    (compact JSON, verbatim) + the numbered corpus passages [n] (citable)."""
    from app.rag_chat import build_results_context

    responses = [
        {
            "article": {"id": "a1", "title": "A"},
            "section_title": None,
            "excerpt": "Moteur ? : Oui (92 %)",
            "score": 0.9,
        },
    ]
    stats = {"n_results": 2, "status": {"AUTO_ACCEPTED": 2}, "fields": {}}
    sections = [
        {
            "article": {"id": "a2", "title": "B"},
            "section_title": "Methods",
            "excerpt": "cryolésion",
            "score": 0.8,
        },
    ]
    block, included = build_results_context(responses, stats, sections, budget_chars=500)
    assert "Moteur ? : Oui (92 %)" in block
    assert '"n_results":2' in block
    assert "[1]" in block and "cryolésion" in block
    # The citations payload maps to the CORPUS passages only.
    assert [s["n"] for s in included] == [1]
    assert included[0]["section_title"] == "Methods"


def test_build_results_context_budget_drops_least_relevant_responses():
    from app.rag_chat import build_results_context

    responses = [
        {
            "article": {"id": f"a{i}", "title": f"T{i}"},
            "excerpt": "x" * 60,
            "score": 1.0 - i * 0.1,
        }
        for i in range(5)
    ]
    stats = {"n_results": 5}
    block, included = build_results_context(responses, stats, [], budget_chars=200)
    assert "T0" in block  # the most relevant response is kept
    assert "T4" not in block  # the least relevant one never makes it in
    assert included == []  # no corpus passage → nothing citable


def test_build_results_context_empty_responses():
    from app.rag_chat import build_results_context

    block, included = build_results_context([], {"n_results": 0}, [], budget_chars=500)
    assert '"n_results":0' in block
    assert block.strip()
    assert included == []


async def test_chat_results_happy_path(client, session, researcher_user, do_login, monkeypatch):
    """mode=results: the system prompt is the results one, the context carries
    the rendered responses + the lot stats + the corpus passages, and the
    citations point to corpus sections."""
    from app.i18n import t

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    project = await _project(session, project_id)
    arts = await _articles_of(session, project)
    lot = await _results_search(session, project, arts)
    lot_ids = {str(a.id) for a in arts}

    seen = {}

    async def fake_stream(self, model, messages):
        seen["sys"] = messages[0]["content"]
        seen["ctx"] = messages[-1]["content"]
        yield "[1] cryolésion."

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    status, events = await _read_sse(
        client,
        project_id,
        {
            "question": "Quoi ?",
            "model": "Kev-4B",
            "mode": "results",
            "search_id": str(lot.id),
        },
    )
    assert status == 200
    assert seen["sys"] == t("en", "chat_system_prompt_results")
    assert "Moteur ? : Oui (92 %)" in seen["ctx"]  # rendered response
    assert '"n_results":2' in seen["ctx"]  # lot stats, compact JSON
    assert "[1]" in seen["ctx"]  # a corpus passage, numbered
    citations = events["citations"][0]
    assert citations and all(c["n"] == 1 for c in citations)
    # Citations resolve to CORPUS articles of the lot (payload contract:
    # n, article_id, title, excerpt).
    assert all(c["article_id"] in lot_ids for c in citations)
    assert all(c["title"] and c["excerpt"] for c in citations)


async def test_chat_results_without_search_id_400(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "Quoi ?", "model": "Kev-4B", "mode": "results"},
    )
    assert resp.status_code == 400
    assert "chat_results_requires_search" in resp.text


async def test_chat_results_foreign_search_404_llm_not_called(
    client, session, researcher_user, do_login, monkeypatch
):
    """A results-mode search from another project: 404 (no oracle) and the LLM
    never runs."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)

    foreign = Project(title="Foreign P", created_by=researcher_user.id)
    session.add(foreign)
    await session.flush()
    session.add(
        ProjectMember(
            project_id=foreign.id,
            user_id=researcher_user.id,
            role_in_project=ProjectMemberRole.LEAD,
        )
    )
    fa = Article(
        project_id=foreign.id,
        title="Foreign paper",
        pmid="78",
        sections=[{"title": "Methods", "kind": "methods", "text": "nothing to see"}],
    )
    session.add(fa)
    await session.flush()
    foreign_lot = await _results_search(session, foreign, [fa])

    calls = []

    async def fake_stream(self, model, messages):
        calls.append(model)
        yield "[1] x"

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={
            "question": "Quoi ?",
            "model": "Kev-4B",
            "mode": "results",
            "search_id": str(foreign_lot.id),
        },
    )
    assert resp.status_code == 404
    assert "search_not_found" in resp.text
    assert calls == []


async def test_chat_results_blind_search_404_llm_not_called(
    client, session, researcher_user, do_login, monkeypatch
):
    """Results-mode chat on a blind search: 404 (the lot's stats and the
    results index would be an oracle on the masked answers) — the LLM never
    runs."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    project = await _project(session, project_id)
    blind = await _results_search(
        session, project, (await _articles_of(session, project))[:2], kind="blind"
    )

    calls = []

    async def fake_stream(self, model, messages):
        calls.append(model)
        yield "[1] x"

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={
            "question": "Quoi ?",
            "model": "Kev-4B",
            "mode": "results",
            "search_id": str(blind.id),
        },
    )
    assert resp.status_code == 404
    assert "search_not_found" in resp.text
    assert calls == []


async def test_chat_results_no_results_400(client, session, researcher_user, do_login):
    """A search whose lot has no prediction: 400 chat_no_results (the panel
    would not offer the mode — the endpoint stays the source of truth)."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    project = await _project(session, project_id)
    lot = await _lot_search(session, project, [a.id for a in await _articles_of(session, project)])
    resp = await client.post(
        f"/api/v1/projects/{project_id}/chat",
        json={"question": "Quoi ?", "model": "Kev-4B", "mode": "results", "search_id": str(lot.id)},
    )
    assert resp.status_code == 400
    assert "chat_no_results" in resp.text


async def test_chat_results_top30_bounded(client, session, researcher_user, do_login, monkeypatch):
    """A 40-article lot: the context carries the top 30 responses (K fixed,
    bounded backend-side), never the 40."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project_id = await _chat_project(session, researcher_user)
    project = await _project(session, project_id)
    for i in range(38):  # 2 (chat project) + 38 = 40
        session.add(
            Article(
                project_id=project.id,
                title=f"Big {i}",
                pmid=str(200 + i),
                sections=[{"title": "Methods", "kind": "methods", "text": f"method text {i}"}],
            )
        )
    await session.commit()
    lot = await _results_search(session, project, await _articles_of(session, project))
    await vectorize_project(session, project.id)  # corpus (40 articles)

    seen = {}

    async def fake_stream(self, model, messages):
        seen["ctx"] = messages[-1]["content"]
        yield "ok"

    monkeypatch.setattr(OpenAICompatibleService, "chat_stream", fake_stream)

    status, _ = await _read_sse(
        client,
        project_id,
        {
            "question": "moteur",
            "model": "Kev-4B",
            "mode": "results",
            "search_id": str(lot.id),
        },
    )
    assert status == 200
    assert seen["ctx"].count("Oui (92 %)") == 30
