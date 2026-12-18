"""Bounded, resumable execution of the pinned corpus screening queue."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Event, Lock, local
from time import monotonic

from src.common.progress import Progress
from src.screening.classify import prompts
from src.screening.classify.base import Classifier
from src.screening.classify.llm import FatalClassificationError, LLMClassifier, TerminalClassificationTimeout
from src.screening.rules import can_reuse, evidence_for, failure_reason, verdict_fields
from src.screening.store import Store

_OUTCOMES = {"relevant": "relevant", "gray": "gray", "exclude": "exclude",
             "failed": "failed (retry on resume)"}


def screen_batch(store: Store, batch: str, classifier: Classifier, stats: Counter,
                 progress: Progress, *, workers: int, resume: bool) -> None:
    """Screen pinned items with at most 'workers' outstanding model requests.

    The calling thread alone looks up and saves results. A model slot is only
    released after its outcome is committed. Results can commit out of order;
    the store retains the original batch order. Fatal model errors stop new
    submissions, but already dispatched outcomes are drained. On interruption,
    cancel queued requests and salvage completed outcomes without waiting for
    running requests; unfinished items can be retried on resume.

    The built-in LLM uses one independent client per pool thread with multiple
    workers. An LLM with an injected session requires a single worker; custom
    classifiers shared across multiple workers must be thread-safe.

    Progress counts only items needing a model call on this run. Reuse on
    resume is counted separately before dispatch.
    """
    if type(workers) is not int or workers < 1:
        raise ValueError("workers must be a positive integer")

    total = store.batch_size(batch)
    items = iter(store.batch_items(batch))
    clone_llm = workers > 1 and type(classifier) is LLMClassifier
    if clone_llm and classifier.uses_custom_session:
        raise ValueError("an LLMClassifier with an injected session requires workers=1")

    if resume:
        reused = Counter()
        for item in items:
            pid, digest = item["paper_id"], item["input_hash"]
            saved = item["result"] or {}
            if not can_reuse(saved, digest):
                saved = store.reusable(pid, digest) or {}
                if not can_reuse(saved, digest):
                    continue
                # Another batch may have completed this input while this one was paused.
                store.save_result(batch, saved)
            stats["reused"] += 1
            reused[saved["label"]] += 1
        reused_total = reused.total()
        total -= reused_total
        progress.emit("reuse_summary", f"Reused: {reused_total} papers "
                      f"({reused['relevant']} relevant, {reused['gray']} gray, "
                      f"{reused['exclude']} exclude); {total} to screen")
        # Re-read in pinned order instead of holding all pending abstracts in memory.
        items = (item for item in store.batch_items(batch)
                 if not can_reuse(item["result"] or {}, item["input_hash"]))
    if not total:
        return

    thread_state = local()
    stop = Event()
    dispatch_lock = Lock()

    def stop_submissions():
        # Serialize the fatal signal with submit(), never with network or SQLite I/O.
        with dispatch_lock:
            stop.set()

    def classify(row, evidence):
        # Measure in the worker, including retries and backoff but not executor queue time.
        started = monotonic()
        fatal = timed_out = False
        try:
            client = classifier
            if clone_llm:
                # One client per pool thread, with the configuration that planned the batch.
                client = getattr(thread_state, "classifier", None)
                if client is None:
                    client = thread_state.classifier = classifier.clone()
            row.update(verdict_fields(client.classify(evidence)))
            if isinstance(client, LLMClassifier):
                row.update(model=client.model, prompt_version=prompts.PROMPT_VERSION)
        except Exception as exc:
            fatal = isinstance(exc, FatalClassificationError)
            if fatal:
                stop_submissions()
            timed_out = isinstance(exc, TerminalClassificationTimeout)
            row.update(status="failed", reason=failure_reason(exc))
        except BaseException:
            stop_submissions()
            raise
        row["elapsed_s"] = monotonic() - started
        return row, fatal, timed_out

    completed = 0

    def report(row, *, timed_out=False):
        nonlocal completed
        completed += 1
        decision = row["label"] if row["status"] == "done" else row["status"]
        outcome = "failed (timeout; retry on resume)" if timed_out else _OUTCOMES[decision]
        progress.emit("paper_result", f"{completed}/{total} {outcome} ({row['elapsed_s']:.2f} s)")

    pending = set()
    fatal_reported = False

    def commit(future):
        nonlocal fatal_reported
        row, fatal, timed_out = future.result()
        store.save_result(batch, row)
        pending.remove(future)
        report(row, timed_out=timed_out)
        if fatal and not fatal_reported:
            # The stored reason uses the usual redactor; do not log custom exception text.
            progress.emit("configuration_error", "Model configuration error; correct it before resuming.")
            fatal_reported = True

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="corpus-screen")
    drained = False
    exhausted = False
    try:
        while True:
            for future in tuple(pending):
                if future.done():
                    commit(future)

            if exhausted or stop.is_set():
                if not pending:
                    break
            elif len(pending) < workers:
                item = next(items, None)
                if item is None:
                    exhausted = True
                    continue
                pid, digest, record = item["paper_id"], item["input_hash"], item["record"]
                row = {"paper_id": pid, "input_hash": digest, "status": "done", "label": None}
                evidence = evidence_for(record)
                with dispatch_lock:
                    if stop.is_set():
                        continue
                    pending.add(pool.submit(classify, row, evidence))
                    stats["attempted"] += 1
                continue

            # A short timed wait stays responsive to Ctrl+C, including on Windows.
            wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
        drained = True
    except KeyboardInterrupt:
        stop_submissions()
        for future in pending:
            if future.cancel():
                stats["attempted"] -= 1
        for future in tuple(pending):
            if future.done() and not future.cancelled():
                try:
                    commit(future)
                except KeyboardInterrupt:
                    # Also covers a classifier that raised KeyboardInterrupt.
                    continue
        raise
    finally:
        # On normal/fatal completion all futures were drained above. On Ctrl+C
        # running requests may finish, but these workers never access the store.
        pool.shutdown(wait=drained, cancel_futures=True)
