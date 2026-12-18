"""Merge completed collection batches into the deduplicated main corpus."""

from __future__ import annotations

import pathlib
from typing import Iterable

from src.collection.settings import saved_batch_config
from src.common import records, run_store

NOT_IN_CORPUS = "not_in_corpus.jsonl"
SUBSTANDARD = "substandard.jsonl"


def merge_into(by_id: dict[str, dict], rows: Iterable[dict]) -> None:
    for row in rows:
        pid = row["paper_id"]
        by_id[pid] = records.merge_records(by_id[pid], row) if pid in by_id else row


def exclusion_reasons(record: dict) -> list[str]:
    """Gate on missing content or explicitly typed notices, independent of downloadability."""
    reasons = [f"missing_{field}" for field in ("title", "abstract") if not records.clean_text(record.get(field))]
    doc_type = records.normalize_doc_type(record.get("doc_type"))
    if doc_type in records.EXCLUDED_DOC_TYPES:
        reasons.append(f"doc_type:{doc_type}")
    return reasons


def merge_scopus_aliases(by_id: dict[str, dict]) -> dict[str, str]:
    """Fold legacy EIDs into DOI records and return only the aliases actually merged."""
    claims: dict[str, str | None] = {}
    for paper_id, row in by_id.items():
        if records.doi_for(row):
            for alias in row.get("aliases", []):
                if claims.setdefault(alias, paper_id) != paper_id:
                    claims[alias] = None  # Claimed by two DOIs: ambiguous, never merged.
    merged_aliases = {}
    for alias, paper_id in claims.items():
        if paper_id is not None and alias in by_id:
            previous = by_id.pop(alias)
            by_id[paper_id] = records.merge_records(by_id[paper_id], {**previous, "paper_id": paper_id})
            merged_aliases[alias] = paper_id
    return merged_aliases


def load_metadata(path: pathlib.Path) -> dict[str, dict]:
    rows = run_store.read_jsonl(path)
    by_id = {row["paper_id"]: row for row in map(records.read_record, rows)}
    if len(by_id) != len(rows):
        raise ValueError(f"duplicate paper_id in {path}")
    return by_id


def write_metadata(path: pathlib.Path, by_id: dict[str, dict]) -> None:
    # Stable order independent of provider timing, also when a page is replayed on resume.
    run_store.write_jsonl(path, (by_id[pid] for pid in sorted(by_id)))


def _completed_batches(root: pathlib.Path):
    for batch in sorted(root.iterdir()):
        if not batch.is_dir() or batch.is_symlink() or batch.resolve() != batch:
            continue
        header = run_store.read_state(batch).get("collect")
        if header and header.get("status") == "done" and header.get("complete") is True:
            saved_batch_config(header, batch)
            yield batch, header


def update_corpus(root: pathlib.Path) -> tuple[int, int, dict[pathlib.Path, int]]:
    """Rebuild corpus and exclusion reports; return (eligible, excluded, excluded per batch)."""
    by_id: dict[str, dict] = {}
    batch_ids: dict[pathlib.Path, tuple[str, ...]] = {}
    with run_store.run_lock(root, timeout=60):
        for batch, header in _completed_batches(root):
            batch_rows = load_metadata(batch / "metadata.jsonl")
            if len(batch_rows) != header.get("records_after_dedupe"):
                raise ValueError(f"completed collection metadata count mismatch in {batch}")
            batch_ids[batch] = tuple(batch_rows)
            merge_into(by_id, batch_rows.values())
        merged_aliases = merge_scopus_aliases(by_id)
        eligible, excluded = {}, {}
        for paper_id, row in by_id.items():
            if reasons := exclusion_reasons(row):
                excluded[paper_id] = {"paper_id": paper_id, "exclusion_reasons": reasons, **row}
            else:
                eligible[paper_id] = row
        write_metadata(root / "corpus.jsonl", eligible)
        write_metadata(root / NOT_IN_CORPUS, excluded)
        batch_excluded = {}
        for batch, paper_ids in batch_ids.items():
            excluded_ids = {merged_aliases.get(pid, pid) for pid in paper_ids}.intersection(excluded)
            write_metadata(batch / SUBSTANDARD, {pid: excluded[pid] for pid in excluded_ids})
            batch_excluded[batch] = len(excluded_ids)
    return len(eligible), len(excluded), batch_excluded
