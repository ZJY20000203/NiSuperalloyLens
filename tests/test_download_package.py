"""Offline checks for the download package's public entry and persisted batches."""
from contextlib import closing, redirect_stderr
from io import StringIO
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from src import downloading
from src.common.artifact_names import safe_name
from src.common.run_store import write_jsonl
from src.downloading import runner


class DownloadPackageTests(TestCase):
    def test_python_module_entry(self):
        self.assertIs(downloading.run_download, runner.run_download)
        result = subprocess.run([sys.executable, '-m', 'src.download', '--help'],
                                capture_output=True, text=True, timeout=15, check=True)
        self.assertIn('usage: python -m src.download', result.stdout)
        self.assertIn('--resume', result.stdout)
        self.assertEqual(result.stderr, '')

    def test_cli_reads_its_configuration(self):
        # Regression: the CLI imported a credential that config.py did not define.
        from src.downloading.cli import main

        with (TemporaryDirectory() as tmp, redirect_stderr(StringIO()) as output,
              patch.object(runner, 'DOWNLOAD_ROOT', Path(tmp) / 'missing')):
            self.assertEqual(main(['--resume']), 0)
        self.assertIn('No unfinished batches to resume', output.getvalue())

    def test_retry_then_resume_same_sqlite_batch(self):
        pid = 'springer:download-fixture'  # Single route: no DOI fallback.
        url = 'https://publisher.example/article.xml'
        xml = b'<article><body><p>Verified article text.</p></body></article>'
        session = MagicMock()
        session.get.side_effect = [
            SimpleNamespace(status_code=503, headers={}),
            SimpleNamespace(status_code=200, headers={'Content-Type': 'application/xml'}, content=xml),
        ]
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()) as output:
            folder = Path(tmp).resolve()
            selected = folder / 'selected.jsonl'
            root = folder / 'downloads'
            write_jsonl(selected, [{'paper_id': pid, 'label': 'relevant', 'links': [{'kind': 'pdf', 'url': url}]}])
            options = dict(output_dir=root, workers=1, retries=0, delay=0, profile_name='demo')
            with patch.object(runner.requests, 'Session', return_value=session) as session_factory:
                session.__enter__.return_value = session
                first = runner.run_download(selected, limit=1, **options)
                self.assertEqual((first['batch_id'], first['batch_remaining']), ('D1', 1))
                second = runner.run_download(selected, resume=True, **options)
                self.assertEqual((second['batch_id'], second['batch_remaining']), ('D1', 0))
                self.assertEqual(session_factory.call_count, 2)
                self.assertEqual(session.get.call_count, 2)

            artifact = root / 'xml' / Path(safe_name(pid)).with_suffix('.xml')
            self.assertEqual(artifact.read_bytes(), xml)
            with closing(sqlite3.connect(root / 'download_state.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT batch_id, profile, closed_at IS NOT NULL FROM download_batches').fetchall(),
                                 [(1, 'demo', 1)])
                self.assertEqual(db.execute('SELECT batch_id, paper_id, status FROM download_batch_items').fetchall(),
                                 [(1, pid, 'done')])
            self.assertTrue(any(line.startswith('[download] ') for line in output.getvalue().splitlines()))
