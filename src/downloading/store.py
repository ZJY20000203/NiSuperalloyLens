"""Download ledger, selection snapshots, and legacy state migration."""

from __future__ import annotations

from contextlib import closing
import json
import os
import pathlib
import sqlite3

from src.common import records, run_store

from .failures import ACQ_GOT, normalize_acq_status, record_failure, resolve_failure, sanitize_metadata
from .fetch import artifact_hash, artifact_paths, checked_path, write_artifact

_ALLOWED_LABELS = {"relevant", "gray"}


def new_status(paper_id, candidate_hash, status, **fields):
    return dict(paper_id=paper_id, candidate_hash=candidate_hash, status=status, **fields)


def recover(paper_id, candidate_hash, previous, paths, run_dir):
    before = previous.get("before", {})
    for fmt, path in paths.items():
        digest = artifact_hash(path, fmt)
        if digest and digest != before.get(fmt):
            return new_status(paper_id, candidate_hash, "done", acq_status=ACQ_GOT,
                               reason="recovered completed artifact", url="", format=fmt,
                               path=path.relative_to(run_dir).as_posix(), file_hash=digest)
    return None


def read_selected(path: pathlib.Path) -> list[dict]:
    """Read one export snapshot. A later row for the same ID supersedes it."""
    latest = {}
    for row in run_store.read_jsonl(path):
        if not isinstance(row.get("label"), str):
            raise ValueError("selected.jsonl requires a screening label on every row")
        rec = records.read_record(row)
        for field in ("label", "source_batch", "input_hash", "publisher", "book_title"):
            if isinstance(row.get(field), str):
                rec[field] = row[field]
        latest[rec["paper_id"]] = (rec if row["label"] in _ALLOWED_LABELS
                                    and row.get("status", "done") == "done" else None)
    return [rec for rec in latest.values() if rec is not None]


def open_download_state(path: pathlib.Path) -> sqlite3.Connection:
    db = sqlite3.connect(checked_path(path))
    try:
        db.execute("PRAGMA synchronous = FULL")
        db.execute("""CREATE TABLE IF NOT EXISTS downloads (
            paper_id TEXT PRIMARY KEY,
            status TEXT NOT NULL CHECK (status IN ('running', 'done', 'retry', 'terminal')),
            updated_at TEXT NOT NULL,
            result_json TEXT NOT NULL
        )""")
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("""CREATE TABLE IF NOT EXISTS download_batches (
            batch_id INTEGER PRIMARY KEY,
            selected_count INTEGER NOT NULL,
            deferred INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            closed_at TEXT
        )""")
        if not any(col[1] == "profile" for col in db.execute("PRAGMA table_info(download_batches)")):
            db.execute("ALTER TABLE download_batches ADD COLUMN profile TEXT NOT NULL DEFAULT ''")
        db.execute("DROP INDEX IF EXISTS one_open_download_batch")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_open_download_batch_per_profile
            ON download_batches (profile) WHERE closed_at IS NULL""")
        db.execute("""CREATE TABLE IF NOT EXISTS download_batch_items (
            batch_id INTEGER NOT NULL REFERENCES download_batches(batch_id),
            position INTEGER NOT NULL,
            paper_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued', 'running', 'done', 'retry', 'terminal', 'withdrawn')),
            metadata_json TEXT,
            PRIMARY KEY (batch_id, paper_id),
            UNIQUE (batch_id, position)
        )""")
        if not any(col[1] == "metadata_json" for col in db.execute("PRAGMA table_info(download_batch_items)")):
            db.execute("ALTER TABLE download_batch_items ADD COLUMN metadata_json TEXT")
        db.execute("""CREATE TABLE IF NOT EXISTS download_profile_results (
            profile TEXT NOT NULL,
            paper_id TEXT NOT NULL,
            result_json TEXT NOT NULL,
            PRIMARY KEY (profile, paper_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS download_imports (
            profile TEXT PRIMARY KEY,
            recorded_json TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS imported_download_batches (
            profile TEXT NOT NULL,
            legacy_id INTEGER NOT NULL,
            batch_id INTEGER NOT NULL REFERENCES download_batches(batch_id),
            PRIMARY KEY (profile, legacy_id)
        )""")
        _migrate_download_statuses(db)
        return db
    except BaseException:
        db.close()
        raise


def _migrate_download_statuses(db: sqlite3.Connection) -> None:
    """Translate structured labels once, without changing checkpoint state or timestamps."""
    if db.execute("PRAGMA user_version").fetchone()[0] >= 1:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        for table in ("downloads", "download_profile_results"):
            updates = []
            for row_id, encoded in db.execute(f"SELECT rowid, result_json FROM {table}"):
                result = json.loads(encoded)
                canonical = normalize_acq_status(result)
                if canonical is not result:
                    updates.append((json.dumps(canonical, ensure_ascii=False), row_id))
            db.executemany(f"UPDATE {table} SET result_json = ? WHERE rowid = ?", updates)
        db.execute("PRAGMA user_version = 1")


def save_download(db: sqlite3.Connection, result: dict, batch_id: int | None, profile: str) -> None:
    """Record a result for its profile; only successful artifacts are global, failed routes stay per profile."""
    pid, status = result["paper_id"], result["status"]
    encoded = json.dumps(normalize_acq_status(result), ensure_ascii=False)
    with db:
        db.execute("""INSERT INTO download_profile_results (profile, paper_id, result_json)
            VALUES (?, ?, ?) ON CONFLICT(profile, paper_id) DO UPDATE SET result_json=excluded.result_json""",
                   (profile, pid, encoded))
        if status == "done":
            db.execute("""INSERT INTO downloads (paper_id, status, updated_at, result_json)
                VALUES (?, ?, CURRENT_TIMESTAMP, ?)
                ON CONFLICT(paper_id) DO UPDATE SET status=excluded.status,
                    updated_at=excluded.updated_at, result_json=excluded.result_json""", (pid, status, encoded))
        if batch_id is not None:
            db.execute("UPDATE download_batch_items SET status = ? WHERE batch_id = ? AND paper_id = ?",
                       (status, batch_id, pid))


def start_download_batch(db, papers, selected_count: int, deferred: int, profile: str) -> int:
    """Pin the queue (with a metadata snapshot per paper) before any request is sent."""
    with db:
        cursor = db.execute("INSERT INTO download_batches (selected_count, deferred, profile) VALUES (?, ?, ?)",
                            (selected_count, deferred, profile))
        batch_id = cursor.lastrowid
        db.executemany("INSERT INTO download_batch_items (batch_id, position, paper_id, metadata_json) "
                       "VALUES (?, ?, ?, ?)", ((batch_id, pos, rec["paper_id"],
                                               json.dumps(sanitize_metadata(rec), ensure_ascii=False))
                                              for pos, rec in enumerate(papers)))
    return batch_id


def valid_acquired(root: pathlib.Path, pid: str, previous: dict) -> bool:
    fmt = previous.get("format")
    if previous.get("status") != "done" or fmt not in {"pdf", "xml"} or not previous.get("file_hash"):
        return False
    path = artifact_paths(root / "pdf", pid)[fmt]
    return previous.get("path") == path.relative_to(root).as_posix() and artifact_hash(path, fmt) == previous["file_hash"]


def result_index(db, profile: str) -> dict[str, dict]:
    rows = db.execute("SELECT paper_id, result_json FROM download_profile_results WHERE profile = ?", (profile,))
    return {pid: json.loads(item) for pid, item in rows}


def acquired_index(db) -> dict[str, dict]:
    return {pid: json.loads(item) for pid, item in
            db.execute("SELECT paper_id, result_json FROM downloads WHERE status = 'done'")}


def append_download_summary(path: pathlib.Path, summary: dict) -> None:
    with checked_path(path).open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(summary, ensure_ascii=False, allow_nan=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _legacy_tables(db) -> set[str]:
    return {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _import_profile_batches(dest, source, profile: str, metadata: dict[str, dict]) -> dict[int, int]:
    mapped = {}
    if not {"download_batches", "download_batch_items"} <= _legacy_tables(source):
        return mapped
    for old_id, selected, deferred, created, closed in source.execute(
            "SELECT batch_id, selected_count, deferred, created_at, closed_at FROM download_batches ORDER BY batch_id"):
        prior = dest.execute("SELECT batch_id FROM imported_download_batches WHERE profile = ? AND legacy_id = ?",
                             (profile, old_id)).fetchone()
        if prior:
            mapped[old_id] = prior[0]
            continue
        with dest:
            cursor = dest.execute("INSERT INTO download_batches (profile, selected_count, deferred, created_at, closed_at) "
                                  "VALUES (?, ?, ?, ?, ?)", (profile, selected, deferred, created, closed))
            mapped[old_id] = cursor.lastrowid
            rows = source.execute("SELECT position, paper_id, status FROM download_batch_items WHERE batch_id = ? "
                                  "ORDER BY position", (old_id,))
            dest.executemany("INSERT INTO download_batch_items (batch_id, position, paper_id, status, metadata_json) "
                             "VALUES (?, ?, ?, ?, ?)",
                             ((cursor.lastrowid, pos, pid, status,
                               json.dumps(sanitize_metadata(metadata.get(pid, {"paper_id": pid})), ensure_ascii=False))
                              for pos, pid, status in rows))
            dest.execute("INSERT INTO imported_download_batches VALUES (?, ?, ?)", (profile, old_id, cursor.lastrowid))
    return mapped


def import_shared_library(db, root: pathlib.Path, screen_root: pathlib.Path) -> None:
    """Copy verified artifacts and migrate old statuses once; never remove the source."""
    imported = dict(db.execute("SELECT profile, recorded_json FROM download_imports"))
    for legacy in sorted(root.iterdir()):
        source_path = legacy / "download_state.sqlite3"
        profile = legacy.name
        if not legacy.is_dir() or profile in imported or not source_path.exists():
            continue
        checked_path(legacy / ".run.lock")
        with run_store.run_lock(legacy), closing(sqlite3.connect(checked_path(source_path).as_uri() + "?mode=ro",
                                                                uri=True)) as source:
            if "downloads" not in _legacy_tables(source):
                continue
            export = run_store.artifact_path(screen_root.resolve(), f"{profile}/selected.jsonl")
            metadata = {rec["paper_id"]: {**rec, "metadata_source": "current screening export (reconstructed)"}
                        for rec in read_selected(export)} if export.is_file() else {}
            mapped = _import_profile_batches(db, source, profile, metadata)
            last_batch = {}
            if mapped:
                for old_id, pid in source.execute("SELECT batch_id, paper_id FROM download_batch_items ORDER BY batch_id"):
                    last_batch[pid] = f"D{mapped[old_id]}"
            acquired = acquired_index(db)
            review_entries = conflicts = verified_count = 0
            conflict_ids = []
            for pid, timestamp, raw in source.execute("SELECT paper_id, updated_at, result_json FROM downloads"):
                result = json.loads(raw)
                if result["paper_id"] != pid:
                    raise ValueError("legacy download state has inconsistent paper IDs")
                status = result["status"]
                if status == "running":
                    found = recover(pid, result.get("candidate_hash", ""), _prior_running(result),
                                     artifact_paths(legacy / "pdf", pid), legacy)
                    if found:
                        result, status = found, "done"
                shared = acquired.get(pid, {})
                already = valid_acquired(root, pid, shared)
                if status == "done":
                    if not valid_acquired(legacy, pid, result):
                        conflicts += 1
                        conflict_ids.append({"paper_id": pid, "reason": "legacy file missing or invalid"})
                        continue
                    fmt = result["format"]
                    target = artifact_paths(root / "pdf", pid)[fmt]
                    existing_hash = artifact_hash(target, fmt)
                    if (already and (shared["format"], shared["file_hash"]) != (fmt, result["file_hash"])) or (
                            existing_hash and existing_hash != result["file_hash"]):
                        conflicts += 1
                        conflict_ids.append({"paper_id": pid, "reason": "different verified content; original retained"})
                        continue
                    if not already and existing_hash != result["file_hash"]:
                        src = artifact_paths(legacy / "pdf", pid)[fmt]
                        write_artifact(target, src.read_bytes())
                    save_download(db, result, None, profile)
                    acquired[pid] = result
                    resolve_failure(root, pid)
                    verified_count += 1
                else:
                    if status in {"retry", "terminal"}:
                        rec = metadata.get(pid, {"paper_id": pid, "metadata_source": "legacy metadata unavailable"})
                        record_failure(root, rec, {**result, "migration_id": records.fingerprint([profile, pid, timestamp]),
                                                    "historical_timestamp": timestamp},
                                       profile=profile, batch_id=last_batch.get(pid, "legacy"), original=rec)
                        review_entries += 1
                        if already:
                            resolve_failure(root, pid)
                    if status == "running":
                        # The shared files are the only paths whose future writes can be recovered here.
                        result["before"] = {fmt: artifact_hash(path, fmt) for fmt, path in artifact_paths(root / "pdf", pid).items()}
                    save_download(db, result, None, profile)
            entry = {"profile": profile, "verified_artifacts": verified_count, "review_entries": review_entries,
                     "batch_mapping": {f"D{k}": f"D{v}" for k, v in mapped.items()}, "conflicts": conflict_ids,
                     "conflict_count": conflicts, "source_retained": True}
            imported[profile] = json.dumps(entry, ensure_ascii=False)
            with db:
                db.execute("INSERT INTO download_imports (profile, recorded_json) VALUES (?, ?)", (profile, imported[profile]))
    if imported:
        state = root / "state"
        if state.resolve() != state or (state.exists() and not state.is_dir()):
            raise ValueError("unsafe shared download state directory")
        manifest = checked_path(state / "migration.json")
        expected = {"imports": [json.loads(raw) for _, raw in sorted(imported.items())]}
        if not manifest.exists() or json.loads(manifest.read_text(encoding="utf-8")) != expected:
            run_store.write_json(manifest, expected)


def _prior_running(result: dict) -> dict:
    # Historical incomplete checkpoints may have no usable previous-hash mapping.
    return {**result, "before": result["before"] if isinstance(result.get("before"), dict) else {}}
