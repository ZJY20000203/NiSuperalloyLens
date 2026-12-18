"""SQLite snapshots and checkpoints for yearly PDF download batches."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from src.common import records, run_store

from .fetch import checked_path


def read_relevant(path: Path, year: int) -> tuple[list[dict], int]:
    """Pin the relevant records for one publication year, in export order."""
    found: dict[str, dict] = {}
    unknown = 0
    for row in run_store.read_jsonl(checked_path(path)):
        if row.get("label") != "relevant" or row.get("status", "done") != "done":
            raise ValueError("download input must be a relevant.jsonl export (completed relevant rows only)")
        rec = records.read_record(row)
        raw_year = row.get("year")
        year_text = str(raw_year) if type(raw_year) in (str, int) else ""
        if len(year_text) != 4 or not year_text.isascii() or not year_text.isdigit() or year_text[0] == "0":
            unknown += 1
        elif int(year_text) == year:
            pid = rec["paper_id"]
            if pid in found:
                raise ValueError("duplicate paper_id in relevant.jsonl")
            rec.pop("abstract", None)
            found[pid] = rec
    return list(found.values()), unknown


def open_download_state(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(checked_path(path))
    try:
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = sqlite3.Row
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 2:
            return db
        if version != 0 or db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'").fetchone():
            raise ValueError("incompatible download ledger; use a fresh output/downloads directory")
        db.executescript("""BEGIN IMMEDIATE;
            CREATE TABLE batches (
                id INTEGER PRIMARY KEY, year INTEGER NOT NULL, input_path TEXT NOT NULL,
                paper_limit INTEGER, unknown_year INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX batch_year ON batches(year, id);
            CREATE TABLE items (
                batch_id INTEGER NOT NULL REFERENCES batches(id), position INTEGER NOT NULL,
                paper_id TEXT NOT NULL, metadata_json TEXT NOT NULL,
                admitted INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'deferred'
                    CHECK (status IN ('deferred', 'queued', 'retry', 'done', 'terminal')),
                result_json TEXT,
                PRIMARY KEY (batch_id, paper_id), UNIQUE (batch_id, position)
            );
            CREATE INDEX paper_status ON items(paper_id, status);
            PRAGMA user_version = 2;
            COMMIT;
        """)
        return db
    except BaseException:
        db.close()
        raise


def latest_batch(db: sqlite3.Connection, year: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM batches WHERE year = ? ORDER BY id DESC LIMIT 1", (year,)).fetchone()


def add_batch(db: sqlite3.Connection, year: int, source: Path, limit: int | None) -> sqlite3.Row:
    papers, unknown = read_relevant(source, year)
    with db:
        bid = db.execute("INSERT INTO batches(year, input_path, paper_limit, unknown_year) VALUES (?, ?, ?, ?)",
                         (year, str(source), limit, unknown)).lastrowid
        db.executemany("INSERT INTO items(batch_id, position, paper_id, metadata_json) VALUES (?, ?, ?, ?)",
                       ((bid, pos, rec["paper_id"], json.dumps(rec, ensure_ascii=False))
                        for pos, rec in enumerate(papers)))
    return latest_batch(db, year)


def rows_for(db: sqlite3.Connection, bid: int) -> list[sqlite3.Row]:
    return db.execute("SELECT * FROM items WHERE batch_id = ? ORDER BY position", (bid,)).fetchall()


def save_result(db: sqlite3.Connection, bid: int, result: dict, *, attempted: bool = False) -> None:
    with db:
        db.execute("UPDATE items SET status = ?, result_json = ?, attempts = attempts + ? "
                   "WHERE batch_id = ? AND paper_id = ?",
                   (result["status"], json.dumps(result, ensure_ascii=False), int(attempted), bid, result["paper_id"]))


def terminal_rows_for_year(db: sqlite3.Connection, year: int) -> list[sqlite3.Row]:
    return db.execute("""WITH latest AS (
        SELECT paper_id, MAX(batch_id) AS batch_id FROM items JOIN batches ON batches.id = items.batch_id
        WHERE batches.year = ? AND items.status != 'deferred' GROUP BY paper_id
    ) SELECT items.* FROM items JOIN latest USING (paper_id, batch_id)
      WHERE items.status = 'terminal' ORDER BY items.paper_id""", (year,)).fetchall()
