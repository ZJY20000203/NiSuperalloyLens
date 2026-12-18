"""Single-paper PDF retrieval, validation, and artifact writes."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
from html.parser import HTMLParser
import os
import pathlib
import re
import tempfile
from threading import Lock
import time
from typing import NamedTuple
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import requests

from src.common import records, run_store
from src.common.artifact_names import safe_name
from src.common.urls import host_matches, split_http_url

ACQ_GOT = "acquired"
ACQ_FORBIDDEN = "access_denied"
ACQ_NOT_FOUND = "not_found"
ACQ_MANUAL = "manual_review"

USER_AGENT = "LiteraturePipeline/2.0"
TIMEOUT = "request timed out"

ELSEVIER_HOST = "api.elsevier.com"
ELSEVIER_DOI_API = "https://api.elsevier.com/content/article/doi/{doi}"
WILEY_TDM_HOST = "api.wiley.com"
WILEY_TDM_PATH = "/onlinelibrary/tdm/v1/articles/"
WILEY_TDM_HEADER = "Wiley-TDM-Client-Token"
_WILEY_TDM_INTERVAL = 5.0  # WileyLabs TDM client default, shared by all workers.
_WILEY_TDM_LOCK = Lock()
_wiley_tdm_next_at = 0.0

_FAILURE_PRECEDENCE = (ACQ_FORBIDDEN, ACQ_MANUAL, ACQ_NOT_FOUND)
_REDIRECTS = {301, 302, 303, 307, 308}
_MAX_HOPS = 6
_URL_CREDENTIAL = re.compile(
    r"(?<![\w-])(?:(?:x-els-)?api[-_]?key|key|(?:access[-_]?|refresh[-_]?|inst)?token|"
    r"wiley-tdm-client-token|x-els-insttoken|"
    r"authorization|password|session[-_]?id|cookie|signature|sig|"
    r"x-amz-[\w-]+|x-goog-[\w-]+)\s*[:=]", re.I,
)

Candidate = tuple[str, dict[str, str], dict[str, str]]  # url, headers, params


class Reply(NamedTuple):
    """Outcome of one candidate request; body is set only for a complete 200 response."""

    body: bytes | None
    content_type: str
    status: int | None
    error: str
    headers: Mapping
    url: str


# ---------------------------------------------------------------- candidate routes


def _usable_url(url: str) -> bool:
    return split_http_url(url) is not None


def _contains_secret(url: str, *secrets: str | None) -> bool:
    decoded = unquote(url)
    return any(secret and (secret in url or secret in decoded) for secret in secrets)


def _resolve_url(base: str, location: str) -> str:
    """Resolve a redirect or citation link; never downgrade HTTPS to HTTP."""
    try:
        target = urljoin(base, location) if location else ""
        if _usable_url(target) and not (urlsplit(base).scheme == "https" and urlsplit(target).scheme == "http"):
            return target
    except ValueError:
        pass
    return ""


def _origin(url: str) -> tuple:
    p = urlsplit(url)
    return p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80)


def _is_wiley_tdm_url(url: str) -> bool:
    return (_usable_url(url) and _origin(url) == ("https", WILEY_TDM_HOST, 443)
            and urlsplit(url).path.startswith(WILEY_TDM_PATH))


def _pace_wiley_tdm() -> None:
    global _wiley_tdm_next_at
    with _WILEY_TDM_LOCK:
        remaining = _wiley_tdm_next_at - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        _wiley_tdm_next_at = time.monotonic() + _WILEY_TDM_INTERVAL


def _is_wiley_article(doi: str, links: list[dict]) -> bool:
    return doi.startswith(("10.1002/", "10.1111/")) or any(
        host_matches(urlsplit(link["url"]).hostname, "wiley.com") for link in links)


def _candidates(rec: dict, elsevier_key: str = "", *, wiley_token: str = "") -> list[Candidate]:
    """Prefer PDF links, then authorized publisher retrieval, then landing pages and the DOI resolver."""
    cands: list[Candidate] = []

    def add(url: str, headers=None, params=None, *, wiley_tdm: bool = False) -> None:
        url = url.strip()
        if not _usable_url(url):
            return
        p = urlsplit(url)
        url = urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))
        if _contains_secret(url, elsevier_key, wiley_token):
            return
        params = dict(params or {})
        if any(c[0] == url and c[2] == params for c in cands):
            return
        head = dict(headers or {})
        if p.hostname == ELSEVIER_HOST:
            if (not elsevier_key or _origin(url) != ("https", ELSEVIER_HOST, 443)
                    or not p.path.startswith("/content/article/")):
                return
            head["X-ELS-APIKey"] = elsevier_key
        if p.hostname == WILEY_TDM_HOST:
            if not wiley_tdm or not wiley_token or not _is_wiley_tdm_url(url):
                return
            head[WILEY_TDM_HEADER] = wiley_token
        cands.append((url, head, params))

    links = records.read_record(rec).get("links", [])
    for link in links:
        if link.get("kind") == "pdf":
            add(link["url"])

    doi = records.doi_for(rec)
    if doi.startswith("10.1016/"):
        url = ELSEVIER_DOI_API.format(doi=quote(doi, safe="/()"))
        add(url, {"Accept": "application/pdf"}, {"httpAccept": "application/pdf"})
    if wiley_token and doi and _is_wiley_article(doi, links):
        add(f"https://{WILEY_TDM_HOST}{WILEY_TDM_PATH}{quote(doi, safe='')}", wiley_tdm=True)
    for link in links:
        if link.get("kind") == "landing":
            add(link["url"])
    if doi:
        add(f"https://doi.org/{quote(doi, safe='/()')}")
    return cands


# ---------------------------------------------------------------- HTTP


class _CitationMeta(HTMLParser):
    pdf_url: str | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and (attrs.get("name") or "").lower() == "citation_pdf_url" and not self.pdf_url:
            self.pdf_url = attrs.get("content")


def _extract_pdf_from_html(html: str) -> str | None:
    parser = _CitationMeta()
    parser.feed(html)
    return parser.pdf_url


def _header(headers, name: str) -> str:
    return next((str(v) for k, v in (headers or {}).items() if k.lower() == name.lower()), "")


def _retryable_http(status: int | None) -> bool:
    return status is None or status in {206, 408, 425, 429} or 500 <= status <= 599


def _is_preview(headers) -> bool:
    status = _header(headers, "X-ELS-Status").lower()
    return "limited" in status or "preview" in status


def _transport_failure(exc: requests.RequestException, target: str) -> Reply:
    if isinstance(exc, requests.exceptions.Timeout) or re.search(r"\bread timed out\b", str(exc), re.I):
        # Reading a response can wrap a socket read timeout in ConnectionError.
        return Reply(None, "", None, TIMEOUT, {}, target)
    return Reply(None, "", None, "network request failed", {}, target)


def _status_error(status: int) -> str:
    return TIMEOUT if status == 408 else f"HTTP {status}"


def _try_get(session, url, retries, backoff, headers=None, params=None, *, secrets=()) -> Reply:
    """Use bounded redirects; never forward API headers across origins."""
    original_headers = {"Accept": "application/pdf", **(headers or {})}
    wiley_token = original_headers.get(WILEY_TDM_HEADER)
    if wiley_token and not _is_wiley_tdm_url(url):
        raise ValueError("Wiley TDM credentials require the official HTTPS article endpoint")
    secrets = (*secrets, original_headers.get("X-ELS-APIKey"), wiley_token)
    for attempt in range(retries + 1):
        target, req_params, req_headers = url, params or None, original_headers
        for hop in range(_MAX_HOPS):
            try:
                # No authentication cookies should leak to another candidate or redirect.
                cookies = getattr(session, "cookies", None)
                if cookies is not None:
                    cookies.clear()
                if wiley_token and _is_wiley_tdm_url(target):
                    _pace_wiley_tdm()
                r = session.get(target, timeout=(5, 30 if wiley_token else 20), headers=req_headers, params=req_params,
                                allow_redirects=False)
            except requests.RequestException as exc:
                failure = _transport_failure(exc, target)
                break
            status = r.status_code
            if _is_preview(r.headers):
                return Reply(None, "", status, "preview response", r.headers, target)
            if status not in _REDIRECTS:
                if status == 200 and not _header(r.headers, "Content-Range"):
                    return Reply(r.content, _header(r.headers, "Content-Type").lower(), status, "", r.headers, target)
                status = 206 if status == 200 else status  # A partial body is never a complete artifact.
                failure = Reply(None, "", status, _status_error(status), r.headers, target)
                break
            next_url = _resolve_url(target, _header(r.headers, "Location"))
            if hop == _MAX_HOPS - 1 or not next_url:
                return Reply(None, "", status, "unsafe or excessive redirects", {}, target)
            if _contains_secret(next_url, *secrets):
                return Reply(None, "", status, "redirect exposes API credentials", {}, target)
            if _origin(target) != _origin(next_url) or WILEY_TDM_HEADER in req_headers:
                # Only forward the content preference, never credentials. Once
                # stripped, do not restore credentials on a redirect back.
                req_headers = {"Accept": original_headers["Accept"]}
            target, req_params = next_url, None
        if not _retryable_http(failure.status) or attempt == retries:
            return failure
        if backoff:
            time.sleep(backoff * (attempt + 1))
    raise AssertionError("retries must be nonnegative")


# ---------------------------------------------------------------- validation


def _is_pdf(body: bytes) -> bool:
    """Check header, complete trailer, and the referenced xref table or stream."""
    if not re.match(rb"%PDF-[12]\.\d[\r\n]", body):
        return False
    footer = re.search(rb"(?:^|[\r\n])startxref\s+(\d{1,16})\s+%%EOF[\x00\t\n\x0c\r ]*\Z", body[-4096:])
    if not footer:
        return False
    pos = int(footer[1])
    if not 9 <= pos < len(body):
        return False
    xref = body[pos:pos + 4096]
    return bool(re.match(rb"xref\s+\d+\s+\d+\s", xref) or (
        re.match(rb"\d+\s+\d+\s+obj\b", xref) and re.search(rb"/Type\s*/XRef\b", xref.split(b"stream", 1)[0])
    ))


def _is_paywalled_article_page(body: bytes) -> bool:
    return bool(re.search(rb'"hasAccess"\s*:\s*"N"', body))


# ---------------------------------------------------------------- artifacts


def checked_path(path: pathlib.Path) -> pathlib.Path:
    """Do not open or replace a linked artifact or follow a linked output directory."""
    if path.is_symlink() or path.resolve() != path or (path.exists() and not path.is_file()):
        raise ValueError(f"unsafe download artifact path: {path.name}")
    return path


def artifact_path(pdf_dir: pathlib.Path, paper_id: str) -> pathlib.Path:
    """Return the absolute path of the paper's PDF artifact."""
    return pathlib.Path(os.path.abspath(pdf_dir)) / safe_name(paper_id)


def write_artifact(path: pathlib.Path, content: bytes) -> None:
    checked_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    tmp = pathlib.Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        checked_path(path)
        run_store.replace_file(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def artifact_hash(path: pathlib.Path) -> str | None:
    """SHA-256 of a valid on-disk PDF, else None."""
    path = checked_path(path)
    if not path.is_file():
        return None
    body = path.read_bytes()
    if not _is_pdf(body):
        return None
    return hashlib.sha256(body).hexdigest()


def copy_valid_pdf(source: pathlib.Path, destination: pathlib.Path) -> str | None:
    """Reuse a verified PDF from the old shared directory without changing the source."""
    source = checked_path(source)
    if not source.is_file():
        return None
    body = source.read_bytes()
    if not _is_pdf(body):
        return None
    write_artifact(destination, body)
    return hashlib.sha256(body).hexdigest()


def public_url(url: str, *secrets: str) -> str:
    """Strip query and fragment; omit URLs carrying credentials in the remaining parts."""
    p = split_http_url(url)
    if p is None:
        return ""
    clean = urlunsplit((p.scheme, p.netloc, p.path, "", ""))
    decoded = unquote(clean)
    if _URL_CREDENTIAL.search(decoded) or _contains_secret(clean, *secrets):
        return ""
    return clean


# ---------------------------------------------------------------- one paper


def download_one(session, rec: dict, out_dir: pathlib.Path, retries: int, backoff: float,
                 elsevier_key: str = "", *, wiley_token: str = "") -> dict:
    """Perform one network acquisition; reuse/recovery are handled by the coordinator."""
    pid = rec["paper_id"]
    path = artifact_path(out_dir, pid)
    secrets = (elsevier_key, wiley_token)
    outcomes = []  # (acq_status, reason, url, retryable)

    def succeeded(body: bytes, url: str) -> dict:
        write_artifact(path, body)
        return dict(paper_id=pid, status="done", acq_status=ACQ_GOT, reason="", path=str(path),
                    url=public_url(url, elsevier_key, wiley_token), format="pdf", file_hash=hashlib.sha256(body).hexdigest())

    def inspect(reply: Reply) -> dict | None:
        body, ctype, status = reply.body, reply.content_type, reply.status
        if _is_preview(reply.headers):
            outcomes.append((ACQ_FORBIDDEN, "preview only (full text not authorized)", reply.url, False))
        elif reply.error:
            label = (ACQ_FORBIDDEN if status in {401, 403} else
                     ACQ_NOT_FOUND if status in {404, 410} else ACQ_MANUAL)
            outcomes.append((label, reply.error, reply.url, _retryable_http(status)))
        elif body and _is_pdf(body):
            return succeeded(body, reply.url)
        elif body and "html" in ctype and _is_paywalled_article_page(body):
            outcomes.append((ACQ_FORBIDDEN, "article page hasAccess=N (no entitlement)", reply.url, False))
        else:
            truncated = "pdf" in ctype or bool(body and body.startswith(b"%PDF-"))
            outcomes.append((ACQ_MANUAL, "not a valid PDF response", reply.url, truncated))
        return None

    for url, headers, params in _candidates(rec, elsevier_key, wiley_token=wiley_token):
        reply = _try_get(session, url, retries, backoff, headers, params, secrets=secrets)
        if WILEY_TDM_HEADER in headers:
            # Keep only the canonical API URL in the ledger, not a signed delivery URL.
            if found := inspect(reply._replace(url=url)):
                return found
            continue
        if found := inspect(reply):
            return found
        body = reply.body
        if (body and not reply.error and "html" in reply.content_type and not _is_preview(reply.headers)
                and not _is_paywalled_article_page(body)):
            citation = _extract_pdf_from_html(body.decode(errors="replace"))
            target = _resolve_url(reply.url, citation.strip()) if citation else ""
            if target and target != reply.url and not _contains_secret(target, *secrets):
                if found := inspect(_try_get(session, target, retries, backoff, secrets=secrets)):
                    return found

    # A temporary failure on any route keeps the paper retryable, even if
    # another route is terminal; separately report the most specific reason.
    order = {label: i for i, label in enumerate(_FAILURE_PRECEDENCE)}
    label, reason, url, _ = next((item for item in outcomes if item[1] == TIMEOUT), None) or min(
        outcomes, key=lambda x: order[x[0]], default=(ACQ_NOT_FOUND, "no usable PDF or landing URL", "", False))
    return dict(paper_id=pid, status="retry" if any(x[3] for x in outcomes) else "terminal",
                acq_status=label, reason=reason, path="", url=public_url(url, elsevier_key, wiley_token), format="")
