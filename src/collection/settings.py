"""Validated configuration of one collection batch."""

from __future__ import annotations

import pathlib

from src.collection.adapters import ADAPTERS
from src.collection.query import SearchSpec
from src.common import records

REQUIRED_SETTINGS = {"query": "--query", "sources": "--sources", "max_results_per_source": "--max-results"}
SETTING_NAMES = {**REQUIRED_SETTINGS, "search_workers": "--search-workers",
                 "year_from": "--year-from", "year_to": "--year-to"}


def batch_spec(config: dict) -> SearchSpec:
    """Validate saved or supplied settings and return the search they describe."""
    sources = config["sources"]
    if (not isinstance(sources, list) or not sources or
            any(not isinstance(source, str) or source not in ADAPTERS for source in sources) or
            len(sources) != len(set(sources))):
        raise ValueError("--sources must contain distinct supported sources")
    for name in ("max_results_per_source", "search_workers"):
        if type(config[name]) is not int or config[name] < 1:
            raise ValueError(f"{SETTING_NAMES[name]} must be a positive integer")
    for name in ("year_from", "year_to"):
        year = config[name]
        if year is not None and (type(year) is not int or not 1000 <= year <= 9999):
            raise ValueError(f"{SETTING_NAMES[name]} must be a four-digit year")
    if not isinstance(config["query"], str):
        raise ValueError("--query must be a Boolean search query")
    spec = SearchSpec(config["query"], config["year_from"], config["year_to"], config["max_results_per_source"])
    spec.validate()
    return spec


def saved_batch_config(header: dict, path: pathlib.Path) -> dict:
    """Return the batch configuration after checking it was written by this schema, unmodified."""
    config = header.get("config")
    if (header.get("schema_version") != records.SCHEMA_VERSION or not isinstance(config, dict) or
            set(config) != {*SETTING_NAMES, "collect_dir"} or config.get("collect_dir") != path.name or
            header.get("config_hash") != records.fingerprint(config)):
        raise ValueError(f"invalid or unsupported collection configuration in {path}")
    return config
