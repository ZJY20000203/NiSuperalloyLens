"""Atomic JSONL snapshots and process-scoped run directory locking."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from src.common.records import SCHEMA_VERSION


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    with Path(path).open(encoding='utf-8') as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError('expected a JSON object')
            except ValueError as exc:
                raise ValueError(f'{path}:{number}: invalid JSONL record') from exc
            rows.append(row)
    return rows


def sync_dir(path: Path) -> None:
    """Persist a rename on POSIX; Windows has no directory fsync."""
    if os.name == 'nt':
        return
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        # Some network or virtual filesystems do not support directory fsync.
        pass


def _is_transient_windows_lock(exc: OSError) -> bool:
    """Recognize the flaky Windows errors that a short retry resolves."""
    if os.name != 'nt':
        return False
    # 5=ACCESS_DENIED, 32=SHARING_VIOLATION, 33=LOCK_VIOLATION (e.g. antivirus or
    # a search indexer briefly holding the destination).
    if getattr(exc, 'winerror', None) in (5, 32, 33):
        return True
    return exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY)


def replace_file(source: Path, dest: Path) -> None:
    """Atomically move `source` over `dest`, retrying transient Windows lock errors."""
    attempts = 6
    for attempt in range(1, attempts + 1):
        try:
            os.replace(source, dest)
            return
        except OSError as exc:
            if attempt == attempts or not _is_transient_windows_lock(exc):
                raise
            time.sleep(0.2 * attempt)


@contextmanager
def _atomic_text(path: Path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n', dir=path.parent,
                                         prefix=f'.{path.name}.', suffix='.tmp', delete=False) as stream:
            temp = Path(stream.name)
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        replace_file(temp, path)
        sync_dir(path.parent)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def write_jsonl(path: Path, rows) -> None:
    with _atomic_text(path) as stream:
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('JSONL rows must be objects')
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')


def write_json(path: Path, value: dict) -> None:
    with _atomic_text(path) as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write('\n')


def upsert_jsonl(path: Path, row: dict, key: str = 'paper_id') -> None:
    path = Path(path)
    prev = read_jsonl(path) if path.exists() else []
    indexed = {item[key]: item for item in prev}
    if len(indexed) != len(prev):
        raise ValueError(f'{path}: duplicate {key}')
    indexed[row[key]] = row
    write_jsonl(path, indexed.values())


@contextmanager
def run_lock(run_dir: Path, *, timeout: float = 0):
    """One writer per directory, optionally waiting up to timeout seconds for it."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / '.run.lock').open('a+b') as stream:
        fd = stream.fileno()
        windows = os.name == 'nt'
        if windows:
            import msvcrt
        else:
            import fcntl
        deadline = time.monotonic() + timeout
        while True:
            try:
                if windows:
                    stream.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if windows:
                    contended = (exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
                                 or getattr(exc, 'winerror', None) in (32, 33))
                elif isinstance(exc, BlockingIOError):
                    contended = True
                else:
                    raise
                remaining = deadline - time.monotonic()
                if not contended or remaining <= 0:
                    raise RuntimeError(f'run directory already locked: {run_dir}') from exc
                time.sleep(min(0.1, remaining))
        try:
            yield
        finally:
            if windows:
                stream.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)


def read_state(run_dir: Path) -> dict[str, dict]:
    path = Path(run_dir) / 'state.jsonl'
    rows = read_jsonl(path) if path.exists() else []
    try:
        indexed = {row['key']: row for row in rows}
    except (KeyError, TypeError) as exc:
        raise ValueError(f'{path}: invalid state keys') from exc
    if len(indexed) != len(rows) or not all(isinstance(key, str) and key for key in indexed):
        raise ValueError(f'{path}: invalid or duplicate state keys')
    return indexed


def save_state(run_dir: Path, row: dict) -> None:
    upsert_jsonl(Path(run_dir) / 'state.jsonl', row, key='key')


def require_collected(run_dir: Path) -> dict:
    """Validate a completed standalone collection or legacy pipeline run."""
    run_dir = Path(run_dir)
    state = read_state(run_dir)
    header = state.get('collect', state.get('run'))
    if not header or header.get('status') != 'done':
        raise ValueError(f'{run_dir}: collection is not complete; run python -m src.collect or migrate legacy metadata first')
    if header.get('schema_version') != SCHEMA_VERSION:
        raise ValueError(f'{run_dir}: unsupported run schema')
    if not (run_dir / 'metadata.jsonl').is_file():
        raise FileNotFoundError(f'{run_dir}: missing metadata.jsonl')
    return header


def artifact_path(run_dir: Path, relative: str) -> Path:
    """Resolve a canonical in-run path without accepting links or traversal."""
    if not isinstance(relative, str) or not relative or '\\' in relative or ':' in relative:
        raise ValueError('invalid run artifact path')
    if any(part in ('', '.', '..') for part in relative.split('/')):
        raise ValueError('invalid run artifact path')
    path = run_dir.joinpath(*relative.split('/'))
    if path.is_symlink() or path.resolve() != path:
        raise ValueError('unsafe run artifact path')
    return path


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def read_index(path: Path, key: str) -> dict[str, dict]:
    if not path.exists():
        return {}
    indexed = {}
    for row in read_jsonl(path):
        value = row.get(key)
        if not isinstance(value, str) or not value or value in indexed:
            raise ValueError(f'{path.name}: invalid or duplicate {key}')
        indexed[value] = row
    return indexed


def read_object(path: Path) -> dict:
    with path.open(encoding='utf-8') as stream:
        result = json.load(stream)
    if not isinstance(result, dict):
        raise ValueError(f'{path.name}: expected a JSON object')
    return result


def write_object(path: Path, value: dict) -> None:
    # One JSONL row is also a valid JSON object; use the same durable writer.
    write_jsonl(path, [value])
