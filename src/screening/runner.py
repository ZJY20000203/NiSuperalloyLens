"""Independent, resumable screening of the deduplicated collection snapshot."""
from __future__ import annotations

from collections import Counter
from datetime import date
import json
from pathlib import Path
import re
import sqlite3
from typing import Callable, Iterator

from src.common import records, run_store
from src.common.paths import CORPUS, SCREEN_ROOT
from src.common.progress import Progress
from src.screening.classify import prompts
from src.screening.classify.base import Classifier
from src.screening.classify.llm import LLMClassifier, render_prompt
from src.screening.rules import can_reuse, classifier_identity, evidence_for, input_fingerprint, manual_fingerprint
from src.screening.store import Store, is_positive_int64

_MANUAL_HASH = manual_fingerprint()
_BATCH = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_S[1-9][0-9]*")
_RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]", re.IGNORECASE)
_KEEP = {"relevant", "gray"}
_RENDER_VERSION = 1  # Bump if historical prompt rendering can no longer be reproduced.


def _profile_path(root: Path, profile: str) -> Path:
    if (not isinstance(profile, str) or not re.fullmatch(r"[\w.-]{1,120}", profile)
            or profile[0] == "." or profile[-1] == "." or _RESERVED.fullmatch(profile.split(".", 1)[0])):
        raise ValueError("screening profile must be a directory name (letters, digits, '_', '-' or '.')")
    path = root.resolve() / profile
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("unsafe screening profile directory")
    return path


def _readable_part(value: str, fallback: str) -> str:
    return re.sub(r"[^\w.-]+", "-", str(value)).strip("._-")[:44].rstrip("._-") or fallback


def _automatic_name(identity_data: dict, *, legacy: bool = False) -> str:
    model_id = str(identity_data.get("model", identity_data.get("name", "model")))
    if not legacy:
        # Avoid repeating a provider when the model ID already starts with it.
        provider, sep, tail = model_id.rpartition("/")
        provider = provider.rsplit("/", 1)[-1]
        if sep and provider and (tail == provider or tail.startswith(provider + "-")):
            model_id = tail
    model = _readable_part(model_id, "model")
    if _RESERVED.fullmatch(model.split(".", 1)[0]):
        model = "model-" + model
    prompt = _readable_part(identity_data.get("prompt_version", prompts.PROMPT_VERSION), "prompt")
    return f"{model}-{prompt}"


def _automatic_profile(root: Path, identity_data: dict, identity: str, *, existing_only: bool = False) -> str:
    short = _automatic_name(identity_data)
    suffixed = f"{short}_{identity[:12]}"
    legacy = f"{_automatic_name(identity_data, legacy=True)}_{identity[:12]}"
    occupied = set()
    for name in dict.fromkeys((short, suffixed, legacy)):
        db_path = run_store.artifact_path(_profile_path(root, name), "screening.sqlite3")
        if db_path.exists():
            with Store(db_path, None, read_only=existing_only) as store:
                if store.identity == identity:
                    return name
            occupied.add(name)
    if existing_only:
        raise ValueError("no screening profile matches the current configuration; run python -m src.screen first")
    if short not in occupied:
        return short
    if suffixed not in occupied:
        return suffixed
    raise ValueError("screening profile name and short fingerprint collide with existing configurations")


def _screen_target(root: Path, profile: str | None, screen_dir: str | Path) -> tuple[str | None, str]:
    path = Path(screen_dir)
    batch = path.name
    if not _BATCH.fullmatch(batch) or ".." in path.parts:
        raise ValueError("--screen-dir must be a YYYY-MM-DD_S1 name or its screening directory path")
    if not path.anchor and len(path.parts) == 1:
        return profile, batch
    root = root.resolve()
    if path.parent.parent.resolve() != root:
        raise ValueError("--screen-dir path must be directly under a profile in the screening root")
    target_profile = path.parent.name
    expected = _profile_path(root, target_profile) / batch
    if path.resolve() != expected or path.is_symlink():
        raise ValueError("unsafe --screen-dir path")
    if profile is not None and profile != target_profile:
        raise ValueError("screening profile does not match the --screen-dir path")
    return target_profile, batch


def _profile_databases(root: Path):
    if not root.is_dir():
        return
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        try:
            path = run_store.artifact_path(_profile_path(root, child.name), "screening.sqlite3")
        except ValueError:
            continue
        if path.is_file():
            yield child.name, path


def _automatic_export_profile(root: Path) -> str:
    from src.common.config import DF_BASE_URL, DF_MODEL_ID

    if DF_BASE_URL and DF_MODEL_ID:
        data = LLMClassifier.identity_for(DF_MODEL_ID, DF_BASE_URL)
        return _automatic_profile(root, data, records.fingerprint(data))
    profiles = [name for name, _ in _profile_databases(root)]
    if len(profiles) == 1:
        return profiles[0]
    raise ValueError("cannot choose a screening configuration; use a complete --screen-dir path")


def resolve_download_profile(root: Path = SCREEN_ROOT, *, require_export: bool = True) -> Path:
    """Find the current LLM profile's published export without creating or changing it."""
    from src.common.config import DF_BASE_URL, DF_MODEL_ID

    if not DF_MODEL_ID or not DF_BASE_URL:
        raise ValueError("download requires DF_MODEL_ID and DF_BASE_URL to identify the screening configuration")
    data = LLMClassifier.identity_for(DF_MODEL_ID, DF_BASE_URL)
    name = _automatic_profile(root, data, records.fingerprint(data), existing_only=True)
    directory = _profile_path(root, name)
    if require_export and not run_store.artifact_path(directory, "selected.jsonl").is_file():
        raise ValueError(f"screening profile {name} has no selected.jsonl; run python -m src.screen --export-only first")
    return directory


def _guard_short_batch(root: Path, profile: str, batch: str) -> None:
    """Require explicit selection when a short ID can refer to another profile."""
    for name, path in _profile_databases(root):
        if name == profile:
            continue
        try:
            with Store(path, None) as other:
                matches = other.batch_exists(batch)
        except (OSError, ValueError, sqlite3.Error):
            continue
        if matches:
            raise ValueError(f"{batch} also identifies a batch outside the active profile; "
                             "use --screen-dir with the complete batch directory path")


def _corpus_rows(path: Path) -> Iterator[dict]:
    # The collector publishes by atomic replacement. Each scan holds a single
    # read handle, never across a model call, and keeps only paper IDs in memory.
    seen = set()
    with path.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("expected object")
                record = records.read_record(row)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{path}:{index}: invalid corpus record") from exc
            pid = record["paper_id"]
            if pid in seen:
                raise ValueError(f"{path}:{index}: duplicate paper_id; rebuild the corpus")
            seen.add(pid)
            yield record


def _input_hash(record: dict, identity: str, cache_input: Callable | None) -> str:
    if not record["abstract"]:
        return _MANUAL_HASH
    return input_fingerprint(identity, evidence_for(record), cache_input)


def _pick(store: Store, corpus: Path, limit: int, cache_input: Callable | None, stats: Counter,
          paper_ids: frozenset | None = None) -> Iterator[dict]:
    for record in _corpus_rows(corpus):
        if paper_ids is not None and record["paper_id"] not in paper_ids:
            continue
        if paper_ids is not None:
            stats["listed_found"] += 1
        # Manual outcomes do not spend the model allowance, even after it is exhausted.
        if record["abstract"] and stats["planned_model"] >= limit:
            continue
        pid = record["paper_id"]
        status = "done" if record["abstract"] else "manual"
        digest = _input_hash(record, store.identity, cache_input)
        if can_reuse(store.reusable(pid, digest) or {}, digest, status):
            stats["skipped_existing"] += 1
            continue
        stats["planned_model" if status == "done" else "planned_manual"] += 1
        yield {"paper_id": pid, "input_hash": digest, "record": record}


def _export_batch(store: Store, profile_dir: Path, batch: str) -> Counter:
    hidden = {"model", "prompt_version", "method", "input_hash"}
    counts = Counter()
    rows = store.batch_items(batch)  # validate batch before writing any output
    batch_dir = run_store.artifact_path(profile_dir, batch)
    target = run_store.artifact_path(profile_dir, f"{batch}/screening.jsonl")

    def merged():
        for item in rows:
            result = item["result"]
            if result is None:
                counts["pending"] += 1
            else:
                counts[result["status"]] += 1
                if result["status"] == "done":
                    counts[result["label"]] += 1
                elapsed = result.get("elapsed_s")
                row = {"paper_id": item["paper_id"], "status": result["status"],
                       "label": result["label"], "elapsed_s": round(elapsed, 2) if elapsed is not None else None,
                       "reason": result["reason"]}
                row.update((key, value) for key, value in {**item["record"], **result}.items()
                           if key not in row and key not in hidden)
                row["input_hash"] = item["input_hash"]
                yield row

    batch_dir.mkdir(exist_ok=True)
    run_store.write_jsonl(target, merged())
    return counts


def _export_selected(store: Store, profile_dir: Path, corpus: Path,
                     cache_input: Callable | None) -> tuple[int, int, int]:
    """Write kept papers in download order: all relevant rows, then all gray rows.

    The downloader processes selected.jsonl in file order, so relevant papers are
    fetched first; download_priority (1 relevant, 2 gray) records the same intent.
    """
    count = remaining = missing_abstract = 0

    def selected():
        nonlocal count, remaining, missing_abstract
        for priority, wanted in enumerate(("relevant", "gray"), 1):
            first_pass = priority == 1
            for record in _corpus_rows(corpus):
                pid = record["paper_id"]
                if not record["abstract"]:
                    missing_abstract += first_pass
                    continue
                if not store.has_judgment(pid):
                    remaining += first_pass
                    continue
                digest = _input_hash(record, store.identity, cache_input)
                row = store.reusable(pid, digest) or {}
                if not can_reuse(row, digest, "done"):
                    remaining += first_pass
                elif row["label"] == wanted and wanted in _KEEP:
                    count += 1
                    out = {"paper_id": pid, "label": row["label"], "download_priority": priority,
                           "title": record["title"], **record, "input_hash": digest,
                           "source_batch": row["source_batch"], "screen_reason": row["reason"]}
                    if isinstance(row.get("facets"), dict):
                        out["facets"] = row["facets"]
                    yield out

    run_store.write_jsonl(run_store.artifact_path(profile_dir, "selected.jsonl"), selected())
    return count, remaining, missing_abstract


def _profile_metadata(classifier: Classifier) -> dict:
    if type(classifier) is LLMClassifier:
        # This identity contains prompt text and a one-way service fingerprint, not credentials.
        return {"llm_identity": classifier.cache_identity(), "render_version": _RENDER_VERSION}
    return {}


def _offline_cache_input(store: Store) -> Callable:
    identity = store.metadata.get("llm_identity")
    if (not isinstance(identity, dict) or not isinstance(identity.get("rubric"), str)
            or store.metadata.get("render_version") != _RENDER_VERSION
            or records.fingerprint(identity) != store.identity):
        raise ValueError("profile has no compatible offline prompt; provide its original classifier")
    return lambda evidence: {"prompt": render_prompt(evidence, identity["rubric"])}


def _summary_workers(profile_dir: Path, batch: str) -> int | None:
    """Recover settings for runs that predate SQLite worker persistence."""
    path = run_store.artifact_path(profile_dir, f"{batch}/summary.json")
    try:
        with path.open(encoding="utf-8") as stream:
            summary = json.load(stream)
    except (FileNotFoundError, ValueError):
        return None
    if isinstance(summary, dict) and summary.get("batch") == batch:
        value = summary.get("screen_workers")
        if is_positive_int64(value):
            return value
    return None


def run_corpus_screen(profile: str | None = None, classifier: Classifier | None = None, *, limit: int | None = None,
                      screen_dir: str | Path | None = None, batch: str | None = None,
                      resume: bool = False, export_only: bool = False, timeout: float = 120.0,
                      max_attempts: int = 3, workers: int | None = None,
                      corpus: Path = CORPUS, root: Path = SCREEN_ROOT,
                      paper_ids: frozenset | set | None = None) -> dict:
    """Create, resume, or export a profile batch; never write to collection directories.

    paper_ids restricts a new batch to those corpus records (e.g. a gold set); when
    given without limit, every listed paper is queued.
    """
    root = Path(root)
    if paper_ids is not None:
        if resume or export_only:
            raise ValueError("--paper-ids only applies to a new screening batch")
        paper_ids = frozenset(paper_ids)
        if not paper_ids:
            raise ValueError("--paper-ids file contains no paper IDs")
        if limit is None:
            limit = len(paper_ids)
    if batch is not None and screen_dir is not None:
        raise ValueError("specify only one screening batch")
    if screen_dir is not None:
        profile, batch = _screen_target(root, profile, screen_dir)
    if batch is not None and not _BATCH.fullmatch(batch):
        raise ValueError("--screen-dir must have the form YYYY-MM-DD_S1")
    if not export_only and workers is not None and not is_positive_int64(workers):
        raise ValueError("--screen-workers must be a positive 64-bit integer")
    if not (resume or export_only) and workers is None:
        raise ValueError("new screening requires --screen-workers")
    if export_only:
        if resume or limit is not None:
            raise ValueError("--export-only cannot be combined with --resume or --max-papers")
    elif resume:
        if batch is None or limit is not None:
            raise ValueError("--resume requires --screen-dir and cannot change --max-papers")
    elif batch is not None or not is_positive_int64(limit):
        raise ValueError("new screening requires --max-papers N (positive integer); --screen-dir is allocated automatically")

    corpus = Path(corpus)
    if not resume and not corpus.is_file():
        raise FileNotFoundError(f"missing deduplicated corpus: {corpus}")
    if not export_only and classifier is None:
        classifier = LLMClassifier(retries=max_attempts, timeout=timeout)
    identity = classifier_identity(classifier) if classifier is not None else None
    cache_input = getattr(classifier, "cache_input", None)
    metadata = _profile_metadata(classifier) if classifier is not None else {}
    progress = Progress(None, "screen")
    stats = Counter()
    try:
        if profile is None:
            if classifier is None:
                profile = _automatic_export_profile(root)
            else:
                identity_data = metadata.get("llm_identity", {"name": getattr(classifier, "name", "model")})
                if resume or export_only:
                    profile = _automatic_profile(root, identity_data, identity)
                else:
                    # Reserve the name before releasing the allocation lock so two
                    # different configurations cannot both claim the same short name.
                    with run_store.run_lock(root.resolve(), timeout=2):
                        profile = _automatic_profile(root, identity_data, identity)
                        path = run_store.artifact_path(_profile_path(root, profile), "screening.sqlite3")
                        if not path.is_file():
                            with Store(path, identity, metadata):
                                pass
            if batch is not None:
                _guard_short_batch(root, profile, batch)
        profile_dir = _profile_path(root, profile)
        db_path = run_store.artifact_path(profile_dir, "screening.sqlite3")
        if (resume or export_only) and not db_path.is_file():
            raise ValueError(f"screening configuration {profile} has no database; use an existing --screen-dir path")
        with run_store.run_lock(profile_dir), Store(db_path, None if resume or export_only else identity, metadata) as store:
            if identity is not None and store.identity != identity:
                raise ValueError("model, service or prompt changed for this profile; restore its configuration or use a new profile")
            if export_only and classifier is None:
                cache_input = _offline_cache_input(store)
            if batch is not None and not store.batch_exists(batch):
                raise ValueError(f"unknown screening batch: {batch}")
            if not export_only:
                if resume and workers is None:
                    workers = store.batch_workers(batch) or _summary_workers(profile_dir, batch)
                    if workers is None:
                        raise ValueError("this batch has no saved worker count; specify --screen-workers N once to resume")
                if workers > 1 and type(classifier) is LLMClassifier and classifier.uses_custom_session:
                    raise ValueError("a custom model session requires --screen-workers 1")
                if resume:
                    store.save_batch_workers(batch, workers)
                else:
                    batch = store.new_batch(date.today().isoformat(), limit,
                                            _pick(store, corpus, limit, cache_input, stats, paper_ids),
                                            workers=workers)
            planned = store.batch_size(batch) if batch is not None else 0
            batch_path = (root / profile / batch).as_posix() if batch is not None else None

            def finish(*, interrupted: bool = False) -> dict:
                counts = _export_batch(store, profile_dir, batch) if batch is not None else Counter()
                selected, remaining, missing_abstract = _export_selected(store, profile_dir, corpus, cache_input)
                result = {
                    "profile": profile, "batch": batch, "screen_dir": batch_path,
                    "screen_workers": None if export_only else workers,
                    "complete": not (counts["failed"] or counts["pending"]), "export_only": export_only,
                    "planned": planned, "done": counts["done"], "manual": counts["manual"],
                    "failed": counts["failed"], "pending": counts["pending"], "selected": selected,
                    "remaining_model_papers": remaining, "corpus_missing_abstract": missing_abstract,
                    "attempted": stats["attempted"], "reused": stats["reused"],
                    "skipped_existing": stats["skipped_existing"],
                    "labels": {label: counts[label] for label in ("relevant", "gray", "irrelevant")},
                }
                if interrupted:
                    result["interrupted"] = True
                if batch is not None:
                    target = run_store.artifact_path(profile_dir, f"{batch}/summary.json")
                    if not export_only or not target.exists():
                        run_store.write_json(target, result)
                return result

            if not export_only:
                if resume:
                    start = f"Screening resumed: {planned} papers in the saved batch"
                else:
                    model_count = stats["planned_model"]
                    if model_count < limit:
                        start = f"Screening started: requested up to {limit} papers; only {model_count} need model screening"
                    else:
                        start = f"Screening started: {model_count} papers queued for model screening"
                    if stats["planned_manual"]:
                        start += f"; {stats['planned_manual']} newly queued for manual review"
                    if paper_ids is not None and stats["listed_found"] < len(paper_ids):
                        start += (f"; {len(paper_ids) - stats['listed_found']} of {len(paper_ids)} "
                                  "listed paper IDs are not in the corpus")
                progress.emit("stage_start", f"{start} (workers: {workers})\n                    Batch: {batch_path}")
                try:
                    from src.screening.workers import screen_batch

                    screen_batch(store, batch, classifier, stats, progress, workers=workers)
                except KeyboardInterrupt:
                    try:
                        finish(interrupted=True)
                    except (OSError, ValueError, sqlite3.Error):
                        progress.emit("export_pending", "Saved results are intact; exports can be refreshed later.")
                    finally:
                        progress.emit("interrupted", f'Screening interrupted. Resume with --resume --screen-dir "{batch_path}"')
                    raise
            summary = finish()
    except sqlite3.Error as exc:
        raise RuntimeError(f"screening database error: {type(exc).__name__}") from exc

    if export_only:
        message = f"Export complete: {summary['selected']} selected papers"
    else:
        labels = summary["labels"]
        message = (f"Batch summary: {labels['relevant']} relevant, {labels['gray']} gray, "
                   f"{labels['irrelevant']} excluded, {summary['manual']} manual review, {summary['failed']} failed")
        if summary["pending"]:
            message += f", {summary['pending']} not processed"
    message += f"\n                    Remaining papers needing model screening: {summary['remaining_model_papers']}"
    if summary["corpus_missing_abstract"]:
        message += f"\n                    Papers still missing an abstract in the corpus: {summary['corpus_missing_abstract']}"
    progress.emit("stage_end", message)
    return summary
