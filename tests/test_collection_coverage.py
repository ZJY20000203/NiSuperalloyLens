"""Collection completeness, query compatibility, and cap-extension regressions."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from src.collection import runner
from src.collection.adapters import Adapter, OffsetResponse
from src.collection.cli import main
from src.collection.providers import elsevier_scopus, springer_meta
from src.collection.query import SearchSpec
from src.common import run_store

SETTINGS = dict(query='"nickel" OR "cobalt"', sources=['springer'], max_results_per_source=2,
                search_workers=1, year_from=2016, year_to=2025)


def row(number, year):
    return dict(doi=f'10.1234/p{number}', title=f'Paper {number}', abstract='Abstract', year=str(year))


class CollectionCoverageTests(TestCase):
    def test_help_hides_removed_options(self):
        with redirect_stdout(StringIO()) as output, self.assertRaises(SystemExit) as exited:
            main(['--help'])
        self.assertEqual(exited.exception.code, 0)
        self.assertNotIn('--scopus-', output.getvalue())
        self.assertIn('Total raw-record limit per source, not incremental. '
                      'Use a larger total value with --resume to fetch more records.', ' '.join(output.getvalue().split()))

    def test_springer_total_and_grouped_query(self):
        reply = Mock()
        reply.json.return_value = {'result': [{'total': '12636', 'start': '10001'}],
                                   'records': [{'doi': '10.1234/p1', 'publicationDate': '2019-01-01'}]}
        with patch.object(springer_meta, 'SPRINGER_META_API_KEY', 'fixture'), patch.object(springer_meta.requests, 'get', return_value=reply) as get:
            result = springer_meta.search_springer_page('A OR B', 2016, 2025, start=10001)
            self.assertEqual(result.total, 12636)
            self.assertEqual(result.records[0]['year'], '2019')
            params = get.call_args.kwargs['params']
            self.assertEqual(params['q'], '(A OR B) AND datefrom:2016-01-01 AND dateto:2025-12-31')
            self.assertEqual(params['s'], 10001)
            with self.assertRaises(springer_meta.SpringerPageRejected):
                springer_meta.search_springer_page('A OR B', 2016, 2025, start=10002)

    def test_only_capped_sources_resume_at_saved_offsets(self):
        input_rows = [row(1, 2025), row(2, 2024), row(3, 2016), row(4, 2017), row(5, 2018)]
        def springer(_query, *, start, page_size, **_years):
            return springer_meta.SpringerPage(input_rows[start-1:start-1+page_size], len(input_rows))
        arxiv_request = Mock(return_value=OffsetResponse([row(6, 2020)], 1))
        configuration = {**SETTINGS, 'sources': ['springer', 'arxiv']}
        with (
            TemporaryDirectory() as tmp, redirect_stderr(StringIO()) as output,
            patch.object(springer_meta, 'SPRINGER_META_API_KEY', 'fixture'),
            patch.object(springer_meta, 'search_springer_page', side_effect=springer) as provider,
            patch.dict(runner.ADAPTERS, arxiv=Adapter(0, 25, arxiv_request)),
        ):
            root = Path(tmp)
            self.assertTrue(runner.collect_batch(root, None, False, configuration))
            directory = next(p for p in root.iterdir() if p.is_dir())
            name = Path(directory.name)
            first = run_store.read_state(directory)
            self.assertEqual(first['collect']['search_coverage'], 'max_results')
            self.assertEqual(first['source:springer']['next_cursor'], 3)
            self.assertEqual(first['source:arxiv']['end_reason'], 'exhausted')
            self.assertEqual(first['source:springer']['total_hits'], 5)
            self.assertIn('Deduplicated records per year in this batch:\n'
                          '  2016: 0, 2017: 0, 2018: 0, 2019: 0, 2020: 1\n'
                          '  2021: 0, 2022: 0, 2023: 0, 2024: 1, 2025: 1', output.getvalue())
            self.assertNotIn('No records fetched for years:', output.getvalue())
            self.assertNotIn('Springer: 2/5 raw hits fetched', output.getvalue())
            supplied = dict.fromkeys(configuration)
            self.assertTrue(runner.collect_batch(root, name, True, supplied))
            provider.assert_called_once()
            with self.assertRaisesRegex(ValueError, 'cannot be lowered'):
                runner.collect_batch(root, name, True, {**supplied, 'max_results_per_source': 1})
            with self.assertRaisesRegex(ValueError, '--year-from differs'):
                runner.collect_batch(root, name, True, {**supplied, 'year_from': 2017, 'max_results_per_source': 10})
            self.assertEqual(run_store.read_state(directory), first)
            self.assertTrue(runner.collect_batch(root, name, True, {**supplied, 'max_results_per_source': 10}))
            self.assertEqual([call.kwargs['start'] for call in provider.call_args_list], [1, 3])
            arxiv_request.assert_called_once()
            after = run_store.read_state(directory)
            self.assertEqual(after['collect']['limit_history'], [2, 10])
            self.assertEqual(after['collect']['search_coverage'], 'exhausted')
            self.assertEqual(after['collect']['year_counts']['2016'], 1)
            self.assertEqual(after['source:springer']['fetched'], 5)
            self.assertEqual(len(run_store.read_jsonl(root / 'corpus.jsonl')), 6)
            with self.assertRaisesRegex(ValueError, 'No capped or unfinished source'):
                runner.collect_batch(root, name, True, {**supplied, 'max_results_per_source': 20})

    def test_cursor_cap_increase_survives_a_failed_request(self):
        settings = {**SETTINGS, 'sources': ['scopus'], 'max_results_per_source': 1}
        with (
            TemporaryDirectory() as tmp, redirect_stderr(StringIO()),
            patch.object(elsevier_scopus, 'search_scopus_page', side_effect=[
                elsevier_scopus.ScopusPage([row(1, 2025)], 2, 'saved-token'),
                RuntimeError('simulated timeout'), elsevier_scopus.ScopusPage([row(2, 2024)], 2, None),
            ]) as provider,
        ):
            root = Path(tmp)
            self.assertTrue(runner.collect_batch(root, None, False, settings))
            directory = next(p for p in root.iterdir() if p.is_dir())
            supplied = dict.fromkeys(settings)
            self.assertFalse(runner.collect_batch(root, Path(directory.name), True,
                                                 {**supplied, 'max_results_per_source': 3}))
            interim = run_store.read_state(directory)
            self.assertEqual(interim['collect']['config']['max_results_per_source'], 3)
            self.assertEqual(interim['source:scopus']['next_cursor'], 'saved-token')
            self.assertTrue(runner.collect_batch(root, Path(directory.name), True, supplied))
            self.assertEqual([c.kwargs['cursor'] for c in provider.call_args_list], ['*', 'saved-token', 'saved-token'])

    def test_unknown_total_and_short_page_are_not_claimed_as_complete_coverage(self):
        page = Adapter(1, 25, Mock(return_value=OffsetResponse([row(1, 2025)], None))).fetch_page(
            'nickel', SearchSpec('nickel', None, None, 100), 1)
        self.assertTrue(page.done)
        self.assertIsNone(page.total)
        self.assertEqual(page.end_reason, 'unknown')
