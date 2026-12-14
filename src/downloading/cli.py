"""Command-line interface for standalone full-text download."""

from __future__ import annotations

import argparse
import sqlite3
import sys

from src.common.progress import Progress
from src.common.redact import redact

from .runner import DEFAULT_WORKERS, run_shared_download


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m src.download", add_help=False, allow_abbrev=False,
        usage=("%(prog)s [--help] [--max-downloads] [--retries] [--delay] [--download-workers]\n"
               "                             [--proxy-mode] [--proxy-url] [--resume] [--retry-terminal]"),
        description="Download authorized full-text from screening profile selected.jsonl.",
        formatter_class=lambda prog: argparse.HelpFormatter(prog, width=110, max_help_position=28),
    )
    ap.add_argument("--help", action="help", help="Show this help message and exit")
    ap.add_argument("--max-downloads", dest="limit", type=int, metavar="",
                    help="Open a fixed batch of up to this many papers")
    ap.add_argument("--retries", type=int, default=1, metavar="",
                    help="Extra retries per candidate URL (default: 1; e.g. network errors, 429, 407, 5xx)")
    ap.add_argument("--delay", type=float, default=1.0, metavar="",
                    help="Per-worker interval between papers (default: 1.0 second)")
    ap.add_argument("--download-workers", dest="workers", type=int, default=DEFAULT_WORKERS, metavar="",
                    help=f"Max concurrent download workers (default: {DEFAULT_WORKERS})")
    ap.add_argument("--proxy-mode", choices=("direct", "proxy"), default="direct", metavar="",
                    help="Download transport mode: direct or proxy (default: direct)")
    ap.add_argument("--proxy-url", metavar="", help="HTTP(S) proxy; prefer LIT_DOWNLOAD_PROXY for credentials")
    ap.add_argument("--resume", action="store_true", help="Resume unfinished fixed batches across screening profiles")
    ap.add_argument("--retry-terminal", action="store_true", help="Include prior permanent failures in a new bounded batch")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _parser()
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        ap.print_help()
        return 0
    args = vars(ap.parse_args(argv))
    if args["resume"] and args["limit"] is not None:
        ap.error("--resume cannot be combined with --max-downloads; it reuses the fixed batch")
    if not args["resume"] and args["limit"] is None:
        ap.error("specify --max-downloads to open a fixed batch or --resume to continue it")
    if args["resume"] and args["retry_terminal"]:
        ap.error("--retry-terminal requires a new batch with --max-downloads; --resume only continues unfinished work")
    from src.common.config import ELSEVIER_API_KEY, WILEY_TDM_CLIENT_TOKEN

    try:
        return run_shared_download(args, ELSEVIER_API_KEY, wiley_token=WILEY_TDM_CLIENT_TOKEN)
    except KeyboardInterrupt:
        Progress(None, "download").emit("error", "Interrupted. Use --resume to continue unfinished batches.")
        return 130
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        ap.exit(1, f"download failed: {redact(str(exc))}\n")
