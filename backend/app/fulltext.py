"""Full text outside PMC: legal open sources (open access, preprints).

Order: Europe PMC JATS full text (by PMCID, found via the PMID if needed) → open
PDFs listed by Unpaywall, arXiv, OpenAlex and Crossref (publisher versions, accepted
manuscripts, preprints), then Semantic Scholar as a last resort (rate-limited without
a key). For HAL records, the deposited main file is re-requested if nothing else
matched. Sources are keyed by identifiers (DOI/PMID), so they work for any import
source (PubMed, Europe PMC, OpenAlex, HAL, file). Articles truly paywalled with no
open copy stay without full text (abstract only); no pirate source.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import unicodedata
from itertools import pairwise
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.article_text import classify_title
from app.db.models import ArticleFile
from app.model_access import check_public_url, pinned_client

logger = logging.getLogger(__name__)

EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
OPENALEX = "https://api.openalex.org/works"
UNPAYWALL = "https://api.unpaywall.org/v2"
CROSSREF = "https://api.crossref.org/works"
S2 = "https://api.semanticscholar.org/graph/v1/paper"
_ARXIV_DOI = re.compile(r"^10\.48550/arxiv\.(.+)$", re.IGNORECASE)

MIN_CHARS = 1500  # below: landing page / paywall, not an article
MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_PDF_PAGES = 80
MAX_PDF_TRIES = 4
MAX_REDIRECTS = 5
_VERSIONS = {
    "submittedVersion": "preprint",
    "acceptedVersion": "accepted",
    "publishedVersion": "published",
}
_XREF_VERSION = {"vor": "published", "am": "accepted", "cr": "accepted", "preprint": "preprint"}
_S2_VERSION = {
    "BRONZE": "published",
    "SILVER": "published",
    "GOLD": "published",
    "HYBRID": "published",
    "GREEN": "accepted",
}
_UA = {"User-Agent": "Diggypaper/1.0 (systematic review; open-access full text)"}

_HEADING = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*\.?\s+|[IVX]+\.\s+)?"
    r"(abstract|introduction|background|materials?\s+and\s+methods?|methods?|"
    r"patients\s+and\s+methods|experimental\s+procedures|results?(?:\s+and\s+discussion)?|"
    # quantificateurs possessifs au suffixe : backtracking interdit sur les
    # espaces (ReDoS quadratic sinon — code-scanning #8, vérifié empiriquement).
    r"discussion|conclusions?|references|acknowledg\w+|bibliography)\s*+:?\s*+$",
    re.IGNORECASE,
)
_STOP = ("references", "bibliography", "acknowledg")


def text_to_sections(lines: list[str]) -> list[dict]:
    """Split a list of text lines into IMRaD sections.

    Recognises common headings (Abstract, Introduction, Methods, Results,
    Discussion, …) and splits at each one. Stops at References /
    Bibliography / Acknowledgments. Lines without a recognised heading are
    grouped under a single "Full text" section.
    """
    sections: list[dict] = []
    title, buf = "", []

    def flush() -> None:
        text = re.sub(r"\s+", " ", " ".join(buf)).strip()
        if text:
            sections.append(
                {"title": title or "Full text", "kind": classify_title(title), "text": text}
            )

    for raw in lines:
        line = raw.strip()
        m = _HEADING.match(line)
        if not m:
            buf.append(line[:-1] if line.endswith("-") else line + " ")
            continue
        flush()
        buf = []
        if m.group(1).lower().startswith(_STOP):
            return sections  # references / acknowledgments: end of the body
        title = line
    flush()
    return sections


_MARGIN_NUM = re.compile(r"^\d{1,4}$")


def _strip_margin_linenumbers(lines: list[str]) -> list[str]:
    """Retire les numéros de ligne de marge isolés (72, 73, 74…) des pré-prints,
    seulement si le document est visiblement numéroté : ≥ 10 lignes d'entiers purs
    ET ≥ 8 % des lignes ET valeurs majoritairement croissantes (+1 ou +5 au moins
    70 % du temps). Les lignes mixtes (« 72 the rats showed… ») ne sont jamais
    touchées ; dans le doute, on conserve (spec 2026-12-07-preprint-linenumbers).

    Audit K3 (2026-12-08) : parmi les entiers purs, seul celui qui prolonge la
    progression (+1/+5 depuis la dernière valeur retirée) est un numéro de marge
    — un nombre seul qui interrompt la progression (« 120 » d'un tableau) est
    conservé. Limite connue : un nombre de donnée tombant pile sur la progression
    est indissociable d'un numéro de marge."""
    hits = [bool(_MARGIN_NUM.match(line.strip())) for line in lines]
    values = [int(line.strip()) for line, hit in zip(lines, hits, strict=True) if hit]
    steps = sum(1 for a, b in pairwise(values) if b - a in (1, 5))
    if len(values) < 10 or len(values) < 0.08 * len(lines) or steps < 0.7 * (len(values) - 1):
        return lines
    drop = [False] * len(lines)
    last: int | None = None
    for i, (line, hit) in enumerate(zip(lines, hits, strict=True)):
        if not hit:
            continue
        value = int(line.strip())
        if last is not None and value - last not in (1, 5):
            continue  # nombre seul hors progression : donnée, conservée
        drop[i] = True  # numéro de marge (prolonge la progression) : retiré
        last = value
    return [line for line, gone in zip(lines, drop, strict=True) if not gone]


def _strip_page_furniture(pages: list[list[str]]) -> list[str]:
    """Retire les numéros de page en header/footer (audit K3 2026-12-08) : un
    entier pur en première ou dernière ligne d'une page n'est effacé que si le
    motif se répète sur ≥ 2 pages avec une progression +1/+5 (≥ 70 %) — et
    jamais la première ni la dernière ligne du corpus tout entier. Les pages
    d'une seule ligne et les nombres isolés en milieu de page (« 42 » d'un
    tableau, « -1 ») sont conservés : dans le doute, on conserve."""
    if len(pages) < 2:
        return [line for page in pages for line in page]

    def edge_values(take) -> list[int | None]:
        out: list[int | None] = []
        for page in pages:
            line = take(page).strip() if page else ""
            out.append(int(line) if _MARGIN_NUM.match(line) else None)
        return out

    def pattern_ok(values: list[int | None]) -> bool:
        vals = [v for v in values if v is not None]
        if len(vals) < 2:
            return False
        steps = sum(1 for a, b in pairwise(vals) if b - a in (1, 5))
        return steps >= 0.7 * (len(vals) - 1)

    headers = edge_values(lambda page: page[0])
    footers = edge_values(lambda page: page[-1])
    header_ok, footer_ok = pattern_ok(headers), pattern_ok(footers)
    flat: list[str] = []
    for i, page in enumerate(pages):
        if len(page) >= 2:
            if header_ok and headers[i] is not None and i != 0:
                page = page[1:]  # jamais en début de corpus
            if footer_ok and footers[i] is not None and i != len(pages) - 1:
                page = page[:-1]  # jamais en fin de corpus
        flat += page
    return flat


def pdf_to_sections(data) -> list[dict]:
    """PDF text (bytes or an open PdfReader) → [{title, kind, text}] split at the
    usual headings (IMRaD); header/footer page numbers and margin line numbers of
    preprints are stripped (_strip_page_furniture per page, then
    _strip_margin_linenumbers — specs 2026-12-07 + audit K3 2026-12-08)."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data)) if isinstance(data, bytes) else data
    pages: list[list[str]] = []
    for page in reader.pages[:MAX_PDF_PAGES]:
        # NUL is forbidden in Postgres JSONB ("unsupported Unicode escape sequence")
        pages.append((page.extract_text() or "").replace("\x00", "").splitlines())
    return text_to_sections(_strip_margin_linenumbers(_strip_page_furniture(pages)))


def pdf_sections_and_pages(data: bytes) -> tuple[list[dict], int]:
    """(sections, page count) from ONE PdfReader: the page tree is parsed once, not
    twice. The count (spec 2026-11-06-ux-refonte-v4 R2: OCR estimate) is capped at
    MAX_PDF_PAGES, the number of pages the OCR actually processes."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    return pdf_to_sections(reader), min(len(reader.pages), MAX_PDF_PAGES)


async def _get_json(http: httpx.AsyncClient, url: str, params: dict | None = None) -> dict | None:
    try:
        resp = await http.get(url, params=params, headers=_UA)
        return resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


async def _epmc_xml(pmcid: str, http: httpx.AsyncClient) -> list[dict]:
    from app.pubmed import _MAX_XML_BYTES, _extract_sections

    try:
        resp = await http.get(f"{EPMC}/{pmcid}/fullTextXML", headers=_UA)
        if resp.status_code != 200 or len(resp.content) > _MAX_XML_BYTES:
            return []
        return _extract_sections(resp.text)
    except Exception:  # noqa: BLE001 - network or malformed XML: next source
        return []


async def _epmc_ids(
    pmid: str | None, http: httpx.AsyncClient, doi: str | None = None
) -> tuple[str | None, str | None, str | None]:
    """(pmcid, doi, pmid) known to Europe PMC for this PMID (or, without PMID, this DOI)."""
    if pmid:
        query = f"EXT_ID:{pmid} AND SRC:MED"
    elif doi and '"' not in doi:
        query = f'DOI:"{doi}"'
    else:
        return None, None, None
    data = await _get_json(
        http, f"{EPMC}/search", {"query": query, "format": "json", "resultType": "lite"}
    )
    rows = ((data or {}).get("resultList") or {}).get("result") or []
    row = next((r for r in rows if r.get("pmcid")), rows[0] if rows else {})
    return row.get("pmcid"), row.get("doi"), row.get("pmid")


def _arxiv_pdf(doi: str | None) -> str | None:
    """Direct arXiv PDF URL if this DOI is an arXiv DOI (``10.48550/arXiv.{id}``)."""
    if not doi:
        return None
    m = _ARXIV_DOI.match(doi)
    return f"https://arxiv.org/pdf/{m.group(1)}" if m else None


async def _crossref_pdfs(doi: str, email: str, http: httpx.AsyncClient) -> list[tuple[str, str]]:
    """The publisher's official PDF links (Crossref ``link``), version mapped."""
    data = await _get_json(http, f"{CROSSREF}/{quote(doi, safe='/')}", {"mailto": email})
    out: list[tuple[str, str]] = []
    for link in ((data or {}).get("message") or {}).get("link") or []:
        if link.get("content-type") == "application/pdf" and link.get("URL"):
            out.append((link["URL"], _XREF_VERSION.get(link.get("content-version"), "")))
    return out


async def _s2_pdf(doi: str, http: httpx.AsyncClient) -> list[tuple[str, str]]:
    """Semantic Scholar's open-access PDF. Degrades gracefully: no key → rate-limited (429 → [])."""
    data = await _get_json(http, f"{S2}/DOI:{quote(doi, safe='/')}", {"fields": "openAccessPdf"})
    oa = (data or {}).get("openAccessPdf") or {}
    if not oa.get("url"):
        return []
    return [(oa["url"], _S2_VERSION.get(oa.get("status"), ""))]


async def _pdf_candidates(
    pmid: str | None, doi: str | None, email: str, http: httpx.AsyncClient
) -> list[tuple[str, str]]:
    """[(PDF url, version)]: Unpaywall, arXiv, OpenAlex, Crossref, then Semantic Scholar as a
    last resort (rate-limited without a key: only asked when the others found nothing),
    final versions first."""
    found: list[tuple[str, str]] = []
    if doi:
        up = await _get_json(http, f"{UNPAYWALL}/{quote(doi, safe='/')}", {"email": email})
        for loc in (up or {}).get("oa_locations") or []:
            if loc.get("url_for_pdf"):
                found.append((loc["url_for_pdf"], _VERSIONS.get(loc.get("version"), "")))
        ax = _arxiv_pdf(doi)
        if ax:
            found.append((ax, "preprint"))
    ref = f"doi:{quote(doi, safe='/')}" if doi else (f"pmid:{pmid}" if pmid else None)
    if ref:
        oa = await _get_json(
            http, f"{OPENALEX}/{ref}", {"mailto": email, "select": "locations,best_oa_location"}
        )
        for loc in (oa or {}).get("locations") or []:
            if loc.get("pdf_url"):
                found.append((loc["pdf_url"], _VERSIONS.get(loc.get("version"), "")))
    if doi:
        found += await _crossref_pdfs(doi, email, http)
    if doi and not found:  # last resort: do not hammer a rate-limited endpoint per article
        found += await _s2_pdf(doi, http)
    seen: set[str] = set()
    unique = []
    for u, v in found:
        if u not in seen:
            seen.add(u)
            unique.append((u, v))
    rank = {"published": 0, "accepted": 1, "": 2, "preprint": 3}
    return sorted(unique, key=lambda uv: rank[uv[1]])


async def _download_pdf(url: str, http: httpx.AsyncClient) -> bytes | None:
    """Open PDF; redirects are followed by hand, each hop must stay public
    (a URL provided by Unpaywall/OpenAlex must not lead to the internal network).

    Each hop is connected through a transport pinned to the IP that
    ``check_public_url`` validated, so a DNS rebind between the check and the
    connect cannot reach the internal network (same hardening as the model
    calls — ``app.model_access.pinned_client``).
    """
    try:
        for _ in range(MAX_REDIRECTS + 1):
            try:
                pinned_ip = await asyncio.to_thread(check_public_url, url)
            except ValueError:
                return None
            client = pinned_client(http.timeout, pinned_ip) if pinned_ip is not None else http
            owned = client is not http
            try:
                async with client.stream("GET", url, headers=_UA) as resp:
                    if resp.is_redirect and resp.headers.get("location"):
                        url = str(resp.url.join(resp.headers["location"]))
                        continue
                    if resp.status_code != 200:
                        return None
                    chunks, size = [], 0
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_PDF_BYTES:
                            return None
                        chunks.append(chunk)
                data = b"".join(chunks)
                return data if data.startswith(b"%PDF") else None
            finally:
                if owned:
                    await client.aclose()
        return None
    except httpx.HTTPError:
        return None


async def store_pdf(session: AsyncSession, article_id, data: bytes) -> None:
    """Keeps the article's PDF (single one; replaces the old one). No commit."""
    await session.execute(delete(ArticleFile).where(ArticleFile.article_id == article_id))
    session.add(ArticleFile(article_id=article_id, data=data))


def pmc_not_archived(sections: list[dict]) -> bool:
    """The "body" returned by PMC is just the notice of a non-archivable preprint."""
    return not long_enough(sections) and any(
        "do not permit archiving in pmc" in (s.get("text") or "").lower() for s in sections
    )


def long_enough(sections: list[dict]) -> bool:
    return sum(len(s["text"]) for s in sections) >= MIN_CHARS


_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "are", "not", "into", "using",
    "between", "during", "after", "before", "among", "its", "via", "les", "des", "une",
    "dans", "pour", "sur", "par", "avec", "der", "die", "das", "und", "von", "mit", "los",
    "las", "del", "con", "por", "una",
}  # fmt: skip
HEAD_CHARS = 6000  # about the first two pages: title, authors, abstract
TITLE_COVERAGE = 0.8


def _words(text: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.findall(r"[a-z0-9]+", plain)


def doi_in(text: str, doi: str | None) -> bool:
    """Does this DOI appear EXACTLY in the text (not as a prefix of another DOI)? Tolerates a
    line break between two characters of the DOI."""
    if not doi:
        return False
    pattern = r"\s?".join(re.escape(c) for c in doi.strip().lower())
    return re.search(pattern + r"(?![0-9a-z_\-]|\.[0-9a-z])", text.lower()) is not None


def pdf_matches_article(title: str | None, doi: str | None, sections: list[dict]) -> bool | None:
    """Is the extracted text really that of this article? True / False / None (unverifiable).

    The significant words of the title must appear (≥ 80%) at the top of the document;
    failing that, the article's DOI at the top of the document suffices (symbol titles,
    Greek, badly extracted…).
    """
    head = " ".join(s["text"] for s in sections)[:HEAD_CHARS]
    wanted = {w for w in _words(title or "") if len(w) >= 3 and w not in _STOPWORDS}
    if len(wanted) < 3:
        return None  # title missing or too short to decide
    if len(wanted & set(_words(head))) / len(wanted) >= TITLE_COVERAGE:
        return True
    return doi_in(head, doi)


def match_scores(sections: list[dict], candidates: list[tuple]) -> list[tuple[float, object]]:
    """Candidate articles (id, title, doi) ranked by similarity to this PDF, best first.

    2.0 = the article's DOI is at the top of the document; otherwise, fraction of
    title words found."""
    head = " ".join(s["text"] for s in sections)[:HEAD_CHARS]
    words = set(_words(head))
    scored = []
    for art_id, title, doi in candidates:
        if doi_in(head, doi):
            scored.append((2.0, art_id))  # the DOI beats a simple title
            continue
        wanted = {w for w in _words(title or "") if len(w) >= 3 and w not in _STOPWORDS}
        if len(wanted) >= 3:
            scored.append((len(wanted & words) / len(wanted), art_id))
    return sorted(scored, key=lambda t: -t[0])


def safe_fulltext_url(url: str | None) -> str | None:
    """Only http(s) links are stored: any other scheme (e.g. javascript:) would be
    a stored-XSS vector in the article link rendered by the frontend."""
    return url if url and url.startswith(("http://", "https://")) else None


async def _apply_fulltext(
    session: AsyncSession,
    art,
    sections: list[dict],
    source: str | None,
    url: str | None,
    pdf: bytes | None,
) -> None:
    """Replaces the source atomically (text, PDF, methods); the commit stays with the caller."""
    # Batch processing intercepts an error and commits the rest: this savepoint prevents keeping a
    # half-replaced source (text from one source, PDF or methods from another).
    async with session.begin_nested():
        if pdf is not None:
            await store_pdf(session, art.id, pdf)
        else:  # JATS: the old PDF no longer matches the adopted text
            await session.execute(delete(ArticleFile).where(ArticleFile.article_id == art.id))
        art.sections, art.fulltext_source, art.fulltext_url = (
            sections,
            source,
            safe_fulltext_url(url),
        )
        art.fulltext_note = None
        # No methods inherited from the old source: this text's, or none.
        art.methods_text = " ".join(s["text"] for s in sections if s["kind"] == "methods") or None
        await session.flush()


async def apply_uploaded_pdf(session, art, sections: list[dict], data: bytes) -> None:
    """Adopts this PDF as the article's full text (manual upload). No commit."""
    await _apply_fulltext(session, art, sections, "pdf:upload", None, data)


async def find_open_fulltext(
    pmid: str | None,
    pmcid: str | None,
    doi: str | None,
    email: str,
    http: httpx.AsyncClient,
    title: str | None = None,
) -> tuple[list[dict], str | None, str | None, bytes | None]:
    """Full text via open sources → (sections, source, url, pdf) or 4 × empty."""
    (epmc_pmcid, epmc_doi, _pmid) = (
        await _epmc_ids(pmid, http, doi) if not (pmcid and doi) else (None, None, None)
    )
    pmcid, doi = pmcid or epmc_pmcid, doi or epmc_doi
    if pmcid:
        sections = await _epmc_xml(pmcid, http)
        if long_enough(sections):
            return sections, "europepmc", f"https://europepmc.org/article/PMC/{pmcid}", None
    for url, version in (await _pdf_candidates(pmid, doi, email, http))[:MAX_PDF_TRIES]:
        data = await _download_pdf(url, http)
        if data is None:
            continue
        try:
            sections = pdf_to_sections(data)
        except Exception:  # noqa: BLE001 - unreadable/encrypted PDF: next candidate
            logger.info("pdf unreadable for pmid %s", pmid)
            continue
        if not long_enough(sections):
            continue
        if pdf_matches_article(title, doi, sections) is False:
            logger.info("pdf from %s is not pmid %s: skipped", urlsplit(url).hostname, pmid)
            continue  # PDF from another article (wrong resource, cover page…)
        return sections, (f"pdf:{version}" if version else "pdf"), url, data
    return [], None, None, None


async def refresh_article_metadata(session: AsyncSession, art, http: httpx.AsyncClient) -> None:
    """Re-reads the PubMed record (PMCID/DOI/title/abstract/biblio may have
    changed: published preprint)."""
    from app.pubmed import fetch_metadata
    from app.settings.service import get_setting
    from app.tasks import _biblio

    if not art.pmid:
        return
    metas = await fetch_metadata([art.pmid], await get_setting(session, "ncbi_api_key"), http)
    meta = next((m for m in metas if m.get("pmid") == art.pmid), None)
    if meta is None:
        return
    for field in ("pmcid", "doi", "title", "abstract"):
        if meta.get(field):
            setattr(art, field, meta[field])
    for key, value in _biblio(meta).items():
        if value is not None:
            setattr(art, key, value)


async def _hal_retry(art, http: httpx.AsyncClient) -> tuple[list[dict], str | None, bytes | None]:
    """Last resort for HAL articles: re-request the deposited main file.

    The file may have been uploaded to HAL after the import (theses are updated), or
    the import download may have failed transiently. Returns ``(sections, url, pdf)``
    or 3 × empty.
    """
    from app.hal import HalAdapter  # lazy: breaks the fulltext <-> hal import cycle

    adapter = HalAdapter(http)
    metas = await adapter.fetch_metadata([art.native_id])
    url = next((m.get("fulltext_id") for m in metas if m.get("native_id") == art.native_id), None)
    if not url:
        return [], None, None
    data = await _download_pdf(url, http)
    if data is None:
        return [], None, None
    try:
        sections = pdf_to_sections(data)
    except Exception:  # noqa: BLE001 - unreadable/encrypted PDF: give up on this record
        logger.info("hal pdf unreadable for %s", art.native_id)
        return [], None, None
    if not long_enough(sections):
        return [], None, None
    if art.title and pdf_matches_article(art.title, art.doi, sections) is False:
        return [], None, None  # the deposited file is another document
    return sections, url, data


async def complete_article(
    session: AsyncSession, art, email: str, http: httpx.AsyncClient
) -> str | None:
    """Seeks this article's full text; found source, or None (nothing is modified).

    A manually uploaded text (``pdf:upload``) is never overwritten by an automatic search.
    """
    if art.fulltext_source in ("pdf:upload", "upload", "ocr") and long_enough(art.sections or []):
        return None
    # Link identifiers on the row (Europe PMC's resolution): a PMID-only article
    # gains its PMCID/DOI, a DOI-only one its PMID — cross-source re-imports then
    # dedupe on the row, and find_open_fulltext is called with the resolved ids
    # (its own Europe PMC lookup is skipped).
    pmcid, doi, pmid = art.pmcid, art.doi, art.pmid
    if not (pmcid and doi) and (pmid or doi):
        epmc_pmcid, epmc_doi, epmc_pmid = await _epmc_ids(pmid, http, doi)
        pmcid, doi, pmid = pmcid or epmc_pmcid, doi or epmc_doi, pmid or epmc_pmid
        for col, val in (("pmcid", pmcid), ("doi", doi), ("pmid", pmid)):
            if val and not getattr(art, col):
                setattr(art, col, val)
    sections, source, url, pdf = await find_open_fulltext(pmid, pmcid, doi, email, http, art.title)
    if not sections and art.source == "hal" and art.native_id:
        sections, url, pdf = await _hal_retry(art, http)
        source = "hal" if sections else None
    if not sections:
        return None
    await _apply_fulltext(session, art, sections, source, url, pdf)
    return source
