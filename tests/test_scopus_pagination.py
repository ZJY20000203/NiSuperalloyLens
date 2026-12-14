"""Offline Scopus cursor, exhaustion, and checkpoint tests."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from src.collection import runner
from src.collection.adapters import ADAPTERS, ScopusCursorStopped
from src.collection.providers import elsevier_scopus as api
from src.collection.query import SearchSpec
from src.common import run_store


class ScopusPaginationTests(TestCase):
    def test_transport_uses_cursor_without_start_and_keeps_server_total(self):
        reply = Mock(status_code=200)
        reply.json.return_value = {'search-results': {
            'cursor': {'@current': '*', '@next': 'opaque+/='}, 'opensearch:totalResults': '20069',
            'entry': [{'eid': '2-s2.0-555', 'dc:title': 'Example'}],
        }}
        with patch.object(api, 'ELSEVIER_API_KEY', 'fixture'), patch.object(api.requests, 'get', return_value=reply) as get:
            result = api.search_scopus_page('TITLE-ABS-KEY(nickel)', year_from=2024, year_to=2025, cursor='*', count=25)
        params = get.call_args.kwargs['params']
        self.assertEqual(params['cursor'], '*')
        self.assertEqual(params['date'], '2024-2025')
        self.assertNotIn('start', params)
        self.assertEqual((result.total, result.next_cursor, result.records[0]['eid']), (20069, 'opaque+/=', '2-s2.0-555'))

    def test_single_year_is_not_sent_as_a_range(self):
        self.assertEqual(api.scopus_search_params('q', 2024, 2024), {'query': 'q', 'date': '2024'})

    def test_one_transport_retry_uses_the_same_cursor(self):
        reply = Mock(status_code=200)
        reply.json.return_value = {'search-results': {'opensearch:totalResults': '0', 'entry': []}}
        with (
            patch.object(api, 'ELSEVIER_API_KEY', 'fixture'),
            patch.object(api, 'sleep') as sleep,
            patch.object(api.requests, 'get', side_effect=[api.requests.ReadTimeout(), reply]) as get,
        ):
            page = api.search_scopus_page('TITLE-ABS-KEY(nickel)', year_from=None, year_to=None, cursor='saved-token', count=25)
        self.assertEqual(page.total, 0)
        self.assertEqual([call.kwargs['params']['cursor'] for call in get.call_args_list], ['saved-token'] * 2)
        sleep.assert_called_once_with(1)

    def test_non_advance_with_unfetched_hits_is_not_exhaustion(self):
        spec = SearchSpec('nickel', None, None, 10000)
        with patch.object(api, 'search_scopus_page', return_value=api.ScopusPage([{}], 6000, 'same')):
            with self.assertRaises(ScopusCursorStopped):
                ADAPTERS['scopus'].fetch_page('TITLE-ABS-KEY(nickel)', spec, 'same', fetched=5000)

    def test_user_cap_is_not_exhaustion(self):
        spec = SearchSpec('nickel', None, None, 5001)
        with patch.object(api, 'search_scopus_page', return_value=api.ScopusPage([{}], 20069, 'next')):
            page = ADAPTERS['scopus'].fetch_page('TITLE-ABS-KEY(nickel)', spec, 'current', fetched=5000)
        self.assertTrue(page.done)
        self.assertEqual((page.total, page.end_reason), (20069, 'max_results'))

    def test_cursor_resume_continues_after_5000_with_same_batch(self):
        settings = dict(query='nickel', sources=['scopus'], max_results_per_source=10000,
                        search_workers=1, year_from=2024, year_to=2025)
        raw = dict(doi='10.1234/test', title='Title', abstract='Abstract', year='2024')
        positions = []
        def provider(query, *, cursor, count, **_settings):
            self.assertEqual(query, 'TITLE-ABS-KEY(nickel)')
            positions.append(cursor)
            page = 0 if cursor == '*' else int(cursor.removeprefix('opaque-'))
            if page == 200 and positions.count(cursor) == 1:
                raise RuntimeError('temporary network failure')
            n = min(count, 5052 - page * 25)
            return api.ScopusPage([raw] * n, 5052, f'opaque-{page+1}')
        with TemporaryDirectory() as tmp, patch.object(api, 'search_scopus_page', side_effect=provider), redirect_stderr(StringIO()) as output:
            root = Path(tmp)
            self.assertFalse(runner.collect_batch(root, None, False, settings))
            batch = next(p for p in root.iterdir() if p.is_dir())
            state = run_store.read_state(batch)
            self.assertEqual(state['source:scopus']['next_cursor'], 'opaque-200')
            self.assertEqual(state['source:scopus']['fetched'], 5000)
            self.assertTrue(runner.collect_batch(root, Path(batch.name), True, dict.fromkeys(settings)))
            state = run_store.read_state(batch)
            self.assertEqual(positions[200:], ['opaque-200', 'opaque-200', 'opaque-201', 'opaque-202'])
            self.assertEqual(state['source:scopus']['fetched'], 5052)
            self.assertEqual(state['source:scopus']['end_reason'], 'exhausted')
            self.assertTrue(state['collect']['complete'])
            self.assertNotIn('opaque-', output.getvalue())
            self.assertEqual(state['source:scopus']['total_hits'], 5052)
            self.assertEqual(state['collect']['search_coverage'], 'exhausted')
            self.assertNotIn('raw hits fetched', output.getvalue())
