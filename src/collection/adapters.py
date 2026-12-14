"""Fetch exactly one provider page at a time for the collection runner."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from src.collection.providers import arxiv, elsevier_scopus, springer_meta
from src.collection.query import SearchSpec


@dataclass(frozen=True)
class Page:
    records: list[dict]
    next_cursor: int | str | None
    done: bool
    total: int | None = None
    end_reason: str | None = None  # "exhausted" | "max_results" | "unknown" once done


class ScopusCursorStopped(RuntimeError):
    pass


@dataclass(frozen=True)
class ScopusAdapter:
    """Scopus Search API with server-side cursor pagination (no 5000-record offset ceiling)."""

    initial_cursor: str = "*"
    page_size: int = 25
    backend = None

    def fetch_page(self, native: str, spec: SearchSpec, cursor: str, *, fetched: int) -> Page:
        if not isinstance(cursor, str) or not 0 <= fetched < spec.max_results:
            raise ValueError("invalid Scopus cursor checkpoint")
        size = min(self.page_size, spec.max_results - fetched)
        try:
            result = elsevier_scopus.search_scopus_page(native, year_from=spec.year_from, year_to=spec.year_to,
                                                        cursor=cursor, count=size)
        except elsevier_scopus.ScopusSearchError as exc:
            if exc.cursor_rejected:
                raise ScopusCursorStopped(str(exc)) from None
            raise
        received = len(result.records)
        if received > size:
            raise ValueError("Scopus returned more records than requested")
        if result.total is None:
            raise ValueError("Scopus cursor response did not report total hits")
        after = fetched + received
        if after >= result.total:
            return Page(result.records, None, True, result.total, "exhausted")
        next_cursor = result.next_cursor if result.next_cursor != cursor else None
        if after >= spec.max_results:
            return Page(result.records, next_cursor, True, result.total, "max_results")
        if not received or not next_cursor:
            raise ScopusCursorStopped("Scopus cursor stopped advancing before all reported hits were fetched")
        return Page(result.records, next_cursor, False, result.total)


@dataclass(frozen=True)
class OffsetResponse:
    records: list[dict]
    total: int | None


def _offset_end(received: int, after: int, size: int, limit: int, total: int | None) -> str | None:
    if total is not None and after >= total:
        return "exhausted"
    if after >= limit:
        return "max_results"
    if total is None and received < size:
        return "unknown"
    if not received:
        raise ValueError("Provider returned an empty page before all reported hits were fetched")
    return None


def _springer(native: str, spec: SearchSpec, cursor: int, size: int) -> OffsetResponse:
    result = springer_meta.search_springer_page(native, year_from=spec.year_from, year_to=spec.year_to,
                                                start=cursor, page_size=size)
    return OffsetResponse(result.records, result.total)


def _arxiv(native: str, spec: SearchSpec, cursor: int, size: int) -> list[dict]:
    return arxiv.search_arxiv_raw(native, year_from=spec.year_from, year_to=spec.year_to,
                                  start=cursor, max_results=size)


def _springer_backend() -> str:
    return springer_meta.springer_backend()


@dataclass(frozen=True)
class Adapter:
    """Offset-paginated provider (Springer, arXiv)."""

    initial_cursor: int
    page_size: int
    request: Callable[[str, SearchSpec, int, int], list[dict] | OffsetResponse]
    backend: Callable[[], str] | None = None

    def fetch_page(self, native: str, spec: SearchSpec, cursor: int, *, fetched: int = 0) -> Page:
        """The result limit counts provider rows, not retained or unique papers."""
        seen = cursor - self.initial_cursor
        if not 0 <= seen < spec.max_results:
            raise ValueError(f"invalid provider cursor {cursor}")
        size = min(self.page_size, spec.max_results - seen)
        response = self.request(native, spec, cursor, size)
        records, total = (response.records, response.total) if isinstance(response, OffsetResponse) else (response, None)
        if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
            raise ValueError("provider did not return a list of records")
        if len(records) > size:
            raise ValueError("provider returned more records than requested")
        end = _offset_end(len(records), seen + len(records), size, spec.max_results, total)
        return Page(records, cursor + len(records), end is not None, total, end)


ADAPTERS = {
    "scopus": ScopusAdapter(),
    "springer": Adapter(1, 25, _springer, _springer_backend),
    "arxiv": Adapter(0, 100, _arxiv),
}
