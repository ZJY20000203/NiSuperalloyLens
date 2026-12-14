"""Coordinate fixed download batches, checkpointing, and resume across screening profiles.

One batch belongs to one screening profile. Its queue is pinned in SQLite before
any request; every paper commits on completion, so an interrupted batch resumes
exactly where it stopped. Artifacts are shared by all profiles under one root.
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
import pathlib
import re
import sqlite3
from threading import local
import time

import requests

from src.common import run_store
from src.common.paths import DOWNLOAD_ROOT, SCREEN_ROOT
from src.common.progress import Progress
from src.common.redact import redact
from src.screening.runner import resolve_download_profile

from .failures import (
    ACQ_FORBIDDEN, ACQ_MANUAL, ACQ_NOT_FOUND, load_reviews, normalize_acq_status, record_failure, resolve_failure,
)
from .fetch import (
    PROXY_AUTH, TIMEOUT, USER_AGENT, artifact_hash, artifact_paths, candidate_hash, checked_path, download_one,
    resolve_download_proxy,
)
from .store import (
    acquired_index, append_download_summary, import_shared_library, new_status, open_download_state, read_selected,
    recover, result_index, save_download, start_download_batch, valid_acquired,
)

DEFAULT_WORKERS = 10
_OPEN_ITEM_STATUSES = ("queued", "running", "retry")
_FAILURE_TEXT = {ACQ_FORBIDDEN: "access denied", ACQ_NOT_FOUND: "full text not found",
                 ACQ_MANUAL: "full text could not be verified"}


def _result_text(result: dict) -> str:
    status = result["status"]
    if status == "done":
        return f"Success, full text acquired ({result['format'].upper()})"
    reason = _FAILURE_TEXT.get(result["acq_status"], "full text unavailable")
    detail = result.get("reason", "")
    if detail == TIMEOUT:
        reason = "timed out after attempts"
    elif detail in {PROXY_AUTH, "network request failed", "proxy connection failed"} or re.fullmatch(r"HTTP \d{3}", detail):
        reason = detail
    return f"Failed, {reason}{', retryable' if status == 'retry' else ''}"


@dataclass
class _Tally:
    skipped_downloaded: int = 0
    skipped_terminal: int = 0
    recovered: int = 0
    attempted: int = 0
    new_downloads: int = 0
    pending: int = 0
    terminal: int = 0
    verified: dict[str, bool] = field(default_factory=dict)  # paper_id -> shared artifact valid


def _library_root(output_dir: pathlib.Path) -> pathlib.Path:
    root = pathlib.Path(os.path.abspath(output_dir))
    for directory in (root, root / "pdf", root / "xml", root / "state"):
        if directory.resolve() != directory or (directory.exists() and not directory.is_dir()):
            raise ValueError(f"unsafe download directory: {directory}")
    checked_path(root / ".run.lock")
    return root


def _validate(limit, workers, retries, backoff, delay, resume) -> None:
    if not isinstance(workers, int) or workers < 1:
        raise ValueError("--download-workers must be a positive integer")
    if limit is not None and (not isinstance(limit, int) or limit < 1):
        raise ValueError("--max-downloads must be a positive integer")
    if retries < 0 or not all(math.isfinite(value) and value >= 0 for value in (backoff, delay)):
        raise ValueError("retries, backoff, and delay must be finite and nonnegative")
    if resume == (limit is not None):
        raise ValueError("a fixed batch requires either --max-downloads or --resume, not both")


def _set_item_status(db, batch_id: int, paper_id: str, status: str) -> None:
    with db:
        db.execute("UPDATE download_batch_items SET status = ? WHERE batch_id = ? AND paper_id = ?",
                   (status, batch_id, paper_id))


def _resumed_items(db, batch_id: int, roster: list[dict]) -> tuple[list[tuple[dict, str]], int]:
    """Refresh the pinned queue from the latest roster; unfinished papers no longer selected are withdrawn."""
    latest = {rec["paper_id"]: rec for rec in roster}
    items, withdrawn = [], 0
    for pid, status in db.execute("SELECT paper_id, status FROM download_batch_items WHERE batch_id = ? "
                                  "ORDER BY position", (batch_id,)).fetchall():
        if status == "withdrawn":
            continue
        if pid in latest:
            items.append((latest[pid], status))
        elif status in _OPEN_ITEM_STATUSES:
            _set_item_status(db, batch_id, pid, "withdrawn")
            withdrawn += 1
    return items, withdrawn


def _plan(db, root: pathlib.Path, profile: str, items, batch_id: int | None, reviews: dict, tally: _Tally, *,
          elsevier_key: str, wiley_token: str, retry_terminal: bool) -> list[tuple[dict, dict, str]]:
    """Skip verified and unchanged terminal papers, recover finished files, and order the rest."""
    previous_results = result_index(db, profile)
    acquired = acquired_index(db)
    queue = ([], [], [])  # interrupted, never tried or changed routes, unchanged failures
    for rec, item_status in items:
        pid = rec["paper_id"]
        tally.verified[pid] = valid_acquired(root, pid, acquired.get(pid, {}))
        if tally.verified[pid]:
            tally.skipped_downloaded += 1
            if pid in reviews:
                resolve_failure(root, pid)
            if batch_id is not None and item_status != "done":
                _set_item_status(db, batch_id, pid, "done")
            continue
        if item_status == "done":
            continue  # A missing or corrupt earlier file is eligible for a new batch, not this one.
        previous = previous_results.get(pid, {})
        status = previous.get("status")
        route = candidate_hash(rec, elsevier_key, wiley_token=wiley_token)
        same_route = previous.get("candidate_hash") == route
        if not retry_terminal and (item_status == "terminal"
                                   or (item_status is None and status == "terminal" and same_route)):
            tally.skipped_terminal += 1
            continue
        paths = artifact_paths(root / "pdf", pid)
        if status == "running" and (restored := recover(pid, route, previous, paths, root)):
            save_download(db, restored, batch_id, profile)
            tally.verified[pid] = True
            resolve_failure(root, pid)
            tally.recovered += 1
            continue
        priority = 0 if status == "running" else 2 if same_route and status in {"retry", "terminal"} else 1
        queue[priority].append((rec, paths, route))
    return [item for group in queue for item in group]


def _execute(db, root: pathlib.Path, profile: str, batch_id: int, batch, tally: _Tally, progress: Progress, *,
             workers: int, retries: int, backoff: float, delay: float, proxy: str | None,
             elsevier_key: str, wiley_token: str) -> str | None:
    """Download the batch with bounded concurrency; the calling thread alone commits results."""
    worker_state = local()
    batch_label = f"D{batch_id}"
    batch_error = None
    in_flight = {}

    def acquire(rec):
        remaining = getattr(worker_state, "ready_at", 0) - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        started = time.monotonic()
        with requests.Session() as session:
            session.trust_env = False
            if proxy is not None:
                session.proxies.update({"http": proxy, "https": proxy})
            session.headers.update({"User-Agent": USER_AGENT})
            result = download_one(session, rec, root / "pdf", retries, backoff, elsevier_key, wiley_token=wiley_token)
        finished = time.monotonic()
        result["elapsed_s"] = round(finished - started, 3)
        worker_state.ready_at = finished + delay
        return finished, result

    def original_metadata(pid):
        row = db.execute("SELECT metadata_json FROM download_batch_items WHERE batch_id = ? AND paper_id = ?",
                         (batch_id, pid)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def fail(rec, result):
        record_failure(root, rec, result, profile=profile, batch_id=batch_label,
                       original=original_metadata(rec["paper_id"]))

    def commit_finished():
        nonlocal batch_error
        finished, _ = wait(in_flight, return_when=FIRST_COMPLETED)
        completed, error = [], None
        for job in finished:
            rec, route = in_flight.pop(job)
            try:
                when, result = job.result()
            except BaseException as exc:
                error = exc
                if isinstance(exc, Exception):
                    # Never persist arbitrary exception text: it may contain request details or credentials.
                    # Keep the 'running' checkpoint: a file may have reached disk before the exception.
                    fail(rec, dict(paper_id=rec["paper_id"], status="retry", acq_status=ACQ_MANUAL,
                                   reason=f"unexpected download error ({type(exc).__name__})",
                                   path="", format="", url="", candidate_hash=route))
                continue
            completed.append((when, rec, route, normalize_acq_status(result)))
        for _, rec, route, result in sorted(completed, key=lambda item: item[0]):
            if result["path"]:
                result["path"] = pathlib.Path(result["path"]).relative_to(root).as_posix()
            result["candidate_hash"] = route
            if result["status"] != "done":
                fail(rec, result)
            save_download(db, result, batch_id, profile)
            tally.attempted += 1
            if result["status"] == "done":
                tally.verified[rec["paper_id"]] = True
                resolve_failure(root, rec["paper_id"])
                tally.new_downloads += 1
            elif result["status"] == "retry":
                tally.pending += 1
            elif result["status"] == "terminal":
                tally.terminal += 1
            progress.emit("result", f"{tally.attempted}/{len(batch)} papers: {_result_text(result)}, "
                          f"{result['elapsed_s']:.1f} s")
            if result.get("batch_error") == PROXY_AUTH and batch_error is None:
                batch_error = PROXY_AUTH
                progress.emit("error", "Batch paused: proxy authentication required (HTTP 407). "
                              "Check proxy credentials and use --resume. No new requests will be scheduled.")
        if error is not None:
            raise error

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="selected-download") as pool:
        for rec, paths, route in batch:
            if batch_error:
                break
            before = {fmt: artifact_hash(path, fmt) for fmt, path in paths.items()}
            save_download(db, new_status(rec["paper_id"], route, "running", before=before), batch_id, profile)
            in_flight[pool.submit(acquire, rec)] = (rec, route)
            if len(in_flight) == workers:
                commit_finished()
        while in_flight:
            commit_finished()
    return batch_error


def _roster_status(db, root: pathlib.Path, profile: str, roster: list[dict], tally: _Tally, *,
                   elsevier_key: str, wiley_token: str) -> dict:
    """Where every eligible paper of the profile stands after this batch."""
    results = result_index(db, profile)
    acquired = acquired_index(db)
    reviews = load_reviews(root)
    formats = Counter()
    total_pending = needs_review = 0
    for rec in roster:
        pid = rec["paper_id"]
        if pid not in tally.verified:
            tally.verified[pid] = valid_acquired(root, pid, acquired.get(pid, {}))
        result = results.get(pid, {})
        if tally.verified[pid]:
            formats[acquired[pid]["format"]] += 1
        elif (result.get("status") == "terminal"
              and result.get("candidate_hash") == candidate_hash(rec, elsevier_key, wiley_token=wiley_token)):
            needs_review += 1
        else:
            total_pending += 1
    failures = sum(reviews.get(rec["paper_id"], {}).get("status") in {"retryable", "needs_review"} for rec in roster)
    return dict(total_pending=total_pending, needs_review=needs_review, failures=failures,
                pdf=formats["pdf"], xml=formats["xml"])


def _run_batch(selected_path: pathlib.Path, root: pathlib.Path, profile: str, *, limit: int | None = None,
               workers: int = DEFAULT_WORKERS, retries: int = 1, backoff: float = 1.0, delay: float = 1.0,
               elsevier_key: str = "", wiley_token: str = "", retry_terminal: bool = False,
               proxy_mode: str = "direct", proxy_url: str | None = None, resume: bool = False) -> dict:
    """Open (limit) or resume one fixed batch. The caller holds the lock on root."""
    proxy = resolve_download_proxy(proxy_mode, proxy_url)
    _validate(limit, workers, retries, backoff, delay, resume)
    started_at = datetime.now(timezone.utc).isoformat()
    clock = time.monotonic()
    progress = Progress(None, "download")
    keys = dict(elsevier_key=elsevier_key, wiley_token=wiley_token)
    db_path = checked_path(root / "download_state.sqlite3")
    no_batch = {"batch_id": None, "attempted": 0, "pending": 0, "batch_remaining": 0, "complete": True}
    if resume and not db_path.is_file():
        progress.emit("end", "No unfinished download batch. No requests sent.")
        return no_batch

    with closing(open_download_state(db_path)) as db:
        existing = db.execute("SELECT batch_id, deferred FROM download_batches "
                              "WHERE profile = ? AND closed_at IS NULL", (profile,)).fetchone()
        if resume and not existing:
            progress.emit("end", "No unfinished download batch. No requests sent.")
            return no_batch
        if existing and not resume:
            raise ValueError(f"batch D{existing[0]} is unfinished; use --resume before opening a new batch")
        selected_path = checked_path(pathlib.Path(os.path.abspath(selected_path)))
        if not selected_path.is_file():
            raise ValueError("selected.jsonl is missing; run python -m src.screen --export-only first")
        raw_selected = read_selected(selected_path)
        reviews = load_reviews(root)
        roster = [rec for rec in raw_selected if reviews.get(rec["paper_id"], {}).get("status") != "excluded"]
        if existing:
            batch_id, deferred = existing
            items, withdrawn = _resumed_items(db, batch_id, roster)
        else:
            batch_id, deferred, withdrawn = None, 0, 0
            items = [(rec, None) for rec in roster]

        for directory in ("pdf", "xml", "state"):
            (root / directory).mkdir(exist_ok=True)
        summary_path = checked_path(root / "state" / "summary.jsonl")
        tally = _Tally()
        eligible = _plan(db, root, profile, items, batch_id, reviews, tally, retry_terminal=retry_terminal, **keys)
        batch = eligible if resume else eligible[:limit]
        if not resume:
            deferred = len(eligible) - len(batch)
            batch_id = start_download_batch(db, (rec for rec, _, _ in batch), len(roster), deferred, profile)
        label = "download target" if len(raw_selected) != len(roster) else "total selected"
        progress.emit("start", f"Batch D{batch_id}: {label} {len(roster)}, already acquired {tally.skipped_downloaded}, "
                      f"recovered {tally.recovered}, to attempt {len(batch)}.")

        batch_error = _execute(db, root, profile, batch_id, batch, tally, progress, workers=workers, retries=retries,
                               backoff=backoff, delay=delay, proxy=proxy, **keys)

        batch_remaining, = db.execute("SELECT COUNT(*) FROM download_batch_items WHERE batch_id = ? AND status IN "
                                      f"({', '.join('?' * len(_OPEN_ITEM_STATUSES))})",
                                      (batch_id, *_OPEN_ITEM_STATUSES)).fetchone()
        if not batch_remaining:
            with db:
                db.execute("UPDATE download_batches SET closed_at = CURRENT_TIMESTAMP WHERE batch_id = ?", (batch_id,))
        roster_status = _roster_status(db, root, profile, roster, tally, **keys)
        summary = dict(
            selected=len(roster), attempted=tally.attempted, new_downloads=tally.new_downloads,
            skipped=tally.skipped_downloaded + tally.skipped_terminal, skipped_downloaded=tally.skipped_downloaded,
            skipped_terminal=tally.skipped_terminal, recovered=tally.recovered, deferred=deferred,
            pending=tally.pending, terminal=tally.terminal, complete=not batch_remaining,
            selected_raw=len(raw_selected), excluded=len(raw_selected) - len(roster), **roster_status,
            profile=profile, batch_id=f"D{batch_id}", resume=resume, batch_remaining=batch_remaining,
            withdrawn=withdrawn, batch_error=batch_error, started_at=started_at,
            elapsed_s=round(time.monotonic() - clock, 3),
        )
        append_download_summary(summary_path, summary)
        progress.emit("end", f"Batch D{batch_id} summary: newly acquired {tally.new_downloads}; "
                      f"PDF: {summary['pdf']}, XML: {summary['xml']}; left in batch {batch_remaining}, "
                      f"total pending {summary['total_pending']}, needs review {summary['needs_review']}.")
        return summary


def run_download(selected_path: pathlib.Path, *, output_dir: pathlib.Path, profile_name: str, **options) -> dict:
    """Open or resume one fixed batch of a profile's selected.jsonl under the shared library root.

    options: limit, resume, workers, retries, backoff, delay, retry_terminal, proxy_mode, proxy_url,
    elsevier_key, wiley_token (see _run_batch).
    """
    root = _library_root(output_dir)
    with run_store.run_lock(root):
        return _run_batch(pathlib.Path(selected_path), root, profile_name, **options)


def _refresh_review_status(root: pathlib.Path, screen_root: pathlib.Path) -> int:
    """Make review edits visible even on a no-op resume, without changing screening exports."""
    reviews = load_reviews(root)
    global_status = Counter(report["status"] for report in reviews.values())
    by_profile = {}
    for export in sorted(screen_root.glob("*/selected.jsonl")):
        try:
            safe_export = checked_path(pathlib.Path(os.path.abspath(export)))
            if not safe_export.is_file():
                continue
            selected = read_selected(safe_export)
        except (OSError, ValueError, TypeError):
            by_profile[export.parent.name] = {"error": "selected.jsonl could not be read"}
            continue
        statuses = Counter(reviews.get(rec["paper_id"], {}).get("status", "") for rec in selected)
        by_profile[export.parent.name] = {
            "selected_raw": len(selected), "selected": len(selected) - statuses["excluded"],
            "excluded": statuses["excluded"], "needs_review": statuses["needs_review"],
            "retryable": statuses["retryable"], "failures": statuses["needs_review"] + statuses["retryable"],
        }
    needs_review = global_status["needs_review"]
    run_store.write_json(checked_path(root / "state" / "status.json"), {
        "updated_at": datetime.now(timezone.utc).isoformat(), "needs_review": needs_review,
        "retryable": global_status["retryable"], "failures": needs_review + global_status["retryable"],
        "excluded": global_status["excluded"], "profiles": by_profile})
    return needs_review


def run_shared_download(args: dict, elsevier_key: str, *, wiley_token: str = "") -> int:
    """CLI operation: open a batch for the current profile, or resume every open batch. Return the exit code."""
    progress = Progress(None, "download")
    options = dict(args, elsevier_key=elsevier_key, wiley_token=wiley_token)
    root = pathlib.Path(os.path.abspath(DOWNLOAD_ROOT))
    if root.resolve() != root or (root.exists() and not root.is_dir()):
        raise ValueError("unsafe shared download directory")
    if args["resume"] and not root.is_dir():
        progress.emit("end", "No unfinished batches to resume. No download requests sent. 0 papers need review.")
        return 0
    profile = None if args["resume"] else resolve_download_profile()
    root = _library_root(root)
    with run_store.run_lock(root):
        with closing(open_download_state(checked_path(root / "download_state.sqlite3"))) as db:
            import_shared_library(db, root, SCREEN_ROOT)
            open_batches = db.execute("SELECT batch_id, profile FROM download_batches "
                                      "WHERE closed_at IS NULL AND profile <> '' ORDER BY batch_id").fetchall()
        if profile is not None:
            progress.emit("profile", f"Screening profile: {profile.name}")
            summary = _run_batch(profile / "selected.jsonl", root, profile.name, **options)
            _refresh_review_status(root, SCREEN_ROOT)
            return int(bool(summary["batch_remaining"]))
        if not open_batches:
            count = _refresh_review_status(root, SCREEN_ROOT)
            progress.emit("end", f"No unfinished batches to resume. No download requests sent. {count} papers need review.")
            return 0
        unfinished = False
        for batch_id, name in open_batches:
            progress.emit("profile", f"Resuming batch D{batch_id} for screening profile {name}.")
            try:
                directory = run_store.artifact_path(SCREEN_ROOT.resolve(), name)
                summary = _run_batch(directory / "selected.jsonl", root, name, **options)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                progress.emit("error", f"Batch D{batch_id} could not resume: {redact(str(exc))}")
                unfinished = True
                continue
            unfinished |= bool(summary["batch_remaining"])
            if summary.get("batch_error") == PROXY_AUTH:
                break  # The configured proxy is shared by all batches in this invocation.
        count = _refresh_review_status(root, SCREEN_ROOT)
        progress.emit("end", f"Resume checked all available batches. {count} papers need review." if not unfinished
                      else f"Resume stopped with unfinished work. {count} papers need review.")
        return int(unfinished)
