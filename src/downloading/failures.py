"""Shared, reviewable download failures.

Only the top-level status and review_note are intended for manual edits.
Use excluded to suppress a paper and needs_review or retryable to reopen it.
The original snapshot and attempt log belong to the downloader. Resolved
reports leave the active set without being deleted.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlunsplit
from uuid import uuid4

from src.common import records, run_store
from src.common.urls import split_http_url

_STATUSES = {"retryable", "needs_review", "excluded"}
_FAILURE_STATUS = {"retry": "retryable", "terminal": "needs_review"}
ACQ_GOT = "acquired"
ACQ_FORBIDDEN = "access_denied"
ACQ_NOT_FOUND = "not_found"
ACQ_MANUAL = "manual_review"
_LEGACY_ACQ_STATUS = {
    "已获取": ACQ_GOT,
    "权限不足": ACQ_FORBIDDEN,
    "未找到": ACQ_NOT_FOUND,
    "需人工处理": ACQ_MANUAL,
}
_REPORT_NAME = re.compile(r"paper_[0-9a-f]{64}\.json")
_INLINE_URL = re.compile(r"https?://[^\s<>\"']+", re.I)
_SECRET = re.compile(
    r"(?<![\w-])((?:x-els-)?api[-_]?key|key|(?:access[-_]?|refresh[-_]?|inst)?token|"
    r"authorization|proxy-authorization|password|session[-_]?id|cookie|signature|sig|"
    r"x-amz-[\w-]+|x-goog-[\w-]+)\s*[:=]\s*(?:(?:bearer|basic)\s+)?[^\s&;#<>,\"']+",
    re.I,
)


def normalize_acq_status(row: dict) -> dict:
    """Canonicalize known legacy acquisition labels without changing free text."""
    status = row.get("acq_status")
    if isinstance(status, str) and status in _LEGACY_ACQ_STATUS:
        return {**row, "acq_status": _LEGACY_ACQ_STATUS[status]}
    return row


def normalize_report_acq_status(report: dict) -> dict:
    return {**normalize_acq_status(report), "attempts": [
        normalize_acq_status(attempt) if isinstance(attempt, dict) else attempt
        for attempt in report["attempts"]
    ]}


def _public_url(value) -> str:
    """Scheme, host and path only; '' when even those carry something secret."""
    parts = split_http_url(value.strip()) if isinstance(value, str) else None
    if parts is None or _SECRET.search(unquote(parts.netloc)) or _SECRET.search(unquote(parts.path)):
        return ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _clean_text(value) -> str:
    if not isinstance(value, str):
        return ""

    def strip_url(match: re.Match) -> str:
        raw = match[0]
        trimmed = raw.rstrip(".,;)]}")
        return (_public_url(trimmed) or "[redacted URL]") + raw[len(trimmed):]

    return _SECRET.sub(lambda m: f"{m[1]}=[redacted]", _INLINE_URL.sub(strip_url, value))


def sanitize_metadata(rec: dict) -> dict:
    """Snapshot bibliographic fields only; never copy provider payloads or headers."""
    clean = {}
    for key in ("paper_id", "title", "abstract", "journal", "doc_type", "source", "source_db",
                "metadata_source", "publisher", "book_title", "label", "source_batch", "input_hash"):
        if isinstance(rec.get(key), str):
            clean[key] = _clean_text(rec[key])
    if isinstance(rec.get("year"), str):
        clean["year"] = _clean_text(rec["year"])
    elif type(rec.get("year")) is int:
        clean["year"] = rec["year"]
    for key in ("authors", "sources"):
        value = rec.get(key)
        if isinstance(value, str):
            clean[key] = _clean_text(value)
        elif isinstance(value, (list, tuple)):
            clean[key] = [_clean_text(item) for item in value if isinstance(item, str)]
    if isinstance(rec.get("open_access"), bool):
        clean["open_access"] = rec["open_access"]

    # A clean DOI remains useful even when there are no surviving landing URLs.
    doi_inputs = {"paper_id": clean.get("paper_id", ""), "doi": _clean_text(rec.get("doi"))}
    doi = records.doi_for({key: value.split("?", 1)[0].split("#", 1)[0]
                           for key, value in doi_inputs.items()})
    if doi:
        clean["doi"] = doi

    for key in ("url", "pdf_url", "source_url"):
        if url := _public_url(rec.get(key)):
            clean[key] = url
    for key in ("links", "source_links"):
        value = rec.get(key)
        if not isinstance(value, (list, tuple)):
            continue
        links = []
        for item in value:
            if isinstance(item, str) and (url := _public_url(item)):
                link = url
            elif isinstance(item, dict) and (url := _public_url(item.get("url"))):
                link = {"url": url}
                if isinstance(item.get("kind"), str):
                    link["kind"] = _clean_text(item["kind"])
            else:
                continue
            links.append(link)
        clean[key] = links
    return clean


def _report_name(paper_id: str) -> str:
    if not isinstance(paper_id, str) or not paper_id.strip():
        raise ValueError("download failure requires a nonempty paper_id")
    digest = hashlib.sha256(paper_id.encode("utf-8")).hexdigest()
    return f"paper_{digest}.json"


def _root(root: Path) -> Path:
    # Canonicalize relative components without silently following symlinked roots.
    root = Path(os.path.abspath(root))
    directory = run_store.artifact_path(root, "failures")
    if directory.exists() and not directory.is_dir():
        raise ValueError("failure reports path is not a directory")
    return root


def _file(root: Path, relative: str) -> Path:
    path = run_store.artifact_path(root, relative)
    if path.exists() and not path.is_file():
        raise ValueError(f"invalid failure reports file: {path.name}")
    return path


def _load(path: Path) -> dict | None:
    try:
        report = run_store.read_object(path)
    except FileNotFoundError:
        return None
    paper_id = report.get("paper_id")
    if (not isinstance(paper_id, str) or not paper_id.strip() or _report_name(paper_id) != path.name
            or not isinstance(report.get("status"), str) or report["status"] not in _STATUSES
            or not isinstance(report.get("review_note"), str)
            or not isinstance(report.get("original"), dict) or not isinstance(report.get("attempts"), list)):
        raise ValueError(f"invalid active failure report: {path.name}")
    return normalize_report_acq_status(report)


def load_reviews(root: Path) -> dict:
    """Read active reports keyed by exact paper ID; never look in history."""
    root = _root(root)
    reviews = {}
    for path in sorted((root / "failures").glob("*.json")):
        if not _REPORT_NAME.fullmatch(path.name):
            continue
        if (report := _load(_file(root, f"failures/{path.name}"))) is not None:
            reviews[report["paper_id"]] = report
    return reviews


def _migration_recorded(root: Path, name: str, previous: dict | None, migration_id: str) -> bool:
    def contains(report: dict) -> bool:
        return any(isinstance(attempt, dict) and attempt.get("migration_id") == migration_id
                   for attempt in report.get("attempts", []))

    if previous is not None and contains(previous):
        return True
    history = run_store.artifact_path(root, "failures/history")
    if history.exists() and not history.is_dir():
        raise ValueError("failure report history path is not a directory")
    for path in history.glob(f"{Path(name).stem}_*.json"):
        archived = run_store.read_object(_file(root, f"failures/history/{path.name}"))
        if contains(archived):
            return True
    return False


def _recommendation(result: dict) -> str:
    reason = str(result.get("reason", "")).casefold()
    category = str(result.get("acq_status", ""))
    if "proxy authentication" in reason or reason == "http 407":
        return "Verify the proxy credentials and resume the unfinished batch."
    if result.get("status") == "retry":
        if "429" in reason or "rate limit" in reason:
            return "Wait for the provider's rate limit to reset, reduce concurrency, and resume the batch."
        if "unexpected download error" in reason:
            return "Check the reported error type and local file or network configuration, then resume the batch."
        return "Check network and provider availability, then resume the unfinished batch."
    if category == ACQ_FORBIDDEN or any(word in reason for word in ("entitlement", "not authorized", "http 401", "http 403")):
        return "Open the publisher landing page using authorized institutional access, or add a lawful full-text link. If access is unavailable, mark this record excluded."
    if category == ACQ_NOT_FOUND or any(word in reason for word in ("no usable", "http 404", "http 410")):
        return "Search by title and authors in the original source or a repository; verify the citation and add a working lawful full-text link."
    return "Open the original source to distinguish full text from a preview or malformed response, and add a verified full-text link if available."


def record_failure(root: Path, rec: dict, result: dict, *, profile: str, batch_id: str,
                   original: dict | None = None) -> None:
    """Append an acquisition attempt and freeze source metadata on first failure."""
    result = normalize_acq_status(result)
    paper_id = rec.get("paper_id")
    name = _report_name(paper_id)
    outcome = result.get("status")
    if not isinstance(outcome, str) or outcome not in _FAILURE_STATUS:
        raise ValueError("download failure outcome must be retry or terminal")
    if result.get("paper_id", paper_id) != paper_id:
        raise ValueError("download failure paper_id does not match acquisition result")
    migration_id = result.get("migration_id")
    if migration_id is not None and (not isinstance(migration_id, str)
                                     or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", migration_id)):
        raise ValueError("invalid download failure migration ID")
    root = _root(root)
    directory = _file(root, "failures/.run.lock").parent
    with run_store.run_lock(directory, timeout=10):
        path = _file(root, f"failures/{name}")
        previous = _load(path)
        if migration_id is not None and _migration_recorded(root, name, previous, migration_id):
            return
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        if migration_id is not None and isinstance(result.get("historical_timestamp"), str):
            try:
                historical = datetime.fromisoformat(result["historical_timestamp"])
                now = (historical if historical.tzinfo else historical.replace(tzinfo=timezone.utc)).isoformat()
            except ValueError:
                pass
        if previous is None:
            snapshot = sanitize_metadata(rec if original is None else original)
            snapshot["paper_id"] = _clean_text(paper_id)
            attempts = []
            first_failed_at = now
            status, note = _FAILURE_STATUS[outcome], ""
        else:
            snapshot = previous["original"]
            attempts = previous["attempts"]
            first_failed_at = previous.get("first_failed_at", now)
            status = "excluded" if previous["status"] == "excluded" else _FAILURE_STATUS[outcome]
            note = previous["review_note"]
        attempt = {"timestamp": now, "profile": _clean_text(profile), "batch_id": _clean_text(str(batch_id)),
                   "status": outcome, "acq_status": _clean_text(result.get("acq_status")),
                   "reason": _clean_text(result.get("reason")), "url": _public_url(result.get("url")),
                   "recommendation": _recommendation(result)}
        elapsed = result.get("elapsed_s")
        if type(elapsed) in {int, float} and math.isfinite(elapsed) and elapsed >= 0:
            attempt["elapsed_s"] = elapsed
        if migration_id is not None:
            attempt["migration_id"] = migration_id
            if previous is not None:
                # An imported historical row is evidence, not a new outcome or review decision.
                run_store.write_json(path, {**previous, "attempts": [*attempts, attempt]})
                return
        run_store.write_json(path, {**snapshot, "paper_id": paper_id, "status": status, "review_note": note,
                                    "first_failed_at": first_failed_at, "last_failed_at": now,
                                    **{key: attempt[key] for key in ("acq_status", "reason", "url", "recommendation")},
                                    "original": snapshot, "latest_metadata": sanitize_metadata(rec),
                                    "attempts": [*attempts, attempt]})


def resolve_failure(root: Path, paper_id: str) -> None:
    """Atomically archive a successful paper's active report, if it has one."""
    name = _report_name(paper_id)
    root = _root(root)
    path = _file(root, f"failures/{name}")
    if not path.exists():
        return
    directory = _file(root, "failures/.run.lock").parent
    with run_store.run_lock(directory, timeout=10):
        path = _file(root, f"failures/{name}")
        if not path.exists():
            return
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        archive_name = f"{path.stem}_{timestamp}_{uuid4().hex}.json"
        archive = _file(root, f"failures/history/{archive_name}")
        archive.parent.mkdir(exist_ok=True)
        run_store.replace_file(path, archive)
