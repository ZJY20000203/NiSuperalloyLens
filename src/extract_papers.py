"""Extract structured alloy data from committed MinerU Markdown in a legacy pipeline run."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
from pathlib import Path

from src import parse_papers
from src.common import records, run_store
from src.common.artifact_names import safe_name
from src.common.progress import Progress

STATUS = 'extraction_status.jsonl'
EXTRACTION_VERSION = 1
GROUPS = ('paper', 'properties', 'creep', 'processing')


def _is_result(value):
    return (isinstance(value, dict) and isinstance(value.get('paper'), dict)
            and all(isinstance(value.get(group), list)
                    and all(isinstance(row, dict) for row in value[group]) for group in GROUPS[1:]))


def _result_path(run_dir, paper_id):
    return run_store.artifact_path(run_dir, f'extracted/{Path(safe_name(paper_id)).stem}.json')


def _recover(output, paper_id, input_hash):
    try:
        result = run_store.read_object(output)
        payload = {group: result.get(group) for group in GROUPS}
        if (result.get('paper_id') == paper_id and result.get('input_hash') == input_hash
                and _is_result(payload) and result.get('result_hash') == records.fingerprint(payload)):
            return run_store.file_sha256(output)
    except (OSError, ValueError):
        pass
    return None


def run_extract(run_dir: Path, *, resume: bool = False, extractor=None, api_key: str | None = None,
                model: str | None = None, base_url: str | None = None) -> dict:
    from alloy_data_extraction.extraction import AlloyExtractionError, AlloyExtractor
    from src.common import config

    api_key = api_key if api_key is not None else config.DF_API_KEY
    model = model if model is not None else config.DF_MODEL_ID
    base_url = base_url if base_url is not None else config.DF_BASE_URL
    run_dir = Path(run_dir).resolve()
    run_store.require_collected(run_dir)
    with run_store.run_lock(run_dir):
        downloads, download_hash = parse_papers.download_snapshot(run_dir)
        states = run_store.read_state(run_dir)
        parsing = states.get('parse', {})
        if parsing.get('status') not in {'done', 'partial', 'running'}:
            raise ValueError('run the PDF parse stage before extraction')
        if parsing.get('download_hash') != download_hash:
            raise ValueError('parse state is stale; resume PDF parsing first')
        parse_path = run_store.artifact_path(run_dir, parse_papers.STATUS)
        if not parse_path.exists():
            raise ValueError('parse status is missing; resume PDF parsing first')
        parse_rows = run_store.read_index(parse_path, 'paper_id')
        status_path = run_store.artifact_path(run_dir, STATUS)
        if not resume and (status_path.exists() or 'extract' in states):
            raise ValueError('extract stage already started; use --resume')
        state = dict(key='extract', download_hash=download_hash, parse_hash=records.fingerprint(parse_rows), status='running')
        run_store.save_state(run_dir, state)
        old = run_store.read_index(status_path, 'paper_id')
        run_store.write_jsonl(status_path, [row for pid, row in old.items() if pid in downloads])
        progress = Progress(run_dir, 'extract')
        progress.emit('stage_start', f'Alloy data extraction: checking {len(downloads)} paper records', total=len(downloads))
        rows, candidates = {}, []
        reused = 0

        def record(pid, status, reason='', **extra):
            row = dict(paper_id=pid, status=status)
            if reason:
                row['reason'] = reason
            row.update(extra)
            rows[pid] = row
            run_store.upsert_jsonl(status_path, row)

        for pid, download in downloads.items():
            row = parse_rows.get(pid, {})
            if download.get('status') != 'done' or download.get('format') != 'pdf':
                record(pid, 'skipped', 'no_pdf')
                continue
            expected = records.fingerprint([parse_papers.PARSE_VERSION, pid, download.get('file_hash'),
                                            parsing.get('model_version')])
            if row.get('status') != 'done' or row.get('input_hash') != expected:
                record(pid, 'blocked', 'upstream_parse_not_done')
                continue
            artifact = parse_papers.read_parsed(run_dir, pid, expected)
            if not artifact or any(row.get(key) != value for key, value in artifact.items()):
                record(pid, 'blocked', 'invalid_parse_artifact')
                continue
            candidates.append((pid, row))
        if candidates and extractor is None and not all(value.strip() for value in (api_key, model, base_url)):
            for pid, _ in candidates:
                record(pid, 'pending', 'missing_extraction_configuration')
        elif candidates:
            service = extractor if extractor is not None else AlloyExtractor(api_key, model, base_url)
            context = service if extractor is None and hasattr(service, '__enter__') else nullcontext(service)
            with context:
                for index, (pid, row) in enumerate(candidates, 1):
                    markdown_path = row['markdown_path']
                    input_hash = records.fingerprint([EXTRACTION_VERSION, pid, row['input_hash'],
                                                      row['markdown_hash'], service.fingerprint])
                    output = _result_path(run_dir, pid)
                    relative = output.relative_to(run_dir).as_posix()
                    digest = _recover(output, pid, input_hash)
                    if digest is not None:
                        reused += 1
                        record(pid, 'done', input_hash=input_hash, path=relative, file_hash=digest)
                        continue
                    record(pid, 'pending', 'extracting', input_hash=input_hash)
                    source = run_store.artifact_path(run_dir, markdown_path)
                    try:
                        markdown = source.read_text(encoding='utf-8')
                        with progress.waiting(f'Paper {index}/{len(candidates)}: extracting alloy data', index=index):
                            data = service.extract(markdown)
                        if not _is_result(data):
                            raise ValueError('invalid extraction output')
                        payload = {group: data[group] for group in GROUPS}
                        result = dict(paper_id=pid, input_hash=input_hash, result_hash=records.fingerprint(payload),
                                      schema_version='ni-superalloy-v2',
                                      source=dict(pdf=downloads[pid]['path'], markdown=markdown_path,
                                                  markdown_sha256=row['markdown_hash']), **payload)
                    except AlloyExtractionError:
                        record(pid, 'failed', 'extraction_service_error', input_hash=input_hash)
                        continue
                    except (ValueError, OSError):
                        record(pid, 'failed', 'invalid_extraction_input_or_output', input_hash=input_hash)
                        continue
                    run_store.write_object(output, result)
                    record(pid, 'done', input_hash=input_hash, path=relative,
                           file_hash=run_store.file_sha256(output))
        totals = {status: sum(row['status'] == status for row in rows.values())
                  for status in ('done', 'failed', 'pending', 'skipped', 'blocked')}
        summary = dict(complete=not (totals['failed'] or totals['pending'] or totals['blocked']),
                       total=len(rows), reused=reused, succeeded=totals.pop('done'), **totals)
        run_store.save_state(run_dir, {**state, **summary, 'status': 'done' if summary['complete'] else 'partial'})
        progress.emit('stage_end', 'Alloy data extraction stage finished', **summary)
        return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('run_dir', type=Path, help='Legacy run directory previously processed by src.parse_papers')
    ap.add_argument('--resume', action='store_true')
    args = ap.parse_args(argv)
    try:
        summary = run_extract(args.run_dir, resume=args.resume)
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        from src.common.redact import redact
        ap.exit(2, f'extract: {redact(exc)}\n')
    print(json.dumps(summary))
    return 0 if summary['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
