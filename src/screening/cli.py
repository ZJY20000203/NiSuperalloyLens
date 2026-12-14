"""Standalone CLI for resumable corpus abstract screening."""

from __future__ import annotations

import argparse
import math
import sys

from src.common.redact import redact
from src.screening.store import is_positive_int64


def _announce() -> None:
    """Print the active model and prompt version (never credentials)."""
    from src.common import config
    from src.screening.classify import prompts

    print(f"当前模型 = {config.DF_MODEL_ID or '(未设置 DF_MODEL_ID)'}，{prompts.describe_active()}", flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="screen.py", add_help=False, allow_abbrev=False,
        usage=("%(prog)s [--help] [--max-papers] [--paper-ids] [--screen-workers] [--timeout]\n"
               "                 [--max-attempts] [--screen-dir] [--resume] [--export-only]"),
        description="Resumable large language models screening of the deduplicated corpus.",
        formatter_class=lambda prog: argparse.HelpFormatter(prog, width=100),
    )
    ap.add_argument("--help", action="help", help="Show this help message and exit")
    ap.add_argument("--max-papers", type=int, metavar="", help="Maximum papers needing model calls")
    ap.add_argument("--paper-ids", metavar="",
                    help="Only screen these papers: .txt (one ID/DOI per line) or .csv (paper_id/doi column)")
    ap.add_argument("--screen-workers", type=int, metavar="", help="Maximum number of papers screened concurrently")
    ap.add_argument("--timeout", type=float, metavar="",
                    help="Timeout per model request in seconds (default: 120)")
    ap.add_argument("--max-attempts", type=int, metavar="",
                    help="Total attempts per paper on request failures (default: 3)")
    ap.add_argument("--screen-dir", metavar="", help="Existing batch name or path for resume or export")
    ap.add_argument("--resume", action="store_true", help="Resume an existing screening run using saved queue")
    ap.add_argument("--export-only", action="store_true", help="Refresh selected.jsonl without model requests")
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        ap.print_help()
        return 0
    args = ap.parse_args(argv)
    if args.export_only:
        disallowed = [option for option, supplied in (
            ("--resume", args.resume), ("--max-papers", args.max_papers is not None),
            ("--paper-ids", args.paper_ids is not None),
            ("--screen-workers", args.screen_workers is not None),
            ("--timeout", args.timeout is not None), ("--max-attempts", args.max_attempts is not None),
        ) if supplied]
        if disallowed:
            ap.error(f"--export-only cannot be combined with {', '.join(disallowed)}")
    else:
        if args.resume:
            if args.screen_dir is None:
                ap.error("--resume requires --screen-dir")
            if args.max_papers is not None:
                ap.error("--resume cannot be combined with --max-papers; it reuses the saved queue")
            if args.paper_ids is not None:
                ap.error("--resume cannot be combined with --paper-ids; it reuses the saved queue")
        elif args.screen_dir is not None:
            ap.error("--screen-dir is only allowed with --resume or --export-only")
        missing = [option for option, absent in (
            ("--max-papers", not args.resume and args.max_papers is None and args.paper_ids is None),
            ("--screen-workers", not args.resume and args.screen_workers is None),
        ) if absent]
        if missing:
            ap.error(f"the following arguments are required: {', '.join(missing)}")
        if args.max_papers is not None and not is_positive_int64(args.max_papers):
            ap.error("--max-papers must be a positive 64-bit integer")
        if args.screen_workers is not None and not is_positive_int64(args.screen_workers):
            ap.error("--screen-workers must be a positive 64-bit integer")
        if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
            ap.error("--timeout must be finite and positive")
        if args.max_attempts is not None and args.max_attempts < 1:
            ap.error("--max-attempts must be positive")
    try:
        # Importing reads .env and validates SCREEN_* settings.
        from src.screening.runner import run_corpus_screen
        from src.screening.gold import read_ids

        _announce()
        paper_ids = read_ids(args.paper_ids) if args.paper_ids is not None else None
        summary = run_corpus_screen(None, limit=args.max_papers, screen_dir=args.screen_dir,
                                    resume=args.resume, export_only=args.export_only,
                                    timeout=args.timeout if args.timeout is not None else 120.0,
                                    max_attempts=args.max_attempts if args.max_attempts is not None else 3,
                                    workers=args.screen_workers, paper_ids=paper_ids)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        ap.exit(1, f"screen: {redact(str(exc))}\n")
    return 0 if summary["complete"] or summary.get("export_only") else 1
