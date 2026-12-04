"""NCBI E-utilities client tests (app/pubmed) — 100% offline (httpx.MockTransport)."""

import xml.etree.ElementTree as ET

import httpx
import pytest

from app.pubmed import NCBIError, fetch_metadata, fetch_methods, fetch_pmids, search_volume


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """No real sleep in tests (NCBI throttle 3/10 req/s)."""

    async def _noop(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.pubmed._sleep", _noop)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def esearch_params(request: httpx.Request) -> dict:
    """esearch is POST: the params ride in the form body (the URL carries none)."""
    return dict(httpx.QueryParams(request.content))


# --- search_volume ---


async def test_search_volume_returns_count():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/entrez/eutils/esearch.fcgi"
        params = esearch_params(request)
        assert params["db"] == "pubmed"
        assert params["term"] == "cancer AND mice"
        assert params["retmax"] == "0"
        return httpx.Response(200, json={"esearchresult": {"count": "42"}})

    async with _client(handler) as http:
        count = await search_volume("cancer AND mice", None, http)
    assert count == 42


async def test_search_volume_sends_api_key():
    def handler(request: httpx.Request) -> httpx.Response:
        assert esearch_params(request)["api_key"] == "my-key"
        return httpx.Response(200, json={"esearchresult": {"count": "7"}})

    async with _client(handler) as http:
        count = await search_volume("cancer", "my-key", http)
    assert count == 7


async def test_esearch_is_post_with_term_in_body():
    """esearch goes over POST: the NCBI front bounds the GET URL (~4 096 chars → 414)."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert esearch_params(request)["term"] == "cancer AND mice"
        return httpx.Response(200, json={"esearchresult": {"count": "42"}})

    async with _client(handler) as http:
        assert await search_volume("cancer AND mice", None, http) == 42


async def test_esearch_accepts_a_20k_term():
    """A 20 000-char term travels complete in the POST body (no URL truncation)."""
    term = "x" * 20000

    def handler(request: httpx.Request) -> httpx.Response:
        assert esearch_params(request)["term"] == term
        return httpx.Response(200, json={"esearchresult": {"count": "1"}})

    async with _client(handler) as http:
        assert await search_volume(term, None, http) == 1


# --- fetch_pmids ---


async def test_fetch_pmids_default_retmax_is_configured_cap():
    """M1: default retmax = the instance's import cap."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/entrez/eutils/esearch.fcgi"
        assert esearch_params(request)["retmax"] == "5000"  # IMPORT_MAX_ARTICLES (default)
        return httpx.Response(200, json={"esearchresult": {"idlist": ["1", "2"]}})

    async with _client(handler) as http:
        assert await fetch_pmids("cancer", None, http) == ["1", "2"]


async def test_fetch_pmids_never_asks_more_than_the_ncbi_window(monkeypatch):
    """An esearch request is bounded by the NCBI limit (9 999), whatever the cap."""
    from app.core.config import get_settings

    def handler(request: httpx.Request) -> httpx.Response:
        assert esearch_params(request)["retmax"] == "9999"
        return httpx.Response(200, json={"esearchresult": {"idlist": ["1"]}})

    monkeypatch.setattr(get_settings(), "import_max_articles", 99999)

    async with _client(handler) as http:
        assert await fetch_pmids("cancer", None, http, retmax=50000) == ["1"]


async def test_fetch_pmids_sends_api_key():
    def handler(request: httpx.Request) -> httpx.Response:
        assert esearch_params(request)["api_key"] == "my-key"
        return httpx.Response(200, json={"esearchresult": {"idlist": ["1"]}})

    async with _client(handler) as http:
        assert await fetch_pmids("cancer", "my-key", http) == ["1"]


# --- retry on transient error (m5) ---


async def test_esearch_retry_on_503_then_success():
    """m5: transient 503 -> retry (max 2) then success (3 calls total)."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, json={"esearchresult": {"count": "5"}})

    async with _client(handler) as http:
        assert await search_volume("cancer", None, http) == 5
    assert calls["n"] == 3


async def test_esearch_retry_exhausted_raises():
    """m5: persistent 503 -> raises after 2 retries (3 calls total).

    C-1: the exception is NCBIError (clean message, no URL nor key), not
    httpx.HTTPStatusError (whose str() contains the full URL with api_key).
    """
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, text="Service Unavailable")

    async with _client(handler) as http:
        with pytest.raises(NCBIError) as exc_info:
            await search_volume("cancer", "my-key", http)
    assert calls["n"] == 3
    assert str(exc_info.value) == "HTTP 503"
    assert "eutils" not in str(exc_info.value)
    assert "my-key" not in str(exc_info.value)


async def test_esearch_retry_on_429_honours_retry_after(monkeypatch):
    """429 (NCBI rate cap exceeded) -> retry after "Retry-After", not a batch failure."""
    waits: list[float] = []

    async def _record(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr("app.pubmed._sleep", _record)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "7"}, text="Too Many Requests")
        return httpx.Response(200, json={"esearchresult": {"count": "3"}})

    async with _client(handler) as http:
        assert await search_volume("cancer", None, http) == 3
    assert calls["n"] == 2
    assert waits[-1] == 7.0  # Retry-After respected (not the default backoff)


async def test_retry_after_is_capped(monkeypatch):
    """An absurd Retry-After does not strand the worker: capped wait, then NCBIError."""
    waits: list[float] = []

    async def _record(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr("app.pubmed._sleep", _record)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "3600"})

    async with _client(handler) as http:
        with pytest.raises(NCBIError) as exc_info:
            await search_volume("cancer", "my-key", http)
    assert str(exc_info.value) == "HTTP 429"
    assert max(waits) == 30.0  # _RETRY_AFTER_MAX
    assert "my-key" not in str(exc_info.value)


async def test_timeout_raises_ncbi_error():
    """C-1: persistent timeout → NCBIError('timeout') (no raw httpx exception)."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("timeout", request=request)

    async with _client(handler) as http:
        with pytest.raises(NCBIError) as exc_info:
            await search_volume("cancer", None, http)
    assert calls["n"] == 3
    assert str(exc_info.value) == "timeout"


async def test_fetch_methods_503_raises_ncbi_error():
    """C-1: fetch_methods 503 → NCBIError (without the URL)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    async with _client(handler) as http:
        with pytest.raises(NCBIError) as exc_info:
            await fetch_methods("PMC111", http)
    assert str(exc_info.value) == "HTTP 503"
    assert "ncbi.nlm.nih.gov" not in str(exc_info.value)


async def test_efetch_retry_on_timeout():
    """m5: transient timeout -> retry then success."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(200, text=_EFETCH_XML)

    async with _client(handler) as http:
        articles = await fetch_metadata(["111", "222"], None, http)
    assert len(articles) == 2
    assert calls["n"] == 2


async def test_no_retry_on_parse_error():
    """m5: parsing error (invalid XML) -> no retry (single call)."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, text="<not-xml")

    async with _client(handler) as http:
        with pytest.raises(ET.ParseError):
            await fetch_metadata(["111"], None, http)
    assert calls["n"] == 1


# --- XML size limit (I5) ---


async def test_xml_size_limit_metadata():
    """I5: efetch XML payload > 10 MB -> refused (defense in depth)."""
    big = "<PubmedArticleSet><x>" + "A" * (10 * 1024 * 1024 + 1) + "</x></PubmedArticleSet>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=big)

    async with _client(handler) as http:
        with pytest.raises(ValueError, match="too large"):
            await fetch_metadata(["111"], None, http)


async def test_xml_size_limit_methods():
    """I5: PMC OA XML payload > 10 MB -> refused."""
    big = "<PMCPublication><x>" + "A" * (10 * 1024 * 1024 + 1) + "</x></PMCPublication>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=big)

    async with _client(handler) as http:
        with pytest.raises(ValueError, match="too large"):
            await fetch_methods("PMC111", http)


# --- fetch_metadata ---

# Real PubMed structure (verified 2026-10-12 on efetch):
# - PMID is a direct child of MedlineCitation (NOT in Article).
# - ArticleIdList is in PubmedData (sibling of MedlineCitation, NOT inside it).
_EFETCH_XML = """<?xml version="1.0"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>111</PMID>
      <Article>
        <ArticleTitle>Article one</ArticleTitle>
        <Abstract>
          <AbstractText Label="BACKGROUND">Abstract one.</AbstractText>
        </Abstract>
        <Language>English</Language>
        <ELocationID EIdType="doi" ValidYN="Y">10.1/one</ELocationID>
      </Article>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="pubmed">111</ArticleId>
        <ArticleId IdType="pmc">PMC111</ArticleId>
      </ArticleIdList>
    </PubmedData>
  </PubmedArticle>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>222</PMID>
      <Article>
        <ArticleTitle>Article two</ArticleTitle>
        <Abstract>
          <AbstractText>Abstract two.</AbstractText>
        </Abstract>
        <Language>Français</Language>
      </Article>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="pubmed">222</ArticleId>
      </ArticleIdList>
    </PubmedData>
  </PubmedArticle>
</PubmedArticleSet>"""


async def test_fetch_metadata_sends_api_key():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["api_key"] == "my-key"
        return httpx.Response(200, text=_EFETCH_XML)

    async with _client(handler) as http:
        articles = await fetch_metadata(["111", "222"], "my-key", http)
    assert len(articles) == 2


async def test_fetch_metadata_parses_xml():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/entrez/eutils/efetch.fcgi"
        assert request.url.params["db"] == "pubmed"
        assert request.url.params["retmode"] == "xml"
        assert request.url.params["id"] == "111,222"
        return httpx.Response(200, text=_EFETCH_XML)

    async with _client(handler) as http:
        articles = await fetch_metadata(["111", "222"], None, http)
    assert len(articles) == 2
    a1, a2 = articles
    assert a1["pmid"] == "111"
    assert a1["pmcid"] == "PMC111"
    assert a1["doi"] == "10.1/one"
    assert a1["title"] == "Article one"
    assert a1["abstract"] == "Abstract one."
    assert a1["language"] == "English"
    assert a2["pmid"] == "222"
    assert a2["pmcid"] is None
    assert a2["doi"] is None
    assert a2["title"] == "Article two"
    assert a2["abstract"] == "Abstract two."
    assert a2["language"] == "Français"


async def test_fetch_metadata_empty_list():
    async with _client(lambda r: (_ for _ in ()).throw(AssertionError("no call"))) as http:
        assert await fetch_metadata([], None, http) == []


# --- fetch_methods ---

# PMC full text in JATS (lowercase tags: sec/title/p) — verified 2026-10-12
# on efetch db=pmc (the old oa.fcgi is obsolete, systematic 404).
_PMC_XML = """<?xml version="1.0"?>
<pmc-articleset>
  <article>
    <body>
      <sec>
        <title>Introduction</title>
        <p>Intro text.</p>
      </sec>
      <sec>
        <title>Methods</title>
        <p>We used a randomised design.</p>
        <sec>
          <title>Participants</title>
          <p>100 participants.</p>
        </sec>
      </sec>
      <sec>
        <title>Results</title>
        <p>Results text.</p>
      </sec>
    </body>
  </article>
</pmc-articleset>"""


async def test_fetch_methods_extracts_methods_section():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/entrez/eutils/efetch.fcgi"
        assert request.url.params["db"] == "pmc"
        assert request.url.params["id"] == "PMC111"
        return httpx.Response(200, text=_PMC_XML)

    async with _client(handler) as http:
        methods = await fetch_methods("PMC111", http)
    assert methods is not None
    assert "We used a randomised design" in methods
    assert "100 participants" in methods
    assert "Intro text" not in methods
    assert "Results text" not in methods


async def test_fetch_methods_none_without_pmcid():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("NCBI must not be called without a pmcid")

    async with _client(handler) as http:
        assert await fetch_methods("", http) is None


async def test_fetch_methods_none_when_no_methods_section():
    xml = """<?xml version="1.0"?>
<pmc-articleset>
  <article>
    <body>
      <sec>
        <title>Results</title>
        <p>Only results.</p>
      </sec>
    </body>
  </article>
</pmc-articleset>"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=xml)

    async with _client(handler) as http:
        assert await fetch_methods("PMC999", http) is None


def test_parse_biblio_metadata():  # noqa: E501
    from app.pubmed import _parse_pubmed_xml

    xml = """<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>1</PMID><Article>
    <Journal><Title>Nature</Title><JournalIssue><PubDate><Year>2024</Year><Month>May</Month>
    </PubDate></JournalIssue></Journal><ArticleTitle>T</ArticleTitle>
    <AuthorList><Author><LastName>Doe</LastName><Initials>J</Initials></Author>
    <Author><CollectiveName>The Group</CollectiveName></Author>
    <Author><LastName>Poe</LastName><Initials>P</Initials></Author></AuthorList>
    <PublicationTypeList><PublicationType>Review</PublicationType></PublicationTypeList>
    </Article></MedlineCitation><PubmedData><ArticleIdList>
    <ArticleId IdType="doi">10.1/x</ArticleId></ArticleIdList></PubmedData></PubmedArticle>
    <PubmedArticle><MedlineCitation><PMID>2</PMID><Article>
    <Journal><ISOAbbreviation>J Neu</ISOAbbreviation><JournalIssue><PubDate>
    <MedlineDate>2023 Jan-Feb</MedlineDate></PubDate></JournalIssue></Journal>
    <ArticleDate><Year>2022</Year><Month>12</Month><Day>31</Day></ArticleDate>
    </Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"""
    a, b = _parse_pubmed_xml(xml)
    assert (a["journal"], a["pub_date"], a["doi"]) == ("Nature", "2024-05", "10.1/x")
    assert a["authors"] == ["Doe J", "The Group", "Poe P"] and a["pub_types"] == ["Review"]
    assert (b["journal"], b["pub_date"]) == ("J Neu", "2022-12-31")  # electronic date first


def test_sections_drop_latex_and_mark_display_formulas():
    from app.pubmed import _extract_sections

    xml = """<article xmlns:mml="http://www.w3.org/1998/Math/MathML"><body><sec><title>Methods</title>
    <p>Reward is <inline-formula><alternatives><mml:math><mml:mi>p</mml:mi><mml:mo>&lt;</mml:mo>
    <mml:mn>0.05</mml:mn></mml:math><tex-math>\\documentclass[12pt]{minimal}\\begin{document}$p&lt;0.05$
    \\end{document}</tex-math></alternatives></inline-formula> here.
    <disp-formula><alternatives><tex-math>\\documentclass{minimal}\\usepackage{amsmath}\\begin{document}
    $$R=0$$\\end{document}</tex-math><mml:math><mml:mi>R</mml:mi></mml:math></alternatives></disp-formula>
    where Po is the probability.</p></sec></body></article>"""
    (sec,) = _extract_sections(xml)
    assert "documentclass" not in sec["text"] and "usepackage" not in sec["text"]
    assert "Reward is p" in sec["text"] and "0.05 here." in sec["text"]
    assert "[formula]" in sec["text"]
    assert sec["text"].endswith("where Po is the probability.")


async def test_fetch_all_pmids_splits_queries_over_the_ncbi_window(monkeypatch):
    """Beyond the NCBI window, the request is split by date: everything is retrieved."""
    import re
    from datetime import date

    from app import pubmed
    from app.pubmed import fetch_all_pmids

    monkeypatch.setattr(pubmed, "PUBMED_WINDOW", 5)
    # 40 articles spread over 40 consecutive days of 2021 (pmid = 1000 + day)
    records = {str(1000 + d): date(2021, 1, 1).toordinal() + d for d in range(40)}

    def in_range(term: str) -> list[str]:
        lo, hi = (
            date.fromisoformat(x.replace("/", "-")).toordinal()
            for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', term)
        )
        return [p for p, day in records.items() if lo <= day <= hi]

    async def volume(term, key, http):
        return len(in_range(term))

    async def pmids(term, key, http, retmax=None):
        # Like esearch on narrow windows: oldest first. The code reverses each
        # slice, so "most recent first" holds no matter where today's date puts
        # the bisection boundaries (a newest-first mock made got[0] depend on it).
        return sorted(in_range(term))[: retmax or 10**9]

    monkeypatch.setattr(pubmed, "search_volume", volume)
    monkeypatch.setattr(pubmed, "fetch_pmids", pmids)
    client = httpx.AsyncClient()  # non utilisé : fetch_pmids est stubbé
    got = await fetch_all_pmids("sleep", None, client, count=40, limit=10**9)
    assert sorted(got) == sorted(records) and len(set(got)) == 40  # tous, sans doublon
    assert got[0] == "1039"  # most recent first
    capped = await fetch_all_pmids("sleep", None, client, count=40, limit=12)
    assert len(capped) == 12 and capped[0] == "1039"  # configurable cap: keep the recent ones


async def test_fetch_all_pmids_bisection_uses_user_date_bounds(monkeypatch):
    """User bounds: the bisection starts within [date_from, date_to] (not today+366)."""
    import re
    from datetime import date

    from app import pubmed
    from app.pubmed import fetch_all_pmids

    monkeypatch.setattr(pubmed, "PUBMED_WINDOW", 5)
    # 10 articles 2021-01-10 → 2021-01-19 (pmid = 1000 + jour)
    records = {str(1000 + d): date(2021, 1, 10).toordinal() + d for d in range(10)}
    terms: list[str] = []

    def in_range(term: str) -> list[str]:
        lo, hi = (
            date.fromisoformat(x.replace("/", "-")).toordinal()
            for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', term)
        )
        return [p for p, day in records.items() if lo <= day <= hi]

    async def volume(term, key, http):
        terms.append(term)
        return len(in_range(term))

    async def pmids(term, key, http, retmax=None):
        return in_range(term)[: retmax or 10**9]

    monkeypatch.setattr(pubmed, "search_volume", volume)
    monkeypatch.setattr(pubmed, "fetch_pmids", pmids)
    client = httpx.AsyncClient()  # non utilisé : fetch_pmids est stubbé
    got = await fetch_all_pmids(
        "q",
        None,
        client,
        count=10,
        limit=10**9,
        date_from=date(2021, 1, 5),
        date_to=date(2021, 1, 20),
    )
    assert sorted(got) == sorted(records) and len(set(got)) == 10
    assert got[0] == "1009"  # the most recent
    for term in terms:  # chaque feuillet reste dans [2021/01/05, 2021/01/20]
        lo, hi = (
            date.fromisoformat(x.replace("/", "-"))
            for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', term)
        )
        assert date(2021, 1, 5) <= lo <= hi <= date(2021, 1, 20)
    lo0, hi0 = (
        date.fromisoformat(x.replace("/", "-"))
        for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', terms[0])
    )
    assert (lo0, hi0) == (date(2021, 1, 5), date(2021, 1, 20))  # racine : bornes utilisateur


async def test_fetch_all_pmids_only_date_from_keeps_default_hi(monkeypatch):
    """Single bound (date_from): the high bound falls back to today+366 (≥ today)."""
    import re
    from datetime import date, timedelta

    from app import pubmed
    from app.pubmed import fetch_all_pmids

    monkeypatch.setattr(pubmed, "PUBMED_WINDOW", 5)
    records = {str(1000 + d): date(2021, 1, 10).toordinal() + d for d in range(6)}
    terms: list[str] = []

    def in_range(term: str) -> list[str]:
        lo, hi = (
            date.fromisoformat(x.replace("/", "-")).toordinal()
            for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', term)
        )
        return [p for p, day in records.items() if lo <= day <= hi]

    async def volume(term, key, http):
        terms.append(term)
        return len(in_range(term))

    async def pmids(term, key, http, retmax=None):
        return in_range(term)[: retmax or 10**9]

    monkeypatch.setattr(pubmed, "search_volume", volume)
    monkeypatch.setattr(pubmed, "fetch_pmids", pmids)
    client = httpx.AsyncClient()  # non utilisé : fetch_pmids est stubbé
    got = await fetch_all_pmids("q", None, client, count=6, limit=10**9, date_from=date(2021, 1, 5))
    assert len(got) == 6
    assert '"2021/01/05"[dp]' in terms[0]
    lo, hi = (
        date.fromisoformat(x.replace("/", "-"))
        for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', terms[0])
    )
    assert hi == date.today() + timedelta(days=366) and hi >= date.today()


async def test_fetch_all_pmids_only_date_to_keeps_default_lo(monkeypatch):
    """Single bound (date_to): the root low bound stays 1800/01/01."""
    import re
    from datetime import date

    from app import pubmed
    from app.pubmed import fetch_all_pmids

    monkeypatch.setattr(pubmed, "PUBMED_WINDOW", 5)
    records = {str(1000 + d): date(2021, 1, 10).toordinal() + d for d in range(6)}
    terms: list[str] = []

    def in_range(term: str) -> list[str]:
        lo, hi = (
            date.fromisoformat(x.replace("/", "-")).toordinal()
            for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', term)
        )
        return [p for p, day in records.items() if lo <= day <= hi]

    async def volume(term, key, http):
        terms.append(term)
        return len(in_range(term))

    async def pmids(term, key, http, retmax=None):
        return in_range(term)[: retmax or 10**9]

    monkeypatch.setattr(pubmed, "search_volume", volume)
    monkeypatch.setattr(pubmed, "fetch_pmids", pmids)
    client = httpx.AsyncClient()  # non utilisé : fetch_pmids est stubbé
    got = await fetch_all_pmids("q", None, client, count=6, limit=10**9, date_to=date(2021, 1, 20))
    assert len(got) == 6
    lo, hi = (
        date.fromisoformat(x.replace("/", "-"))
        for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', terms[0])
    )
    assert (lo, hi) == (date(1800, 1, 1), date(2021, 1, 20))  # default lower bound unchanged


async def test_fetch_all_pmids_user_dates_cap_keeps_most_recent(monkeypatch):
    """limit cap on the bisection path: keep the newest of the range."""
    import re
    from datetime import date

    from app import pubmed
    from app.pubmed import fetch_all_pmids

    monkeypatch.setattr(pubmed, "PUBMED_WINDOW", 5)
    records = {str(1000 + d): date(2021, 1, 1).toordinal() + d for d in range(1, 31)}

    def in_range(term: str) -> list[str]:
        lo, hi = (
            date.fromisoformat(x.replace("/", "-")).toordinal()
            for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', term)
        )
        return [p for p, day in records.items() if lo <= day <= hi]

    async def volume(term, key, http):
        return len(in_range(term))

    async def pmids(term, key, http, retmax=None):
        return in_range(term)[: retmax or 10**9]

    monkeypatch.setattr(pubmed, "search_volume", volume)
    monkeypatch.setattr(pubmed, "fetch_pmids", pmids)
    client = httpx.AsyncClient()  # non utilisé : fetch_pmids est stubbé
    got = await fetch_all_pmids(
        "sleep",
        None,
        client,
        count=30,
        limit=12,
        date_from=date(2021, 1, 1),
        date_to=date(2021, 1, 30),
    )
    assert len(got) == 12 and got[0] == "1029"  # the most recent of the range


async def test_fetch_all_pmids_no_dates_unchanged_bounds(monkeypatch):
    """No bounds: the bisection starts from 1800/01/01 -> today+366 (current behavior)."""
    import re
    from datetime import date, timedelta

    from app import pubmed
    from app.pubmed import fetch_all_pmids

    monkeypatch.setattr(pubmed, "PUBMED_WINDOW", 5)
    records = {str(1000 + d): date(2021, 1, 1).toordinal() + d for d in range(40)}
    terms: list[str] = []

    def in_range(term: str) -> list[str]:
        lo, hi = (
            date.fromisoformat(x.replace("/", "-")).toordinal()
            for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', term)
        )
        return [p for p, day in records.items() if lo <= day <= hi]

    async def volume(term, key, http):
        terms.append(term)
        return len(in_range(term))

    async def pmids(term, key, http, retmax=None):
        return in_range(term)[: retmax or 10**9]

    monkeypatch.setattr(pubmed, "search_volume", volume)
    monkeypatch.setattr(pubmed, "fetch_pmids", pmids)
    client = httpx.AsyncClient()  # non utilisé : fetch_pmids est stubbé
    got = await fetch_all_pmids("sleep", None, client, count=40, limit=10**9)
    assert sorted(got) == sorted(records) and len(set(got)) == 40  # everything is retrieved
    lo, hi = (
        date.fromisoformat(x.replace("/", "-"))
        for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', terms[0])
    )
    assert lo == date(1800, 1, 1) and hi == date.today() + timedelta(days=366)


async def test_fetch_all_pmids_shortcut_with_dates_single_bounded_esearch(monkeypatch):
    """Direct path (count <= window) with bounds: a single bounded esearch, retmax =
    min(count, limit), NCBI order not reversed."""
    from datetime import date

    from app import pubmed
    from app.pubmed import fetch_all_pmids

    calls: list[tuple[str, int | None]] = []

    async def pmids(term, key, http, retmax=None):
        calls.append((term, retmax))
        return ["a", "b", "c"]

    monkeypatch.setattr(pubmed, "fetch_pmids", pmids)
    client = httpx.AsyncClient()  # non utilisé : fetch_pmids est stubbé
    got = await fetch_all_pmids(
        "q",
        None,
        client,
        count=40,
        limit=10**9,
        date_from=date(2024, 3, 1),
        date_to=date(2024, 3, 31),
    )
    assert len(calls) == 1
    term, retmax = calls[0]
    assert term == '(q) AND ("2024/03/01"[dp] : "2024/03/31"[dp])'
    assert retmax == 40  # min(count, limit)
    assert got == ["a", "b", "c"]  # ordre NCBI, pas d'inversion


async def test_fetch_all_pmids_shortcut_query_with_dp_still_bounded(monkeypatch):
    """Query already containing [dp] + bounds: the direct path ANDs the user bounds too
    (intersection, like the bisection leaves) — spec 2026-10-29 §7."""
    from datetime import date

    from app import pubmed
    from app.pubmed import fetch_all_pmids

    query = "cancer AND 2020[dp]"
    calls: list[str] = []

    async def pmids(term, key, http, retmax=None):
        calls.append(term)
        return ["1"]

    monkeypatch.setattr(pubmed, "fetch_pmids", pmids)
    client = httpx.AsyncClient()  # non utilisé : fetch_pmids est stubbé
    got = await fetch_all_pmids(
        query,
        None,
        client,
        count=5,
        limit=10**9,
        date_from=date(2020, 3, 1),
        date_to=date(2020, 6, 30),
    )
    assert calls == ['(cancer AND 2020[dp]) AND ("2020/03/01"[dp] : "2020/06/30"[dp])']
    assert got == ["1"]


def test_term_bounded_ands_user_bounds_even_if_query_has_dp():
    """Common root (esearch count + direct path): bounds always ANDed."""
    from datetime import date

    from app.pubmed import _term_bounded

    term = _term_bounded("cancer AND 2020[DP]", date(2020, 3, 1), None)
    assert term.startswith('(cancer AND 2020[DP]) AND ("2020/03/01"[dp] : "')


async def test_fetch_all_pmids_bisection_query_with_dp_keeps_leaf_subrange(monkeypatch):
    """Query with [dp] + bounds: the leaves keep the [dp] sub-interval within the user
    bounds (bisection mechanics unchanged, bounded convergence)."""
    import re
    from datetime import date

    from app import pubmed
    from app.pubmed import fetch_all_pmids

    monkeypatch.setattr(pubmed, "PUBMED_WINDOW", 5)
    query = "cancer AND 2020[dp]"
    records = {str(1000 + d): date(2021, 1, 10).toordinal() + d for d in range(8)}
    terms: list[str] = []

    def in_range(term: str) -> list[str]:
        lo, hi = (
            date.fromisoformat(x.replace("/", "-")).toordinal()
            for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', term)
        )
        return [p for p, day in records.items() if lo <= day <= hi]

    async def volume(term, key, http):
        terms.append(term)
        return len(in_range(term))

    async def pmids(term, key, http, retmax=None):
        return in_range(term)[: retmax or 10**9]

    monkeypatch.setattr(pubmed, "search_volume", volume)
    monkeypatch.setattr(pubmed, "fetch_pmids", pmids)
    client = httpx.AsyncClient()  # non utilisé : fetch_pmids est stubbé
    got = await fetch_all_pmids(
        query,
        None,
        client,
        count=8,
        limit=10**9,
        date_from=date(2021, 1, 5),
        date_to=date(2021, 1, 20),
    )
    assert sorted(got) == sorted(records) and len(got) == 8  # tout l'intersection
    for term in terms:  # feuillet : (query) AND ("sous-intervalle"[dp] : "sous-intervalle"[dp])
        assert term.startswith(f"({query}) AND (")
        lo, hi = (
            date.fromisoformat(x.replace("/", "-"))
            for x in re.findall(r'"(\d{4}/\d\d/\d\d)"', term)
        )
        assert date(2021, 1, 5) <= lo <= hi <= date(2021, 1, 20)
    assert len(terms) < 100  # bounded convergence


def test_import_cap_zero_means_unlimited(monkeypatch):
    from app.core.config import get_settings
    from app.pubmed import UNLIMITED, _esearch_max

    monkeypatch.setattr(get_settings(), "import_max_articles", 0)
    assert _esearch_max() == UNLIMITED
    monkeypatch.setattr(get_settings(), "import_max_articles", 50000)
    assert _esearch_max() == 50000  # no more hard-coded 10,000 cap
