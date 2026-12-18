"""Springer Nature Meta v2 (preferred) or Open Access API, one offset page at a time."""

from datetime import datetime, timezone
from typing import Any, NamedTuple

import requests

from src.common import records as literature_records
from src.common.config import SPRINGER_META_API_KEY, SPRINGER_OA_API_KEY

OA_URL = "https://api.springernature.com/openaccess/json"
META_URL = "https://api.springernature.com/meta/v2/json"


def _normalise_abstract(value: Any) -> str:
    """Springer returns a plain string, but Nature journals return a structured value:
    {"h1": "Abstract", "p": "<text>"} or ["<text>", ...]. Normalise all shapes to one string."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        body = value.get("p")
        if body:
            return _normalise_abstract(body)
        return " ".join(_normalise_abstract(v) for v in value.values())
    if isinstance(value, list):
        return " ".join(_normalise_abstract(v) for v in value)
    return ""


class SpringerPage(NamedTuple):
    records: list[dict]
    total: int | None


class SpringerPageRejected(RuntimeError):
    pass


def build_query(keywords: str, year_from: int | None, year_to: int | None) -> str:
    """Express year bounds as publication-date constraints (the API has no reliable year: filter)."""
    terms = []
    if keywords:
        terms.append(f"({keywords})" if year_from or year_to else keywords)
    if year_from:
        terms.append(f"datefrom:{year_from}-01-01")
    if year_to:
        terms.append(f"dateto:{year_to}-12-31")
    return " AND ".join(terms) if terms else "*"


def _nonnegative_int(value: Any) -> int | None:
    digits = str(value)
    return int(digits) if digits.isascii() and digits.isdecimal() else None


def _doc_type(record: dict) -> str | None:
    # Meta/OA can return structured genre and broad contentType, but neither is required.
    genre = record.get("genre")
    genres = genre if isinstance(genre, list) else [genre]
    return literature_records.merge_doc_types(record.get("contentType"), *genres)


def _call(url: str, api_key: str, query: str, start: int, page_size: int) -> SpringerPage:
    params = {
        "q": query,
        "s": start,
        "p": page_size,
        "api_key": api_key,
    }
    resp = requests.get(url, params=params, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    summary = data.get("result") if isinstance(data, dict) else None
    page_info = summary[0] if isinstance(summary, list) and summary and isinstance(summary[0], dict) else {}
    total = _nonnegative_int(page_info.get("total"))
    returned_start = _nonnegative_int(page_info.get("start"))
    records = data.get("records") if isinstance(data, dict) else None
    if records and returned_start is not None and returned_start != start:
        raise SpringerPageRejected(f"Springer returned offset {returned_start}, requested {start}")
    if not isinstance(records, list) or any(not isinstance(item, dict) or "error" in item for item in records):
        raise ValueError("Springer returned an invalid records payload")
    papers = []
    for rec in records:
        urls = rec.get("url", []) or []
        pdf_url = None
        for u in urls:
            if u.get("format") and "pdf" in u.get("format").lower():
                pdf_url = u.get("value")
                break
        papers.append(
            {
                "source": "springer",
                "title": rec.get("title"),
                "doi": rec.get("doi"),
                "identifier": rec.get("identifier"),
                "abstract": _normalise_abstract(rec.get("abstract")),
                "doc_type": _doc_type(rec),
                "authors": [
                    a.get("creator") for a in rec.get("creators", []) if a.get("creator")
                ],
                "journal": rec.get("publicationName"),
                "year": (rec.get("publicationDate", "") or "")[:4],
                "publication_date": rec.get("publicationDate"),
                "url": urls[0].get("value") if urls else None,
                "pdf_url": pdf_url,
                "open_access": rec.get("openaccess"),
                "keywords": rec.get("keyword", []),
                "subject_area": rec.get("subject", []),
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    return SpringerPage(papers, total)


def springer_backend() -> str:
    if SPRINGER_META_API_KEY:
        return "meta"
    if SPRINGER_OA_API_KEY:
        return "oa"
    raise RuntimeError("Springer is not configured: set SPRINGER_META_API_KEY or SPRINGER_OA_API_KEY")


def search_springer_page(keywords: str, year_from: int | None = None, year_to: int | None = None,
                         start: int = 1, page_size: int = 25) -> SpringerPage:
    """Use one endpoint and one query for a resumable sequence of pages."""
    backend = springer_backend()
    url, key = (META_URL, SPRINGER_META_API_KEY) if backend == "meta" else (OA_URL, SPRINGER_OA_API_KEY)
    try:
        return _call(url, key, build_query(keywords, year_from, year_to), start, page_size)
    except requests.RequestException as exc:
        response = exc.response
        detail = f"HTTP {response.status_code}" if response is not None else type(exc).__name__
        if start > 1 and response is not None and response.status_code in (400, 416, 422):
            raise SpringerPageRejected(f"Springer rejected offset {start} ({detail})") from None
        raise RuntimeError(f"Springer request failed at offset {start}: {detail}") from None
