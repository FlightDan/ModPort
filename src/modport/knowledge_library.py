"""Version-pair knowledge projections; never stores project execution state."""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

ENTRY_FIELDS = {'id', 'category', 'summary', 'applicability', 'migration', 'compat',
                'verification', 'evidence'}
OPTIONAL_ENTRY_FIELDS = {'triples'}
MAX_TRIPLES_PER_ENTRY = 64
MAX_TRIPLE_TEXT_LEN = 256


def _validate_triples(triples):
    if not isinstance(triples, list) or not 1 <= len(triples) <= MAX_TRIPLES_PER_ENTRY:
        raise ValueError('knowledge entry triples must be a bounded nonempty list')
    cleaned = []
    for item in triples:
        if not isinstance(item, dict) or set(item) != {'subject', 'predicate', 'object'}:
            raise ValueError('knowledge triple requires subject/predicate/object only')
        row = {}
        for field in ('subject', 'predicate', 'object'):
            val = item.get(field)
            if not isinstance(val, str) or not val.strip() or len(val.strip()) > MAX_TRIPLE_TEXT_LEN:
                raise ValueError(f'invalid knowledge triple {field}')
            row[field] = val.strip()
        cleaned.append(row)
    return cleaned


def project_entries(entries):
    """Validate a portable, explicitly reviewed generic supplement."""
    if not isinstance(entries, list) or not entries:
        raise ValueError('generic_knowledge_entries must contain entries')
    result, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - (ENTRY_FIELDS | OPTIONAL_ENTRY_FIELDS):
            raise ValueError('knowledge entry contains unsupported/project fields')
        if not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,127}', entry.get('id', '')):
            raise ValueError('knowledge entry requires stable id')
        if entry['id'] in seen:
            raise ValueError('duplicate knowledge entry id')
        seen.add(entry['id'])
        for field in ENTRY_FIELDS - {'evidence'}:
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                raise ValueError(f'knowledge entry requires {field}')
        evidence = entry.get('evidence')
        if not isinstance(evidence, list) or not evidence:
            raise ValueError('knowledge entry requires sources')
        for source in evidence:
            if not isinstance(source, dict) or set(source) != {'source', 'locator', 'supports'}:
                raise ValueError('knowledge source requires source/locator/supports only')
            if not all(isinstance(value, str) and value.strip() for value in source.values()):
                raise ValueError('invalid knowledge source')
            url = urlparse(source['source'])
            if url.scheme not in {'https', 'http'} or not url.netloc:
                raise ValueError('knowledge source must be portable HTTP(S) URL')
        projected = {key: entry[key] for key in ENTRY_FIELDS}
        if 'triples' in entry:
            projected['triples'] = _validate_triples(entry['triples'])
        result.append(json.loads(json.dumps(projected)))
    return result


def revision_identity(manifest):
    return {key: manifest[key] for key in ('skill_id', 'source', 'target')} | {
        'revision': manifest.get('knowledge_revision') or manifest['bundle_sha256']}
