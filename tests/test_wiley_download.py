"""Wiley authentication, redirect isolation, and terminal retry contract."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from src.common.run_store import write_jsonl
from src.downloading import fetch, runner

PID = 'doi:10.1002/mawe.200300663'
RECORD = {'paper_id': PID, 'label': 'relevant'}
TOKEN = 'fake-wiley-tdm-token'
HEADER = fetch.WILEY_TDM_HEADER
API_URL = 'https://api.wiley.com/onlinelibrary/tdm/v1/articles/10.1002%2Fmawe.200300663'
CDN_URL = 'https://alm.wiley.com/delivery/private-signature?signature=fixture'


def _fixture_pdf():
    head = b'%PDF-1.4\n'
    return head + b'xref\n0 1\n0000000000 65535 f \nstartxref\n' + str(len(head)).encode() + b'\n%%EOF\n'


class WileyDownloadTests(TestCase):
    def test_wiley_route_classification_and_fingerprint(self):
        self.assertNotIn(API_URL, [url for url, *_ in fetch._candidates(RECORD)])
        self.assertEqual(fetch._candidates(RECORD, wiley_token=TOKEN)[0], (API_URL, {HEADER: TOKEN}, {}))
        outside = {'paper_id': 'doi:10.1234/fixture',
                   'links': [{'kind': 'landing', 'url': 'https://wiley.com.example.org/article'}]}
        self.assertFalse(any(HEADER in headers for _, headers, _ in fetch._candidates(outside, wiley_token=TOKEN)))
        wiley_link = {**outside, 'links': [{'kind': 'landing', 'url': 'https://onlinelibrary.wiley.com/article'}]}
        self.assertTrue(any(HEADER in headers for _, headers, _ in fetch._candidates(wiley_link, wiley_token=TOKEN)))
        self.assertNotEqual(fetch.candidate_hash(RECORD, ''), fetch.candidate_hash(RECORD, '', wiley_token=TOKEN))
        self.assertEqual(fetch.candidate_hash(RECORD, '', wiley_token=TOKEN),
                         fetch.candidate_hash(RECORD, '', wiley_token='rotated-token'))
        self.assertEqual(fetch.candidate_hash(outside, ''), fetch.candidate_hash(outside, '', wiley_token=TOKEN))

    def test_blocks_redirect_that_includes_token(self):
        session = Mock()
        session.get.return_value = SimpleNamespace(status_code=302, headers={'Location': f'https://alm.wiley.com/?t={TOKEN}'})
        with patch.object(fetch, '_pace_wiley_tdm'):
            reply = fetch._try_get(session, API_URL, 0, 0, {HEADER: TOKEN})
        self.assertEqual(reply[3], 'redirect exposes API credentials')
        session.get.assert_called_once()
        self.assertNotIn(TOKEN, str(reply))

    def test_wiley_requests_share_a_five_second_interval(self):
        with (patch.object(fetch, '_wiley_tdm_next_at', 0),
              patch.object(fetch.time, 'monotonic', side_effect=[100, 100, 101, 105]),
              patch.object(fetch.time, 'sleep') as sleep):
            fetch._pace_wiley_tdm()
            fetch._pace_wiley_tdm()
        sleep.assert_called_once_with(4)

    def test_new_route_retries_previous_terminal_result_and_strips_token_on_redirect(self):
        session = MagicMock()
        session.__enter__.return_value = session
        session.get.side_effect = [
            SimpleNamespace(status_code=403, headers={}),
            SimpleNamespace(status_code=302, headers={'Location': CDN_URL}),
            SimpleNamespace(status_code=200, headers={'Content-Type': 'application/pdf'}, content=_fixture_pdf()),
        ]
        with (
            TemporaryDirectory() as tmp,
            redirect_stderr(StringIO()),
            patch.object(fetch, '_pace_wiley_tdm') as pace,
            patch.object(runner.requests, 'Session', return_value=session),
        ):
            folder = Path(tmp).resolve()
            selected, root = folder / 'selected.jsonl', folder / 'downloads'
            write_jsonl(selected, [RECORD])
            options = dict(output_dir=root, limit=1, workers=1, retries=0, delay=0, profile_name='demo')
            first = runner.run_download(selected, **options)
            self.assertEqual((first['batch_id'], first['batch_remaining'], first['needs_review']), ('D1', 0, 1))
            second = runner.run_download(selected, wiley_token=TOKEN, **options)
            self.assertEqual((second['batch_id'], second['batch_remaining'], second['needs_review']), ('D2', 0, 0))
            attempts = session.get.call_args_list
            self.assertEqual([call.args[0] for call in attempts], ['https://doi.org/10.1002/mawe.200300663', API_URL, CDN_URL])
            self.assertEqual(attempts[1].kwargs['headers'][HEADER], TOKEN)
            self.assertNotIn(HEADER, attempts[0].kwargs['headers'])
            self.assertNotIn(HEADER, attempts[2].kwargs['headers'])
            self.assertTrue(all(call.kwargs['allow_redirects'] is False for call in attempts))
            pace.assert_called_once()
            pdf, = (root / 'pdf').glob('*.pdf')
            self.assertEqual(pdf.read_bytes(), _fixture_pdf())
            state = (root / 'download_state.sqlite3').read_bytes()
            self.assertIn(API_URL.encode(), state)
            self.assertNotIn(TOKEN.encode(), state)
            self.assertNotIn(b'private-signature', state)
