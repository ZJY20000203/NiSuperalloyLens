"""Standalone CLI for resumable corpus abstract screening."""

from __future__ import annotations

import argparse
import math
import sys

from src.common.redact import redact
from src.screening.store import is_positive_int64


def _positive_int(text: str) -> int:
    value = int(text)
    if not is_positive_int64(value):
        raise argparse.ArgumentTypeError("must be a positive 64-bit integer")
    return value


def _year(text: str) -> int:
    if not (len(text) == 4 and text.isascii() and text.isdigit()):
        raise argparse.ArgumentTypeError("must be a four-digit year")
    return int(text)


def _seconds(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be finite and positive")
    return value


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="screen.py", add_help=False, allow_abbrev=False,
        usage=("%(prog)s [--help] [--max-papers] [--year] [--screen-workers] [--timeout]\n"
               "                 [--max-attempts] [--screen-dir] [--resume] [--export-only]"),
        description="Resumable large language model screening of the deduplicated corpus.",
        formatter_class=lambda prog: argparse.HelpFormatter(prog, width=100),
    )
    ap.add_argument("--help", action="help", help="Show this help message and exit")
    ap.add_argument("--max-papers", type=_positive_int, metavar="",
                    help="Total paper limit per batch, not incremental; raise it on resume to queue more")
    ap.add_argument("--year", type=_year, metavar="", help="Only queue papers published in this year")
    ap.add_argument("--screen-workers", type=_positive_int, metavar="",
                    help="Maximum number of papers screened concurrently")
    ap.add_argument("--timeout", type=_seconds, metavar="", help="Timeout per model request in seconds (default: 120)")
    ap.add_argument("--max-attempts", type=_positive_int, metavar="",
                    help="Total attempts per paper on request failures (default: 3)")
    ap.add_argument("--screen-dir", metavar="", help="Existing batch name or path for resume or export")
    ap.add_argument("--resume", action="store_true", help="Resume a batch and fill available slots from the current corpus")
    ap.add_argument("--export-only", action="store_true",
                    help="Refresh relevant.jsonl, gray.jsonl and exclude.jsonl without model requests")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _parser()
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        ap.print_help()
        return 0
    args = ap.parse_args(argv)
    if args.export_only and (args.timeout is not None or args.max_attempts is not None):
        ap.error("--export-only cannot be combined with --timeout or --max-attempts")
    options = dict(screen_dir=args.screen_dir, limit=args.max_papers, year=args.year,
                   workers=args.screen_workers, resume=args.resume, export_only=args.export_only)
    try:
        # Importing reads .env and validates SCREEN_* settings.
        from src.screening.runner import check_options, run_corpus_screen

        check_options(**options)
    except ValueError as exc:
        ap.error(redact(str(exc)))
    try:
        summary = run_corpus_screen(None, timeout=args.timeout if args.timeout is not None else 120.0,
                                    max_attempts=args.max_attempts if args.max_attempts is not None else 3,
                                    **options)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        ap.exit(1, f"screen: {redact(str(exc))}\n")
    return 0 if summary["complete"] or summary["export_only"] else 1
