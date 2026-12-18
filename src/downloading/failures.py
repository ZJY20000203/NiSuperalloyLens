"""Project the SQLite ledger into a yearly handoff list for manual PDF downloads."""
from __future__ import annotations

import json

from src.common import records, run_store
from src.common.redact import redact

from .fetch import artifact_hash, artifact_path, checked_path, public_url
from .store import save_result, terminal_rows_for_year


def write_year_failures(db, root, year: int, pdf_dir) -> tuple[int, int]:
    """Reconcile terminal failures with local PDFs, then publish the remaining handoff."""
    entries = []
    recognized = 0
    for row in terminal_rows_for_year(db, year):
        metadata = json.loads(row["metadata_json"])
        result = json.loads(row["result_json"])
        pid = row["paper_id"]
        path = artifact_path(pdf_dir, pid)
        if digest := artifact_hash(path):
            save_result(db, row["batch_id"], dict(paper_id=pid, status="done", acq_status="acquired",
                                                   format="pdf", path=path.relative_to(root).as_posix(),
                                                   file_hash=digest))
            recognized += 1
            continue
        landing = next((safe for link in metadata.get("links", []) if link["kind"] == "landing"
                        and (safe := public_url(link["url"]))), "")
        entries.append(dict(paper_id=pid, title=redact(metadata["title"]), year=year,
                            doi=records.doi_for(metadata) or None, landing_url=landing or None,
                            last_url=public_url(result.get("url", "")) or None,
                            acq_status=result["acq_status"], reason=result["reason"],
                            expected_filename=path.name))
    run_store.write_jsonl(checked_path(pdf_dir.parent / "failures.jsonl"), entries)
    return recognized, len(entries)
