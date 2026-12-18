"""Collect metadata from literature providers with page-level continuation."""

from __future__ import annotations

from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import datetime as _dt
import pathlib
from threading import Event
from time import monotonic
from typing import Callable, NamedTuple

from src.collection import corpus
from src.collection.adapters import ADAPTERS, Adapter, Page, ScopusAdapter, ScopusCursorStopped
from src.collection.providers import elsevier_scopus
from src.collection.providers.springer_meta import SpringerPageRejected
from src.collection.query import SearchSpec, translate
from src.collection.settings import REQUIRED_SETTINGS, SETTING_NAMES, batch_spec, saved_batch_config
from src.common import records, run_store
from src.common.paths import COLLECT_ROOT
from src.common.progress import Progress, grid
from src.common.redact import redact

__all__ = ["COLLECT_ROOT", "SETTING_NAMES", "collect_batch"]

_PENDING_PAGE = "pending_page"
_HEADER_KEYS = ("key", "status", "records_before_dedupe", "records_after_dedupe", "complete",
                "config", "schema_version", "config_hash")
_COVERAGE_PRECEDENCE = ("incomplete", "max_results", "unknown", "exhausted")


def _in_year_window(year: str, spec: SearchSpec) -> bool:
    if spec.year_from is None and spec.year_to is None:
        return True
    if len(year) != 4 or not year.isascii() or not year.isdigit():
        return False
    value = int(year)
    return (spec.year_from is None or value >= spec.year_from) and (spec.year_to is None or value <= spec.year_to)


# ---------------------------------------------------------------- page fetching (worker threads)


class _PageResult(NamedTuple):
    page: Page
    rows: list[dict]
    started_at: float
    request_elapsed: float
    lookups: dict[str, float]


def _complete_scopus_record(raw: dict, record: dict, year_in_window: bool, attempted_eids: set[str],
                            lookups: dict[str, float]) -> dict:
    """Try to recover missing text or a usable year, with at most one detail request per EID."""
    eid = records.scopus_eid(raw.get("eid"))
    recoverable = record["doc_type"] not in records.EXCLUDED_DOC_TYPES
    needs_text = recoverable and (not record["title"] or not record["abstract"])
    if eid and eid not in attempted_eids and (needs_text or not year_in_window):
        attempted_eids.add(eid)
        kind, lookup = "metadata", elsevier_scopus.enrich_by_eid
    elif not eid and year_in_window and recoverable and not record["abstract"] and records.doi_for(record):
        kind, lookup = "abstracts", elsevier_scopus.fill_abstract
    else:
        return record
    started = monotonic()
    record = records.normalize(lookup(dict(raw)), "scopus")
    lookups[kind] = lookups.get(kind, 0.0) + monotonic() - started
    return record


def _fetch_page(source: str, adapter: Adapter | ScopusAdapter, spec: SearchSpec, current: dict,
                progress: Progress, stopping: Event, attempted_eids: set[str]) -> _PageResult:
    """Fetch and normalize one page. Shared data and checkpoints belong to the coordinator."""
    if stopping.is_set():
        raise InterruptedError("collection stopped")
    with progress.waiting(f"Fetching {source} page after {current['fetched']} records", compact=True, source=source):
        started_at = monotonic()
        page = adapter.fetch_page(current["native_query"], spec, current["next_cursor"], fetched=current["fetched"])
        request_elapsed = monotonic() - started_at
        lookups: dict[str, float] = {}
        rows = []
        for raw in page.records:
            if stopping.is_set():
                raise InterruptedError("collection stopped")  # Do not start further detail requests.
            record = records.normalize(raw, source)
            year_in_window = _in_year_window(record.get("year", ""), spec)
            if not year_in_window and record.get("year"):
                continue  # Known to fall outside the requested years: not worth enriching.
            if source == "scopus":
                record = _complete_scopus_record(raw, record, year_in_window, attempted_eids, lookups)
            if _in_year_window(record.get("year", ""), spec):
                rows.append(record)
    return _PageResult(page, rows, started_at, request_elapsed, lookups)


# ---------------------------------------------------------------- coordinator (main thread)


def _page_message(source: str, page_number: int, counts: str, result: _PageResult) -> str:
    message = f"{source} page {page_number}: {counts}; elapsed: {monotonic() - result.started_at:.1f}s"
    if result.lookups:
        details = [f"request: {result.request_elapsed:.1f}s"]
        details += [f"{kind}: {result.lookups[kind]:.1f}s" for kind in ("abstracts", "metadata") if kind in result.lookups]
        message += f" ({', '.join(details)})"
    return message


def _failure_advice(error: Exception) -> str:
    if isinstance(error, ScopusCursorStopped):
        return "cursor rejected or stopped; verify cursor access before starting a new batch"
    if isinstance(error, SpringerPageRejected):
        return f"{error}; checkpoint saved; check the provider before retrying this offset"
    return "checkpoint saved, can resume"


def _initial_source_state(source: str, spec: SearchSpec) -> dict:
    translation = translate(spec.query, source)
    return {"key": f"source:{source}", "native_query": translation.native, "warnings": translation.warnings,
            "next_cursor": ADAPTERS[source].initial_cursor, "fetched": 0, "in_window": 0}


def _collect_sources(sources: list[str], spec: SearchSpec, run_dir: pathlib.Path, state: dict, progress: Progress,
                     search_workers: int, *, commit_page: Callable[[dict, list[dict]], int]) -> None:
    """Fetch sources concurrently, each strictly page by page; a page is committed before the next is requested."""
    queued = deque()
    for source in sources:
        previous = state.get(f"source:{source}")
        if previous and previous["status"] == "done":
            progress.emit("source_reused", f"{source} already completed, skipped", source=source, fetched=previous["fetched"])
        else:
            queued.append(source)
    if not queued:
        return

    workers = min(search_workers, len(queued))
    stopping = Event()
    pending = {}
    attempted_eids: set[str] = set()  # Only the Scopus worker uses this set, one page at a time.

    def save(current: dict) -> None:
        run_store.save_state(run_dir, current)
        state[current["key"]] = current

    def fail(source: str, current: dict, error: Exception) -> None:
        blocked = isinstance(error, (ScopusCursorStopped, SpringerPageRejected))
        save(dict(current, status="partial" if current["fetched"] else "failed", error=redact(str(error)),
                  non_resumable=blocked))
        progress.emit("source_failed", f"{source} failed ({type(error).__name__}); {_failure_advice(error)}",
                      source=source, error_type=type(error).__name__)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="literature-search") as pool:
        def submit(source: str, current: dict) -> None:
            adapter = ADAPTERS[source]
            if adapter.backend is not None:
                try:
                    backend = adapter.backend()
                    if current.get("backend", backend) != backend:
                        raise ValueError(f"{source} backend changed; restore the original credentials or start a new run")
                except Exception as exc:
                    fail(source, current, exc)
                    return
                if "backend" not in current:
                    current = dict(current, backend=backend)
                    save(current)  # Pin before the first request: a crash may leave that page in metadata.
            task = pool.submit(_fetch_page, source, adapter, spec, current, progress, stopping, attempted_eids)
            pending[task] = (source, current)

        def commit(source: str, current: dict, result: _PageResult) -> None:
            page = result.page
            current = dict(current, next_cursor=page.next_cursor, fetched=current["fetched"] + len(page.records),
                           in_window=current["in_window"] + len(result.rows), status="done" if page.done else "running",
                           pages_saved=current.get("pages_saved", 0) + 1)
            if page.total is not None:
                current["total_hits"] = page.total
            if page.end_reason is not None:
                current["end_reason"] = page.end_reason
            unique = commit_page(current, result.rows)
            counts = f"{current['fetched']}/{spec.max_results} records"
            progress.emit("page_saved", _page_message(source, current["pages_saved"], counts, result), source=source,
                          received=len(page.records), fetched=current["fetched"], unique=unique, source_done=page.done)
            if not page.done:
                submit(source, current)  # Only after this cursor has been durably saved.

        try:
            while queued or pending:
                while queued and len(pending) < workers:
                    source = queued.popleft()
                    current = dict(state.get(f"source:{source}") or _initial_source_state(source, spec))
                    current.pop("error", None)
                    current.pop("non_resumable", None)
                    current["status"] = "running"
                    save(current)
                    submit(source, current)
                if not pending:
                    break
                # A timed wait lets the coordinator handle Ctrl+C even on Windows.
                finished, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                for future in finished:
                    source, current = pending.pop(future)
                    try:
                        result = future.result()
                    except Exception as exc:
                        fail(source, current, exc)
                    else:
                        commit(source, current, result)
        finally:
            stopping.set()
            for future in pending:
                future.cancel()


# ---------------------------------------------------------------- batch state


def _batch_path(root: pathlib.Path, value: pathlib.Path) -> pathlib.Path:
    candidate = root / value if len(value.parts) == 1 and not value.anchor else value.absolute()
    if candidate.parent.resolve() != root or candidate.resolve().parent != root or candidate.is_symlink():
        raise ValueError("--collect-dir must name a direct batch directory under output/collects")
    return root / candidate.name


def _allocate_batch(root: pathlib.Path) -> pathlib.Path:
    """Reserve YYYY-MM-DD_Cn with an exclusive mkdir, which also works across processes."""
    root.mkdir(parents=True, exist_ok=True)
    day = _dt.date.today().isoformat()
    index = 1
    while True:
        path = root / f"{day}_C{index}"
        try:
            path.mkdir()
        except FileExistsError:
            index += 1
        else:
            return path


def _ordered_header(header: dict) -> dict:
    keys = dict.fromkeys((*_HEADER_KEYS, *header))
    return {key: header[key] for key in keys if key in header}


def _source_rows(state: dict, sources: list[str]) -> list[dict]:
    return [state[f"source:{source}"] for source in sources]


def _batch_counts(state: dict) -> int:
    return sum(row["in_window"] for key, row in state.items() if key.startswith("source:"))


def _source_coverage(row: dict) -> str:
    return (row.get("end_reason") or "unknown") if row.get("status") == "done" else "incomplete"


def _batch_coverage(state: dict, sources: list[str]) -> str:
    reasons = {_source_coverage(row) for row in _source_rows(state, sources)}
    return next(reason for reason in _COVERAGE_PRECEDENCE if reason in reasons)


def _year_counts(by_id: dict[str, dict]) -> dict[str, int]:
    return dict(sorted(Counter(row.get("year") or "unknown" for row in by_id.values()).items()))


def _year_summary(progress: Progress, counts: dict[str, int], spec: SearchSpec) -> None:
    if spec.year_from is None or spec.year_to is None or spec.year_to - spec.year_from >= 30:
        return
    rows = [f"{year}: {counts.get(str(year), 0)}" for year in range(spec.year_from, spec.year_to + 1)]
    progress.emit("coverage_summary", grid("Deduplicated records per year in this batch:", rows))


def _checkpoint_page(path: pathlib.Path, state: dict, by_id: dict, pending: dict) -> None:
    """Apply a saved provider page once, even if the metadata snapshot already contains it."""
    if pending["records"]:
        # Pending pages can predate additive record fields such as doc_type.
        corpus.merge_into(by_id, map(records.read_record, pending["records"]))
        corpus.write_metadata(path / "metadata.jsonl", by_id)
    source = pending["source"]
    state[source["key"]] = source
    state["collect"] = dict(state["collect"], records_before_dedupe=_batch_counts(state),
                            records_after_dedupe=len(by_id))
    state.pop(_PENDING_PAGE, None)
    # Publish the new source cursor and remove the pending page in the same snapshot.
    run_store.write_jsonl(path / "state.jsonl", state.values())


def _extend_batch_limit(path: pathlib.Path, state: dict, config: dict, new_maximum: int) -> dict:
    """Reopen capped sources at a higher --max-results; exhausted sources stay closed."""
    old_maximum = config["max_results_per_source"]
    new_config = dict(config, max_results_per_source=new_maximum)
    batch_spec(new_config)
    reopen = {}
    can_continue = False
    for source in config["sources"]:
        key = f"source:{source}"
        row = state.get(key, {})
        reason = _source_coverage(row)
        if reason not in ("max_results", "incomplete"):
            continue
        if row.get("non_resumable"):
            raise ValueError(f"{source} has no usable continuation; increasing --max-results cannot fix it")
        if reason == "max_results":
            if row.get("next_cursor") in (None, ADAPTERS[source].initial_cursor):
                raise ValueError(f"{source} has no saved next page; start a new batch")
            if row["fetched"] != old_maximum:
                raise ValueError(f"{source} has an inconsistent capped checkpoint")
            reopened = dict(row, status="running")
            reopened.pop("end_reason", None)
            reopen[key] = reopened
        can_continue = True
    if not can_continue:
        raise ValueError("No capped or unfinished source to continue at a higher limit")
    header = state["collect"]
    proposed = dict(state, **reopen)
    proposed["collect"] = _ordered_header(dict(
        header, config=new_config, config_hash=records.fingerprint(new_config),
        limit_history=[*header.get("limit_history", [old_maximum]), new_maximum],
        status="running", complete=False, search_coverage="incomplete",
    ))
    run_store.write_jsonl(path / "state.jsonl", proposed.values())
    state.update(proposed)
    return new_config


def _new_batch(root: pathlib.Path, requested: pathlib.Path | None, supplied: dict) -> tuple[pathlib.Path, dict]:
    if requested is not None:
        raise ValueError("--collect-dir can only be used with --resume")
    missing = [flag for key, flag in REQUIRED_SETTINGS.items() if supplied[key] is None]
    if missing:
        raise ValueError(f"required for a new collection: {', '.join(missing)}")
    if supplied["search_workers"] is None:
        if len(supplied["sources"]) != 1:
            raise ValueError("--search-workers is required when collecting from multiple sources")
        supplied = dict(supplied, search_workers=1)
    batch_spec(supplied)  # Validate before reserving a directory.
    path = _allocate_batch(root)
    return path, dict(supplied, collect_dir=path.name)


def _resumed_config(state: dict, path: pathlib.Path, supplied: dict) -> dict:
    header = state.get("collect")
    if not header:
        raise ValueError(f"no resumable collection state in {path}")
    config = saved_batch_config(header, path)
    for key, flag in SETTING_NAMES.items():
        if supplied[key] is None:
            continue
        if key == "max_results_per_source":
            if supplied[key] < config[key]:
                raise ValueError("--max-results cannot be lowered on resume")
        elif supplied[key] != config[key]:
            raise ValueError(f"{flag} differs from the saved configuration; start a new collection")
    return config


# ---------------------------------------------------------------- public entry


def collect_batch(root: pathlib.Path, requested: pathlib.Path | None, resume: bool, supplied: dict) -> bool:
    """Create or resume one batch, then rebuild the corpus. Return True when the batch completed."""
    started_at = monotonic()
    root = root.resolve()
    if resume:
        if requested is None:
            raise ValueError("--resume requires an explicit --collect-dir")
        path = _batch_path(root, requested)
        if not (path / "state.jsonl").is_file():
            raise ValueError(f"no resumable collection state in {path}")
    else:
        path, config = _new_batch(root, requested, supplied)

    with run_store.run_lock(path):
        state = run_store.read_state(path)
        if resume:
            config = _resumed_config(state, path, supplied)
        else:
            state["collect"] = _ordered_header(dict(
                key="collect", status="running", records_before_dedupe=0, records_after_dedupe=0,
                complete=False, config=config, schema_version=records.SCHEMA_VERSION,
                config_hash=records.fingerprint(config),
            ))
            run_store.save_state(path, state["collect"])
        spec = batch_spec(config)

        metadata_path = path / "metadata.jsonl"
        if not metadata_path.exists():
            if state["collect"]["status"] == "done" or any(key.startswith("source:") for key in state):
                raise FileNotFoundError(f"missing collection metadata: {metadata_path}")
            corpus.write_metadata(metadata_path, {})
        by_id = corpus.load_metadata(metadata_path)
        if _PENDING_PAGE in state:
            _checkpoint_page(path, state, by_id, state[_PENDING_PAGE])

        old_maximum = spec.max_results
        new_maximum = supplied.get("max_results_per_source") if resume else None
        if new_maximum is not None and new_maximum > old_maximum:
            config = _extend_batch_limit(path, state, config, new_maximum)
            spec = batch_spec(config)

        sources, workers = config["sources"], config["search_workers"]
        raw_before = sum(state.get(f"source:{source}", {}).get("fetched", 0) for source in sources)
        progress = Progress(None, "collect")
        if resume:
            increased = f"; limit raised from {old_maximum} to {spec.max_results}" if spec.max_results > old_maximum else ""
            progress.emit("stage_start", f"Resuming search: {len(sources)} sources, "
                          f"concurrent source workers = {workers}, {len(by_id)} existing records{increased}")
        else:
            progress.emit("stage_start", f"Starting search across {len(sources)} sources, "
                          f"concurrent source workers = {workers}, max {spec.max_results} results per source")
        if state["collect"]["status"] not in ("running", "done"):
            state["collect"] = dict(state["collect"], status="running")
            run_store.save_state(path, state["collect"])

        def commit_page(source: dict, page_rows: list[dict]) -> int:
            pending = dict(key=_PENDING_PAGE, source=source, records=page_rows)
            run_store.save_state(path, pending)
            _checkpoint_page(path, state, by_id, pending)
            return len(by_id)

        _collect_sources(sources, spec, path, state, progress, workers, commit_page=commit_page)
        source_rows = _source_rows(state, sources)
        statuses = [row["status"] for row in source_rows]
        complete = all(status == "done" for status in statuses)
        coverage = _batch_coverage(state, sources)
        counts_by_year = _year_counts(by_id)
        raw_fetched = sum(row["fetched"] for row in source_rows)
        final = dict(state["collect"],
                     status="done" if complete else "partial" if any(s in ("done", "partial") for s in statuses) else "failed",
                     records_before_dedupe=_batch_counts(state), records_after_dedupe=len(by_id), complete=complete,
                     search_coverage=coverage, raw_fetched=raw_fetched, year_counts=counts_by_year)
        if final != state["collect"]:
            run_store.save_state(path, final)
        if not complete:
            hint = ("pagination cannot continue as configured; see source error above"
                    if any(row.get("non_resumable") for row in source_rows)
                    else f"resume with --collect-dir {path.name} --resume")
            _year_summary(progress, counts_by_year, spec)
            progress.emit("stage_end", f"Search partial: {statuses.count('done')}/{len(statuses)} sources completed; "
                          f"{len(by_id)} records after deduplication; {hint}")
            return False

    corpus_started = monotonic()
    try:
        corpus_size, excluded, batch_excluded = corpus.update_corpus(root)
    except (ValueError, OSError, RuntimeError) as exc:
        progress.emit("corpus_failed", f"Collection completed but corpus update failed: {redact(str(exc))}; "
                      f"resume with --collect-dir {path.name} --resume")
        return False
    finished_at = monotonic()
    count = f"{raw_fetched - raw_before} new raw records" if resume else f"{raw_fetched} raw matches"
    _year_summary(progress, counts_by_year, spec)
    progress.emit("corpus_excluded", f"Substandard records: {batch_excluded[path]} in this batch; not in corpus total: {excluded};"
                  f" batch report: {path.name}/{corpus.SUBSTANDARD}")
    if coverage == "exhausted":
        heading = "Search exhausted: "
    else:
        reasons = {_source_coverage(row) for row in source_rows}
        details = []
        if "max_results" in reasons:
            details.append("per-source result limit reached")
        if "unknown" in reasons:
            details.append("coverage unconfirmed")
        heading = f"Search limited: {'; '.join(details)}; "
    progress.emit("stage_end", f"{heading}{count}, {len(by_id)} deduplicated; corpus total: {corpus_size}; "
                  f"elapsed: {finished_at - started_at:.1f}s (corpus update: {finished_at - corpus_started:.1f}s)")
    return True
