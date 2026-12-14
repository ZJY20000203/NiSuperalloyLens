"""Compare screening profiles against human gold labels. Read-only; no model calls.

Usage
-----
    python -m src.screening.compare --gold gold.csv
    python -m src.screening.compare --gold gold.csv --profiles <profile> <profile> --out compare.csv

--profiles takes directory names under output/screenings (or full paths); default
is every profile there. gold.csv format: see src/screening/gold.py.

Metrics per profile, on gold papers it has judged
------------------------------------------------
    false_excl   useful papers labelled irrelevant / useful papers   (main metric)
    excl_saved   not-useful papers labelled irrelevant / not-useful papers
    keep_prec    useful papers among kept (relevant + gray) papers
    rel/gray/irr share of each label
    tier_agree   agreement with your abstract-only gold_tier, if filled in
    corpus       label shares over everything the profile has screened
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from pathlib import Path

from src.common import run_store
from src.common.paths import SCREEN_ROOT
from src.screening.gold import read_gold
from src.screening.store import Store

_LABEL_TO_TIER = {"relevant": "include", "gray": "gray", "irrelevant": "exclude"}


def _profile_dirs(names: list[str] | None, root: Path) -> list[Path]:
    if not names:
        return sorted(p for p in root.iterdir()
                      if p.is_dir() and (p / "screening.sqlite3").is_file()) if root.is_dir() else []
    dirs = []
    for name in names:
        path = Path(name)
        if not path.is_dir():
            path = root / name
        if not (path / "screening.sqlite3").is_file():
            raise ValueError(f"not a screening profile directory: {name}")
        dirs.append(path)
    return dirs


def load_results(profile_dir: Path) -> dict[str, dict]:
    """Latest saved result per paper over all batches (later batches win)."""
    latest: dict[str, dict] = {}
    db = run_store.artifact_path(profile_dir, "screening.sqlite3")
    with Store(db, None, read_only=True) as store:
        for batch in store.batch_ids():
            for item in store.batch_items(batch):
                result = item["result"]
                if result is None:
                    continue
                if result.get("status") == "done" or item["paper_id"] not in latest:
                    latest[item["paper_id"]] = {**result, "title": item["record"].get("title", "")}
    return latest


def _ratio(num: int, den: int) -> str:
    return f"{num}/{den}={num / den:.1%}" if den else "-"


def evaluate(gold: dict[str, dict], results: dict[str, dict]) -> dict[str, str]:
    c = Counter()
    for pid, g in gold.items():
        r = results.get(pid)
        if r is None or r.get("status") != "done":
            c["missing" if r is None else "failed"] += 1
            continue
        label = r["label"]
        c["judged"] += 1
        c[label] += 1
        useful = g["useful"]
        c["useful" if useful else "not_useful"] += 1
        if label == "irrelevant":
            c["false_excl" if useful else "true_excl"] += 1
        else:
            c["kept"] += 1
            c["kept_useful"] += useful
        if g["gold_tier"]:
            c["tier_n"] += 1
            c["tier_ok"] += _LABEL_TO_TIER[label] == g["gold_tier"]
        if r.get("elapsed_s") is not None:
            c["elapsed_n"] += 1
            c["elapsed_ms"] += int(r["elapsed_s"] * 1000)
    corpus = Counter(r["label"] for r in results.values() if r.get("status") == "done")
    total = sum(corpus.values())
    return {
        "judged": f"{c['judged']}/{len(gold)}" + (f" (missing {c['missing']}, failed {c['failed']})"
                                                  if c["missing"] or c["failed"] else ""),
        "false_excl": _ratio(c["false_excl"], c["useful"]),
        "excl_saved": _ratio(c["true_excl"], c["not_useful"]),
        "keep_prec": _ratio(c["kept_useful"], c["kept"]),
        "rel/gray/irr": f"{c['relevant']}/{c['gray']}/{c['irrelevant']}",
        "tier_agree": _ratio(c["tier_ok"], c["tier_n"]),
        "avg_s": f"{c['elapsed_ms'] / c['elapsed_n'] / 1000:.1f}" if c["elapsed_n"] else "-",
        "corpus rel/gray/irr": (f"{corpus['relevant'] / total:.0%}/{corpus['gray'] / total:.0%}/"
                                f"{corpus['irrelevant'] / total:.0%} of {total}") if total else "-",
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="compare", description="Compare screening profiles with gold labels.")
    ap.add_argument("--gold", required=True, help="gold CSV (paper_id/doi, useful, optional gold_tier, note)")
    ap.add_argument("--profiles", nargs="*", help="profile names or paths (default: all)")
    ap.add_argument("--root", default=str(SCREEN_ROOT), help="screening root (default: output/screenings)")
    ap.add_argument("--out", help="write per-paper disagreements to this CSV")
    args = ap.parse_args(argv)
    try:
        gold = read_gold(args.gold)
        dirs = _profile_dirs(args.profiles, Path(args.root))
        if not gold:
            raise ValueError("gold file has no labelled rows ('useful' column)")
        if not dirs:
            raise ValueError("no screening profiles found")
        all_results = {d.name: load_results(d) for d in dirs}
    except (OSError, ValueError) as exc:
        ap.exit(1, f"compare: {exc}\n")

    useful = sum(g["useful"] for g in gold.values())
    print(f"Gold papers: {len(gold)} (useful {useful}, not useful {len(gold) - useful})\n")
    rows = {name: evaluate(gold, res) for name, res in all_results.items()}
    columns = ["judged", "false_excl", "excl_saved", "keep_prec", "rel/gray/irr", "tier_agree", "avg_s",
               "corpus rel/gray/irr"]
    print("| profile | " + " | ".join(columns) + " |")
    print("|" + "---|" * (len(columns) + 1))
    for name, row in rows.items():
        print(f"| {name} | " + " | ".join(row[c] for c in columns) + " |")

    print("\nFalse exclusions (useful papers labelled irrelevant):")
    any_false = False
    for name, res in all_results.items():
        for pid, g in gold.items():
            r = res.get(pid)
            if g["useful"] and r and r.get("status") == "done" and r["label"] == "irrelevant":
                any_false = True
                print(f"  [{name}] {pid} | {r.get('title', '')[:80]}\n      reason: {r.get('reason', '')[:300]}")
    if not any_false:
        print("  none")

    if args.out:
        names = list(all_results)
        with open(args.out, "w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["paper_id", "title", "useful", "gold_tier", "note"]
                            + [f"{n}:label" for n in names] + [f"{n}:reason" for n in names])
            for pid, g in gold.items():
                labels = [all_results[n].get(pid, {}).get("label") or "" for n in names]
                tiers = {_LABEL_TO_TIER.get(lab, lab) for lab in labels}
                wrong = any(g["useful"] and lab == "irrelevant" for lab in labels)
                if len(tiers) <= 1 and not wrong and (not g["gold_tier"] or tiers == {g["gold_tier"]}):
                    continue  # every profile agrees with each other and with the gold label
                title = next((all_results[n][pid].get("title", "") for n in names if pid in all_results[n]), "")
                writer.writerow([pid, title, int(g["useful"]), g["gold_tier"] or "", g["note"]] + labels
                                + [all_results[n].get(pid, {}).get("reason", "") for n in names])
        print(f"\nDisagreements written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
