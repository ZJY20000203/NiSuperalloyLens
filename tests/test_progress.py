"""Regression checks for terminal prefixes and structured log compatibility."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from src.common.progress import Progress
from src.common.run_store import read_jsonl


class ProgressTests(TestCase):
    def test_terminal_prefixes_and_structured_timestamps(self):
        for stage, opening, closing in (
            ('collect', 'stage_start', 'stage_end'),
            ('screen', 'stage_start', 'stage_end'),
            ('download', 'start', 'end'),
        ):
            with self.subTest(stage=stage), TemporaryDirectory() as tmp, redirect_stderr(StringIO()) as output:
                folder = Path(tmp)
                progress = Progress(folder, stage)
                progress.emit(opening, 'Starting')
                progress.emit('waiting', 'Working')
                progress.emit(closing, 'Finished')
                self.assertEqual(output.getvalue().splitlines(), ['Starting', f'[{stage}] Working', 'Finished'])
                rows = read_jsonl(folder / 'progress.jsonl')
                self.assertEqual([row['event'] for row in rows], [opening, 'waiting', closing])
                self.assertTrue(all(row['stage'] == stage and row['timestamp'] for row in rows))

    def test_unrelated_stage_format_is_unchanged(self):
        with redirect_stderr(StringIO()) as output:
            Progress(None, 'parse').emit('stage_start', 'Starting')
        self.assertRegex(output.getvalue(), r'^\[\d{2}:\d{2}:\d{2}\] \[parse\] Starting$')
