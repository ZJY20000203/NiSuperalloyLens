"""Offline smoke test for the legacy-run MinerU parse and extraction stages."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
import zipfile

from src.common import records, run_store
from src.common.artifact_names import safe_name

PID = 'doi:10.1234/parse-fixture'
MARKDOWN = '# Creep of a fixture alloy\n\nThe alloy ruptured after 124.5 h at 760 C/310 MPa.\n'


class _FakeMinerU:
    def __init__(self):
        self.uploaded = []

    def create_batch(self, files):
        self.files = files
        return 'batch-1', [f'https://upload.example/{i}' for i, _ in enumerate(files)]

    def upload(self, url, path):
        self.uploaded.append(Path(path).name)

    def batch_results(self, batch_id):
        return [{'data_id': item['data_id'], 'file_name': item['name'], 'state': 'done',
                 'full_zip_url': 'https://cdn.example/result.zip'} for item in self.files]

    def download_zip(self, url):
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            archive.writestr('result/full.md', MARKDOWN)
        return buffer.getvalue()


class _FakeExtractor:
    fingerprint = 'fake-extractor-v1'

    def extract(self, markdown):
        assert 'ruptured' in markdown
        return {'paper': {'alloy_name': 'fixture'}, 'properties': [], 'creep': [{'rupture_time_h': 124.5}],
                'processing': []}


def _legacy_run(run_dir: Path) -> None:
    pdf = b'%PDF-1.4\nfixture\n%%EOF\n'
    relative = f'pdfs/{safe_name(PID)}'
    (run_dir / 'pdfs').mkdir(parents=True)
    (run_dir / relative).write_bytes(pdf)
    metadata, screening = [{'paper_id': PID, 'title': 'Fixture'}], [{'paper_id': PID, 'label': 'relevant'}]
    run_store.write_jsonl(run_dir / 'metadata.jsonl', metadata)
    run_store.write_jsonl(run_dir / 'screening.jsonl', screening)
    run_store.write_jsonl(run_dir / 'download_status.jsonl', [{
        'paper_id': PID, 'status': 'done', 'format': 'pdf', 'path': relative,
        'file_hash': hashlib.sha256(pdf).hexdigest()}])
    hashes = {'metadata_hash': records.fingerprint(metadata), 'screening_hash': records.fingerprint(screening)}
    run_store.write_jsonl(run_dir / 'state.jsonl', [
        {'key': 'run', 'status': 'done', 'schema_version': records.SCHEMA_VERSION},
        {'key': 'screen', 'status': 'done', **hashes}, {'key': 'fetch', 'status': 'done', **hashes}])


@skipUnless(importlib.util.find_spec('alloy_data_extraction'), 'install packages/alloy_data_extraction')
class ParseExtractTests(TestCase):
    def test_parse_then_extract_then_reuse(self):
        from src.extract_papers import run_extract
        from src.parse_papers import run_parse

        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            run_dir = Path(tmp).resolve() / 'run'
            _legacy_run(run_dir)
            client = _FakeMinerU()
            parsed = run_parse(run_dir, client=client, model_version='vlm', poll_interval=0.01)
            self.assertEqual((parsed['complete'], parsed['succeeded']), (True, 1))
            self.assertEqual(client.uploaded, [safe_name(PID)])
            markdown = run_dir / 'parsed' / Path(safe_name(PID)).stem / 'full.md'
            self.assertEqual(markdown.read_text(encoding='utf-8'), MARKDOWN)

            extracted = run_extract(run_dir, extractor=_FakeExtractor())
            self.assertEqual((extracted['complete'], extracted['succeeded']), (True, 1))
            result = run_store.read_object(run_dir / 'extracted' / f'{Path(safe_name(PID)).stem}.json')
            self.assertEqual(result['creep'], [{'rupture_time_h': 124.5}])

            again = run_extract(run_dir, resume=True, extractor=_FakeExtractor())
            self.assertEqual(again['reused'], 1)
            self.assertEqual(run_parse(run_dir, resume=True, client=_FakeMinerU(), model_version='vlm')['reused'], 1)
