"""Stable full-text filenames shared by download, parsing, and extraction."""

import hashlib
import re


def safe_name(paper_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", paper_id)[:90].strip("._-")
    digest = hashlib.sha256(paper_id.encode("utf-8")).hexdigest()[:24]
    return f"paper_{slug or 'id'}_{digest}.pdf"
