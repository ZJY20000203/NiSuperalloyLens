"""Independent, resumable screening of the deduplicated collection snapshot."""
from __future__ import annotations

from collections import Counter
from datetime import date
import json
from pathlib import Path
import re
import sqlite3
from time import monotonic
from typing import Callable, Iterator

from src.common import records, run_store
from src.common.paths import CORPUS, SCREEN_ROOT
from src.common.progress import Progress, grid
from src.screening.classify import prompts
from src.screening.classify.base import Classifier
from src.screening.classify.llm import LLMClassifier, render_prompt
from src.screening.rules import can_reuse, classifier_identity, evidence_for, input_fingerprint
from src.screening.store import Store, is_positive_int64

_BATCH = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_S[1-9][0-9]*")
_RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]", re.IGNORECASE)
# Map each public roster name to its stored judgment label.
_ROSTERS = ("relevant", "gray", "exclude")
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


def _automatic_profile(root: Path, identity_data: dict, identity: str) -> str:
    short = _automatic_name(identity_data)
    suffixed = f"{short}_{identity[:12]}"
    legacy = f"{_automatic_name(identity_data, legacy=True)}_{identity[:12]}"
    occupied = set()
    for name in dict.fromkeys((short, suffixed, legacy)):
        db_path = run_store.artifact_path(_profile_path(root, name), "screening.sqlite3")
        if db_path.exists():
            with Store(db_path, None) as store:
                if store.identity == identity:
                    return name
            occupied.add(name)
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
    return input_fingerprint(identity, evidence_for(record), cache_input)


def _pick(store: Store, corpus: Path, cache_input: Callable | None, stats: Counter, *,
          limit: int | None, year: int | None, batch: str | None = None) -> Iterator[dict]:
    """Queue up to limit papers not already pinned and without a reusable judgment."""
    if limit == 0:
        return
    wanted = None if year is None else str(year)
    for record in _corpus_rows(corpus):
        if limit is not None and stats["queued"] >= limit:
            return
        if wanted is not None and record.get("year") != wanted:
            continue
        pid = record["paper_id"]
        if batch is not None and store.batch_contains(batch, pid):
            continue
        digest = _input_hash(record, store.identity, cache_input)
        if can_reuse(store.reusable(pid, digest) or {}, digest):
            stats["skipped_existing"] += 1
            continue
        stats["queued"] += 1
        yield {"paper_id": pid, "input_hash": digest, "record": record}


def _export_batch(store: Store, profile_dir: Path, batch: str) -> Counter:
    hidden = {"model", "prompt_version", "method", "input_hash", "elapsed_s", "facets"}
    counts = Counter()
    rows = store.batch_items(batch)  # validate batch before writing any output
    batch_dir = run_store.artifact_path(profile_dir, batch)
    target = run_store.artifact_path(profile_dir, f"{batch}/screening.jsonl")

    def merged():
        for item in rows:
            result = item["result"]
            if result is None:
                counts["pending"] += 1
                continue
            counts[result["status"]] += 1
            if result["status"] == "done":
                counts[result["label"]] += 1
            row = {"paper_id": item["paper_id"], "status": result["status"], "label": result["label"]}
            if "facets" in result:
                row["facets"] = result["facets"]
            row["reason"] = result["reason"]
            row.update((key, value) for key, value in {**item["record"], **result}.items()
                       if key not in row and key not in hidden)
            row["input_hash"] = item["input_hash"]
            yield row

    batch_dir.mkdir(exist_ok=True)
    run_store.write_jsonl(target, merged())
    return counts


def _current_verdicts(store: Store, corpus: Path, cache_input: Callable | None) -> tuple[dict, dict]:
    """Judgments whose input still matches the corpus, and per-year total/remaining counts."""
    verdicts, by_year = {}, {}
    for record in _corpus_rows(corpus):
        pid = record["paper_id"]
        year = by_year.setdefault(record.get("year") or "unknown", {"total": 0, "remaining": 0})
        year["total"] += 1
        if store.has_judgment(pid):  # skip hashing papers that were never judged
            digest = _input_hash(record, store.identity, cache_input)
            row = store.reusable(pid, digest) or {}
            if can_reuse(row, digest):
                verdicts[pid] = row
                continue
        year["remaining"] += 1
    return verdicts, dict(sorted(by_year.items()))


def _roster_rows(corpus: Path, verdicts: dict, label: str) -> Iterator[dict]:
    """Judged records of one label, in corpus order."""
    for record in _corpus_rows(corpus):
        verdict = verdicts.get(record["paper_id"])
        if verdict is None or verdict["label"] != label:
            continue
        row = {"paper_id": record["paper_id"], "label": label}
        if isinstance(verdict.get("facets"), dict):
            row["facets"] = verdict["facets"]
        row["screen_reason"] = verdict["reason"]
        row.update({**record, "input_hash": verdict["input_hash"], "source_batch": verdict["source_batch"]})
        yield row


def _export_corpus(store: Store, profile_dir: Path, corpus: Path, cache_input: Callable | None) -> dict:
    """Publish one JSONL roster per judgment label and tally current corpus coverage."""
    verdicts, by_year = _current_verdicts(store, corpus, cache_input)
    for label in _ROSTERS:
        run_store.write_jsonl(run_store.artifact_path(profile_dir, f"{label}.jsonl"), _roster_rows(corpus, verdicts, label))
    labels = Counter(row["label"] for row in verdicts.values())
    return {"total": sum(year["total"] for year in by_year.values()),
            **{label: labels[label] for label in _ROSTERS},
            "remaining": sum(year["remaining"] for year in by_year.values()), "by_year": by_year}


def _corpus_report(tally: dict) -> str:
    cells = [f"{year}: {counts['remaining']}/{counts['total']}" for year, counts in tally["by_year"].items()]
    return (f"Corpus {tally['total']} = {tally['relevant']} relevant + {tally['gray']} gray + {tally['exclude']} exclude"
            f" + {tally['remaining']} remaining\n" + grid("Remaining per year (remaining/total):", cells))


def _batch_summary(result: dict, settings: dict) -> dict:
    """Keep the on-disk summary scoped to the batch and its publication year."""
    summary = {
        "profile": result["profile"], "screen_dir": result["screen_dir"],
        "batch": {
            "id": result["batch"], "max_papers": settings["limit"], "queued_total": result["planned"],
            "screen_workers": settings["workers"],
            **{key: result[key] for key in ("done", "failed", "pending", "complete", "labels")},
        },
    }
    year = settings["year"]
    if year is not None:
        coverage = result["corpus"]["by_year"].get(str(year), {"total": 0, "remaining": 0})
        summary["year_coverage"] = {"year": year, **coverage, "complete": coverage["remaining"] == 0}
    summary["last_run"] = {key: result[key] for key in ("export_only", "attempted", "reused")}
    if result.get("interrupted"):
        summary["last_run"]["interrupted"] = True
    return summary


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


def check_options(*, screen_dir: str | Path | None = None, limit: int | None = None, year: int | None = None,
                  workers: int | None = None, resume: bool = False, export_only: bool = False) -> None:
    """Reject option combinations before any file or model access."""
    if export_only:
        if resume or limit is not None or year is not None or workers is not None:
            raise ValueError("--export-only cannot be combined with --resume, --max-papers, --year or --screen-workers")
        return
    if workers is not None and not is_positive_int64(workers):
        raise ValueError("--screen-workers must be a positive 64-bit integer")
    if limit is not None and not is_positive_int64(limit):
        raise ValueError("--max-papers must be a positive 64-bit integer")
    if resume:
        if screen_dir is None:
            raise ValueError("--resume requires --screen-dir")
        if year is not None:
            raise ValueError("--resume uses the saved year; do not pass --year")
        return
    if screen_dir is not None:
        raise ValueError("--screen-dir is only allowed with --resume or --export-only")
    if limit is None and year is None:
        raise ValueError("new screening requires --max-papers N, --year YYYY, or both")
    if year is not None and (type(year) is not int or not 1000 <= year <= 9999):
        raise ValueError("--year must be a four-digit year")
    if workers is None:
        raise ValueError("new screening requires --screen-workers")


def run_corpus_screen(profile: str | None = None, classifier: Classifier | None = None, *,
                      limit: int | None = None, year: int | None = None, screen_dir: str | Path | None = None,
                      resume: bool = False, export_only: bool = False, timeout: float = 120.0,
                      max_attempts: int = 3, workers: int | None = None,
                      corpus: Path = CORPUS, root: Path = SCREEN_ROOT) -> dict:
    """Create, resume, or export a profile batch; never write to collection directories.

    A new batch queues up to limit papers without a reusable judgment, only from
    one publication year when year is given; with a year and no limit it queues
    every such paper of that year. Resume keeps the pinned queue and appends
    eligible papers up to the saved (or raised) total limit.
    """
    check_options(screen_dir=screen_dir, limit=limit, year=year, workers=workers,
                  resume=resume, export_only=export_only)
    started = monotonic()
    root, corpus = Path(root), Path(corpus)
    batch = None
    if screen_dir is not None:
        profile, batch = _screen_target(root, profile, screen_dir)
    if not corpus.is_file():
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
            if batch is not None:
                saved = store.batch_settings(batch)  # also rejects an unknown batch
                year = saved["year"]
                if resume:
                    if limit is not None and (saved["limit"] is None or limit < saved["limit"]):
                        raise ValueError("--max-papers cannot be lowered on resume (including an unlimited batch)")
                    if limit is None:
                        limit = saved["limit"]
                    if workers is None:
                        workers = saved["workers"]
            if not export_only and workers > 1 and type(classifier) is LLMClassifier and classifier.uses_custom_session:
                raise ValueError("a custom model session requires --screen-workers 1")
            if resume:
                slots = None if limit is None else limit - store.batch_size(batch)
                store.extend_batch(batch, _pick(store, corpus, cache_input, stats, limit=slots, year=year, batch=batch),
                                   workers=workers, limit=limit)
            elif not export_only:
                batch = store.new_batch(date.today().isoformat(),
                                        _pick(store, corpus, cache_input, stats, limit=limit, year=year),
                                        workers=workers, limit=limit, year=year)
            planned = store.batch_size(batch) if batch is not None else 0
            batch_path = (root / profile / batch).as_posix() if batch is not None else None

            def finish(*, interrupted: bool = False) -> dict:
                counts = _export_batch(store, profile_dir, batch) if batch is not None else Counter()
                result = {
                    "profile": profile, "batch": batch, "screen_dir": batch_path, "year": year,
                    "screen_workers": None if export_only else workers,
                    "complete": not (counts["failed"] or counts["pending"]), "export_only": export_only,
                    "planned": planned, "done": counts["done"], "failed": counts["failed"],
                    "pending": counts["pending"], "attempted": stats["attempted"], "reused": stats["reused"],
                    "skipped_existing": stats["skipped_existing"],
                    "labels": {label: counts[label] for label in _ROSTERS},
                    "corpus": _export_corpus(store, profile_dir, corpus, cache_input),
                }
                if interrupted:
                    result["interrupted"] = True
                if batch is not None:
                    target = run_store.artifact_path(profile_dir, f"{batch}/summary.json")
                    if not export_only or not target.exists():
                        run_store.write_json(target, _batch_summary(result, store.batch_settings(batch)))
                return result

            if not export_only:
                if resume:
                    start = f"Screening resumed: {planned} papers in batch ({stats['queued']} newly queued)"
                elif limit is not None and stats["queued"] < limit:
                    start = f"Screening started: requested up to {limit} papers; only {stats['queued']} need screening"
                else:
                    start = f"Screening started: {stats['queued']} papers queued"
                if year is not None:
                    start += f" from {year}"
                progress.emit("stage_start", f"{start} (workers: {workers})\nBatch: {batch_path}")
                try:
                    from src.screening.workers import screen_batch

                    screen_batch(store, batch, classifier, stats, progress, workers=workers, resume=resume)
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
        message = "Export complete"
    else:
        labels = summary["labels"]
        message = (f"Batch summary: {labels['relevant']} relevant, {labels['gray']} gray, "
                   f"{labels['exclude']} exclude, {summary['failed']} failed;"
                   f" this run elapsed: {monotonic() - started:.2f} s")
        if summary["pending"]:
            message += f", {summary['pending']} not processed"
    progress.emit("stage_end", f"{message}\n{_corpus_report(summary['corpus'])}")
    return summary
