"""Pluggable metadata classifier for standalone corpus screening.

A classifier maps one paper's metadata (title, abstract, keywords, etc.) to a
label and a human-readable reason:

    relevant   - clearly on topic (nickel-based superalloy composition /
                 processing / heat treatment / microstructure / properties)
    irrelevant - clearly off topic; excluded from the selected export
    gray       - unclear; included in the selected export for review

Technical failures are recorded separately from judgments. Raise
`ClassificationError` with a safe diagnostic rather than returning a fallback
verdict when classification fails.

To integrate a custom classifier, subclass `Classifier` and pass an instance to
`src.screening.runner.run_corpus_screen`.
"""

from __future__ import annotations

from dataclasses import dataclass

LABELS = ("relevant", "irrelevant", "gray")


@dataclass(frozen=True)
class Verdict:
    label: str   # one of LABELS
    reason: str  # why; stored in screening.jsonl for traceability
    method: str  # e.g. "placeholder", "rule:keyword-v1", "llm:<model>@<prompt-version>"
    # Optional structured attributes (material, topic, ...) kept for later
    # re-filtering without new model calls. Must be JSON-serialisable.
    facets: dict | None = None

    def __post_init__(self) -> None:
        if self.label not in LABELS:
            raise ValueError(f"invalid label {self.label!r}; expected one of {LABELS}")
        if self.facets is not None and not isinstance(self.facets, dict):
            raise ValueError("facets must be a dict or None")


class ClassificationError(RuntimeError):
    """A technical error with a diagnostic safe to persist."""


class Classifier:
    """Base class. Subclasses implement classify and can version their cache."""

    name: str = "base"
    cache_version = 1

    def cache_identity(self) -> dict:
        cls = type(self)
        return {"classifier": f"{cls.__module__}.{cls.__qualname__}",
                "name": self.name, "version": self.cache_version}

    def cache_input(self, record: dict) -> dict:
        """Conservative default for custom classifiers that may use any field."""
        return record

    def classify(self, record: dict) -> Verdict:  # pragma: no cover - abstract
        raise NotImplementedError
