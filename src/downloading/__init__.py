"""Acquire authorized full text for the screened corpus."""

from .cli import main
from .fetch import download_one
from .runner import run_download

__all__ = ["download_one", "main", "run_download"]
