"""Acquire authorized full text for the screened corpus."""

from .cli import main
from .fetch import download_one, resolve_download_proxy
from .runner import run_download

__all__ = ["download_one", "main", "resolve_download_proxy", "run_download"]
