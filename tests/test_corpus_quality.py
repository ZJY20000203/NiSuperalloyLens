"""Offline integration checks for Scopus enrichment and main corpus eligibility."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.collection import corpus, runner
from src.collection.adapters import Adapter
from src.collection.providers import elsevier_scopus
from src.common import records, run_store
from src.screening.rules import evidence_for


def scopus_row(number, **fields):
    return {"eid": f"2-s2.0-{number}", "title": f"Paper {number}", "abstract": "An abstract", **fields}


class CorpusQualityTests(TestCase):
    settings = dict(query="nickel", sources=["scopus"], max_results_per_source=20,
                    search_workers=1, year_from=None, year_to=None)

    def batch(self, root, rows, settings=None):
        adapter = Adapter(0, 25, lambda *_: rows)
        with patch.dict(runner.ADAPTERS, scopus=adapter), redirect_stderr(StringIO()) as output:
            self.assertTrue(runner.collect_batch(root, None, False, settings or self.settings))
        return output.getvalue().splitlines()

    def test_selective_eid_lookup_and_eligibility(self):
        rows = [
            scopus_row(1, doi="10.1234/complete"),
            scopus_row(2), scopus_row(2),
            scopus_row(3, title="", abstract="", url="https://publisher.example/article"),
            scopus_row(4, url="https://www.scopus.com/record/display.uri?eid=2-s2.0-4"),
            scopus_row(5, doi="10.1234/noabstract", abstract=""),
        ]

        def detail(row):
            if row["eid"].endswith("-2"):
                return {**row, "doi": "10.1234/recovered"}
            if row["eid"].endswith("-3"):
                return {**row, "title": "Recovered title", "abstract": "Recovered abstract"}
            return row

        with TemporaryDirectory() as tmp, patch.object(elsevier_scopus, "enrich_by_eid", side_effect=detail) as enrich:
            root = Path(tmp)
            lines = self.batch(root, rows)
            self.assertTrue(lines[0].startswith("Starting search"))
            self.assertTrue(lines[-2].startswith("Not in corpus:"))
            self.assertTrue(lines[-1].startswith("Search stopped:"))
            self.assertNotIn("raw hits fetched", lines[-1])
            self.assertRegex(lines[1], r"^\[collect\] scopus page 1: 6/20 records; elapsed: \d+\.\ds \(request: \d+\.\ds, metadata: \d+\.\ds\)$")
            self.assertEqual([call.args[0]["eid"] for call in enrich.call_args_list],
                             [f"2-s2.0-{n}" for n in (2, 3, 4, 5)])
            batch = next(p for p in root.iterdir() if p.is_dir())
            metadata = run_store.read_jsonl(batch / "metadata.jsonl")
            self.assertIn("scopus:2-s2.0-4", {row["paper_id"] for row in metadata})
            self.assertIn("doi:10.1234/noabstract", {row["paper_id"] for row in metadata})
            corpus = {row["paper_id"]: row for row in run_store.read_jsonl(root / "corpus.jsonl")}
            self.assertEqual(set(corpus), {"doi:10.1234/complete", "doi:10.1234/recovered", "scopus:2-s2.0-3"})
            self.assertEqual(corpus["doi:10.1234/recovered"]["aliases"], ["scopus:2-s2.0-2"])
            self.assertNotIn("aliases", evidence_for(corpus["doi:10.1234/recovered"]))
            self.assertNotIn("authors", corpus["doi:10.1234/complete"])
            excluded = {row["paper_id"]: row for row in run_store.read_jsonl(batch / "not_in_corpus.jsonl")}
            self.assertEqual({pid: row["exclusion_reasons"] for pid, row in excluded.items()}, {
                "scopus:2-s2.0-4": ["no_download_route"],
                "doi:10.1234/noabstract": ["missing_abstract"],
            })
            for row in excluded.values():
                self.assertEqual(list(row)[:2], ["paper_id", "exclusion_reasons"])
                self.assertNotIn("batch_paper_ids", row)
            self.assertNotIn("exclusion_reasons", metadata[0])

    def test_gate_runs_after_alias_merge_and_completion_resume_is_offline(self):
        with TemporaryDirectory() as tmp, patch.object(elsevier_scopus, "enrich_by_eid", side_effect=lambda row: row):
            root = Path(tmp)
            self.batch(root, [scopus_row(7)])
            self.assertEqual(run_store.read_jsonl(root / "corpus.jsonl"), [])
            batch = next(p for p in root.iterdir() if p.is_dir())
            report = batch / "not_in_corpus.jsonl"
            root_report = root / report.name
            [excluded] = run_store.read_jsonl(report)
            self.assertEqual(excluded["exclusion_reasons"], ["no_download_route"])
            self.assertEqual(run_store.read_jsonl(root_report), [excluded])
            self.batch(root, [scopus_row(7, doi="10.1234/same", abstract="")])
            self.assertEqual(run_store.read_jsonl(report), [])
            for directory in root.iterdir():
                if directory.is_dir():
                    self.assertEqual(run_store.read_jsonl(directory / report.name), [])
            self.assertEqual(run_store.read_jsonl(root_report), [])
            report.unlink()  # Resume recreates missing derived files without using the network.
            root_report.unlink()
            [merged] = run_store.read_jsonl(root / "corpus.jsonl")
            self.assertEqual(merged["paper_id"], "doi:10.1234/same")
            self.assertEqual(merged["abstract"], "An abstract")
            self.assertEqual(merged["aliases"], ["scopus:2-s2.0-7"])
            with (
                patch.dict(runner.ADAPTERS, scopus=Adapter(0, 25, lambda *args: self.fail("unexpected request"))),
                patch.object(elsevier_scopus, "enrich_by_eid", side_effect=AssertionError("unexpected enrichment")),
                redirect_stderr(StringIO()),
            ):
                self.assertTrue(runner.collect_batch(root, Path(batch.name), True, dict.fromkeys(self.settings)))
            self.assertEqual(run_store.read_jsonl(root / "corpus.jsonl"), [merged])
            self.assertEqual(run_store.read_jsonl(report), [])
            self.assertEqual(run_store.read_jsonl(root_report), [])

    def test_excluded_aliases_are_deduplicated_across_batches(self):
        with TemporaryDirectory() as tmp, patch.object(elsevier_scopus, "enrich_by_eid", side_effect=lambda row: row):
            root = Path(tmp)
            self.batch(root, [scopus_row(8, title="", abstract="")])
            old_batch = next(p for p in root.iterdir() if p.is_dir())
            [pending] = run_store.read_jsonl(old_batch / "not_in_corpus.jsonl")
            self.assertEqual(pending["exclusion_reasons"], ["missing_title", "missing_abstract", "no_download_route"])
            self.batch(root, [scopus_row(8, doi="10.1234/alias", abstract=""), scopus_row(8, abstract="")])
            new_batch = next(p for p in root.iterdir() if p.is_dir() and p != old_batch)
            [old_row] = run_store.read_jsonl(old_batch / "not_in_corpus.jsonl")
            [new_row] = run_store.read_jsonl(new_batch / "not_in_corpus.jsonl")
            self.assertEqual(old_row["paper_id"], "doi:10.1234/alias")
            self.assertEqual(old_row["exclusion_reasons"], ["missing_abstract"])
            self.assertEqual(old_row, new_row)
            self.assertEqual(run_store.read_jsonl(root / "not_in_corpus.jsonl"), [old_row])
            self.assertEqual(run_store.read_jsonl(root / "corpus.jsonl"), [])

    def test_page_timing_omits_request_without_enrichment(self):
        with TemporaryDirectory() as tmp:
            lines = self.batch(Path(tmp), [scopus_row(10, doi="10.1234/complete")])
            self.assertRegex(lines[1], r"^\[collect\] scopus page 1: 1/20 records; elapsed: \d+\.\ds$")

    def test_page_timing_shows_abstract_lookup_when_attempted(self):
        with TemporaryDirectory() as tmp, patch.object(elsevier_scopus, "fill_abstract", side_effect=lambda row: row):
            lines = self.batch(Path(tmp), [{"doi": "10.1234/lookup", "title": "Paper", "abstract": ""}])
            self.assertRegex(lines[1], r"^\[collect\] scopus page 1: 1/20 records; elapsed: \d+\.\ds \(request: \d+\.\ds, abstracts: \d+\.\ds\)$")

    def test_year_from_detail_must_match_and_conflicting_aliases_do_not_merge(self):
        settings = {**self.settings, "year_from": 2001, "year_to": 2001}
        rows = [scopus_row(1, doi="10.1234/one"), scopus_row(2, doi="10.1234/two", year="2002")]
        with TemporaryDirectory() as tmp, patch.object(
            elsevier_scopus, "enrich_by_eid", side_effect=lambda row: {**row, "year": "2001"}
        ) as enrich:
            root = Path(tmp)
            self.batch(root, rows, settings)
            enrich.assert_called_once()
            self.assertEqual(run_store.read_jsonl(root / "corpus.jsonl")[0]["paper_id"], "doi:10.1234/one")
        records_to_merge = [records.normalize(scopus_row(9, **fields), "scopus") for fields in (
            {}, {"doi": "10.1234/a"}, {"doi": "10.1234/b"}
        )]
        by_id = {row["paper_id"]: row for row in records_to_merge}
        corpus.merge_scopus_aliases(by_id)
        self.assertEqual(set(by_id), {"scopus:2-s2.0-9", "doi:10.1234/a", "doi:10.1234/b"})
