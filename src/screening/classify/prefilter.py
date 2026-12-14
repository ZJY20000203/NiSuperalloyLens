"""Deterministic pre-model exclusion of non-research items. No I/O.

Only unambiguous signals are used; anything else goes to the model. A matched
record is stored like any other judgment (label "irrelevant", method
"rule:<PREFILTER_VERSION>"), so it stays traceable and can be revisited.
"""

from __future__ import annotations

import re

PREFILTER_VERSION = "prefilter-v1"

# Title prefixes that identify notices rather than research papers.
_TITLE = re.compile(
    r"""^\s*(?:
        retracted(?:\s+article)?\s*[:\-.]
      | retraction(?:\s+(?:note|notice|statement))?\s*(?:[:\-.]|of\b|to\b|for\b|$)
      | withdrawn\s*[:\-.]
      | (?:erratum|errata|corrigendum|corrigenda|addendum)\b
      | correction\s*(?::|to\b|$)
      | expression\s+of\s+concern\b
      | editorial\b(?!\s+(?:policy|process))
      | editor'?s?\s+(?:note|preface|introduction)\b
      | (?:guest\s+)?editors?'?\s+(?:note|preface)\b
      | preface\b | foreword\b
      | (?:front|back)\s+matter\b
      | (?:author|subject|keyword)\s+index\b
      | table\s+of\s+contents\b
      | in\s+memoriam\b | obituary\b
      | book\s+review\b
    )""", re.IGNORECASE | re.VERBOSE)

# Abstracts that are only a notice.
_ABSTRACT = re.compile(
    r"""^\s*(?:
        this\s+(?:article|paper|chapter)\s+(?:has\s+been|was)\s+(?:retracted|withdrawn)
      | the\s+(?:publisher|editors?|editor-in-chief)\s+(?:has|have)\s+retracted
      | this\s+article\s+has\s+been\s+removed
      | (?:the\s+)?(?:original\s+)?(?:article|version\s+of\s+this\s+article)\s+(?:was|has\s+been)\s+(?:revised|corrected)
      | an\s+(?:error|correction)\s+(?:to|in)\s+this\s+(?:paper|article)
    )""", re.IGNORECASE | re.VERBOSE)

# Collection-normalised doc types (src.common.records.doc_type) that are never
# research papers. Reviews are excluded by project policy.
_DOC_TYPES = {"erratum": "erratum", "editorial": "editorial", "retracted": "retracted",
              "review": "review", "letter": "letter"}


def prefilter(record: dict) -> str | None:
    """Return an exclusion reason, or None when the model must decide."""
    doc_type = str(record.get("doc_type") or "").strip().lower()
    if doc_type in _DOC_TYPES:
        return f"rule exclusion: document type is {_DOC_TYPES[doc_type]}"
    title = str(record.get("title") or "")
    if _TITLE.search(title):
        return f"rule exclusion: notice or non-research title ({title.strip()[:60]})"
    if _ABSTRACT.search(str(record.get("abstract") or "")):
        return "rule exclusion: abstract is a retraction or correction notice"
    return None
