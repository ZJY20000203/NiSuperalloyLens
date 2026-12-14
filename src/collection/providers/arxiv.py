"""arXiv Atom API, one offset page at a time."""

import datetime
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

import requests

BASE_URL = "https://export.arxiv.org/api/query"


def _format_date_range(year_from: int | None, year_to: int | None) -> str | None:
    """Build submittedDate range filter accepted by arXiv API."""
    if not year_from and not year_to:
        return None
    start = f"{year_from:04d}01010000" if year_from else "000001010000"
    end = f"{year_to:04d}12312359" if year_to else "999912312359"
    return f"submittedDate:[{start} TO {end}]"


def search_arxiv_raw(
    native_query: str,
    year_from: int | None = None,
    year_to: int | None = None,
    start: int = 0,
    max_results: int = 25,
) -> list[dict]:
    """Fetch one result page for a translated arXiv query."""
    date_range = _format_date_range(year_from, year_to)
    # Parenthesise the native query before adding the date range: arXiv binds NOT to the
    # clause that follows it, so an unparenthesised "AND submittedDate:[...]" after
    # "AND NOT ..." is effectively ignored (verified: the unwrapped form returned only 2026 papers).
    query = f"({native_query}) AND {date_range}" if date_range else native_query
    params = {
        "search_query": query,
        "start": start,
        "max_results": max_results,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }
    resp = requests.get(BASE_URL, params=params, timeout=20, headers={"User-Agent": "arxiv-downloader/1.0"})
    resp.raise_for_status()
    return _parse_entries(resp.text)


def _parse_entries(xml_text: str) -> list[dict]:
    ns = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
    root = ET.fromstring(xml_text)
    if root.tag != f"{{{ns['atom']}}}feed":
        raise ValueError("arXiv returned a non-Atom response")
    papers: list[dict] = []
    for entry in root.findall("atom:entry", ns):
        title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
        summary = (entry.findtext("atom:summary", default="", namespaces=ns) or "").strip()
        published = entry.findtext("atom:published", default="", namespaces=ns) or ""
        url = entry.findtext("atom:id", default="", namespaces=ns) or None
        article_path = urlsplit(url).path if url else ""
        if not article_path.startswith("/abs/") or not article_path[5:]:
            raise ValueError("arXiv returned an error feed or invalid article ID")
        doi = entry.findtext("arxiv:doi", default=None, namespaces=ns)

        pdf_url = None
        for ln in entry.findall("atom:link", ns):
            href = ln.attrib.get("href")
            if ln.attrib.get("type") == "application/pdf":
                pdf_url = href
                break
        if not pdf_url and url and "/abs/" in url:
            pdf_url = url.replace("/abs/", "/pdf/") + ".pdf"

        authors = [a.findtext("atom:name", default="", namespaces=ns) for a in entry.findall("atom:author", ns)]
        authors = [a for a in authors if a]

        categories = [c.attrib.get("term") for c in entry.findall("atom:category", ns) if c.attrib.get("term")]

        papers.append(
            {
                "source": "arxiv",
                "title": title,
                "doi": doi,
                "abstract": summary,
                "authors": authors,
                "journal": "arXiv",
                "year": published[:4] if published else None,
                "publication_date": published,
                "url": url,
                "pdf_url": pdf_url,
                "open_access": True,
                "keywords": categories,
                "subject_area": categories,
                "retrieved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "arxiv_id": article_path[5:],
            }
        )
    return papers
