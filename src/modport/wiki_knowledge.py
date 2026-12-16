"""Optional, version-specific Wiki references prepared by the credential-free host.

Repository revisions are copied from GitHub metadata. Research references never
establish project acceptance, and an unavailable Wiki never blocks an assignment.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import time
import uuid
from urllib.parse import quote, unquote

import httpx

from .evidence import atomic_json, workspace_lock
from .http_transport import open_bounded_stream
from .knowledge_library import (
    infer_applies_to_from_observations,
    matches_version_pair,
    parse_version_tuple,
    project_codemod_rules,
    project_entries,
    project_entries_v2,
    validate_applies_to,
)
from .user_paths import data_root


REPOSITORY = 'FlightDan/modport-wiki-for-agents'
REPOSITORY_URL = 'https://github.com/' + REPOSITORY
MAX_DOCUMENT = 512 * 1024
MAX_PAGES = 8
MAX_PACK_BYTES = 64 * 1024 * 1024
RESEARCH_STAGES = frozenset({
    'codemod_prepare', 'compile_inventory', 'architect',
    'skill_lookup', 'skill_diff', 'skill_review', 'skill_publish',
})


def _request_remote(url, *, timeout=5, limit=MAX_DOCUMENT, head=False):
    deadline = time.monotonic() + float(timeout)
    method = 'HEAD' if head else 'GET'
    headers = {'User-Agent': 'ModPort-Wiki', 'Accept': '*/*'}
    try:
        with open_bounded_stream(
            url,
            method=method,
            headers=headers,
            timeout=timeout,
            deadline=deadline,
            max_redirects=0,
            raise_for_status=False,
        ) as stream:
            status = stream.status
            resp_headers = stream.headers
            if status in {301, 302, 303, 307, 308} or status >= 400:
                kept = {
                    key: resp_headers.get(key)
                    for key in ('Location', 'X-RateLimit-Limit', 'X-RateLimit-Remaining', 'X-RateLimit-Reset', 'Retry-After')
                    if resp_headers.get(key) is not None
                }
                return {'status': status, 'headers': kept}
            raw = b'' if head else stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError('Wiki document exceeds the read limit')
            return {'body': raw.decode('utf-8'), 'status': status}
    except TimeoutError as error:
        raise TimeoutError('Wiki download time limit reached') from error
    except (httpx.HTTPError, OSError, ValueError) as error:
        from .wiki_contributions import _redact
        raise OSError(_redact(f'{type(error).__name__}: {str(error)[:1000]}')) from error


def read_remote(url, *, timeout=5, limit=MAX_DOCUMENT):
    value = _request_remote(url, timeout=timeout, limit=limit)
    if value.get('status', 200) != 200:
        headers = value.get('headers', {})
        detail = 'Wiki HTTP request failed'
        if headers.get('X-RateLimit-Remaining') == '0':
            detail = 'GitHub anonymous API rate limit exhausted; reset at ' + headers.get('X-RateLimit-Reset', 'unknown')
        request = httpx.Request('GET', url)
        response = httpx.Response(int(value['status']), headers=headers, request=request)
        raise httpx.HTTPStatusError(detail, request=request, response=response)
    return value['body']


def public_revision(*, revision=None, timeout=10):
    """Read anonymous release redirects and advertised Git refs, without REST or credentials."""
    deadline = time.monotonic() + timeout
    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise TimeoutError('Public Wiki revision discovery time limit reached')
        return min(5, value)
    selected = revision
    if selected is None:
        response = _request_remote(REPOSITORY_URL + '/releases/latest', timeout=remaining(), head=True)
        location = response.get('headers', {}).get('Location')
        if response.get('status') in {301, 302, 303, 307, 308} and isinstance(location, str):
            if location == REPOSITORY_URL + '/releases':
                selected = 'main'
            elif location.startswith(REPOSITORY_URL + '/releases/tag/'):
                selected = _revision(unquote(location[len(REPOSITORY_URL + '/releases/tag/'):]))
            else:
                raise ValueError('Unexpected Wiki release redirect')
        elif response.get('status') == 404:
            selected = 'main'
        else:
            raise OSError('Public Wiki latest release lookup failed: HTTP ' + str(response.get('status')))
    selected = _revision(selected)
    text = read_remote(REPOSITORY_URL + '.git/info/refs?service=git-upload-pack', timeout=remaining())
    raw, offset, refs = text.encode('utf-8'), 0, {}
    while offset < len(raw):
        if offset + 4 > len(raw):
            raise ValueError('Incomplete public Git reference advertisement')
        length = int(raw[offset:offset + 4], 16)
        offset += 4
        if length == 0:
            continue
        if length < 4 or offset + length - 4 > len(raw):
            raise ValueError('Invalid public Git reference packet')
        row = raw[offset:offset + length - 4].decode('utf-8').split('\x00', 1)[0].strip()
        offset += length - 4
        if row.startswith('#'):
            continue
        if ' ' in row:
            identifier, name = row.split(' ', 1)
            refs[name] = identifier
    # An annotated tag advertises a peeled commit separately. These identifiers
    # are copied server metadata; no local content digest is calculated or checked.
    names = ('refs/tags/' + selected + '^{}', 'refs/tags/' + selected, 'refs/heads/' + selected)
    resolved = next((refs[name] for name in names if name in refs), None)
    if resolved is None:
        # Full literal Git object identifiers may refer to commits without a
        # currently advertised branch/tag. This recognizes selector syntax only.
        if re.fullmatch(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})', selected):
            resolved = selected
        else:
            raise ValueError('Wiki branch or tag is not advertised by the public repository: ' + selected)
    return {'requested_revision': selected, 'revision': _revision(resolved), 'metadata_transport': 'public_git'}


def _contained(path):
    path = Path(path).absolute()
    if path.resolve() != path or path.is_symlink():
        raise ValueError('Wiki path must be contained without symbolic links')
    return path


def _read(path):
    with _contained(path).open('rb') as stream:
        raw = stream.read(MAX_DOCUMENT + 1)
    if len(raw) > MAX_DOCUMENT:
        raise ValueError('Wiki document exceeds the read limit')
    return _loads(raw)


def _loads(raw):
    try:
        return json.loads(raw)
    except RecursionError as error:
        raise ValueError('Wiki document is nested too deeply') from error


def _revision(value):
    if (not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,127}', value)
            or any(part in {'', '.', '..'} for part in value.split('/'))):
        raise ValueError('Wiki revision must be a branch, tag or repository revision')
    return value


def _path(value):
    if not isinstance(value, str) or '\\' in value:
        raise ValueError('Wiki entry path is invalid')
    path = PurePosixPath(value)
    if (path.is_absolute() or len(path.parts) < 2 or '..' in path.parts
            or path.parts[0] not in {'contributions', 'platform', 'java', 'compiled', 'inbox'}
            or path.suffix != '.json' or not re.fullmatch(r'[A-Za-z0-9_./-]{1,300}', value)):
        raise ValueError('Wiki entry must reference a contained research JSON file')
    return path.as_posix()


def version_identity(kind, source, target):
    keys = {'minecraft', 'loader', 'loader_version'} if kind == 'platform' else {'java'}
    if kind not in {'platform', 'java'}:
        raise ValueError('Wiki research kind must be platform or java')
    result = {}
    for side, value in (('source', source), ('target', target)):
        if (not isinstance(value, dict) or set(value) != keys or any(
                not isinstance(item, str) or not item.strip() or len(item) > 128
                for item in value.values())):
            raise ValueError('Wiki research requires exact source and target versions')
        if any(item.lower() in {'latest', 'current', 'recommended', 'unknown'} for item in value.values()):
            raise ValueError('Wiki research versions cannot be guessed')
        result[side] = dict(value)
    return result


def validate_contribution(value):
    if not isinstance(value, dict):
        raise ValueError('Wiki contribution shape is invalid')
    sv = value.get('schema_version')
    if type(sv) is not int or sv not in {1, 2} or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,127}', str(value.get('id', ''))):
        raise ValueError('Wiki contribution shape is invalid')
    if sv == 1:
        if set(value) != {'schema_version', 'id', 'kind', 'source', 'target', 'entries'}:
            raise ValueError('Wiki contribution shape is invalid')
        identity = version_identity(value['kind'], value['source'], value['target'])
        return {
            'schema_version': 1,
            'id': value['id'],
            'kind': value['kind'],
            **identity,
            'entries': project_entries(value['entries']),
        }
    allowed_v2 = {
        'schema_version', 'id', 'kind', 'source', 'target',
        'applies_to', 'observed_in', 'codemod_rules', 'entries',
    }
    if set(value) - allowed_v2 or not ({'schema_version', 'id', 'kind', 'source', 'target'} <= set(value)):
        raise ValueError('Wiki contribution shape is invalid')
    kind = value['kind']
    identity = version_identity(kind, value['source'], value['target'])
    raw_rules = value.get('codemod_rules') if value.get('codemod_rules') is not None else []
    raw_entries = value.get('entries') if value.get('entries') is not None else []
    codemod_rules = project_codemod_rules(raw_rules, kind_domain=kind)
    entries = project_entries_v2(raw_entries, kind_domain=kind, allow_empty=bool(codemod_rules))
    if not codemod_rules and not entries:
        raise ValueError('Wiki v2 contribution requires codemod_rules or entries')
    observed: list[dict[str, dict[str, str]]] = [identity]
    for obs in value.get('observed_in') or ():
        if isinstance(obs, dict) and 'source' in obs and 'target' in obs:
            checked = version_identity(kind, obs['source'], obs['target'])
            if checked not in observed:
                observed.append(checked)
    applies_to = (
        validate_applies_to(kind, value['applies_to'])
        if value.get('applies_to') is not None
        else infer_applies_to_from_observations(kind, observed)
    )
    result = {
        'schema_version': 2,
        'id': value['id'],
        'kind': kind,
        **identity,
        'applies_to': applies_to,
        'codemod_rules': codemod_rules,
        'entries': entries,
    }
    if len(observed) > 1:
        result['observed_in'] = observed
    return result


def _catalogue(value):
    if (not isinstance(value, dict) or type(value.get('schema_version')) is not int
            or value['schema_version'] not in {1, 2} or not isinstance(value.get('entries'), list)
            or len(value['entries']) > 4096):
        raise ValueError('Wiki index shape is invalid')
    entries = []
    seen = set()
    for row in value['entries']:
        if not isinstance(row, dict) or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,127}', str(row.get('id', ''))):
            raise ValueError('Wiki index requires stable research IDs')
        if row['id'] in seen:
            raise ValueError('Wiki index contains a duplicate research ID')
        seen.add(row['id'])
        identity = version_identity(row.get('kind'), row.get('source'), row.get('target'))
        item = {'id': row['id'], 'kind': row['kind'], **identity, 'path': _path(row.get('path'))}
        if row.get('applies_to') is not None:
            item['applies_to'] = validate_applies_to(row['kind'], row['applies_to'])
        entries.append(item)
    out = {'schema_version': value['schema_version'], 'entries': entries}
    if isinstance(value.get('codemod_rules_path'), str):
        if value['codemod_rules_path'] != 'codemod-rules.json':
            raise ValueError('Invalid codemod_rules_path in Wiki index')
        out['codemod_rules_path'] = 'codemod-rules.json'
    return out


def _fetch_library(destination, *, revision=None, reader=read_remote, seconds=12, resolver=None):
    destination = _contained(destination)
    destination.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + seconds

    def fetch(url):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Wiki retrieval time limit reached')
        return reader(url, timeout=min(5, remaining), limit=MAX_DOCUMENT)

    selected, observation, transport = revision, None, 'github_api'
    try:
        if selected is None:
            try:
                selected = _loads(fetch('https://api.github.com/repos/' + REPOSITORY + '/releases/latest'))['tag_name']
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 404:
                    raise
                selected = 'main'
        selected = _revision(selected)
        metadata = _loads(fetch('https://api.github.com/repos/' + REPOSITORY + '/commits/' + quote(selected, safe='')))
        resolved = _revision(metadata['sha'])
    except httpx.HTTPStatusError as error:
        if error.response.status_code not in {403, 429}:
            raise
        observation = str(error)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Wiki revision discovery time limit reached')
        public = (resolver or public_revision)(revision=selected, timeout=remaining)
        selected, resolved, transport = public['requested_revision'], public['revision'], public['metadata_transport']
    resolution = {'requested_revision': selected, 'revision': resolved,
                  'metadata_transport': transport, 'metadata_diagnostic': observation}
    atomic_json(destination / 'repository-resolution.json', resolution)
    prefix = 'https://raw.githubusercontent.com/' + REPOSITORY + '/' + quote(resolved, safe='') + '/'
    try:
        index = _catalogue(_loads(fetch(prefix + 'index.json')))
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 404:
            raise ValueError('Wiki research index.json is not published at the selected repository revision') from error
        raise
    atomic_json(destination / 'index.json', index)
    state = {'schema_version': 1, 'repository': REPOSITORY_URL, **resolution,
             'retrieved_at': datetime.now(timezone.utc).isoformat(),
             'status': 'available' if index['entries'] else 'empty'}
    atomic_json(destination / 'repository.json', state)
    return state


def refresh_cache(*, revision=None, cache_root=None, reader=read_remote):
    """Download a versioned catalogue and its pages for subsequent, including offline, Runs."""
    cache = _contained(cache_root or data_root() / 'wiki-cache')
    cache.mkdir(parents=True, exist_ok=True)
    with workspace_lock(cache, timeout_seconds=3):
        import tempfile
        with tempfile.TemporaryDirectory(prefix='refresh-', dir=cache) as temporary:
            state = _fetch_library(Path(temporary), revision=revision, reader=reader)
            index = _read(Path(temporary) / 'index.json')
            deadline, size = time.monotonic() + 30, 0
            pages_for_graph = []
            for row in index['entries']:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Wiki update time limit reached; previous cache retained')
                url = ('https://raw.githubusercontent.com/' + REPOSITORY + '/'
                       + quote(state['revision'], safe='') + '/' + row['path'])
                raw = reader(url, timeout=min(5, remaining), limit=MAX_DOCUMENT)
                size += len(raw.encode('utf-8'))
                if size > MAX_PACK_BYTES:
                    raise ValueError('Wiki update exceeds the research pack size limit')
                page = _page_for(row, _loads(raw))
                pages_for_graph.append(page)
                target = _contained(Path(temporary) / row['path'])
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_json(target, page)
            if pages_for_graph:
                from .graph_rag import ingest_wiki_pages, wiki_graph_path
                ingest_wiki_pages(wiki_graph_path(Path(temporary)), pages_for_graph)
            identifier = uuid.uuid4().hex
            destination = _contained(cache / identifier)
            if not destination.exists():
                shutil.copytree(temporary, destination)
            atomic_json(cache / 'current.json', {'path': identifier, **state})
    return state


def _library(root, *, revision=None, reader=read_remote, cache_root=None, offline=False, resolver=None):
    library = _contained(root / 'artifacts' / 'wiki' / 'library')
    library.mkdir(parents=True, exist_ok=True)
    state_path = library / 'repository.json'
    if state_path.is_file():
        return _read(state_path)
    failure = 'Wiki network access disabled' if offline else None
    if not offline:
        try:
            return _fetch_library(library, revision=revision, reader=reader, resolver=resolver)
        except (OSError, httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            failure = str(error)
    cache = _contained(cache_root or data_root() / 'wiki-cache')
    try:
        current = _read(cache / 'current.json')
        identifier = current['path']
        if not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', identifier):
            raise ValueError('Wiki cache path is invalid')
        cached = _contained(cache / identifier)
        state = _read(cached / 'repository.json')
        if revision is not None and revision not in {state['revision'], state['requested_revision']}:
            raise ValueError('Cached Wiki uses another selected revision')
        atomic_json(library / 'index.json', _catalogue(_read(cached / 'index.json')))
        for row in _read(library / 'index.json')['entries']:
            path = _contained(cached / row['path'])
            if path.is_file():
                target = _contained(library / row['path'])
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_json(target, _page_for(row, _read(path)))
        cached_codemod = _contained(cached / 'codemod-rules.json')
        if cached_codemod.is_file():
            atomic_json(library / 'codemod-rules.json', _read(cached_codemod))
        state = {**state, 'cache_used': True, 'network_observation': failure}
        atomic_json(state_path, state)
        return state
    except (OSError, ValueError, KeyError, TypeError):
        resolution = _read(library / 'repository-resolution.json') if (library / 'repository-resolution.json').is_file() else {}
        state = {'schema_version': 1, 'repository': REPOSITORY_URL, 'status': 'unavailable',
                 'requested_revision': revision, 'revision': None, **resolution, 'reason': failure}
        atomic_json(state_path, state)
        return state


def prepare_references(root, identities, *, revision=None, enabled=True, reader=read_remote,
                       cache_root=None, offline=False, resolver=None):
    """Freeze only research matching supplied exact versions; return path references."""
    if not enabled or not identities:
        return {}
    root = _contained(root)
    directory = _contained(root / 'artifacts' / 'wiki')
    directory.mkdir(parents=True, exist_ok=True)
    with workspace_lock(directory, timeout_seconds=3):
        library = _library(root, revision=revision, reader=reader, cache_root=cache_root, offline=offline, resolver=resolver)
        catalogue = _read(directory / 'library' / 'index.json') if library['status'] != 'unavailable' else {'entries': []}
        saved_pages = []
        matched_codemods: dict[str, list[dict]] = {}
        library_codemod_path = _contained(directory / 'library' / 'codemod-rules.json')
        global_codemods = []
        if library_codemod_path.is_file():
            try:
                raw_cm = _read(library_codemod_path)
                if isinstance(raw_cm, dict) and isinstance(raw_cm.get('rules'), list):
                    global_codemods = raw_cm['rules']
            except (OSError, ValueError, TypeError):
                global_codemods = []

        for kind, identity in identities.items():
            expected = version_identity(kind, identity['source'], identity['target'])
            selection = directory / (kind + '.json')
            if selection.is_file():
                continue
            matching = [
                row for row in catalogue['entries']
                if row['kind'] == kind and matches_version_pair(kind, row, expected['source'], expected['target'])
            ]
            pages, diagnostics = [], []
            kind_codemods: list[dict] = []
            seen_cm_sources: set[tuple[str, str]] = set()
            page_deadline = time.monotonic() + 10
            for row in matching[:MAX_PAGES]:
                try:
                    url = ('https://raw.githubusercontent.com/' + REPOSITORY + '/'
                           + quote(library['revision'], safe='') + '/' + row['path'])
                    cached_page = _contained(directory / 'library' / row['path'])
                    if cached_page.is_file():
                        contribution = _page_for(row, _read(cached_page))
                    else:
                        remaining = page_deadline - time.monotonic()
                        if remaining <= 0 or offline:
                            raise TimeoutError('Wiki page unavailable without network access')
                        text = reader(url, timeout=min(3, remaining), limit=MAX_DOCUMENT)
                        contribution = _page_for(row, _loads(text))
                    if not matches_version_pair(kind, contribution, expected['source'], expected['target']):
                        continue
                    path = directory / 'pages' / (row['id'] + '.json')
                    path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_json(_contained(path), contribution)
                    saved_pages.append(contribution)
                    for cm_rule in contribution.get('codemod_rules') or ():
                        if isinstance(cm_rule, dict):
                            if 'applies_to' in cm_rule and not matches_version_pair(
                                kind, cm_rule, expected['source'], expected['target']
                            ):
                                continue
                            cm_key = (str(cm_rule.get('kind')), str(cm_rule.get('source_value')))
                            if cm_key not in seen_cm_sources:
                                seen_cm_sources.add(cm_key)
                                kind_codemods.append(cm_rule)
                    pages.append({'id': row['id'], 'path': path.relative_to(root).as_posix(),
                                  'source': url, 'repository_path': row['path']})
                except (OSError, httpx.HTTPError, ValueError, TypeError, KeyError) as error:
                    diagnostics.append({'id': row['id'], 'detail': str(error)})
            for g_rule in global_codemods:
                if not isinstance(g_rule, dict) or g_rule.get('domain', 'platform') != kind:
                    continue
                if matches_version_pair(kind, g_rule, expected['source'], expected['target']):
                    cm_key = (str(g_rule.get('kind')), str(g_rule.get('source_value')))
                    if cm_key not in seen_cm_sources:
                        seen_cm_sources.add(cm_key)
                        cleaned_rule = {k: v for k, v in g_rule.items() if k != 'domain'}
                        kind_codemods.append(cleaned_rule)
            if kind_codemods:
                matched_codemods[kind] = kind_codemods
            atomic_json(selection, {'schema_version': 1, 'kind': kind, **expected, **{
                key: library.get(key) for key in ('repository', 'revision', 'requested_revision', 'retrieved_at',
                                                'cache_used', 'metadata_transport', 'metadata_diagnostic')},
                'status': library['status'] if library['status'] == 'unavailable' else ('available' if (pages or kind_codemods) else 'no_matching_material'),
                'reason': library.get('reason'), 'pages': pages, 'diagnostics': diagnostics,
                'matching_entries': len(matching), 'bounded_selection': len(matching) > MAX_PAGES,
                'matched_codemod_rules': len(kind_codemods)})
        if matched_codemods:
            atomic_json(directory / 'codemod-rules.json', {'schema_version': 2, 'rules_by_kind': matched_codemods})
        if saved_pages:
            from .graph_rag import ingest_wiki_pages, run_graph_path
            ingest_wiki_pages(run_graph_path(root), saved_pages)
    return references(root)


def _page_for(row, value):
    page = validate_contribution(value)
    if any(page[key] != row[key] for key in ('id', 'kind', 'source', 'target')):
        raise ValueError('Wiki page does not describe the indexed version pair')
    return page


def _format_range_label(kind: str, side_spec: dict[str, str]) -> str:
    if kind == 'java':
        return f"Java {side_spec.get('java', '*')}"
    loader = side_spec.get('loader', '*').capitalize()
    mc = side_spec.get('minecraft', '*')
    lv = side_spec.get('loader_version', '*')
    return f"{loader} MC {mc} ({lv})"


def _slugify_id(raw: str, prefix: str = 'item') -> str:
    slug = re.sub(r'[^a-z0-9._-]+', '-', raw.strip().lower()).strip('.-_')
    if not slug or not slug[0].isalnum():
        slug = f'{prefix}-{slug}' if slug else prefix
    return slug[:120]


def merge_wiki_documents(raw_pages: list[tuple[str, dict]]) -> dict:
    """Computationally deduplicate submissions, infer version ranges, demote conflicting codemods, and group."""
    codemod_groups: dict[tuple[str, str, str, str], dict] = {}
    spo_groups: dict[tuple[str, str, str, str, str], dict] = {}
    spo_replacements_by_subj: dict[tuple[str, str, str], dict[str, list[dict]]] = {}
    non_mechanical_subjects: set[tuple[str, str]] = set()
    conflicts: list[dict] = []

    def _loader_pair(page: dict) -> str:
        if page['kind'] == 'java':
            return 'java->java'
        s_l = str(page['source'].get('loader', 'forge')).lower()
        t_l = str(page['target'].get('loader', 'neoforge')).lower()
        return f'{s_l}->{t_l}'

    def _page_observations(page: dict) -> list[dict]:
        obs = [{'source': dict(page['source']), 'target': dict(page['target'])}]
        for item in page.get('observed_in') or ():
            if isinstance(item, dict) and 'source' in item and 'target' in item:
                pair = {'source': dict(item['source']), 'target': dict(item['target'])}
                if pair not in obs:
                    obs.append(pair)
        return obs

    # First pass: collect semantic triples and detect non-1:1 split/removed subjects
    for folder, page in raw_pages:
        kind = page['kind']
        lpair = _loader_pair(page)
        is_curated = folder in {'platform', 'java'}
        page_obs = _page_observations(page)
        doc_key = f"{folder}:{page['id']}"

        for entry in page.get('entries') or ():
            triples = entry.get('triples') or []
            if triples:
                t0 = triples[0]
                subj_key = t0['subject'].strip().lower()
                pred_key = t0['predicate'].strip().lower()
                obj_key = t0['object'].strip().lower()
                for tr in triples:
                    if tr['predicate'] in {'split_into', 'removed_in'}:
                        s_raw = tr['subject'].strip()
                        non_mechanical_subjects.add((kind, s_raw.lower()))
                        non_mechanical_subjects.add((kind, s_raw.rsplit('.', 1)[-1].split('#', 1)[0].lower()))
                if pred_key == 'replaced_by':
                    rep_bucket = spo_replacements_by_subj.setdefault((kind, lpair, subj_key), {})
                    rep_bucket.setdefault(obj_key, []).append({'doc': doc_key, 'target': dict(page['target'])})
                g_key = (kind, lpair, subj_key, pred_key, obj_key)
            else:
                g_key = (kind, lpair, entry['id'].lower(), 'legacy_v1', entry['summary'][:80].lower())

            bucket = spo_groups.get(g_key)
            if bucket is None:
                bucket = {
                    'kind': kind,
                    'loader_pair': lpair,
                    'entry': json.loads(json.dumps(entry)),
                    'observations': list(page_obs),
                    'docs': {doc_key},
                    'curated': is_curated,
                }
                spo_groups[g_key] = bucket
            else:
                bucket['docs'].add(doc_key)
                bucket['curated'] = bucket['curated'] or is_curated
                for ob in page_obs:
                    if ob not in bucket['observations']:
                        bucket['observations'].append(ob)
                cur_e = bucket['entry']
                # Union error_signatures, triples, and evidence; prefer richer migration/patterns
                existing_sigs = list(cur_e.get('error_signatures') or [])
                for sig in entry.get('error_signatures') or ():
                    if sig not in existing_sigs and len(existing_sigs) < 16:
                        existing_sigs.append(sig)
                if existing_sigs:
                    cur_e['error_signatures'] = existing_sigs
                existing_ev = list(cur_e.get('evidence') or [])
                for ev in entry.get('evidence') or ():
                    if ev not in existing_ev and len(existing_ev) < 16:
                        existing_ev.append(ev)
                cur_e['evidence'] = existing_ev
                if len(str(entry.get('migration', ''))) > len(str(cur_e.get('migration', ''))):
                    cur_e['migration'] = entry['migration']
                for pat_k in ('before_pattern', 'after_pattern'):
                    if entry.get(pat_k) and not cur_e.get(pat_k):
                        cur_e[pat_k] = entry[pat_k]

        # Collect Track-1 codemod rules
        for rule in page.get('codemod_rules') or ():
            c_key = (kind, lpair, rule['kind'], rule['source_value'])
            cb = codemod_groups.get(c_key)
            if cb is None:
                codemod_groups[c_key] = {
                    'kind': kind,
                    'loader_pair': lpair,
                    'rule_kind': rule['kind'],
                    'source_value': rule['source_value'],
                    'targets': {rule['target_value']: {'rule': dict(rule), 'docs': {doc_key}, 'observations': list(page_obs), 'curated': is_curated}},
                }
            else:
                tb = cb['targets'].get(rule['target_value'])
                if tb is None:
                    cb['targets'][rule['target_value']] = {
                        'rule': dict(rule),
                        'docs': {doc_key},
                        'observations': list(page_obs),
                        'curated': is_curated,
                    }
                else:
                    tb['docs'].add(doc_key)
                    tb['curated'] = tb['curated'] or is_curated
                    for ob in page_obs:
                        if ob not in tb['observations']:
                            tb['observations'].append(ob)

    # Record SPO replacement conflicts across overlapping target versions
    for (kind, lpair, subj_key), obj_map in sorted(spo_replacements_by_subj.items()):
        if len(obj_map) > 1:
            conflicts.append({
                'conflict_kind': 'spo_replacement_conflict',
                'domain': kind,
                'loader_pair': lpair,
                'subject': subj_key,
                'competing_objects': sorted(obj_map.keys()),
                'detail': 'Multiple replacement objects submitted for the same subject; requires maintainer review.',
            })

    # Finalize Track-1 codemod rules with conflict & semantic-demotion checks
    compiled_codemods: list[dict] = []
    for (kind, lpair, rkind, src_val), cb in sorted(codemod_groups.items()):
        leaf_low = src_val.rsplit('.', 1)[-1].lower()
        if (kind, src_val.lower()) in non_mechanical_subjects or (rkind == 'java_import' and (kind, leaf_low) in non_mechanical_subjects):
            conflicts.append({
                'conflict_kind': 'codemod_semantic_demotion',
                'domain': kind,
                'loader_pair': lpair,
                'rule_kind': rkind,
                'source_value': src_val,
                'competing_targets': sorted(cb['targets'].keys()),
                'detail': 'Demoted from automatic pre-agent codemod because SPO graph marks this symbol as split_into/removed_in.',
            })
            continue
        if len(cb['targets']) > 1:
            conflicts.append({
                'conflict_kind': 'codemod_target_conflict',
                'domain': kind,
                'loader_pair': lpair,
                'rule_kind': rkind,
                'source_value': src_val,
                'competing_targets': sorted(cb['targets'].keys()),
                'detail': 'Multiple competing 1:1 target values submitted; excluded from automatic codemod.',
            })
            continue
        only_target, info = next(iter(cb['targets'].items()))
        obs = info['observations']
        corr = max(len(info['docs']), int(info['rule'].get('corroborations') or 1))
        conf = 'curated' if info['curated'] else ('corroborated' if corr >= 2 else 'provisional')
        applies = (
            validate_applies_to(kind, info['rule']['applies_to'])
            if info['rule'].get('applies_to') is not None and len(obs) == 1
            else infer_applies_to_from_observations(kind, obs)
        )
        rule_out = dict(info['rule'])
        rule_out['id'] = _slugify_id(f"{rkind}-{src_val.rsplit('.', 1)[-1]}-{len(compiled_codemods) + 1}", 'cm')
        rule_out['target_value'] = only_target
        rule_out['applies_to'] = applies
        rule_out['corroborations'] = corr
        rule_out['confidence'] = conf
        compiled_codemods.append({'domain': kind, **rule_out, 'observed_in': obs})

    # Finalize Track-2 SPO entries and group compiled pages by (kind, range_signature)
    compiled_entries_by_group: dict[tuple[str, str], dict] = {}
    used_entry_ids: set[str] = set()
    for _g_key, bucket in sorted(spo_groups.items(), key=lambda kv: kv[0]):
        kind = bucket['kind']
        obs = bucket['observations']
        entry = bucket['entry']
        corr = max(len(bucket['docs']), int(entry.get('corroborations') or 1))
        conf = 'curated' if bucket['curated'] else ('corroborated' if corr >= 2 else 'provisional')
        applies = (
            validate_applies_to(kind, entry['applies_to'])
            if entry.get('applies_to') is not None and len(obs) == 1
            else infer_applies_to_from_observations(kind, obs)
        )
        base_eid = _slugify_id(entry['id'], 'entry')
        eid = base_eid
        seq = 2
        while eid in used_entry_ids:
            eid = f'{base_eid[:110]}-{seq}'
            seq += 1
        used_entry_ids.add(eid)
        entry['id'] = eid
        entry['applies_to'] = applies
        entry['corroborations'] = corr
        entry['confidence'] = conf
        range_sig = json.dumps(applies, sort_keys=True)
        grp = compiled_entries_by_group.get((kind, range_sig))
        if grp is None:
            compiled_entries_by_group[(kind, range_sig)] = {
                'kind': kind,
                'applies_to': applies,
                'observations': list(obs),
                'entries': [entry],
                'codemod_rules': [],
            }
        else:
            grp['entries'].append(entry)
            for ob in obs:
                if ob not in grp['observations']:
                    grp['observations'].append(ob)

    for cm in compiled_codemods:
        kind = cm['domain']
        applies = cm['applies_to']
        range_sig = json.dumps(applies, sort_keys=True)
        cm_for_page = {k: v for k, v in cm.items() if k not in {'domain', 'observed_in'}}
        grp = compiled_entries_by_group.get((kind, range_sig))
        if grp is None:
            compiled_entries_by_group[(kind, range_sig)] = {
                'kind': kind,
                'applies_to': applies,
                'observations': list(cm.get('observed_in') or []),
                'entries': [],
                'codemod_rules': [cm_for_page],
            }
        else:
            grp['codemod_rules'].append(cm_for_page)
            for ob in cm.get('observed_in') or ():
                if ob not in grp['observations']:
                    grp['observations'].append(ob)

    compiled_pages: list[dict] = []
    for idx, ((kind, _sig), grp) in enumerate(sorted(compiled_entries_by_group.items()), 1):
        rep_obs = grp['observations'][0]
        src_lbl = _slugify_id(
            rep_obs['source'].get('java') if kind == 'java' else f"{rep_obs['source']['loader']}-{rep_obs['source']['minecraft']}"
        )
        dst_lbl = _slugify_id(
            rep_obs['target'].get('java') if kind == 'java' else f"{rep_obs['target']['loader']}-{rep_obs['target']['minecraft']}"
        )
        pid = _slugify_id(f'compiled-{kind}-{src_lbl}-to-{dst_lbl}-{idx}', 'compiled')
        page_doc = {
            'schema_version': 2,
            'id': pid,
            'kind': kind,
            'source': rep_obs['source'],
            'target': rep_obs['target'],
            'applies_to': grp['applies_to'],
            'codemod_rules': grp['codemod_rules'],
            'entries': grp['entries'],
        }
        if len(grp['observations']) > 1:
            page_doc['observed_in'] = grp['observations']
        compiled_pages.append(validate_contribution(page_doc))

    return {
        'compiled_pages': compiled_pages,
        'codemod_rules': [
            {k: v for k, v in cm.items() if k != 'observed_in'}
            for cm in compiled_codemods
        ],
        'conflicts': conflicts,
    }


def render_wiki_overview_markdown(merged: dict, *, revision: str = 'main') -> str:
    """Render a human-scannable Markdown matrix grouped by Source Range -> Target Range."""
    pages = merged.get('compiled_pages') or []
    conflicts = merged.get('conflicts') or []
    total_cm = sum(len(p.get('codemod_rules') or ()) for p in pages)
    total_spo = sum(len(p.get('entries') or ()) for p in pages)

    lines = [
        f'# ModPort Migration Wiki Overview (`{revision}`)',
        '',
        f'- **版本区间分组 (Version Ranges)**: {len(pages)}',
        f'- **前置自动机械替换 (`codemod_rules`, 0 Token)**: {total_cm}',
        f'- **主-谓-宾（S-P-O）API 变迁与踩坑图谱**: {total_spo}',
        f'- **待审冲突 / 自动降级项 (`conflicts`)**: {len(conflicts)}',
        '',
        '## 版本范围总览 (Version Range Index)',
        '',
        '| 类型 | 源版本范围 (Source Range) | 目标版本范围 (Target Range) | 自动机械替换 | 主谓宾踩坑图谱 |',
        '| --- | --- | --- | ---: | ---: |',
    ]
    for page in pages:
        kind = page['kind']
        applies = page.get('applies_to') or {'source': page['source'], 'target': page['target']}
        src_txt = _format_range_label(kind, applies['source'])
        dst_txt = _format_range_label(kind, applies['target'])
        lines.append(
            f"| `{kind}` | {src_txt} | {dst_txt} | {len(page.get('codemod_rules') or ())} | {len(page.get('entries') or ())} |"
        )

    for page in pages:
        kind = page['kind']
        applies = page.get('applies_to') or {'source': page['source'], 'target': page['target']}
        src_txt = _format_range_label(kind, applies['source'])
        dst_txt = _format_range_label(kind, applies['target'])
        lines.extend(['', f'## {src_txt} → {dst_txt}', ''])
        cm_list = page.get('codemod_rules') or []
        if cm_list:
            lines.extend([
                '### 1. 前置程序自动替换 (`codemod_rules` · 不占 Agent Token)',
                '',
                '| 规则类型 | 旧符号 / 路径 | 新符号 / 路径 | 印证频次 | 状态 |',
                '| --- | --- | --- | ---: | --- |',
            ])
            for cm in cm_list:
                s_val = str(cm['source_value']).replace('|', '\\|')
                t_val = str(cm['target_value']).replace('|', '\\|')
                corr = int(cm.get('corroborations') or 1)
                conf = cm.get('confidence', 'provisional')
                lines.append(f"| `{cm['kind']}` | `{s_val}` | `{t_val}` | {corr} | `{conf}` |")
            lines.append('')

        ent_list = page.get('entries') or []
        if ent_list:
            lines.extend([
                '### 2. 主-谓-宾（S-P-O）API 变迁与运行时踩坑图谱',
                '',
                '| 分类 | 主语 (Subject) | 谓语 (Predicate) | 宾语 (Object) | 核心迁移要点 | 印证 |',
                '| --- | --- | --- | --- | --- | ---: |',
            ])
            for ent in sorted(ent_list, key=lambda e: (str(e.get('category', '')), str(e.get('id', '')))):
                cat = str(ent.get('category', 'general')).replace('|', '\\|')
                trs = ent.get('triples') or [{'subject': ent['id'], 'predicate': 'migrates', 'object': ent['summary'][:60]}]
                t0 = trs[0]
                subj = str(t0['subject']).replace('|', '\\|')
                pred = str(t0['predicate']).replace('|', '\\|')
                obj = str(t0['object']).replace('|', '\\|')
                mig = str(ent.get('summary') or ent.get('migration') or '').replace('\n', ' ').replace('|', '\\|')[:140]
                corr = int(ent.get('corroborations') or 1)
                lines.append(f'| `{cat}` | `{subj}` | `{pred}` | `{obj}` | {mig} | {corr} |')
            lines.append('')

    if conflicts:
        lines.extend([
            '## 待审冲突与自动降级项 (Conflicts & Semantic Demotions)',
            '',
            '| 类型 | 域 | 符号 / 主语 | 竞争目标 | 说明 |',
            '| --- | --- | --- | --- | --- |',
        ])
        for cf in conflicts:
            sym = str(cf.get('source_value') or cf.get('subject') or '').replace('|', '\\|')
            comp = ', '.join(f"`{x}`" for x in (cf.get('competing_targets') or cf.get('competing_objects') or ()))
            lines.append(
                f"| `{cf['conflict_kind']}` | `{cf.get('domain', '')}` | `{sym}` | {comp} | {cf.get('detail', '')} |"
            )
        lines.append('')

    return '\n'.join(lines)


def build_pack(
    library,
    output,
    *,
    revision,
    index_output=None,
    overview_output=None,
    codemod_output=None,
    conflicts_output=None,
    merge_submissions=False,
):
    """Build an explicit local release asset and optional merged overview/codemod artifacts."""
    from zipfile import ZipFile, ZIP_DEFLATED
    from .wiki_contributions import _portable

    library = _contained(library)
    output = _contained(output)
    state = {'schema_version': 1, 'repository': REPOSITORY_URL,
             'requested_revision': _revision(revision), 'revision': _revision(revision),
             'retrieved_at': datetime.now(timezone.utc).isoformat()}

    discovered_raw: list[tuple[str, dict]] = []
    has_inbox_or_v2 = False
    rows, documents, size = [], {}, 0
    for folder in ('inbox', 'contributions', 'platform', 'java'):
        folder_dir = library / folder
        if not folder_dir.is_dir():
            continue
        for path in sorted(folder_dir.rglob('*.json')):
            path = _contained(path)
            raw = path.read_bytes()
            if len(raw) > MAX_DOCUMENT:
                raise ValueError('Wiki document exceeds the read limit')
            page = validate_contribution(_loads(raw))
            _portable(page)
            discovered_raw.append((folder, page))
            if folder == 'inbox' or page.get('schema_version') == 2:
                has_inbox_or_v2 = True
            if not merge_submissions and folder in {'contributions', 'platform', 'java'}:
                relative = _path(path.relative_to(library).as_posix())
                row_item = {key: page[key] for key in ('id', 'kind', 'source', 'target')} | {'path': relative}
                if page.get('applies_to') is not None:
                    row_item['applies_to'] = page['applies_to']
                rows.append(row_item)
                documents[relative] = json.dumps(page, ensure_ascii=False).encode('utf-8')
                size += len(documents[relative])
                if size > MAX_PACK_BYTES:
                    raise ValueError('Research pack exceeds its size limit')

    merged = merge_wiki_documents(discovered_raw)
    use_compiled = bool(merge_submissions or (library / 'inbox').is_dir())
    if use_compiled:
        rows, documents, size = [], {}, 0
        for cpage in merged['compiled_pages']:
            _portable(cpage)
            relative = _path(f"compiled/{cpage['kind']}/{cpage['id']}.json")
            row_item = {key: cpage[key] for key in ('id', 'kind', 'source', 'target')} | {'path': relative}
            if cpage.get('applies_to') is not None:
                row_item['applies_to'] = cpage['applies_to']
            rows.append(row_item)
            documents[relative] = json.dumps(cpage, ensure_ascii=False).encode('utf-8')
            size += len(documents[relative])
            if size > MAX_PACK_BYTES:
                raise ValueError('Research pack exceeds its size limit')

    idx_schema = 2 if (use_compiled or has_inbox_or_v2 or merged['codemod_rules']) else 1
    idx_payload = {'schema_version': idx_schema, 'entries': rows}
    if merged['codemod_rules']:
        idx_payload['codemod_rules_path'] = 'codemod-rules.json'
    index = _catalogue(idx_payload)
    if len(json.dumps(index).encode('utf-8')) > MAX_DOCUMENT:
        raise ValueError('Research index exceeds the read limit')

    codemod_doc = {'schema_version': 2, 'revision': _revision(revision), 'rules': merged['codemod_rules']}
    conflicts_doc = {'schema_version': 2, 'revision': _revision(revision), 'conflicts': merged['conflicts']}
    overview_md = render_wiki_overview_markdown(merged, revision=_revision(revision))

    state['status'] = 'available' if rows else 'empty'
    output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation preserves an existing release artifact on mistakes.
    with ZipFile(output, 'x', compression=ZIP_DEFLATED) as archive:
        archive.writestr('index.json', json.dumps(index, ensure_ascii=False))
        archive.writestr('repository.json', json.dumps(state, ensure_ascii=False))
        if merged['codemod_rules'] or use_compiled:
            archive.writestr('codemod-rules.json', json.dumps(codemod_doc, ensure_ascii=False, indent=2))
            archive.writestr('OVERVIEW.md', overview_md)
        for path, raw in documents.items():
            archive.writestr(path, raw)
    if index_output is not None:
        index_path = _contained(index_output)
        index_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(index_path, index)
    if codemod_output is not None:
        cm_path = _contained(codemod_output)
        cm_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(cm_path, codemod_doc)
    if conflicts_output is not None:
        cf_path = _contained(conflicts_output)
        cf_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(cf_path, conflicts_doc)
    if overview_output is not None:
        ov_path = _contained(overview_output)
        ov_path.parent.mkdir(parents=True, exist_ok=True)
        ov_path.write_text(overview_md + '\n', encoding='utf-8')
    return {
        **state,
        'path': str(output),
        'entries': len(rows),
        'codemod_rules': len(merged['codemod_rules']),
        'conflicts': len(merged['conflicts']),
    }


def import_pack(pack, *, cache_root=None):
    """Install only declared research files; never extract arbitrary archive contents."""
    import tempfile
    from zipfile import ZipFile
    cache = _contained(cache_root or data_root() / 'wiki-cache')
    cache.mkdir(parents=True, exist_ok=True)
    with workspace_lock(cache, timeout_seconds=3), ZipFile(_contained(pack)) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or sum(info.file_size for info in archive.infolist()) > MAX_PACK_BYTES:
            raise ValueError('Research pack contains duplicate files or exceeds its size limit')
        def read(name):
            info = archive.getinfo(name)
            if info.file_size > MAX_DOCUMENT:
                raise ValueError('Wiki document exceeds the read limit')
            return _loads(archive.read(name))
        index = _catalogue(read('index.json'))
        state = read('repository.json')
        if (not isinstance(state, dict) or state.get('repository') != REPOSITORY_URL
                or type(state.get('schema_version')) is not int or state['schema_version'] != 1):
            raise ValueError('Research pack repository is invalid')
        _revision(state.get('requested_revision'))
        _revision(state.get('revision'))
        identifier = uuid.uuid4().hex
        state = {key: state.get(key) for key in ('schema_version', 'repository', 'revision', 'requested_revision', 'retrieved_at')}
        state['status'] = 'available' if index['entries'] else 'empty'
        required_files = {'index.json', 'repository.json'} | {row['path'] for row in index['entries']}
        optional_files = {'codemod-rules.json', 'OVERVIEW.md', 'conflicts.json'}
        if not (required_files <= set(names)) or (set(names) - required_files - optional_files):
            raise ValueError('Research pack contains undeclared files')
        with tempfile.TemporaryDirectory(prefix='import-', dir=cache) as temporary:
            staging = Path(temporary)
            atomic_json(staging / 'index.json', index)
            atomic_json(staging / 'repository.json', state)
            if 'codemod-rules.json' in names:
                cm_doc = read('codemod-rules.json')
                if not isinstance(cm_doc, dict) or not isinstance(cm_doc.get('rules'), list):
                    raise ValueError('Research pack codemod-rules.json is invalid')
                for r_item in cm_doc['rules']:
                    if not isinstance(r_item, dict):
                        raise ValueError('Invalid codemod rule in research pack')
                    dom = r_item.get('domain', 'platform')
                    if dom not in {'platform', 'java'}:
                        raise ValueError('Invalid codemod rule domain in research pack')
                    project_codemod_rules([{k: v for k, v in r_item.items() if k != 'domain'}], kind_domain=dom)
                atomic_json(staging / 'codemod-rules.json', cm_doc)
            pages_for_graph = []
            for row in index['entries']:
                target = _contained(staging / row['path'])
                target.parent.mkdir(parents=True, exist_ok=True)
                page = _page_for(row, read(row['path']))
                pages_for_graph.append(page)
                atomic_json(target, page)
            if pages_for_graph:
                from .graph_rag import ingest_wiki_pages, wiki_graph_path
                ingest_wiki_pages(wiki_graph_path(staging), pages_for_graph)
            destination = _contained(cache / identifier)
            if not destination.exists():
                shutil.copytree(staging, destination)
            atomic_json(cache / 'current.json', {'path': identifier, **state})
    return state


def load_run_wiki_codemod_rules(root, kind='platform'):
    """Load validated Track-1 Wiki codemod rules saved under ``artifacts/wiki/codemod-rules.json``."""
    cm_path = Path(root) / 'artifacts' / 'wiki' / 'codemod-rules.json'
    if not cm_path.is_file() or cm_path.is_symlink():
        return []
    try:
        doc = _read(cm_path)
        raw_list = (doc.get('rules_by_kind') or {}).get(kind) if isinstance(doc, dict) else None
        if not isinstance(raw_list, list):
            return []
        return project_codemod_rules(raw_list, kind_domain=kind)
    except (OSError, ValueError, TypeError):
        return []


def references(root):
    root = Path(root)
    result = {}
    for kind in ('platform', 'java'):
        path = root / 'artifacts' / 'wiki' / (kind + '.json')
        if path.is_file() and not path.is_symlink():
            result['wiki:' + kind] = {'path': path.relative_to(root).as_posix()}
            for page in _read(path).get('pages', []):
                result['wiki:page:' + page['id']] = {'path': page['path']}
    return result


def identities_for(command):
    root = Path(command.run_dir)
    request = dict(command.payload.get('request', command.payload) or {})
    for path, key in ((root / 'run.json', 'request'),):
        if path.is_file():
            request = {**_read(path).get(key, {}), **request}
    preparation = _read(root / 'artifacts' / 'preparation.json') if (root / 'artifacts' / 'preparation.json').is_file() else {}
    manifest = _read(root / 'artifacts' / 'locked-manifest.json') if (root / 'artifacts' / 'locked-manifest.json').is_file() else {}
    def source(key):
        provided, resolved = request.get('source_' + key), preparation.get('source_' + key)
        if provided and resolved and str(provided) != str(resolved):
            return None
        return request.get('source_' + key) or preparation.get('source_' + key)
    def target(key, locked_key):
        provided, resolved = request.get('target_' + key), manifest.get(locked_key)
        if provided and resolved and str(provided) != str(resolved):
            return None
        return provided or resolved
    identities = {}
    locked_loader = 'neoforge_version' if request.get('target_loader', 'neoforge') == 'neoforge' else 'loader_version'
    if source('minecraft') and source('loader_version') and target('minecraft', 'minecraft_version') and target('loader_version', locked_loader):
        identities['platform'] = {'source': {'minecraft': str(source('minecraft')),
            'loader': request.get('source_loader') or 'forge', 'loader_version': str(source('loader_version'))},
            'target': {'minecraft': str(target('minecraft', 'minecraft_version')), 'loader': request.get('target_loader') or 'neoforge',
                       'loader_version': str(target('loader_version', locked_loader))}}
    if source('java') and target('java', 'java_version'):
        identities['java'] = {'source': {'java': str(source('java'))},
                              'target': {'java': str(target('java', 'java_version'))}}
    return identities, request


def finding_path(command):
    prefix = '.modport/wiki-contributions'
    identifier = command.command_id
    if not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', identifier):
        raise ValueError('Contribution execution identifier is invalid')
    return prefix + '/' + quote(identifier, safe='') + '.json'


def export_findings(command, *, workspace=None, entries=None, store_root=None):
    """Export findings without making contribution publication part of Run success."""
    from .wiki_contributions import ContributionStore
    try:
        identities, _ = identities_for(command)
        supplied = entries
        if supplied is None and workspace is not None:
            path = Path(workspace) / finding_path(command)
            if not path.is_file():
                return [], []
            supplied = _read(path)
        if not isinstance(supplied, dict) or set(supplied) - {'platform', 'java'}:
            raise ValueError('Wiki findings must be a platform/java mapping')
        store = ContributionStore(store_root or data_root())
        drafts, diagnostics = [], []
        for kind, rows in supplied.items():
            if not rows:
                continue
            if kind not in identities:
                diagnostics.append(kind + ': exact versions unavailable; draft not exported')
                continue
            try:
                draft = store.create(kind, **identities[kind], entries=rows,
                    origin={'run_id': command.run_id, 'command_id': command.command_id, 'kind': kind})
                drafts.append({'id': draft['id'], 'title': draft['title'], 'status': draft['status']})
            except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
                diagnostics.append(kind + ': ' + str(error))
        return drafts, diagnostics
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        return [], [str(error)]


def export_run_findings(root, *, store_root=None):
    """Recover pending local exports on explicit desktop/CLI request."""
    from types import SimpleNamespace
    root = _contained(root)
    header = _read(root / 'run.json')
    drafts, diagnostics = [], []
    locations = [(root / 'baseline', 'architect', '.modport/wiki-contributions')]
    locations.extend((root / 'workspaces' / 'skills' / kind, 'skill_diff', '.modport/wiki-contributions')
                     for kind in ('platform', 'java'))
    for workspace, stage, relative in locations:
        directory = workspace / relative
        if not directory.is_dir() or directory.is_symlink():
            continue
        for path in sorted(directory.glob('*.json')):
            command = SimpleNamespace(run_dir=str(root), run_id=header['run_id'], stage_id=stage,
                command_id=unquote(path.stem), payload={'request': header['request']})
            found, issues = export_findings(command, workspace=workspace, store_root=store_root)
            drafts.extend(found)
            diagnostics.extend(issues)
    return {'drafts': drafts, 'diagnostics': diagnostics}


def harvest_worker_inbox(
    library,
    *,
    worker_url=None,
    token_env='MODPORT_WIKI_HARVEST_TOKEN',
    ack=False,
    transport=None,
):
    """Pull pending pure-JSON contributions from the Cloudflare Worker inbox into ``library/inbox/``."""
    from .wiki_contributions import DEFAULT_WIKI_WORKER_URL, _portable, _redact, _validate_worker_url

    library_root = _contained(library)
    library_root.mkdir(parents=True, exist_ok=True)
    eff_url = _validate_worker_url(worker_url or os.environ.get('MODPORT_WIKI_WORKER_URL') or DEFAULT_WIKI_WORKER_URL)
    if not isinstance(token_env, str) or not re.fullmatch(r'[A-Z_][A-Z0-9_]{1,63}', token_env):
        raise ValueError('token_env must be a valid uppercase environment variable name')
    harvest_token = os.environ.get(token_env, '').strip()
    if not harvest_token:
        raise ValueError(f'Missing Worker harvest token in environment variable {token_env}')

    headers = {
        'User-Agent': 'ModPort-Wiki-Harvest/2.0',
        'Authorization': f'Bearer {harvest_token}',
        'Accept': 'application/json',
    }
    deadline = time.monotonic() + 30.0
    with open_bounded_stream(
        eff_url + '/v1/inbox',
        method='GET',
        headers=headers,
        timeout=20.0,
        deadline=deadline,
        max_redirects=0,
        raise_for_status=False,
        transport=transport,
    ) as stream:
        raw_body = stream.read(MAX_PACK_BYTES)
        if stream.status != 200:
            raise OSError(_redact(f'Worker inbox harvest failed (HTTP {stream.status}): {raw_body.decode("utf-8", errors="replace")[:300]}'))
        payload = _loads(raw_body.decode('utf-8'))

    items = payload.get('items') if isinstance(payload, dict) and isinstance(payload.get('items'), list) else []
    saved_paths: list[str] = []
    ack_keys: list[str] = []
    rejected: list[dict[str, str]] = []

    for row in items:
        if not isinstance(row, dict):
            continue
        kv_key = str(row.get('key') or '').strip()
        content = row.get('content')
        try:
            validated = validate_contribution(content)
            _portable(validated)
            rel_name = f"inbox/{validated['kind']}/{validated['id']}.json"
            dest = _contained(library_root / rel_name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(dest, validated)
            saved_paths.append(rel_name)
            if kv_key.startswith('inbox:'):
                ack_keys.append(kv_key)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            rejected.append({'key': kv_key[:120], 'reason': str(exc)[:240]})
            if kv_key.startswith('inbox:'):
                ack_keys.append(kv_key)

    acked = 0
    if ack and ack_keys:
        ack_bytes = json.dumps({'keys': ack_keys}).encode('utf-8')
        with open_bounded_stream(
            eff_url + '/v1/inbox/ack',
            method='POST',
            headers={**headers, 'Content-Type': 'application/json; charset=utf-8'},
            content=ack_bytes,
            timeout=15.0,
            deadline=time.monotonic() + 15.0,
            max_redirects=0,
            raise_for_status=False,
            transport=transport,
        ) as ack_stream:
            ack_raw = ack_stream.read(65536)
            if ack_stream.status == 200 and ack_raw:
                ack_doc = _loads(ack_raw.decode('utf-8'))
                if isinstance(ack_doc, dict):
                    acked = int(ack_doc.get('deleted') or 0)

    return {
        'worker_url': eff_url,
        'fetched': len(items),
        'saved': len(saved_paths),
        'saved_paths': saved_paths,
        'rejected': rejected,
        'acked': acked,
    }
