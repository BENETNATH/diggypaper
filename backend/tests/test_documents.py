"""Tests for POST /api/v1/projects/{project_id}/documents (batch upload)."""

import uuid

import pytest
from sqlalchemy import func, select

from app.db.models import Article, ArticleFile, Project, ProjectMember, ProjectMemberRole

BODY = "lorem ipsum dolor sit amet " * 200  # ~5000 chars


async def _make_project(session, project, researcher_user):
    """Commit project, then add researcher as LEAD."""
    session.add(project)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=project.id,
            user_id=researcher_user.id,
            role_in_project=ProjectMemberRole.LEAD,
        )
    )
    await session.commit()


# ============================================================================
# txt upload
# ============================================================================


@pytest.mark.asyncio
async def test_upload_txt_imrad(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    txt = (
        b"Abstract\nshort abstract.\n"
        b"Introduction\nwe did this.\n"
        b"Materials and Methods\nmice were housed.\n"
        b"Results\nthey ran.\n"
        b"References\n[1] x."
    )
    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "my_paper.txt"},
        content=txt,
        headers={"content-type": "text/plain"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["title"] == "my_paper"
    assert data["has_fulltext"] is True
    assert data["fulltext_source"] == "upload"
    assert data["duplicate"] is False


@pytest.mark.asyncio
async def test_upload_txt_no_headings(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    txt = (BODY + "\n").encode()
    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "plain.txt"},
        content=txt,
        headers={"content-type": "text/plain"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["title"] == "plain"
    assert data["has_fulltext"] is True
    assert data["methods_text"] is not None
    assert len(data["methods_text"]) > 100


@pytest.mark.asyncio
async def test_upload_pdf_creates_article(client, session, researcher_user, do_login):
    from tests.test_fulltext import make_pdf

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    pdf = make_pdf(["Methods"] + [BODY[i : i + 80] for i in range(0, 2400, 80)])
    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "paper.pdf"},
        content=pdf,
        headers={"content-type": "application/pdf"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["title"] == "paper"
    assert data["has_fulltext"] is True
    assert data["fulltext_source"] == "upload"
    # spec 2026-11-06-ux-refonte-v4 R2: page count (OCR estimate) on every PDF
    assert data["page_count"] == 1


# ============================================================================
# Déduplication
# ============================================================================


@pytest.mark.asyncio
async def test_upload_duplicate_returns_existing(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    txt = (BODY + "\n").encode()
    url = f"/api/v1/projects/{project.id}/documents"
    r1 = await client.post(
        url, params={"filename": "a.txt"}, content=txt, headers={"content-type": "text/plain"}
    )
    assert r1.status_code == 200
    first_id = r1.json()["id"]

    r2 = await client.post(
        url, params={"filename": "b.txt"}, content=txt, headers={"content-type": "text/plain"}
    )
    assert r2.status_code == 200
    data = r2.json()
    assert data["duplicate"] is True
    assert data["id"] == first_id


@pytest.mark.asyncio
async def test_same_content_different_projects(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    p1 = Project(title="P1", created_by=researcher_user.id)
    await _make_project(session, p1, researcher_user)
    p2 = Project(title="P2", created_by=researcher_user.id)
    session.add(p2)
    await session.commit()
    session.add(
        ProjectMember(
            project_id=p2.id, user_id=researcher_user.id, role_in_project=ProjectMemberRole.LEAD
        )
    )
    await session.commit()

    txt = (BODY + "\n").encode()
    r1 = await client.post(
        f"/api/v1/projects/{p1.id}/documents",
        params={"filename": "a.txt"},
        content=txt,
        headers={"content-type": "text/plain"},
    )
    r2 = await client.post(
        f"/api/v1/projects/{p2.id}/documents",
        params={"filename": "a.txt"},
        content=txt,
        headers={"content-type": "text/plain"},
    )
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["id"] != r2.json()["id"]


# ============================================================================
# Validation erreurs
# ============================================================================


@pytest.mark.asyncio
async def test_upload_wrong_extension_422(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    # .txt content sent as .pdf
    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "fake.pdf"},
        content=b"hello world",
        headers={"content-type": "application/pdf"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_upload_pdf_no_magic_422(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "bad.pdf"},
        content=b"not a pdf at all",
        headers={"content-type": "application/pdf"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_upload_oversized_422(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    big = b"x" * (25 * 1024 * 1024 + 1)
    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "big.txt"},
        content=big,
        headers={"content-type": "text/plain"},
    )
    assert resp.status_code == 422


# ============================================================================
# ArticleFile persisté
# ============================================================================


@pytest.mark.asyncio
async def test_upload_stores_article_file(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    txt = (BODY + "\n").encode()
    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "stored.txt"},
        content=txt,
        headers={"content-type": "text/plain"},
    )
    assert resp.status_code == 200
    art_id = uuid.UUID(resp.json()["id"])

    af = (
        await session.execute(select(ArticleFile).where(ArticleFile.article_id == art_id))
    ).scalar_one()
    assert af.data == txt


# ============================================================================
# PDF scanné (pas de texte)
# ============================================================================


@pytest.mark.asyncio
async def test_upload_scanned_pdf_creates_no_text_layer(client, session, researcher_user, do_login):
    from unittest.mock import patch

    from tests.test_fulltext import make_pdf

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    pdf = make_pdf([""])  # PDF with minimal content → simulates scanned
    with patch("app.fulltext.pdf_to_sections", return_value=[]):
        resp = await client.post(
            f"/api/v1/projects/{project.id}/documents",
            params={"filename": "scan.pdf"},
            content=pdf,
            headers={"content-type": "application/pdf"},
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["has_fulltext"] is False
    assert data["fulltext_note"] == "no_text_layer"
    assert data.get("needs_ocr") is True
    # spec 2026-11-06-ux-refonte-v4 R2: page count for the OCR confirmation panel
    assert data["page_count"] == 1


@pytest.mark.asyncio
async def test_scanned_pdf_dup_needs_ocr(client, session, researcher_user, do_login):
    """A re-uploaded scanned PDF (duplicate) must still offer its OCR run: needs_ocr is True.

    Regression: the duplicate response once omitted needs_ocr, so the OCR button/panel never
    appeared after a re-upload of a textless PDF (the user saw nothing after 100 %).
    """
    from unittest.mock import patch

    from tests.test_fulltext import make_pdf

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    pdf = make_pdf([""])
    data = None
    for _ in range(2):
        with patch("app.fulltext.pdf_to_sections", return_value=[]):
            resp = await client.post(
                f"/api/v1/projects/{project.id}/documents",
                params={"filename": "scan.pdf"},
                content=pdf,
                headers={"content-type": "application/pdf"},
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
    assert data is not None
    assert data["duplicate"] is True
    assert data["fulltext_note"] == "no_text_layer"
    assert data.get("needs_ocr") is True, "a re-uploaded scanned PDF must still offer OCR"


# ============================================================================
# Auth
# ============================================================================


@pytest.mark.asyncio
async def test_upload_requires_project_member(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    # Project created by the user, but NO ProjectMember row → 403
    project = Project(title="P", created_by=researcher_user.id)
    session.add(project)
    await session.commit()

    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "a.txt"},
        content=b"hello",
        headers={"content-type": "text/plain"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_upload_requires_lead_or_admin(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    session.add(project)
    await session.commit()
    # Member as ANNOTATOR (not lead)
    session.add(
        ProjectMember(
            project_id=project.id,
            user_id=researcher_user.id,
            role_in_project=ProjectMemberRole.ANNOTATOR,
        )
    )
    await session.commit()

    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "a.txt"},
        content=b"hello",
        headers={"content-type": "text/plain"},
    )
    assert resp.status_code == 403


# ============================================================================
# OCR
# ============================================================================


@pytest.mark.asyncio
async def test_ocr_scanned_article_success(client, session, researcher_user, do_login):
    """OCR on a scanned article (no_text_layer) → sections filled."""
    from unittest.mock import patch

    from app.fulltext import text_to_sections

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    from tests.test_fulltext import make_pdf

    pdf = make_pdf([""])
    with patch("app.fulltext.pdf_to_sections", return_value=[]):
        r1 = await client.post(
            f"/api/v1/projects/{project.id}/documents",
            params={"filename": "scan.pdf"},
            content=pdf,
            headers={"content-type": "application/pdf"},
        )
    assert r1.status_code == 200
    art_id = r1.json()["id"]
    assert r1.json()["needs_ocr"] is True

    # Now run OCR on it (mock ocr_pdf to return valid sections)
    fake_lines = [
        "Abstract",
        "A short abstract.",
        "Introduction",
        "We did this.",
        "Results",
        "They ran.",
    ]
    fake_sections = text_to_sections(fake_lines)
    with patch("app.api.v1.documents.ocr_pdf", return_value=fake_sections):
        resp = await client.post(f"/api/v1/projects/{project.id}/articles/{art_id}/ocr")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["has_fulltext"] is True
    assert data["fulltext_source"] == "ocr"


@pytest.mark.asyncio
async def test_ocr_on_article_with_text_409(client, session, researcher_user, do_login):
    """OCR on an article that already has text → 409."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    txt = b"Introduction\nsome text.\nResults\nmore text.\n"
    r1 = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "a.txt"},
        content=txt,
        headers={"content-type": "text/plain"},
    )
    assert r1.status_code == 200
    art_id = r1.json()["id"]

    resp = await client.post(f"/api/v1/projects/{project.id}/articles/{art_id}/ocr")
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_ocr_without_file_409(client, session, researcher_user, do_login):
    """OCR on an article with no ArticleFile → 409."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    art = Article(
        project_id=project.id,
        origin="upload",
        origin_ref="fakehash",
        title="NoFile",
        sections=None,
        fulltext_note="no_text_layer",
    )
    session.add(art)
    await session.commit()

    resp = await client.post(f"/api/v1/projects/{project.id}/articles/{art.id}/ocr")
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_ocr_empty_result_422(client, session, researcher_user, do_login):
    """OCR returns too little text → 422 ocr_empty."""
    from unittest.mock import patch

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    from tests.test_fulltext import make_pdf

    pdf = make_pdf([""])
    with patch("app.fulltext.pdf_to_sections", return_value=[]):
        r1 = await client.post(
            f"/api/v1/projects/{project.id}/documents",
            params={"filename": "scan.pdf"},
            content=pdf,
            headers={"content-type": "application/pdf"},
        )
    art_id = r1.json()["id"]

    with patch("app.api.v1.documents.ocr_pdf", return_value=[]):
        resp = await client.post(f"/api/v1/projects/{project.id}/articles/{art_id}/ocr")
    assert resp.status_code == 422
    assert "ocr_empty" in resp.json()["detail"]


def test_ocr_raster_scale_bounds_pixel_memory():
    """Audit run-2 (needs_validation lead): the OCR rasterization scale must bound
    the TOTAL pixel memory, not only one dimension — a near-square page >= 4800 pt
    used to saturate the 20000 px per-dimension cap (20000x20000 px = 1.2 GB pixmap
    in the shared API process)."""
    from app.api.v1.documents import MAX_OCR_PIXELS, _raster_scale

    # a normal A4 page at 300 dpi is untouched
    assert _raster_scale(595, 842) == pytest.approx(300 / 72)
    # a huge near-square page is downsampled to the pixel budget, not 20000x20000
    s = _raster_scale(10000, 10000)
    raster = 10000 * s
    assert raster * raster <= MAX_OCR_PIXELS
    assert raster * raster < 20000 * 20000  # strictly below the old worst case
    # an elongated page still respects the per-dimension cap and the budget
    s = _raster_scale(20000, 5)
    assert 20000 * s <= MAX_OCR_PIXELS**0.5 * 1.01


@pytest.mark.asyncio
async def test_import_articles_share_their_job_ref(client, session, researcher_user, do_login):
    """Regression (staging crash, migration 0035): for import origins the
    ``origin_ref`` is the import job id, SHARED by every article of the job —
    the unique constraint must only bind uploads, never imports."""
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    job_id = "11111111-1111-4111-8111-111111111111"
    session.add_all(
        [
            Article(
                project_id=project.id,
                origin="pubmed",
                origin_ref=job_id,
                title="A1",
                pmid="111",
            ),
            Article(
                project_id=project.id,
                origin="pubmed",
                origin_ref=job_id,
                title="A2",
                pmid="222",
            ),
        ]
    )
    # no IntegrityError: two articles of the same import job are legitimate
    await session.commit()


@pytest.mark.asyncio
async def test_upload_dedup_unique_per_project(client, session, researcher_user, do_login):
    """Same file uploaded twice (same sha) in one project → one article: the
    (project_id, origin, origin_ref) uniqueness must hold for uploads."""
    from sqlalchemy.exc import IntegrityError

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    session.add(
        Article(
            project_id=project.id,
            origin="upload",
            origin_ref="sha-1",
            title="U1",
        )
    )
    await session.commit()
    session.add(
        Article(
            project_id=project.id,
            origin="upload",
            origin_ref="sha-1",
            title="U2",
        )
    )
    with pytest.raises(IntegrityError):
        await session.commit()


# ============================================================================
# GET /projects/{id}/articles/{article_id}/pdf  (P-3: stored-PDF link)
# ============================================================================


@pytest.mark.asyncio
async def test_pdf_download_returns_stored_file(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)
    art = Article(
        project_id=project.id, title="Mice", authors=["Hussain A", "Zee B"], pub_year=2026
    )
    session.add(art)
    await session.flush()
    session.add(ArticleFile(article_id=art.id, data=b"%PDF-1.4 body"))
    await session.commit()

    r = await client.get(f"/api/v1/projects/{project.id}/articles/{art.id}/pdf")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    # inline + the readable shared name (spec P-1/P-3)
    assert r.headers["content-disposition"] == 'inline; filename="hussain et al. 2026 Mice.pdf"'
    assert r.content == b"%PDF-1.4 body"


@pytest.mark.asyncio
async def test_pdf_download_unicode_filename_is_rfc5987(client, session, researcher_user, do_login):
    # Non-ASCII name (ellipsis + μ): a raw latin-1 filename= header crashes the
    # response — must come back percent-encoded (regression: staging 500).
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)
    art = Article(
        project_id=project.id,
        title="Effet du μ-récepteur sur la nociception aiguë chez la souris…",
        authors=["Hussain A"],
        pub_year=2026,
    )
    session.add(art)
    await session.flush()
    session.add(ArticleFile(article_id=art.id, data=b"%PDF-1.4 body"))
    await session.commit()

    r = await client.get(f"/api/v1/projects/{project.id}/articles/{art.id}/pdf")
    assert r.status_code == 200
    disp = r.headers["content-disposition"]
    assert "filename*=UTF-8''" in disp
    assert 'filename="' in disp  # ASCII fallback présent
    assert r.content == b"%PDF-1.4 body"


@pytest.mark.asyncio
async def test_pdf_download_404_without_file(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)
    art = Article(project_id=project.id, title="No file")
    session.add(art)
    await session.commit()
    r = await client.get(f"/api/v1/projects/{project.id}/articles/{art.id}/pdf")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_pdf_download_404_unknown_article(client, session, researcher_user, do_login):
    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)
    r = await client.get(f"/api/v1/projects/{project.id}/articles/{uuid.uuid4()}/pdf")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_pdf_download_requires_membership(client, session, do_login, researcher_user):
    from app.db.models import UserRole
    from tests.conftest import _make_user

    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)
    art = Article(project_id=project.id, title="X")
    session.add(art)
    await session.flush()
    session.add(ArticleFile(article_id=art.id, data=b"%PDF"))
    await session.commit()
    await _make_user(session, "out@lab.fr", UserRole.RESEARCHER, "out-pass-123")
    await do_login("out@lab.fr", "out-pass-123", consent=True)
    r = await client.get(f"/api/v1/projects/{project.id}/articles/{art.id}/pdf")
    assert r.status_code == 403


# ============================================================================
# Rattachement automatique (régression 2026-12-02) : un document déposé qui est
# le texte intégral d'un article existant « résumé seul » est rattaché à cet
# article — plus jamais un doublon « article abstract + PDF avec le titre ».
# ============================================================================


@pytest.mark.asyncio
async def test_upload_pdf_matches_existing_abstract_only_article(
    client, session, researcher_user, do_login
):
    from tests.test_fulltext import make_pdf

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    art = Article(
        project_id=project.id,
        pmid="111",
        title="Machine learning in mice behavior",
        doi="10.1/abc",
        abstract="short abstract",
        sections=None,
        fulltext_source=None,
    )
    session.add(art)
    await session.commit()

    pdf = make_pdf(
        ["Machine learning in mice behavior", "Abstract"]
        + [BODY[i : i + 80] for i in range(0, 2400, 80)]
    )
    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "scan823.pdf"},
        content=pdf,
        headers={"content-type": "application/pdf"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    # attached to the EXISTING article, no new one
    assert data["matched"] is True
    assert data["id"] == str(art.id)
    assert data["title"] == "Machine learning in mice behavior"
    assert data["has_fulltext"] is True
    assert data["fulltext_source"] == "pdf:upload"
    count = (
        await session.execute(
            select(func.count()).select_from(Article).where(Article.project_id == project.id)
        )
    ).scalar_one()
    assert count == 1


@pytest.mark.asyncio
async def test_upload_pdf_no_match_still_creates_article(
    client, session, researcher_user, do_login
):
    """No existing article in the project: the historical behaviour (create) stays."""
    from tests.test_fulltext import make_pdf

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    pdf = make_pdf(["Methods"] + [BODY[i : i + 80] for i in range(0, 2400, 80)])
    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "paper.pdf"},
        content=pdf,
        headers={"content-type": "application/pdf"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data.get("matched") is False
    assert data["title"] == "paper"  # new standalone article, as before


@pytest.mark.asyncio
async def test_upload_pdf_article_with_fulltext_never_replaced(
    client, session, researcher_user, do_login
):
    """A matching article that ALREADY has a full text is left alone: the upload
    creates its own article instead of silently replacing the existing source."""
    from tests.test_fulltext import make_pdf

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    art = Article(
        project_id=project.id,
        title="Machine learning in mice behavior",
        doi="10.1/abc",
        abstract="short abstract",
        sections=[{"title": "m", "kind": "methods", "text": BODY}],
        fulltext_source="europepmc",
    )
    session.add(art)
    await session.commit()

    pdf = make_pdf(
        ["Machine learning in mice behavior", "Abstract"]
        + [BODY[i : i + 80] for i in range(0, 2400, 80)]
    )
    resp = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "other.pdf"},
        content=pdf,
        headers={"content-type": "application/pdf"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["id"] != str(art.id)  # the existing article is untouched
    assert data.get("matched") is False
    await session.refresh(art)
    assert art.fulltext_source == "europepmc"


@pytest.mark.asyncio
async def test_upload_pdf_matched_twice_does_not_duplicate(
    client, session, researcher_user, do_login
):
    """B2 : re-upload du PDF déjà rattaché à un article existant → pas de
    doublon. Le premier upload a posé fulltext_source, le candidat n'est plus
    éligible au match : c'est le sha du PDF stocké sur l'article rattaché qui
    doit identifier le re-upload."""
    from tests.test_fulltext import make_pdf

    await do_login("researcher@lab.fr", "researcher-pass-123", consent=True)
    project = Project(title="P", created_by=researcher_user.id)
    await _make_project(session, project, researcher_user)

    art = Article(
        project_id=project.id,
        title="Machine learning in mice behavior",
        doi="10.1/abc",
        abstract="short abstract",
        sections=None,
        fulltext_source=None,
    )
    session.add(art)
    await session.commit()

    pdf = make_pdf(
        ["Machine learning in mice behavior", "Abstract"]
        + [BODY[i : i + 80] for i in range(0, 2400, 80)]
    )
    r1 = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "scan823.pdf"},
        content=pdf,
        headers={"content-type": "application/pdf"},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["matched"] is True
    assert r1.json()["id"] == str(art.id)

    r2 = await client.post(
        f"/api/v1/projects/{project.id}/documents",
        params={"filename": "scan823.pdf"},
        content=pdf,
        headers={"content-type": "application/pdf"},
    )
    assert r2.status_code == 200, r2.text
    data2 = r2.json()
    # le fichier est déjà rattaché → doublon signalé, aucun nouvel article
    assert data2["id"] == str(art.id)
    assert data2["duplicate"] is True
    count = (
        await session.execute(
            select(func.count()).select_from(Article).where(Article.project_id == project.id)
        )
    ).scalar_one()
    assert count == 1
