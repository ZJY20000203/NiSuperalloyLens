"""Evidence, cache, and verdict rules for standalone corpus screening."""
from __future__ import annotations

from src.common import records
from src.common.redact import redact
from src.screening.classify.base import LABELS, ClassificationError, Verdict


def failure_reason(exc: Exception) -> str:
    if isinstance(exc, ClassificationError):
        return redact(str(exc))
    # Third-party exceptions can include response bodies or secrets.
    return f"classifier error: {type(exc).__name__}"


def can_reuse(row: dict, input_hash: str, status: str) -> bool:
    return (
        row.get("input_hash") == input_hash and row.get("status") == status
        and isinstance(row.get("reason"), str) and bool(row["reason"].strip())
        and (row.get("label") in LABELS if status == "done" else row.get("label") is None)
    )


def classifier_identity(classifier) -> str:
    method = getattr(classifier, "cache_identity", None)
    cls = type(classifier)
    return records.fingerprint(method() if method else {
        "classifier": f"{cls.__module__}.{cls.__qualname__}",
        "version": getattr(classifier, "cache_version", 1),
    })


def evidence_for(record: dict) -> dict:
    return {key: value for key, value in record.items() if key not in {"links", "aliases"}}


def input_fingerprint(identity: str, evidence: dict, cache_input=None) -> str:
    return records.fingerprint({"classifier": identity, "input": cache_input(evidence) if cache_input else evidence})


def manual_fingerprint() -> str:
    return records.fingerprint({"manual": "missing_abstract", "version": 1})


def verdict_fields(verdict: Verdict) -> dict:
    if (not isinstance(verdict, Verdict) or verdict.label not in LABELS
            or not isinstance(verdict.reason, str) or not isinstance(verdict.method, str)):
        raise ClassificationError("classifier did not return a valid Verdict")
    # External classifiers may still return legacy error fallbacks as judgments.
    if verdict.method and verdict.method.startswith("error:"):
        raise ClassificationError("classifier returned a legacy fallback instead of a judgment")
    return {"label": verdict.label, "reason": redact(verdict.reason).strip() or "no reason provided",
            "method": redact(verdict.method),
            **({"facets": verdict.facets} if verdict.facets else {})}
