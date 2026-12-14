"""Elsevier Scopus Search (cursor pages) and Abstract Retrieval (detail lookups)."""

import re
import sys
from datetime import date, datetime, timezone
from time import sleep
from typing import NamedTuple
from urllib.parse import parse_qsl, urlsplit

import requests

from src.common import records
from src.common.config import ELSEVIER_API_KEY
from src.common.records import clean_text as _text
from src.common.urls import host_matches, split_http_url

BASE_URL = "https://api.elsevier.com/content/search/scopus"
ABSTRACT_URL = "https://api.elsevier.com/content/abstract/doi/{doi}"
ABSTRACT_EID_URL = "https://api.elsevier.com/content/abstract/eid/{eid}"
_CREDENTIAL_PARAMS = {"apikey", "xelsapikey", "accesstoken", "insttoken", "xelsinsttoken", "token", "authorization"}


def _headers() -> dict[str, str]:
    return {"X-ELS-APIKey": ELSEVIER_API_KEY, "Accept": "application/json"}


class ScopusPage(NamedTuple):
    records: list[dict]
    total: int | None
    next_cursor: str | None


class ScopusSearchError(RuntimeError):
    def __init__(self, status: int, *, cursor_rejected: bool = False):
        self.cursor_rejected = cursor_rejected
        super().__init__(f"Scopus HTTP {status}" + (" (cursor rejected)" if cursor_rejected else ""))


def search_scopus_page(native_query: str, *, year_from: int | None, year_to: int | None,
                       cursor: str, count: int) -> ScopusPage:
    params = scopus_search_params(native_query, year_from, year_to)
    return _scopus_request(params["query"], cursor, count, date=params.get("date"))


def scopus_search_params(native_query: str, year_from: int | None = None, year_to: int | None = None) -> dict[str, str]:
    """Query-side parameters for a year range.

    Both bounds are sent as Scopus's documented `date` parameter (e.g. date=2015-2025) and
    the query text is left unchanged. A single bound falls back to a PUBYEAR clause.
    """
    if year_from and year_to:
        # Scopus rejects a degenerate range such as 2024-2024; a single year is sent as 2024.
        span = str(year_from) if year_from == year_to else f"{year_from}-{year_to}"
        return {"query": native_query, "date": span}
    query = native_query
    if "PUBYEAR" not in query.upper():
        # Parenthesise first: NOT binds to the next clause, so a year restriction appended
        # after "AND NOT ..." can end up inside the negation.
        if year_from:
            query = f"({native_query}) AND PUBYEAR > {year_from - 1}"
        elif year_to:
            query = f"({native_query}) AND PUBYEAR < {year_to + 1}"
    return {"query": query}


def fill_abstract(record: dict, session: requests.Session | None = None, timeout: float = 20.0) -> dict:
    """Fill `abstract` for one Scopus record from the Abstract Retrieval API.

    The Search API does not return abstracts. Keyed by DOI; the key stays in the
    header. Leaves the record unchanged when there is no DOI, no key, or the call
    fails (screening then sees an empty abstract, which the rubric treats as gray).
    """
    if record.get("abstract") or not record.get("doi") or not ELSEVIER_API_KEY:
        return record
    try:
        resp = (session or requests).get(ABSTRACT_URL.format(doi=record["doi"]), headers=_headers(), timeout=timeout)
        if resp.status_code != 200:
            return record
        core = resp.json().get("abstracts-retrieval-response", {}).get("coredata", {})
        text = (core.get("dc:description") or "").strip()
        if text:
            record["abstract"] = text
    except Exception:  # noqa: BLE001 - abstract is best-effort; never fail collection
        pass
    return record


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _abstract_text(value) -> str:
    if isinstance(value, list):
        return "\n".join(part for item in value if (part := _abstract_text(item)))
    if isinstance(value, dict):
        return "\n".join(part for key in ("abstract", "ce:abstract", "ce:section-title", "ce:para", "ce:section")
                         if (part := _abstract_text(value.get(key)))) or _text(value.get("$"))
    return _text(value)


def _publisher_url(value) -> str:
    """Accept article URLs, not API/metadata URLs or URLs carrying credentials."""
    url = _text(value)
    parts = split_http_url(url)
    if parts is None or any(char.isspace() for char in url):
        return ""
    host = parts.hostname.rstrip(".")
    if (host.startswith("api.") or host_matches(host, "scopus.com") or host in {"doi.org", "dx.doi.org"}
            or parts.path.lower().startswith("/api/")):
        return ""
    if any(re.sub(r"[^a-z]", "", key.lower()) in _CREDENTIAL_PARAMS
           for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
        return ""
    return url


def _publisher_links(*containers: dict) -> dict:
    links = {}
    for container in containers:
        entries = container.get("link")
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list):
            continue
        for entry in entries:
            entry = _object(entry)
            relations = {_text(entry.get(key)).lower().replace("_", "-") for key in ("@ref", "@rel")}
            if relations & {"self", "scopus", "scopus-citedby", "author-affiliation"}:
                continue
            url = _publisher_url(entry.get("@href"))
            if not url:
                continue
            landing = relations & {"scidir", "sciencedirect", "full-text", "fulltext", "publisher", "landing"}
            pdf = (relations & {"pdf", "full-text-pdf", "fulltext-pdf"}
                   or _text(entry.get("@type")).lower() == "application/pdf"
                   or (landing and urlsplit(url).path.lower().endswith((".pdf", "/pdfft"))))
            if pdf:
                links.setdefault("pdf_url", url)
            elif landing:
                links.setdefault("url", url)
    return links


def _cover_date(value) -> str:
    text = _text(value)
    if re.fullmatch(r"[0-9]{4}", text):
        return text if text != "0000" else ""
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            pass
    return ""


def enrich_by_eid(record: dict) -> dict:
    """Fill gaps in a raw Scopus record in place using one Abstract Retrieval request.

    The caller selects and caches records. Missing credentials or EID, request
    failures, and inconsistent identifiers leave the input unchanged. This does
    not call the separate DOI-only fill_abstract fallback.
    """
    eid = records.scopus_eid(record.get("eid"))
    if not eid or not ELSEVIER_API_KEY:
        return record
    try:
        response = requests.get(ABSTRACT_EID_URL.format(eid=eid), headers=_headers(), timeout=20.0,
                                allow_redirects=False)
        if response.status_code != 200:
            return record
        details = _object(_object(response.json()).get("abstracts-retrieval-response"))
        core = _object(details.get("coredata"))
        response_eid = records.scopus_eid(core.get("eid"))
        existing_doi = records.doi_for(record)
        doi = records.doi_for({"doi": core.get("prism:doi")})
        if (response_eid and response_eid != eid) or (existing_doi and doi and existing_doi != doi):
            return record

        bibrecord = _object(_object(details.get("item")).get("bibrecord"))
        head = _object(bibrecord.get("head"))
        cover_date = _cover_date(core.get("prism:coverDate"))
        candidates = {
            "title": _text(core.get("dc:title")),
            "abstract": _abstract_text(core.get("dc:description")) or _abstract_text(head.get("abstracts")),
            "journal": _text(core.get("prism:publicationName")),
            "publication_date": cover_date,
            "year": cover_date[:4],
        }
        updates = {key: value for key, value in candidates.items()
                   if value and (record.get(key) is None or
                                 (isinstance(record[key], str) and not record[key].strip()))}
        if doi and not existing_doi:
            updates["doi"] = doi
        updates.update({key: url for key, url in _publisher_links(core, details).items()
                        if not _publisher_url(record.get(key))})
        record.update(updates)
    except Exception:  # noqa: BLE001 - enrichment is best-effort; never fail collection
        pass
    return record


def _scopus_request(query: str, cursor: str, count: int, date: str | None = None) -> ScopusPage:
    if not ELSEVIER_API_KEY:
        raise RuntimeError("Scopus is not configured: set ELSEVIER_API_KEY")
    # Elsevier free keys often cap count at 25; enforce to avoid 400
    params = {"query": query, "cursor": cursor, "count": min(count, 25), "view": "COMPLETE"}
    if date:
        params["date"] = date
    headers = _headers()

    def fetch():
        for attempt in range(2):
            try:
                return requests.get(BASE_URL, params=params, headers=headers, timeout=20, allow_redirects=False)
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt == 0:
                    sleep(1)
                    continue  # Retry exactly the same page before committing any new records.
                raise RuntimeError(f"Scopus search transport error ({type(exc).__name__})") from None
            except requests.RequestException as exc:
                raise RuntimeError(f"Scopus search transport error ({type(exc).__name__})") from None

    resp = fetch()
    if resp.status_code in (401, 403):
        # Retry with STANDARD when the COMPLETE view is not authorized.
        print("[scopus] WARNING: COMPLETE unavailable; retrying with STANDARD.", file=sys.stderr, flush=True)
        params["view"] = "STANDARD"
        resp = fetch()
    if resp.status_code != 200:
        status = resp.status_code
        # Provider text can echo the opaque cursor or the query. Only classify it, never log it.
        rejected = False
        if status in (400, 403, 410):
            try:
                data = resp.json().get("service-error", {}).get("status", {})
                reason = f"{data.get('statusCode', '')} {data.get('statusText', '')}".casefold()
                rejected = "cursor" in reason and any(word in reason for word in (
                    "invalid", "expired", "not allowed", "not supported", "not authorized", "unsupported",
                    "only supported", "subscriber", "unauthorized", "rejected",
                ))
            except (AttributeError, ValueError):
                pass
        raise ScopusSearchError(status, cursor_rejected=rejected) from None
    payload = resp.json()
    data = payload.get("search-results") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ValueError("Scopus returned no search-results object")
    total_raw = str(data.get("opensearch:totalResults", ""))
    total = int(total_raw) if total_raw.isascii() and total_raw.isdecimal() else None
    navigation = data.get("cursor")
    next_cursor = navigation.get("@next") if isinstance(navigation, dict) else None
    if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor.strip()):
        raise ValueError("Scopus returned an invalid next cursor")
    entries = data.get("entry")
    if total == 0 and (not entries or (
        isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict)
        and str(entries[0].get("error", "")).lower() in {"result set was empty", "no results found"}
    )):
        return ScopusPage([], total, next_cursor)
    if not isinstance(entries, list) or any(not isinstance(e, dict) or "error" in e for e in entries):
        raise ValueError("Scopus returned invalid entries")
    papers = []
    for rec in entries:
        links = rec.get("link", []) or []
        pdf_link = landing = None
        for ln in links:
            href = ln.get("@href")
            ref = (ln.get("@ref") or ln.get("@rel") or "").lower()
            if href and "pdf" in ref and not pdf_link:
                pdf_link = href
            if href and ("scidir" in ref or "full-text" in ref) and not landing:
                landing = href
        papers.append(
            {
                "source": "elsevier",
                "title": rec.get("dc:title"),
                "doi": rec.get("prism:doi"),
                "eid": rec.get("eid") or rec.get("dc:identifier"),
                "pii": rec.get("pii"),
                "abstract": rec.get("dc:description"),
                "authors": [a.get("authname") for a in rec.get("author", []) if a.get("authname")],
                "journal": rec.get("prism:publicationName"),
                "year": (rec.get("prism:coverDate", "") or "")[:4],
                "publication_date": rec.get("prism:coverDate"),
                "url": landing,
                "pdf_url": pdf_link,
                "open_access": rec.get("openaccess"),
                "subtype": rec.get("subtype"),
                "subtype_description": rec.get("subtypeDescription"),
                "keywords": rec.get("authkeywords") if isinstance(rec.get("authkeywords"), list) else [],
                "subject_area": [s.get("@abbrev") for s in rec.get("subject-area", []) if s.get("@abbrev")],
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    return ScopusPage(papers, total, next_cursor)
