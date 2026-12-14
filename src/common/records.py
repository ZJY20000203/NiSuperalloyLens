"""Literature record contract. No network or filesystem access."""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import unquote, urlsplit, urlunsplit

from src.common.urls import split_http_url

SCHEMA_VERSION = 2
_SCOPUS_CODES = {
    'ar': 'article', 'ip': 'article', 're': 'review', 'sh': 'review', 'cp': 'conference',
    'ch': 'book chapter', 'bk': 'book', 'ed': 'editorial', 'le': 'letter', 'er': 'erratum',
    'no': 'note', 'dp': 'data paper',
}


def fingerprint(value) -> str:
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def clean_text(value) -> str:
    return value.strip() if isinstance(value, str) else ''


def parse_doi(value) -> str:
    """Return a lowercase bare DOI from a DOI, doi: prefix or resolver URL, else ''."""
    text = clean_text(value)
    resolver = re.match(r'^https?://(?:dx\.)?doi\.org/', text, flags=re.I)
    if resolver:
        text = unquote(urlsplit(text).path[1:])
    else:
        text = re.sub(r'^doi:\s*', '', text, flags=re.I)
    text = text.strip().lower()
    return text if re.fullmatch(r'10\.\d{4,9}/[^\s]+', text) else ''


def doi_for(row: dict) -> str:
    pid = clean_text(row.get('paper_id'))
    return (parse_doi(pid) if pid.lower().startswith('doi:') else '') or parse_doi(row.get('doi'))


def scopus_eid(value) -> str:
    value = clean_text(value).lower()
    return value if re.fullmatch(r'2-s2\.0-[0-9]+', value) else ''


def _scopus_aliases(values) -> set[str]:
    if not isinstance(values, (list, tuple, set)):
        return set()
    return {f'scopus:{eid}' for value in values
            if isinstance(value, str) and value.startswith('scopus:') and (eid := scopus_eid(value[7:]))}


def _url(value) -> str:
    """Keep article URLs; drop metadata API URLs and URLs carrying credentials."""
    parts = split_http_url(clean_text(value))
    if parts is None:
        return ''
    if parts.hostname == 'api.elsevier.com' and parts.path.lower().startswith(('/content/abstract', '/content/search')):
        return ''
    if re.search(r'(?:^|&)(?:api[-_]?key|access_token|insttoken|token|authorization)=', parts.query, re.I):
        return ''
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, parts.query, ''))


def _authors(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(';')
    return list(dict.fromkeys(text for v in (value or []) if (text := clean_text(v)))) if isinstance(value, (list, tuple)) else []


def _links(row: dict) -> list[dict]:
    candidates = [v for v in (row.get('links') or []) if isinstance(v, dict)]
    candidates.extend([{'kind': 'pdf', 'url': row.get('pdf_url')}, {'kind': 'landing', 'url': row.get('url')}])
    by_url = {}
    for item in candidates:
        kind, url = item.get('kind'), _url(item.get('url'))
        if not url or kind not in ('pdf', 'landing'):
            continue
        if url not in by_url or kind == 'pdf':
            by_url[url] = kind
    return [{'kind': kind, 'url': url} for url, kind in sorted(by_url.items(), key=lambda p: (p[1] != 'pdf', p[0]))]


def doc_type(source: str, raw: dict) -> str:
    if source == 'arxiv':
        return 'preprint'
    desc = clean_text(raw.get('subtype_description')).lower()
    if desc:
        for words, kind in ((('conference', 'proceeding'), 'conference'), (('review', 'survey'), 'review'), (('article',), 'article')):
            if any(word in desc for word in words):
                return kind
        return desc
    code = (clean_text(raw.get('subtype')) or clean_text(raw.get('doc_type'))).lower()
    return _SCOPUS_CODES.get(code, code or 'unknown')


def _access(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, str)):
        text = str(value).casefold().strip()
        if text in {'1', 'true', 'y', 'yes', 'openaccess'}:
            return True
        if text in {'0', 'false', 'n', 'no'}:
            return False
    return None


def read_record(row: dict) -> dict:
    """Read the old and new schemas without emitting the deprecated fields."""
    pid = clean_text(row.get('paper_id'))
    if not pid:
        raise ValueError('paper record is missing paper_id')
    doi = doi_for(row)
    sources = row.get('sources')
    if not isinstance(sources, list):
        sources = [row.get('source_db')]
    result = {'paper_id': f'doi:{doi}' if doi else pid, 'title': clean_text(row.get('title')),
              'abstract': clean_text(row.get('abstract')), 'sources': sorted({clean_text(s) for s in sources if clean_text(s)})}
    values = {'authors': _authors(row.get('authors')), 'year': clean_text(str(row.get('year') or ''))[:4],
              'journal': clean_text(row.get('journal')), 'doc_type': clean_text(row.get('doc_type')), 'links': _links(row)}
    result.update({key: val for key, val in values.items() if val})
    aliases = _scopus_aliases(row.get('aliases')) | _scopus_aliases([pid])
    aliases.discard(result['paper_id'])
    if aliases:
        result['aliases'] = sorted(aliases)
    oa = _access(row.get('open_access'))
    if oa is not None:
        result['open_access'] = oa
    return result


def normalize(raw: dict, source: str) -> dict:
    doi = doi_for(raw)
    if doi:
        pid = f'doi:{doi}'
    else:
        native_id = next((clean_text(raw.get(k)) for k in ('eid', 'arxiv_id', 'identifier', 'pii', 'native_id') if clean_text(raw.get(k))), '')
        if native_id and source == 'arxiv':
            native_id = re.sub(r'v\d+$', '', native_id)
        if native_id:
            pid = f'{source}:{native_id}'
        else:
            url = _url(raw.get('url')) or _url(raw.get('pdf_url'))
            if url:
                pid = f'{source}:url:{fingerprint(url)}'
            else:
                identity = [clean_text(raw.get('title')), _authors(raw.get('authors')), raw.get('year'),
                            clean_text(raw.get('journal')), clean_text(raw.get('abstract'))]
                pid = f'{source}:weak:{fingerprint(identity)}'
    if source == 'scopus' and (eid := scopus_eid(raw.get('eid'))):
        raw = {**raw, 'aliases': [f'scopus:{eid}']}
        if not doi:
            pid = f'scopus:{eid}'
    return read_record({**raw, 'paper_id': pid, 'sources': [source], 'doc_type': doc_type(source, raw)})


def merge_records(old: dict, new: dict) -> dict:
    """Commutative and idempotent merge for duplicate paper IDs."""
    a, b = read_record(old), read_record(new)
    if a['paper_id'] != b['paper_id']:
        raise ValueError('cannot merge different paper IDs')
    merged = dict(a)
    merged['sources'] = sorted(set(a['sources']) | set(b['sources']))
    merged['links'] = [*a.get('links', []), *b.get('links', [])]
    merged['aliases'] = [*a.get('aliases', []), *b.get('aliases', [])]
    for key in ('title', 'abstract', 'authors', 'year', 'journal', 'doc_type'):
        vals = [row[key] for row in (a, b) if row.get(key)]
        if vals:
            merged[key] = max(vals, key=lambda v: (v != 'unknown', len(v), tuple(v) if isinstance(v, list) else v))
    access = [row['open_access'] for row in (a, b) if 'open_access' in row]
    if access:
        merged['open_access'] = any(access)
    return read_record(merged)
