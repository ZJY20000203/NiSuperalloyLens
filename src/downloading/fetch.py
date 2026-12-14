"""Single-paper full-text retrieval, validation, and artifact writes."""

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
from xml.etree import ElementTree as ET

import requests

from src.common import records, run_store
from src.common.artifact_names import safe_name
from src.common.redact import redact
from src.common.urls import host_matches, split_http_url

from .failures import ACQ_FORBIDDEN, ACQ_GOT, ACQ_MANUAL, ACQ_NOT_FOUND

USER_AGENT = "LiteraturePipeline/2.0"
PROXY_AUTH = "proxy authentication required"
TIMEOUT = "request timed out"

ELSEVIER_HOST = "api.elsevier.com"
ELSEVIER_DOI_API = "https://api.elsevier.com/content/article/doi/{doi}"
WILEY_TDM_HOST = "api.wiley.com"
WILEY_TDM_PATH = "/onlinelibrary/tdm/v1/articles/"
WILEY_TDM_HEADER = "Wiley-TDM-Client-Token"
_WILEY_TDM_INTERVAL = 5.0  # WileyLabs TDM client default, shared by all workers.
_WILEY_TDM_LOCK = Lock()
_wiley_tdm_next_at = 0.0

_PROXY_ENV_NAMES = ("LIT_DOWNLOAD_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
_FAILURE_PRECEDENCE = (ACQ_FORBIDDEN, ACQ_MANUAL, ACQ_NOT_FOUND)
_REDIRECTS = {301, 302, 303, 307, 308}
_MAX_HOPS = 6

Candidate = tuple[str, dict[str, str], dict[str, str]]  # url, headers, params


class Reply(NamedTuple):
    """Outcome of one candidate request; body is set only for a complete 200 response."""

    body: bytes | None
    content_type: str
    status: int | None
    error: str
    headers: Mapping
    url: str


def resolve_download_proxy(proxy_mode: str = "direct", proxy_url: str | None = None, *,
                           environ: Mapping[str, str] | None = None) -> str | None:
    """Resolve one explicit HTTP(S) proxy endpoint without exposing it in errors.

    Direct mode is independent of proxy variables. Proxy mode uses the same
    chosen endpoint for HTTP and HTTPS and does not honor implicit bypasses.
    """
    if proxy_mode == "direct":
        if proxy_url is not None:
            raise ValueError("--proxy-url requires --proxy-mode proxy")
        return None
    if proxy_mode != "proxy":
        raise ValueError("proxy mode must be direct or proxy")
    if proxy_url is None:
        env = os.environ if environ is None else environ
        proxy_url = next((env[name] for name in _PROXY_ENV_NAMES if env.get(name)), None)
        if proxy_url is None:
            raise ValueError("proxy mode needs --proxy-url, LIT_DOWNLOAD_PROXY, HTTPS_PROXY, or HTTP_PROXY")
    try:
        if not isinstance(proxy_url, str) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in "\\?#" for c in proxy_url):
            raise ValueError
        parsed = urlsplit(proxy_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.path not in {"", "/"} or parsed.netloc.count("@") > 1
                or (parsed.port is not None and parsed.port < 1)):
            raise ValueError
    except ValueError:
        raise ValueError("invalid download proxy: use an http:// or https:// endpoint with a valid host and optional port") from None
    return proxy_url


# ---------------------------------------------------------------- candidate routes


def _usable_url(url: str) -> bool:
    return split_http_url(url) is not None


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
        add(url, {"Accept": "text/xml"}, {"httpAccept": "text/xml", "view": "FULL"})
    if wiley_token and doi and _is_wiley_article(doi, links):
        add(f"https://{WILEY_TDM_HOST}{WILEY_TDM_PATH}{quote(doi, safe='')}", wiley_tdm=True)
    for link in links:
        if link.get("kind") == "landing":
            add(link["url"])
    if doi:
        add(f"https://doi.org/{quote(doi, safe='/()')}")
    return cands


def candidate_hash(rec: dict, elsevier_key: str, *, wiley_token: str = "") -> str:
    """Fingerprint the routes without the credentials themselves; a new route allows a new attempt."""
    return records.fingerprint({"version": 1, "paper_id": rec["paper_id"], "candidates": [
        [url, headers.get("Accept", "application/pdf"), params]
        for url, headers, params in _candidates(rec, elsevier_key, wiley_token=wiley_token)
    ]})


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
    return status is None or status in {206, 407, 408, 425, 429} or 500 <= status <= 599


def _is_preview(headers) -> bool:
    status = _header(headers, "X-ELS-Status").lower()
    return "limited" in status or "preview" in status


def _transport_failure(exc: requests.RequestException, target: str) -> Reply:
    if isinstance(exc, requests.exceptions.ProxyError):
        # HTTPS CONNECT failures may report the proxy's status only as an exception.
        auth = re.search(r"(?:Tunnel connection failed: 407\b|407 Proxy Authentication Required)", str(exc), re.I)
        return Reply(None, "", 407 if auth else None, PROXY_AUTH if auth else "proxy connection failed", {}, target)
    if isinstance(exc, requests.exceptions.Timeout) or re.search(r"\bread timed out\b", str(exc), re.I):
        # Reading a response can wrap a socket read timeout in ConnectionError.
        return Reply(None, "", None, TIMEOUT, {}, target)
    return Reply(None, "", None, "network request failed", {}, target)


def _status_error(status: int) -> str:
    return PROXY_AUTH if status == 407 else TIMEOUT if status == 408 else f"HTTP {status}"


def _try_get(session, url, retries, backoff, headers=None, params=None) -> Reply:
    """Use bounded redirects; never forward API headers across origins."""
    original_headers = {"Accept": "application/pdf", **(headers or {})}
    wiley_token = original_headers.get(WILEY_TDM_HEADER)
    if wiley_token and not _is_wiley_tdm_url(url):
        raise ValueError("Wiley TDM credentials require the official HTTPS article endpoint")
    secrets = (original_headers.get("X-ELS-APIKey"), wiley_token)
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
            if any(secret and secret in unquote(next_url) for secret in secrets):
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


def _is_full_xml(headers, body: bytes) -> bool:
    # Reject DTDs (including in UTF-16/32) so external or expanding entities
    # cannot reach the parser. A well-formed response needs actual article text.
    if _is_preview(headers) or re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", body.replace(b"\x00", b""), re.I):
        return False
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, LookupError, ValueError):
        return False

    def local(el):
        return el.tag.rsplit("}", 1)[-1]

    if local(root) not in {"full-text-retrieval-response", "article"}:
        return False
    return any(local(el) in {"body", "sections"} and any(text.strip() for text in el.itertext())
               for el in root.iter())


def _is_paywalled_article_page(body: bytes) -> bool:
    return bool(re.search(rb'"hasAccess"\s*:\s*"N"', body))


# ---------------------------------------------------------------- artifacts


def checked_path(path: pathlib.Path) -> pathlib.Path:
    """Do not open or replace a linked artifact or follow a linked output directory."""
    if path.is_symlink() or path.resolve() != path or (path.exists() and not path.is_file()):
        raise ValueError(f"unsafe download artifact path: {path.name}")
    return path


def artifact_paths(pdf_dir: pathlib.Path, paper_id: str) -> dict[str, pathlib.Path]:
    """The PDF lives in <root>/pdf and the XML alternative in its sibling <root>/xml."""
    pdf = pathlib.Path(os.path.abspath(pdf_dir)) / safe_name(paper_id)
    return {"pdf": pdf, "xml": pdf.parent.parent / "xml" / pdf.with_suffix(".xml").name}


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


def artifact_hash(path: pathlib.Path, fmt: str) -> str | None:
    """SHA-256 of a valid on-disk artifact, else None."""
    path = checked_path(path)
    if not path.is_file():
        return None
    body = path.read_bytes()
    if not (_is_pdf(body) if fmt == "pdf" else _is_full_xml({}, body)):
        return None
    return hashlib.sha256(body).hexdigest()


def _public_url(url: str, *secrets: str) -> str:
    # Never persist signed URLs, URL query keys or exception details.
    if not _usable_url(url):
        return ""
    p = urlsplit(url)
    clean = urlunsplit((p.scheme, p.netloc, p.path, "", ""))
    if any(secret and secret in unquote(clean) for secret in secrets):
        return ""
    return redact(clean)


# ---------------------------------------------------------------- one paper


def download_one(session, rec: dict, out_dir: pathlib.Path, retries: int, backoff: float,
                 elsevier_key: str = "", *, wiley_token: str = "") -> dict:
    """Perform one network acquisition; reuse/recovery are handled by the coordinator."""
    pid = rec["paper_id"]
    paths = artifact_paths(out_dir, pid)
    outcomes = []  # (acq_status, reason, url, retryable)

    def succeeded(body: bytes, fmt: str, url: str) -> dict:
        path = paths[fmt]
        write_artifact(path, body)
        return dict(paper_id=pid, status="done", acq_status=ACQ_GOT, reason="", path=str(path),
                    url=_public_url(url, elsevier_key, wiley_token), format=fmt, file_hash=hashlib.sha256(body).hexdigest())

    def inspect(reply: Reply) -> dict | None:
        body, ctype, status = reply.body, reply.content_type, reply.status
        if status == 407:
            return dict(paper_id=pid, status="retry", acq_status=ACQ_MANUAL, reason=PROXY_AUTH,
                        path="", url="", format="", batch_error=PROXY_AUTH)
        if _is_preview(reply.headers):
            outcomes.append((ACQ_FORBIDDEN, "preview only (full text not authorized)", reply.url, False))
        elif reply.error:
            label = (ACQ_FORBIDDEN if status in {401, 403} else
                     ACQ_NOT_FOUND if status in {404, 410} else ACQ_MANUAL)
            outcomes.append((label, reply.error, reply.url, _retryable_http(status)))
        elif body and _is_pdf(body):
            return succeeded(body, "pdf", reply.url)
        elif body and "xml" in ctype and _is_full_xml(reply.headers, body):
            return succeeded(body, "xml", reply.url)
        elif body and "html" in ctype and _is_paywalled_article_page(body):
            outcomes.append((ACQ_FORBIDDEN, "article page hasAccess=N (no entitlement)", reply.url, False))
        else:
            truncated = "pdf" in ctype or bool(body and body.startswith(b"%PDF-"))
            outcomes.append((ACQ_MANUAL, "not a valid full-text response", reply.url, truncated))
        return None

    for url, headers, params in _candidates(rec, elsevier_key, wiley_token=wiley_token):
        reply = _try_get(session, url, retries, backoff, headers, params)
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
            if target and target != reply.url and (found := inspect(_try_get(session, target, retries, backoff))):
                return found

    # A temporary failure on any route keeps the paper retryable, even if
    # another route is terminal; separately report the most specific reason.
    order = {label: i for i, label in enumerate(_FAILURE_PRECEDENCE)}
    label, reason, url, _ = next((item for item in outcomes if item[1] == TIMEOUT), None) or min(
        outcomes, key=lambda x: order[x[0]], default=(ACQ_NOT_FOUND, "no usable PDF or landing URL", "", False))
    return dict(paper_id=pid, status="retry" if any(x[3] for x in outcomes) else "terminal",
                acq_status=label, reason=reason, path="", url=_public_url(url, elsevier_key, wiley_token), format="")
