"""Read paper-ID lists and human gold labels for screening comparisons. No network.

Accepted files
--------------
* .txt : one paper ID or DOI per line; blank lines and lines starting with # ignored.
* .csv : a header row with a "paper_id" or "doi" column (Excel "CSV UTF-8" works).

Gold label columns (CSV only, for src.screening.compare):
    useful     1/0, yes/no, y/n, true/false, 是/否 - is the paper worth extracting
               data from after reading the full text (the ground truth)
    gold_tier  optional: include | gray | exclude (your abstract-only judgment)
    note       optional free text
"""

from __future__ import annotations

import csv
from pathlib import Path

from src.common import records

_TRUE = {"1", "yes", "y", "true", "t", "是", "有用"}
_FALSE = {"0", "no", "n", "false", "f", "否", "无用"}


def normalize_id(value: str) -> str:
    text = (value or "").strip()
    doi = records.parse_doi(text)
    return f"doi:{doi}" if doi else text


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"{path}: cannot decode; save it as UTF-8")


def _csv_rows(path: Path) -> list[dict[str, str]]:
    rows = list(csv.DictReader(_read_text(path).splitlines()))
    if not rows:
        return []
    columns = {name.strip().lower(): name for name in rows[0].keys() if name}
    key = columns.get("paper_id") or columns.get("doi")
    if key is None:
        raise ValueError(f"{path}: CSV needs a 'paper_id' or 'doi' column")
    out = []
    for row in rows:
        clean = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        clean["paper_id"] = normalize_id(row.get(key) or "")
        if clean["paper_id"]:
            out.append(clean)
    return out


def read_ids(path: str | Path) -> frozenset:
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"paper-ID file not found: {path}")
    if path.suffix.lower() == ".csv":
        return frozenset(row["paper_id"] for row in _csv_rows(path))
    ids = set()
    for line in _read_text(path).splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            ids.add(normalize_id(line))
    return frozenset(ids)


def read_gold(path: str | Path) -> dict[str, dict]:
    path = Path(path)
    if path.suffix.lower() != ".csv" or not path.is_file():
        raise ValueError(f"gold file must be an existing .csv: {path}")
    gold = {}
    for index, row in enumerate(_csv_rows(path), 2):
        useful = row.get("useful", "").lower()
        if useful in _TRUE:
            flag = True
        elif useful in _FALSE:
            flag = False
        elif not useful:
            continue  # not labelled yet
        else:
            raise ValueError(f"{path}:{index}: 'useful' must be 1/0 (got {row.get('useful')!r})")
        tier = row.get("gold_tier", "").lower()
        if tier and tier not in ("include", "gray", "exclude"):
            raise ValueError(f"{path}:{index}: gold_tier must be include/gray/exclude")
        gold[row["paper_id"]] = {"useful": flag, "gold_tier": tier or None, "note": row.get("note", "")}
    return gold
