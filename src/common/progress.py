"""Human-readable stderr and append-only JSONL progress, separate from checkpoints."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import sys
from threading import Event, Lock, Thread
from time import monotonic

_WAIT_INTERVAL = 10.0
_TERMINAL_SUMMARY_EVENTS = {
    'collect': {'stage_start', 'stage_end', 'coverage_summary', 'corpus_excluded', 'corpus_failed'},
    'screen': {'stage_start', 'reuse_summary', 'stage_end'},
    'download': {'start', 'end'},
}


def grid(title: str, cells: list[str], per_line: int = 5) -> str:
    """A heading followed by indented rows of comma-separated cells."""
    rows = (", ".join(cells[i:i + per_line]) for i in range(0, len(cells), per_line))
    return "\n".join([title, *(f"  {row}" for row in rows)])


def _stderr(line: str) -> None:
    # A redirected ASCII-only terminal should not break a run.
    stream = sys.stderr
    encoding = getattr(stream, 'encoding', None) or 'utf-8'
    try:
        print(line.encode(encoding, errors='replace').decode(encoding), file=stream, flush=True)
    except (OSError, ValueError):
        pass


class Progress:
    def __init__(self, run_dir: Path | None, stage: str):
        self.path = run_dir / 'progress.jsonl' if run_dir is not None else None
        self.stage = stage
        self.started = monotonic()
        self._lock = Lock()

    def emit(self, event: str, message: str, **fields) -> None:
        """Log only caller-curated fields (never raw request, response or exception)."""
        with self._lock:
            now = datetime.now().astimezone()
            summaries = _TERMINAL_SUMMARY_EVENTS.get(self.stage)
            if summaries is None:
                _stderr(f'[{now:%H:%M:%S}] [{self.stage}] {message}')
            elif event in summaries:
                _stderr(message)
            else:
                _stderr(f'[{self.stage}] {message}')
            if self.path is None:
                return
            entry = dict(timestamp=now.isoformat(timespec='seconds'), stage=self.stage, event=event,
                         elapsed_s=round(monotonic() - self.started, 1), message=message, **fields)
            try:
                if self.path.is_symlink() or (self.path.exists() and not self.path.is_file()):
                    raise OSError('invalid progress log path')
                with self.path.open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
            except OSError:
                self.path = None
                _stderr(f'[{self.stage}] Could not write the progress log; continuing to report progress in the terminal.')

    @contextmanager
    def waiting(self, operation: str, *, compact: bool = False, **fields):
        """Report a heartbeat without changing timeouts; compact stderr-only logs skip the start line."""
        started = monotonic()
        if not compact or self.path is not None:
            self.emit('request_start', operation, **fields)
        finished = Event()

        def heartbeat():
            while not finished.wait(_WAIT_INTERVAL):
                seconds = int(monotonic() - started)
                message = (f'{operation} — waiting ({seconds}s)' if compact
                           else f'{operation}: still waiting ({seconds}s elapsed)')
                self.emit('waiting', message, wait_s=seconds, **fields)

        worker = Thread(target=heartbeat, daemon=True)
        worker.start()
        try:
            yield
        finally:
            finished.set()
            worker.join()
