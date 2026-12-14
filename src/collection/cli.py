"""Command-line interface for standalone literature collection."""

from __future__ import annotations

import argparse
import pathlib

from src.common.progress import Progress
from src.common.redact import redact

from .adapters import ADAPTERS
from .runner import COLLECT_ROOT, SETTING_NAMES, collect_batch


class _CollectHelp(argparse.HelpFormatter):
    def __init__(self, prog: str):
        super().__init__(prog, width=110, max_help_position=24)

    def _format_action_invocation(self, action):
        if action.option_strings:
            return ", ".join(action.option_strings).ljust(20)
        return super()._format_action_invocation(action)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="collect.py", add_help=False, allow_abbrev=False, formatter_class=_CollectHelp,
        usage="%(prog)s [--help] [--query] [--sources] [--year-from] [--year-to]\n"
              "                  [--max-results] [--search-workers] [--collect-dir] [--resume]",
        description="Collect literature metadata (full-text not downloaded).",
    )
    ap.add_argument("--help", action="help", help="Show this help message and exit")
    ap.add_argument("--query", help="Boolean search query for new searches")
    ap.add_argument("--sources", nargs="+", choices=list(ADAPTERS), help="Specify literature sources: scopus springer arxiv")
    ap.add_argument("--year-from", type=int, help="Earliest year, inclusive (default: no lower limit)")
    ap.add_argument("--year-to", type=int, help="Latest year, inclusive (default: no upper limit)")
    ap.add_argument("--max-results", type=int, dest="max_results_per_source",
                    help="Total raw-record limit per source, not incremental. "
                         "Use a larger total value with --resume to fetch more records.")
    ap.add_argument("--search-workers", type=int,
                    help="Max concurrent source workers (single: default 1; multiple: required)")
    ap.add_argument("--collect-dir", type=pathlib.Path, help="Directory path for the collection run when resuming")
    ap.add_argument("--resume", action="store_true", help="Resume an existing collection run using the saved search configuration")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _parser()
    args = ap.parse_args(argv)
    try:
        complete = collect_batch(COLLECT_ROOT, args.collect_dir, args.resume,
                                 {key: getattr(args, key) for key in SETTING_NAMES})
    except KeyboardInterrupt:
        Progress(None, "collect").emit("interrupted", "Search interrupted; use --resume with the batch directory to continue")
        return 130
    except (ValueError, OSError, RuntimeError) as exc:
        ap.error(redact(str(exc)))
    return 0 if complete else 1
