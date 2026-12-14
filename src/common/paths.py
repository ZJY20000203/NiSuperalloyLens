"""Output locations shared by the collect, screen and download stages (relative to the project root)."""

from pathlib import Path

OUTPUT_ROOT = Path("output")
COLLECT_ROOT = OUTPUT_ROOT / "collects"
CORPUS = COLLECT_ROOT / "corpus.jsonl"
SCREEN_ROOT = OUTPUT_ROOT / "screenings"
DOWNLOAD_ROOT = OUTPUT_ROOT / "downloads"
