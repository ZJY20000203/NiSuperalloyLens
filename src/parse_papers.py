"""Parse verified PDFs from a legacy pipeline run using the MinerU v4 cloud service."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

from src.common import records, run_store
from src.common.artifact_names import safe_name
from src.common.progress import Progress

DOWNLOAD = 'download_status.jsonl'
STATUS = 'parse_status.jsonl'
BATCHES = 'parse_batches.jsonl'
DEFAULT_BATCH_SIZE = 10
DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_POLL_TIMEOUT = 900.0
MAX_PDF_BYTES = 200 * 1000 * 1000
PARSE_VERSION = 1


def download_snapshot(run_dir: Path) -> tuple[dict[str, dict], str]:
    """Read a verified legacy download snapshot while holding the run lock."""
    run_store.require_collected(run_dir)
    state = run_store.read_state(run_dir)
    fetch = state.get('fetch', {})
    screen = state.get('screen', {})
    if fetch.get('status') not in {'done', 'partial'} or screen.get('status') != 'done':
        raise ValueError('PDF parsing requires a legacy run with completed screening and a download snapshot; '
                         'year-based download batches are not supported')
    for name in ('metadata', 'screening'):
        snapshot = run_store.read_jsonl(run_store.artifact_path(run_dir, f'{name}.jsonl'))
        if (records.fingerprint(snapshot) != fetch.get(f'{name}_hash')
                or fetch[f'{name}_hash'] != screen.get(f'{name}_hash')):
            raise ValueError('legacy download state is stale; '
                             'use a run with matching metadata and screening snapshots')
    path = run_store.artifact_path(run_dir, DOWNLOAD)
    if not path.is_file():
        raise ValueError(f'legacy download status ({DOWNLOAD}) is missing')
    downloads = run_store.read_index(path, 'paper_id')
    return downloads, records.fingerprint(downloads)


def parsed_directory(run_dir: Path, paper_id: str) -> Path:
    return run_store.artifact_path(run_dir, f'parsed/{Path(safe_name(paper_id)).stem}')


def _relative(run_dir: Path, path: Path) -> str:
    return path.relative_to(run_dir).as_posix()


def read_parsed(run_dir: Path, paper_id: str, fingerprint: str) -> dict | None:
    """Recover a committed directory even if its status write was interrupted."""
    try:
        directory = parsed_directory(run_dir, paper_id)
        prefix = _relative(run_dir, directory)
        marker = run_store.read_object(run_store.artifact_path(run_dir, f'{prefix}/manifest.json'))
        markdown = run_store.artifact_path(run_dir, f'{prefix}/full.md')
        if (marker.get('paper_id') == paper_id and marker.get('input_hash') == fingerprint
                and marker.get('markdown_hash') == run_store.file_sha256(markdown)):
            return dict(markdown_path=_relative(run_dir, markdown), markdown_hash=marker['markdown_hash'])
    except (OSError, ValueError):
        pass
    return None


def _commit_result(write_result, blob, run_dir, paper_id, input_hash):
    directory = parsed_directory(run_dir, paper_id)
    directory.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.parse-', dir=directory.parent) as temporary:
        staging = Path(temporary) / 'new'
        staging.mkdir()
        write_result(blob, staging)
        run_store.write_object(staging / 'manifest.json', dict(
            paper_id=paper_id, input_hash=input_hash,
            markdown_hash=run_store.file_sha256(staging / 'full.md')))
        previous = Path(temporary) / 'previous'
        if directory.exists():
            if not directory.is_dir():
                raise ValueError('parse output is not a directory')
            directory.rename(previous)
        try:
            os.replace(staging, directory)
        except BaseException:
            if previous.exists() and not directory.exists():
                previous.rename(directory)
            raise
        run_store.sync_dir(directory.parent)
    return read_parsed(run_dir, paper_id, input_hash)


def _reason(error):
    code = getattr(error, 'code', None)
    return code if isinstance(code, str) and re.fullmatch(r'[a-z0-9_:-]{1,64}', code) else 'invalid_result'


def _source(run_dir: Path, paper_id: str, row: dict) -> Path:
    name = 'pdfs/' + safe_name(paper_id)
    if row.get('path') != name:
        raise ValueError('pdf_path_mismatch')
    path = run_store.artifact_path(run_dir, name)
    if not path.is_file():
        raise ValueError('pdf_missing')
    size = path.stat().st_size
    if not size or size > MAX_PDF_BYTES:
        raise ValueError('pdf_size_limit')
    if not row.get('file_hash') or run_store.file_sha256(path) != row['file_hash']:
        raise ValueError('pdf_hash_mismatch')
    return path


def run_parse(run_dir: Path, *, api_key: str | None = None, model_version: str | None = None,
              resume: bool = False, retry_failed: bool = False, client=None,
              batch_size: int = DEFAULT_BATCH_SIZE, poll_interval: float = DEFAULT_POLL_INTERVAL,
              poll_timeout: float = DEFAULT_POLL_TIMEOUT) -> dict:
    """Resume a known cloud batch before considering new uploads.

    The journal deliberately excludes signed URLs. A never-started upload can
    reserve a new URL; a possibly started upload is only polled, never replayed.
    """
    from alloy_data_extraction.parsing import MinerUClient, MinerUError, write_result
    from alloy_data_extraction.parsing.mineru import MAX_BATCH_FILES
    from src.common import config

    if retry_failed and not resume:
        raise ValueError('--retry-failed requires --resume')
    if not isinstance(batch_size, int) or not 1 <= batch_size <= MAX_BATCH_FILES:
        raise ValueError(f'MinerU batch size must be between 1 and {MAX_BATCH_FILES}')
    if not math.isfinite(poll_interval) or poll_interval <= 0 or not math.isfinite(poll_timeout) or poll_timeout < 0:
        raise ValueError('poll interval must be positive and poll timeout must be nonnegative')
    model_version = model_version if model_version is not None else config.MINERU_MODEL_VERSION
    if model_version not in {'vlm', 'pipeline'}:
        raise ValueError('MinerU PDF model must be vlm or pipeline')
    api_key = api_key if api_key is not None else config.MINERU_API_KEY
    run_dir = Path(run_dir).resolve()
    run_store.require_collected(run_dir)
    with run_store.run_lock(run_dir):
        downloads, download_hash = download_snapshot(run_dir)
        status_path = run_store.artifact_path(run_dir, STATUS)
        batch_path = run_store.artifact_path(run_dir, BATCHES)
        states = run_store.read_state(run_dir)
        if not resume and (status_path.exists() or batch_path.exists() or 'parse' in states):
            raise ValueError('parse stage already started; use --resume')
        old = run_store.read_index(status_path, 'paper_id')
        batches = run_store.read_index(batch_path, 'attempt_id')
        last = {}
        for batch in batches.values():
            for item in batch['items']:
                last[(item['paper_id'], item['input_hash'])] = (batch, item)
        state = dict(key='parse', download_hash=download_hash, model_version=model_version, status='running')
        run_store.save_state(run_dir, state)
        progress = Progress(run_dir, 'parse')
        progress.emit('stage_start', f'MinerU PDF parsing: checking {len(downloads)} download records', total=len(downloads))
        rows, todo, polling = {}, [], {}
        reused = 0
        run_store.write_jsonl(status_path, [row for pid, row in old.items() if pid in downloads])
        if not batch_path.exists():
            run_store.write_jsonl(batch_path, [])

        def record(pid, source_hash=None, input_hash=None, *, status, reason='', **extra):
            row = dict(paper_id=pid, status=status)
            if source_hash is not None:
                row['source_hash'] = source_hash
            if input_hash is not None:
                row['input_hash'] = input_hash
            if reason:
                row['reason'] = reason
            row.update(extra)
            rows[pid] = row
            run_store.upsert_jsonl(status_path, row)

        def save_batch(batch):
            run_store.upsert_jsonl(batch_path, batch, key='attempt_id')

        def row_for(item, status, reason='', **extra):
            record(item['paper_id'], item['source_hash'], item['input_hash'], status=status, reason=reason, **extra)

        for pid, download in downloads.items():
            if download.get('status') != 'done' or download.get('format') != 'pdf':
                is_xml = download.get('status') == 'done' and download.get('format') == 'xml'
                record(pid, status='skipped', reason='xml_not_supported' if is_xml else 'pdf_not_downloaded')
                continue
            source_hash = download.get('file_hash')
            fingerprint = records.fingerprint([PARSE_VERSION, pid, source_hash, model_version])
            try:
                source = _source(run_dir, pid, download)
            except (OSError, ValueError) as exc:
                supported = {'pdf_path_mismatch', 'pdf_missing', 'pdf_size_limit', 'pdf_hash_mismatch'}
                reason = str(exc) if str(exc) in supported else 'invalid_pdf_path'
                record(pid, source_hash, fingerprint, status='failed', reason=reason)
                continue
            saved = read_parsed(run_dir, pid, fingerprint)
            if saved:
                reused += 1
                record(pid, source_hash, fingerprint, status='done', **saved)
                continue
            prior = last.get((pid, fingerprint))
            if prior is not None:
                batch, item = prior
                phase = item['phase']
                if phase == 'creating':
                    # A crash before POST or before its response could have created a batch.
                    row_for(item, 'failed', 'submit_unknown')
                    continue
                if phase in {'uploading', 'submitted', 'result_failed'}:
                    if phase == 'result_failed' and not retry_failed:
                        row_for(item, 'failed', item['reason'])
                    else:
                        polling.setdefault(batch['batch_id'], (batch, []))[1].append(item)
                        row_for(item, 'pending', 'waiting_for_batch')
                    continue
                if phase == 'failed' and (item.get('ambiguous') or not retry_failed):
                    row_for(item, 'failed', item['reason'])
                    continue
                # reserved was checkpointed before any PUT; the old unused URL is not restored.
            todo.append((pid, source_hash, fingerprint, source))
            record(pid, source_hash, fingerprint, status='pending', reason='not_submitted')

        def submit(service, chunk):
            attempt = uuid.uuid4().hex
            items = [dict(paper_id=pid, source_hash=source_hash, input_hash=fingerprint,
                          data_id=f'{attempt}-{index}', name=source.name, phase='creating')
                     for index, (pid, source_hash, fingerprint, source) in enumerate(chunk)]
            batch = dict(attempt_id=attempt, items=items)
            save_batch(batch)  # before the non-idempotent POST
            try:
                with progress.waiting(f'Requesting {len(items)} upload URLs from MinerU', count=len(items)):
                    bid, urls = service.create_batch([{'name': i['name'], 'data_id': i['data_id']} for i in items])
            except MinerUError as exc:
                ambiguous = getattr(exc, 'ambiguous', False)
                code = 'submit_unknown' if ambiguous else _reason(exc)
                for item in items:
                    item.update(phase='failed', reason=code, ambiguous=ambiguous)
                save_batch(batch)
                for item in items:
                    row_for(item, 'failed', code)
                return code
            batch['batch_id'] = bid
            for item in items:
                item['phase'] = 'reserved'
            save_batch(batch)  # before the first PUT; signed URLs remain in memory
            for item, url, (_, _, _, source) in zip(items, urls, chunk):
                item['phase'] = 'uploading'
                save_batch(batch)  # a crash or transport timeout is now ambiguous
                try:
                    with progress.waiting('Uploading a verified PDF to MinerU'):
                        service.upload(url, source)
                except MinerUError as exc:
                    if not (getattr(exc, 'ambiguous', False) or getattr(exc, 'retryable', False)):
                        item.update(phase='failed', reason=_reason(exc))
                    else:
                        item['reason'] = 'upload_unknown'
                except OSError:
                    # A stream may have failed after the service received some bytes.
                    item['reason'] = 'upload_unknown'
                else:
                    item['phase'] = 'submitted'
                save_batch(batch)
                if item['phase'] == 'failed':
                    row_for(item, 'failed', item['reason'])
                else:
                    polling.setdefault(bid, (batch, []))[1].append(item)
                    row_for(item, 'pending', item.get('reason', 'waiting_for_batch'))
            return ''

        def poll(service, *, wait=True):
            deadline = time.monotonic() + poll_timeout
            while polling:
                for bid, (batch, waiting) in list(polling.items()):
                    try:
                        with progress.waiting('Checking MinerU batch status'):
                            remote = service.batch_results(bid)
                    except MinerUError as exc:
                        for item in waiting:
                            row_for(item, 'pending', _reason(exc))
                        if not getattr(exc, 'retryable', False):
                            polling.pop(bid)
                        continue
                    results = {row.get('data_id'): row for row in remote if row.get('data_id')}
                    next_wait = []
                    for item in waiting:
                        result = results.get(item['data_id'], {})
                        status = result.get('state')
                        if status == 'failed':
                            item.update(phase='failed', reason='remote_parse_failed')
                            save_batch(batch)
                            row_for(item, 'failed', item['reason'])
                        elif status == 'done':
                            try:
                                with progress.waiting('Downloading MinerU parsing results'):
                                    blob = service.download_zip(result.get('full_zip_url'))
                                saved = _commit_result(write_result, blob, run_dir, item['paper_id'], item['input_hash'])
                            except (MinerUError, OSError, ValueError) as exc:
                                if getattr(exc, 'retryable', False):
                                    row_for(item, 'pending', _reason(exc))
                                    next_wait.append(item)
                                else:
                                    item.update(phase='result_failed', reason=_reason(exc))
                                    save_batch(batch)
                                    row_for(item, 'failed', item['reason'])
                            else:
                                if saved is None:
                                    raise RuntimeError('parsed directory failed its commit check')
                                item.update(phase='submitted')  # allows recovery if local results are later damaged
                                item.pop('reason', None)
                                save_batch(batch)
                                row_for(item, 'done', **saved)
                        else:
                            next_wait.append(item)
                    if next_wait:
                        polling[bid] = (batch, next_wait)
                    else:
                        polling.pop(bid)
                if not wait or not polling or time.monotonic() >= deadline:
                    break
                time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))

        if todo or polling:
            if client is None and not api_key.strip():
                for row in list(rows.values()):
                    if row['status'] == 'pending':
                        record(row['paper_id'], row['source_hash'], row['input_hash'],
                               status='pending', reason='missing_mineru_api_key')
            else:
                context = nullcontext(client) if client is not None else MinerUClient(api_key, model_version=model_version)
                with context as service:
                    if polling and todo:
                        poll(service, wait=False)
                    for start in range(0, len(todo), batch_size):
                        code = submit(service, todo[start:start + batch_size])
                        # Avoid multiple blind submissions when the service or credentials are failing.
                        if code:
                            break
                    poll(service)
        pending = sum(row['status'] == 'pending' for row in rows.values())
        failed = sum(row['status'] == 'failed' for row in rows.values())
        summary = dict(complete=not (pending or failed), total=len(rows), reused=reused,
                       succeeded=sum(row['status'] == 'done' for row in rows.values()),
                       skipped=sum(row['status'] == 'skipped' for row in rows.values()),
                       pending=pending, failed=failed)
        run_store.save_state(run_dir, {**state, **summary, 'status': 'done' if summary['complete'] else 'partial'})
        progress.emit('stage_end', 'MinerU PDF parsing stage finished', **summary)
        return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('run_dir', type=Path, help='Legacy run directory, not a year-based download batch')
    ap.add_argument('--resume', action='store_true')
    ap.add_argument('--retry-failed', action='store_true')
    ap.add_argument('--poll-timeout', type=float, default=DEFAULT_POLL_TIMEOUT)
    args = ap.parse_args(argv)
    try:
        summary = run_parse(args.run_dir, resume=args.resume, retry_failed=args.retry_failed,
                            poll_timeout=args.poll_timeout)
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        from src.common.redact import redact
        ap.exit(2, f'parse: {redact(exc)}\n')
    print(json.dumps(summary))
    return 0 if summary['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
