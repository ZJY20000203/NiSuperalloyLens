"""Resume yearly PDF batches using a pinned roster and a cumulative limit."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
import json
import math
import os
from pathlib import Path
from threading import local
import time

import requests

from src.common import run_store
from src.common.paths import DOWNLOAD_ROOT, SCREEN_ROOT
from src.common.progress import Progress

from .fetch import USER_AGENT, artifact_hash, artifact_path, checked_path, copy_valid_pdf, download_one
from .failures import write_year_failures
from .store import add_batch, latest_batch, open_download_state, rows_for, save_result, terminal_rows_for_year

DEFAULT_WORKERS = 5
MAX_PAPER_ATTEMPTS = 3
_MAX_SQLITE_INT = 2**63 - 1
_PENDING = {"queued", "retry"}


def _check_year(year: int) -> None:
    if type(year) is not int or not 1000 <= year <= 9999:
        raise ValueError("--year must be a four-digit publication year")


def _library_root(path: Path, year: int) -> tuple[Path, Path]:
    root = Path(os.path.abspath(path))
    year_dir = root / str(year)
    pdf_dir = year_dir / "pdf"
    for directory in (root, year_dir, pdf_dir):
        if directory.is_symlink() or directory.resolve() != directory or (
            directory.exists() and not directory.is_dir()
        ):
            raise ValueError(f"unsafe download directory: {directory}")
    checked_path(root / ".run.lock")
    checked_path(year_dir / "failures.jsonl")
    return root, pdf_dir


def _default_source(root: Path) -> Path:
    candidates = sorted(path for path in root.glob("*/relevant.jsonl")
                        if path.is_file() and not path.is_symlink() and not path.parent.is_symlink())
    if not candidates:
        raise ValueError(f"no relevant.jsonl found under {root}; run screening or specify --input")
    if len(candidates) > 1:
        paths = "\n  ".join(str(path) for path in candidates)
        raise ValueError(f"multiple relevant.jsonl files found; specify --input:\n  {paths}")
    return candidates[0]


def _admit(db, batch, root, pdf_dir, limit):
    """Resolve existing PDFs and pin additional queue members before sending requests."""
    bid = batch["id"]
    items = rows_for(db, bid)
    terminal = {row["paper_id"]: row for row in terminal_rows_for_year(db, batch["year"])}
    skipped = 0
    pending, deferred = [], []
    slots = None if limit is None else limit - sum(row["admitted"] for row in items)
    with db:
        db.execute("UPDATE batches SET paper_limit = ? WHERE id = ?", (limit, bid))
        for row in items:
            pid, status = row["paper_id"], row["status"]
            file = artifact_path(pdf_dir, pid)
            digest = artifact_hash(file)
            if digest is None and not file.exists():
                digest = copy_valid_pdf(artifact_path(root / "pdf", pid), file)
            if digest:
                skipped += 1
                data = {"paper_id": pid, "status": "done", "acq_status": "acquired", "format": "pdf",
                        "file_hash": digest, "path": file.relative_to(root).as_posix()}
                prior = json.loads(row["result_json"]) if status == "done" else {}
                if prior.get("file_hash") != digest or prior.get("path") != data["path"]:
                    # Keep admitted unchanged: an existing PDF never uses a new slot.
                    db.execute("UPDATE items SET status = 'done', result_json = ? WHERE batch_id = ? AND paper_id = ?",
                               (json.dumps(data), bid, pid))
                continue
            if status == "terminal":
                continue
            if status == "deferred" and pid in terminal:
                # A new same-year batch must not turn a manual handoff back into network work.
                db.execute("UPDATE items SET status = 'terminal', result_json = ? WHERE batch_id = ? AND paper_id = ?",
                           (terminal[pid]["result_json"], bid, pid))
                continue
            if status == "done":
                status = "queued" if row["admitted"] else "deferred"
                db.execute("UPDATE items SET status = ?, attempts = 0, result_json = NULL "
                           "WHERE batch_id = ? AND paper_id = ?", (status, bid, pid))
            rec = json.loads(row["metadata_json"])
            task = (rec, row["attempts"] if status == "retry" else 0)
            (pending if status in _PENDING else deferred).append(task)
        additions = deferred[:slots]
        db.executemany("UPDATE items SET status = 'queued', admitted = 1 WHERE batch_id = ? AND paper_id = ?",
                       ((bid, rec["paper_id"]) for rec, _ in additions))
    return pending + additions, skipped


def _execute(db, bid, tasks, root, pdf_dir, *, workers, retries, delay, elsevier_key, wiley_token):
    """Commit each completed paper; interrupted work remains queued and recoverable."""
    worker = local()
    def fetch(rec):
        remaining = getattr(worker, "next_at", 0) - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        try:
            with requests.Session() as session:
                session.trust_env = False
                session.headers["User-Agent"] = USER_AGENT
                return download_one(session, rec, pdf_dir, retries, 1.0,
                                    elsevier_key, wiley_token=wiley_token)
        finally:
            worker.next_at = time.monotonic() + delay

    iterator = iter(tasks)
    downloaded = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        inflight = {}

        def submit():
            if task := next(iterator, None):
                rec, attempts = task
                inflight[pool.submit(fetch, rec)] = (rec, attempts)

        for _ in range(min(workers, len(tasks))):
            submit()
        try:
            while inflight:
                done, _ = wait(inflight, return_when=FIRST_COMPLETED)
                for future in done:
                    rec, attempts = inflight.pop(future)
                    result = future.result()
                    if result["status"] == "done":
                        result["path"] = artifact_path(pdf_dir, rec["paper_id"]).relative_to(root).as_posix()
                        downloaded += 1
                    elif result["status"] == "retry" and attempts + 1 >= MAX_PAPER_ATTEMPTS:
                        result.update(status="terminal", reason=f"retry limit reached: {result['reason']}")
                    save_result(db, bid, result, attempted=True)
                    submit()
        finally:
            for future in inflight:
                future.cancel()
    return downloaded


def refresh_manual_downloads(*, year: int, output_dir: Path = DOWNLOAD_ROOT) -> dict:
    """Recognize manually supplied PDFs without opening a download session."""
    _check_year(year)
    root, pdf_dir = _library_root(output_dir, year)
    ledger = checked_path(root / "download_state.sqlite3")
    if not ledger.is_file():
        raise ValueError(f"no download batch for {year}")
    with run_store.run_lock(root), closing(open_download_state(ledger)) as db:
        if latest_batch(db, year) is None:
            raise ValueError(f"no download batch for {year}")
        pdf_dir.mkdir(parents=True, exist_ok=True)
        recognized, remaining = write_year_failures(db, root, year, pdf_dir)
    Progress(None, "download").emit("end", f"{year}: recognized {recognized} manual PDFs; "
                   f"remaining manual downloads {remaining}. No network requests sent.")
    return dict(year=year, recognized=recognized, remaining=remaining)


def run_download(*, year: int, source: Path | None = None, limit: int | None = None, resume: bool = False,
                 workers: int = DEFAULT_WORKERS, retries: int = 1, delay: float = 1.0,
                 output_dir: Path = DOWNLOAD_ROOT,
                 elsevier_key: str = "", wiley_token: str = "") -> dict:
    """Run a new yearly batch, or continue/extend the latest batch for that year."""
    _check_year(year)
    if limit is not None and (type(limit) is not int or not 1 <= limit <= _MAX_SQLITE_INT):
        raise ValueError("--max-downloads must be a positive 64-bit integer")
    if (type(workers) is not int or workers < 1 or type(retries) is not int or retries < 0
            or not math.isfinite(delay) or delay < 0):
        raise ValueError("workers must be positive; retries and delay must be nonnegative")
    if resume and source is not None:
        raise ValueError("omit --input with --resume; the batch uses its saved input")
    if not resume and source is None:
        source = _default_source(SCREEN_ROOT)
    if source is not None:
        source = Path(os.path.abspath(source))
        if source.name != "relevant.jsonl":
            raise ValueError("--input must name relevant.jsonl")
    root, pdf_dir = _library_root(output_dir, year)
    ledger = checked_path(root / "download_state.sqlite3")
    if resume and not ledger.is_file():
        raise ValueError(f"no download batch to resume for {year}")
    progress = Progress(None, "download")
    with run_store.run_lock(root), closing(open_download_state(ledger)) as db:
        batch = latest_batch(db, year)
        if resume:
            if batch is None:
                raise ValueError(f"no download batch to resume for {year}")
            saved = batch["paper_limit"]
            if limit is not None and (saved is None or limit < saved):
                raise ValueError("--max-downloads cannot be lowered on resume (including an unlimited batch)")
            limit = saved if limit is None else limit
        else:
            if batch is not None and any(row["status"] in _PENDING for row in rows_for(db, batch["id"])):
                raise ValueError(f"the latest {year} batch has unfinished work; use --resume")
            batch = add_batch(db, year, source, limit)
            progress.emit("start", f"Input: {source}")
        bid = batch["id"]
        pdf_dir.mkdir(parents=True, exist_ok=True)
        tasks, skipped = _admit(db, batch, root, pdf_dir, limit)
        progress.emit("start", f"{year} batch D{bid}: {len(tasks)} PDFs to attempt.")
        try:
            downloaded = _execute(db, bid, tasks, root, pdf_dir, workers=workers, retries=retries, delay=delay,
                                  elsevier_key=elsevier_key, wiley_token=wiley_token)
        finally:
            _, manual = write_year_failures(db, root, year, pdf_dir)
        items = rows_for(db, bid)
        pending = sum(row["status"] in _PENDING for row in items)
        deferred = sum(row["status"] == "deferred" for row in items)
        unknown = batch["unknown_year"]
        progress.emit("end", f"{year} batch D{bid}: skipped {skipped} existing PDFs; downloaded {downloaded}; "
                      f"manual download {manual}; pending {pending}; beyond limit {deferred}; missing/invalid year {unknown}.")
        return dict(year=year, batch_id=bid, skipped=skipped, downloaded=downloaded, manual=manual,
                    pending=pending, deferred=deferred, unknown_year=unknown)
