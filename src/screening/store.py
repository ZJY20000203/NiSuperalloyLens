"""SQLite-backed batches and reusable outcomes for a single screening profile."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import SpooledTemporaryFile


def _read_outcome(encoded: str) -> dict:
    outcome = json.loads(encoded)
    if outcome.get("label") == "irrelevant":  # Keep old checkpoints reusable without rewriting them.
        outcome["label"] = "exclude"
    return outcome


MAX_INT64 = 2**63 - 1  # SQLite INTEGER range
_APPLICATION_ID = 0x5343524E  # SCRN
_SCHEMA_VERSION = 2
_SCHEMA = (
    """CREATE TABLE profile (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        identity TEXT NOT NULL,
        metadata_json TEXT NOT NULL,
        result_sequence INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE batches (
        sequence INTEGER PRIMARY KEY,
        batch_id TEXT NOT NULL UNIQUE,
        day TEXT NOT NULL,
        day_sequence INTEGER NOT NULL,
        item_limit INTEGER CHECK (item_limit > 0),
        year INTEGER,
        workers INTEGER NOT NULL CHECK (workers > 0),
        UNIQUE (day, day_sequence)
    )""",
    """CREATE TABLE batch_items (
        batch_id TEXT NOT NULL REFERENCES batches (batch_id),
        position INTEGER NOT NULL,
        paper_id TEXT NOT NULL,
        input_hash TEXT NOT NULL,
        record_json TEXT NOT NULL,
        result_json TEXT,
        status TEXT CHECK (status IN ('done', 'failed')),
        result_sequence INTEGER,
        PRIMARY KEY (batch_id, position),
        UNIQUE (batch_id, paper_id)
    )""",
    """CREATE INDEX reusable_results
        ON batch_items (paper_id, input_hash, result_sequence DESC)
        WHERE status = 'done'""",
)
_STATUSES = ('done', 'failed')


def is_positive_int64(value) -> bool:
    return type(value) is int and 1 <= value <= MAX_INT64


def _validate_workers(workers) -> None:
    if not is_positive_int64(workers):
        raise ValueError('--screen-workers must be a positive 64-bit integer')


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


@contextmanager
def _transaction(db: sqlite3.Connection, *, write: bool = True) -> Iterator[None]:
    db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
    try:
        yield
        db.execute('COMMIT')
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise


class Store:
    """Open a screening profile with a context-managed connection.

    Passing None for identity verifies and opens an existing profile without
    creating it. The stored identity and metadata are available as attributes;
    metadata supplied on reopen does not replace the original. Read-only
    consumers can additionally open the existing database with read_only=True.
    """

    def __init__(self, path: Path, identity: str | None, metadata: dict | None = None, *,
                 read_only: bool = False):
        if read_only and identity is not None:
            raise ValueError('a read-only screening store cannot initialize a profile')
        self._read_only = read_only
        if identity is not None and (not isinstance(identity, str) or not identity.strip()):
            raise ValueError('screening profile identity must be a nonempty string')
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError('screening profile metadata must be a dict')
        self._path = Path(path)
        self._requested_identity = identity
        self._requested_metadata = _json(metadata if metadata is not None else {})
        self._db: sqlite3.Connection | None = None
        self.identity: str
        self.metadata: dict

    def __enter__(self) -> Store:
        if self._db is not None:
            raise RuntimeError('screening store is already open')
        identity = self._requested_identity
        if identity is None:
            if not self._path.is_file():
                raise ValueError(f'screening database does not exist: {self._path}')
            mode = 'ro' if self._read_only else 'rw'
        else:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            mode = 'rwc'
        db = sqlite3.connect(f'{self._path.absolute().as_uri()}?mode={mode}', uri=True,
                             timeout=10, isolation_level=None)
        try:
            db.execute('PRAGMA foreign_keys = ON')
            self.identity, self.metadata = self._open_profile(db, identity, self._requested_metadata)
        except BaseException:
            db.close()
            raise
        self._db = db
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        db, self._db = self._db, None
        if db is not None:
            db.close()

    @property
    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            raise RuntimeError('screening store is not open')
        return self._db

    @staticmethod
    def _open_profile(db: sqlite3.Connection, identity: str | None, metadata_json: str) -> tuple[str, dict]:
        with _transaction(db, write=identity is not None):
            app_id, = db.execute('PRAGMA application_id').fetchone()
            version, = db.execute('PRAGMA user_version').fetchone()
            if identity is not None and app_id == version == 0:
                if db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone() is None:
                    for statement in _SCHEMA:
                        db.execute(statement)
                    db.execute('INSERT INTO profile (singleton, identity, metadata_json) VALUES (1, ?, ?)',
                               (identity, metadata_json))
                    db.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
                    db.execute(f'PRAGMA user_version = {_SCHEMA_VERSION}')
                    return identity, json.loads(metadata_json)
            if app_id != _APPLICATION_ID:
                raise ValueError('not a screening profile database')
            if version != _SCHEMA_VERSION:
                raise ValueError(f'unsupported screening database schema version: {version}')
            row = db.execute('SELECT identity, metadata_json FROM profile WHERE singleton = 1').fetchone()
            if row is None or not isinstance(row[0], str) or not row[0].strip():
                raise ValueError('screening database is missing its profile identity')
            stored_identity, stored_metadata = row
            if identity is not None and identity != stored_identity:
                raise ValueError('screening profile identity mismatch')
            metadata = json.loads(stored_metadata)
            if not isinstance(metadata, dict):
                raise ValueError('invalid screening profile metadata')
            return stored_identity, metadata

    def new_batch(self, day: str, items: Iterable[dict], *, workers: int, limit: int | None = None,
                  year: int | None = None) -> str:
        """Register precisely the supplied items, in order, as one atomic batch."""
        db = self._connection
        if not isinstance(day, str) or not day.strip():
            raise ValueError('batch day must be a nonempty string')
        if limit is not None and not is_positive_int64(limit):
            raise ValueError('batch limit must be a positive integer')
        _validate_workers(workers)
        with _stage_items(items) as staged, _transaction(db):
            number, = db.execute(
                'SELECT COALESCE(MAX(day_sequence), 0) + 1 FROM batches WHERE day = ?', (day,)
            ).fetchone()
            batch_id = f'{day}_S{number}'
            db.execute('INSERT INTO batches (batch_id, day, day_sequence, item_limit, year, workers) '
                       'VALUES (?, ?, ?, ?, ?, ?)', (batch_id, day, number, limit, year, workers))
            self._insert_items(batch_id, staged, start=0)
        return batch_id

    def _insert_items(self, batch_id: str, staged: Iterable[bytes], *, start: int) -> None:
        self._connection.executemany(
            'INSERT INTO batch_items (batch_id, position, paper_id, input_hash, record_json) '
            'VALUES (?, ?, ?, ?, ?)',
            ((batch_id, position, *json.loads(line)) for position, line in enumerate(staged, start)),
        )

    def batch_settings(self, batch_id: str) -> dict:
        """Return the saved limit, year and worker count of a batch."""
        row = self._connection.execute(
            'SELECT item_limit, year, workers FROM batches WHERE batch_id = ?', (batch_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f'unknown screening batch: {batch_id}')
        return dict(zip(('limit', 'year', 'workers'), row))

    def extend_batch(self, batch_id: str, items: Iterable[dict], *, workers: int, limit: int | None) -> None:
        """Atomically append new items and save the effective settings after planning."""
        _validate_workers(workers)
        db = self._connection
        with _stage_items(items) as staged, _transaction(db):
            start = self.batch_size(batch_id)
            db.execute('UPDATE batches SET workers = ?, item_limit = ? WHERE batch_id = ?',
                       (workers, limit, batch_id))
            self._insert_items(batch_id, staged, start=start)

    def batch_exists(self, batch_id: str) -> bool:
        return self._connection.execute(
            'SELECT 1 FROM batches WHERE batch_id = ?', (batch_id,)
        ).fetchone() is not None

    def batch_size(self, batch_id: str) -> int:
        if not self.batch_exists(batch_id):
            raise ValueError(f'unknown screening batch: {batch_id}')
        count, = self._connection.execute(
            'SELECT COUNT(*) FROM batch_items WHERE batch_id = ?', (batch_id,)
        ).fetchone()
        return count

    def batch_contains(self, batch_id: str, paper_id: str) -> bool:
        return self._connection.execute(
            'SELECT 1 FROM batch_items WHERE batch_id = ? AND paper_id = ?', (batch_id, paper_id)
        ).fetchone() is not None

    def batch_items(self, batch_id: str) -> Iterator[dict]:
        """Yield the frozen records in order, with their saved results if present."""
        if not self.batch_exists(batch_id):
            raise ValueError(f'unknown screening batch: {batch_id}')
        return self._iter_items(batch_id)

    def _iter_items(self, batch_id: str) -> Iterator[dict]:
        # Read by position in pages, so no cursor holds a transaction open
        # while the caller screens an item or calls save_result.
        after = -1
        while True:
            rows = self._connection.execute(
                'SELECT position, paper_id, input_hash, record_json, result_json '
                'FROM batch_items WHERE batch_id = ? AND position > ? ORDER BY position LIMIT 256',
                (batch_id, after),
            ).fetchall()
            if not rows:
                return
            for after, paper_id, input_hash, record, result in rows:
                yield {'paper_id': paper_id, 'input_hash': input_hash, 'record': json.loads(record),
                       'result': None if result is None else _read_outcome(result)}

    def save_result(self, batch_id: str, row: dict) -> None:
        """Update an existing item, preserving the complete outcome row."""
        db = self._connection
        status = row['status']
        if status not in _STATUSES:
            raise ValueError(f'invalid screening result status: {status!r}')
        result = _json(row)
        with _transaction(db):
            db.execute('UPDATE profile SET result_sequence = result_sequence + 1 WHERE singleton = 1')
            updated = db.execute(
                'UPDATE batch_items SET status = ?, result_json = ?, '
                'result_sequence = (SELECT result_sequence FROM profile WHERE singleton = 1) '
                'WHERE batch_id = ? AND paper_id = ? AND input_hash = ?',
                (status, result, batch_id, row['paper_id'], row['input_hash']),
            )
            if updated.rowcount != 1:
                raise ValueError(f'no item with matching paper ID and input hash in batch {batch_id}')

    def reusable(self, paper_id: str, input_hash: str) -> dict | None:
        """Return the newest saved terminal result for the exact input, if any."""
        row = self._connection.execute(
            "SELECT batch_id, result_json FROM batch_items WHERE paper_id = ? AND input_hash = ? "
            "AND status = 'done' ORDER BY result_sequence DESC LIMIT 1",
            (paper_id, input_hash),
        ).fetchone()
        if row is None:
            return None
        batch_id, result = row
        outcome = _read_outcome(result)
        if outcome.get('source_batch') is None:
            outcome['source_batch'] = batch_id
        return outcome

    def has_judgment(self, paper_id: str) -> bool:
        """Check whether any saved done result can be considered for this paper."""
        return self._connection.execute(
            "SELECT 1 FROM batch_items WHERE paper_id = ? AND status = 'done' LIMIT 1", (paper_id,)
        ).fetchone() is not None


@contextmanager
def _stage_items(items: Iterable[dict]) -> Iterator[Iterable[bytes]]:
    # Planning may query this store. Finish before the write transaction,
    # spooling large queues instead of retaining every serialized abstract.
    with SpooledTemporaryFile(max_size=2 * 1024 * 1024, mode='w+b') as staged:
        seen = set()
        for item in items:
            paper_id, input_hash, record = item['paper_id'], item['input_hash'], item['record']
            if not isinstance(paper_id, str) or not isinstance(input_hash, str):
                raise ValueError('paper_id and input_hash must be strings')
            if not isinstance(record, dict):
                raise ValueError('batch item record must be a dict')
            if paper_id in seen:
                raise ValueError(f'duplicate paper_id in batch: {paper_id!r}')
            seen.add(paper_id)
            staged.write((_json((paper_id, input_hash, _json(record))) + '\n').encode('utf-8'))
        staged.seek(0)
        yield staged
