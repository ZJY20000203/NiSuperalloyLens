"""Command-line interface for single-year PDF acquisition."""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
import sys

from src.common.progress import Progress
from src.common.redact import redact

from .runner import DEFAULT_WORKERS, refresh_manual_downloads, run_download


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m src.download", add_help=False, allow_abbrev=False,
                                 description="Download authorized PDFs for one year from relevant.jsonl.")
    ap.add_argument("--help", action="help", help="Show this help message and exit")
    ap.add_argument("--year", type=int, metavar="", help="Publication year")
    ap.add_argument("--input", dest="source", type=Path, metavar="",
                    help="Path to relevant.jsonl; a sole screening export is used by default (new batch only)")
    ap.add_argument("--max-downloads", dest="limit", type=int, metavar="",
                    help="Cumulative paper limit for this batch; may be raised on resume")
    ap.add_argument("--retries", type=int, default=argparse.SUPPRESS, metavar="",
                    help="Extra retries per candidate URL (default: 1)")
    ap.add_argument("--delay", type=float, default=argparse.SUPPRESS, metavar="",
                    help="Per-worker pause between papers, in seconds (default: 1)")
    ap.add_argument("--download-workers", dest="workers", type=int, default=argparse.SUPPRESS, metavar="",
                    help=f"Max concurrent workers (default: {DEFAULT_WORKERS})")
    ap.add_argument("--resume", action="store_true", help="Continue or extend the latest batch for this year")
    ap.add_argument("--refresh-manual", action="store_true",
                    help="Check local PDFs and refresh this year's failure list without downloading")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _parser()
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        ap.print_help()
        return 0
    args = vars(ap.parse_args(argv))
    if args["year"] is None:
        ap.error("--year is required")
    refresh_manual = args.pop("refresh_manual")
    if refresh_manual:
        if (args["resume"] or args["source"] is not None or args["limit"] is not None
                or args.keys() & {"workers", "retries", "delay"}):
            ap.error("--refresh-manual takes --year and cannot be combined with download options")
    elif args["resume"] and args["source"] is not None:
        ap.error("omit --input with --resume; the batch uses its saved input")

    try:
        if refresh_manual:
            refresh_manual_downloads(year=args["year"])
            return 0
        from src.common.config import ELSEVIER_API_KEY, WILEY_TDM_CLIENT_TOKEN

        result = run_download(**args, elsevier_key=ELSEVIER_API_KEY, wiley_token=WILEY_TDM_CLIENT_TOKEN)
        return int(bool(result["pending"]))
    except KeyboardInterrupt:
        mode = "--refresh-manual" if refresh_manual else "--resume"
        Progress(None, "download").emit("error", f"Interrupted. Use {mode} with --year to continue.")
        return 130
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        ap.exit(1, f"download failed: {redact(str(exc))}\n")
