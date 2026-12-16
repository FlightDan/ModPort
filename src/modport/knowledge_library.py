"""Version-pair and version-range knowledge projections; never stores project execution state."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import PurePosixPath
import re
from typing import Any
from urllib.parse import urlparse

ENTRY_FIELDS = {
    'id', 'category', 'summary', 'applicability', 'migration', 'compat',
    'verification', 'evidence',
}
OPTIONAL_ENTRY_FIELDS = {'triples', 'error_signatures', 'before_pattern', 'after_pattern'}
V2_REQUIRED_ENTRY_FIELDS = {'id', 'category', 'summary', 'migration', 'triples'}
V2_ALLOWED_ENTRY_FIELDS = (
    ENTRY_FIELDS
    | OPTIONAL_ENTRY_FIELDS
    | {'applies_to', 'observed_in', 'corroborations', 'confidence'}
)

CONTROLLED_PREDICATES = frozenset({
    'replaced_by',
    'removed_in',
    'signature_changed_to',
    'requires_registration',
    'moved_to_package',
    'split_into',
    'pitfall_when',
    'bus_changed_to',
    'serialized_via',
})
PREDICATE_ALIASES: dict[str, str] = {
    'replaced_with': 'replaced_by',
    'renamed_to': 'replaced_by',
    'replaces': 'replaced_by',
    'removed': 'removed_in',
    'deleted_in': 'removed_in',
    'signature_changed': 'signature_changed_to',
    'requires': 'requires_registration',
    'registered_via': 'requires_registration',
    'moved_to': 'moved_to_package',
    'package_moved_to': 'moved_to_package',
    'splits_into': 'split_into',
    'pitfall': 'pitfall_when',
    'fails_when': 'pitfall_when',
    'crashes_when': 'pitfall_when',
    'bus_changed': 'bus_changed_to',
    'uses_codec': 'serialized_via',
}

CODEMOD_RULE_KINDS = frozenset({'java_import', 'json_field', 'path_rename'})
CODEMOD_RULE_ALLOWED_FIELDS = {
    'id', 'kind', 'source_value', 'target_value', 'object_path', 'files', 'notes',
    'applies_to', 'observed_in', 'corroborations', 'confidence',
}

MAX_TRIPLES_PER_ENTRY = 64
MAX_TRIPLE_TEXT_LEN = 256
MAX_ERROR_SIGNATURES = 16
MAX_ERROR_SIG_LEN = 240
MAX_PATTERN_LEN = 1600
MAX_CODEMOD_RULES = 512

_JAVA_QUALIFIED_CLASS_RE = re.compile(
    r'^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$'
)
_COMPARATOR_TOKEN_RE = re.compile(r'^(>=|<=|>|<|==|=)?([0-9A-Za-z.*+_-]+)$')
_ENTRY_ID_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,127}$')


def normalize_predicate(raw: Any, *, strict_controlled: bool = False) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('invalid knowledge triple predicate')
    cleaned = raw.strip()
    lowered = re.sub(r'[\s-]+', '_', cleaned.lower())
    mapped = PREDICATE_ALIASES.get(lowered, lowered)
    if mapped in CONTROLLED_PREDICATES:
        return mapped
    if strict_controlled:
        allowed = ', '.join(sorted(CONTROLLED_PREDICATES))
        raise ValueError(f'knowledge triple predicate {cleaned!r} must be one of: {allowed}')
    if len(cleaned) > MAX_TRIPLE_TEXT_LEN:
        raise ValueError('invalid knowledge triple predicate')
    return cleaned


def _validate_triples(triples: Any, *, strict_controlled: bool = False) -> list[dict[str, str]]:
    if not isinstance(triples, list) or not 1 <= len(triples) <= MAX_TRIPLES_PER_ENTRY:
        raise ValueError('knowledge entry triples must be a bounded nonempty list')
    cleaned: list[dict[str, str]] = []
    for item in triples:
        if not isinstance(item, dict) or set(item) != {'subject', 'predicate', 'object'}:
            raise ValueError('knowledge triple requires subject/predicate/object only')
        subj = item.get('subject')
        obj = item.get('object')
        if not isinstance(subj, str) or not subj.strip() or len(subj.strip()) > MAX_TRIPLE_TEXT_LEN:
            raise ValueError('invalid knowledge triple subject')
        if not isinstance(obj, str) or not obj.strip() or len(obj.strip()) > MAX_TRIPLE_TEXT_LEN:
            raise ValueError('invalid knowledge triple object')
        pred = normalize_predicate(item.get('predicate'), strict_controlled=strict_controlled)
        cleaned.append({
            'subject': subj.strip(),
            'predicate': pred,
            'object': obj.strip(),
        })
    return cleaned


def _validate_evidence_list(evidence: Any, *, allow_empty: bool = False) -> list[dict[str, str]]:
    if evidence is None and allow_empty:
        return []
    if not isinstance(evidence, list) or (not evidence and not allow_empty):
        raise ValueError('knowledge entry requires sources')
    cleaned: list[dict[str, str]] = []
    for source in evidence:
        if not isinstance(source, dict) or set(source) != {'source', 'locator', 'supports'}:
            raise ValueError('knowledge source requires source/locator/supports only')
        if not all(isinstance(value, str) and value.strip() for value in source.values()):
            raise ValueError('invalid knowledge source')
        url = urlparse(source['source'])
        if url.scheme not in {'https', 'http'} or not url.netloc:
            raise ValueError('knowledge source must be portable HTTP(S) URL')
        cleaned.append({
            'source': source['source'].strip(),
            'locator': source['locator'].strip(),
            'supports': source['supports'].strip(),
        })
    return cleaned


def _validate_error_signatures(raw: Any) -> list[str]:
    if not isinstance(raw, list) or len(raw) > MAX_ERROR_SIGNATURES:
        raise ValueError('error_signatures must be a bounded list of strings')
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > MAX_ERROR_SIG_LEN:
            raise ValueError('invalid error_signature entry')
        text = item.strip()
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


def parse_version_tuple(raw: str) -> tuple[tuple[int, int | str], ...]:
    """Parse a version string into comparable typed segments without lexical 20 > 215 pitfalls."""
    text = str(raw or '').strip()
    if not text:
        return ()
    parts = re.split(r'[._+-]+', text)
    out: list[tuple[int, int | str]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            out.append((0, int(part)))
        else:
            lead = re.match(r'^(\d+)([A-Za-z].*)$', part)
            if lead:
                out.append((0, int(lead.group(1))))
                out.append((1, lead.group(2).lower()))
            else:
                out.append((1, part.lower()))
    return tuple(out)


def compare_versions(left: str, right: str) -> int:
    lt = parse_version_tuple(left)
    rt = parse_version_tuple(right)
    max_len = max(len(lt), len(rt))
    for idx in range(max_len):
        lv = lt[idx] if idx < len(lt) else (0, 0)
        rv = rt[idx] if idx < len(rt) else (0, 0)
        if lv == rv:
            continue
        if lv[0] != rv[0]:
            # Numeric segment outranks pre-release qualifier segment at the same position.
            return 1 if lv[0] < rv[0] else -1
        return -1 if lv[1] < rv[1] else 1
    return 0


def validate_version_spec(field: str, spec: Any) -> str:
    if not isinstance(spec, str) or not spec.strip() or len(spec.strip()) > 128:
        raise ValueError(f'Invalid version range selector for {field}')
    cleaned = ' '.join(spec.replace(',', ' ').split())
    if cleaned == '*':
        return '*'
    if field == 'loader':
        if not re.fullmatch(r'[a-z][a-z0-9_-]{1,31}', cleaned.lower()):
            raise ValueError('Loader selector must be an exact loader name')
        return cleaned.lower()
    tokens = cleaned.split(' ')
    if len(tokens) > 4:
        raise ValueError(f'Too many version range comparators for {field}')
    normalized: list[str] = []
    for tok in tokens:
        m = _COMPARATOR_TOKEN_RE.fullmatch(tok)
        if not m:
            raise ValueError(f'Invalid version range token {tok!r} for {field}')
        op = m.group(1) or ''
        ver = m.group(2)
        if ver.lower() in {'latest', 'current', 'recommended', 'unknown'}:
            raise ValueError(f'Version range selector cannot guess {ver!r}')
        if '*' in ver:
            if op not in {'', '==', '='} or not re.fullmatch(r'[0-9A-Za-z._+-]+\.\*', ver):
                raise ValueError(f'Wildcard version selector {tok!r} must be a suffix prefix.*')
            normalized.append(ver)
        else:
            if not parse_version_tuple(ver):
                raise ValueError(f'Unparseable version {ver!r} for {field}')
            eff_op = '==' if op == '=' else op
            normalized.append(f'{eff_op}{ver}')
    return ' '.join(normalized)


def version_spec_matches(spec: str, actual: str) -> bool:
    cleaned = str(spec or '').strip()
    act = str(actual or '').strip()
    if not cleaned or not act:
        return False
    if cleaned == '*':
        return True
    tokens = cleaned.replace(',', ' ').split()
    for tok in tokens:
        m = _COMPARATOR_TOKEN_RE.fullmatch(tok)
        if not m:
            return False
        op = m.group(1) or '=='
        ver = m.group(2)
        if ver == '*':
            continue
        if ver.endswith('.*'):
            prefix = parse_version_tuple(ver[:-2])
            act_tuple = parse_version_tuple(act)
            if len(act_tuple) < len(prefix) or act_tuple[:len(prefix)] != prefix:
                return False
            continue
        cmp_val = compare_versions(act, ver)
        if op in {'==', '='} and cmp_val != 0:
            return False
        elif op == '>=' and cmp_val < 0:
            return False
        elif op == '<=' and cmp_val > 0:
            return False
        elif op == '>' and cmp_val <= 0:
            return False
        elif op == '<' and cmp_val >= 0:
            return False
    return True


def validate_applies_to(kind: str, applies_to: Any) -> dict[str, dict[str, str]]:
    keys = {'minecraft', 'loader', 'loader_version'} if kind == 'platform' else {'java'}
    if not isinstance(applies_to, Mapping) or set(applies_to) != {'source', 'target'}:
        raise ValueError('applies_to requires source and target mappings')
    out: dict[str, dict[str, str]] = {}
    for side in ('source', 'target'):
        raw_side = applies_to.get(side)
        if not isinstance(raw_side, Mapping) or set(raw_side) != keys:
            raise ValueError(f'applies_to.{side} requires keys {sorted(keys)}')
        out[side] = {k: validate_version_spec(k, raw_side[k]) for k in sorted(keys)}
    return out


def _default_loader_line_spec(loader: str, loader_version: str) -> str:
    parts = [p for p in re.split(r'[._+-]+', loader_version.strip()) if p]
    low = loader.strip().lower()
    if low == 'forge' and len(parts) >= 2 and parts[0].isdigit():
        return f'{parts[0]}.*'
    if low == 'neoforge' and len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
        return f'{parts[0]}.{parts[1]}.*'
    if low in {'fabric', 'quilt'} and len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return f'>={parts[0]}.{parts[1]}.0'
    return loader_version.strip()


def infer_applies_to_from_observations(
    kind: str,
    observations: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, str]]:
    """Compute a safe, non-overbroad version range from 1..N exact observed (source, target) pairs."""
    if not observations:
        raise ValueError('observations must be non-empty to infer applies_to')
    if kind == 'java':
        src_vals = sorted({str(o['source']['java']) for o in observations}, key=parse_version_tuple)
        dst_vals = sorted({str(o['target']['java']) for o in observations}, key=parse_version_tuple)
        src_spec = src_vals[0] if len(src_vals) == 1 else f'>={src_vals[0]} <={src_vals[-1]}'
        dst_spec = dst_vals[0] if len(dst_vals) == 1 else f'>={dst_vals[0]} <={dst_vals[-1]}'
        return {'source': {'java': src_spec}, 'target': {'java': dst_spec}}

    out: dict[str, dict[str, str]] = {}
    for side in ('source', 'target'):
        loaders = sorted({str(o[side]['loader']).lower() for o in observations})
        mcs = sorted({str(o[side]['minecraft']) for o in observations}, key=parse_version_tuple)
        lvs = sorted({str(o[side]['loader_version']) for o in observations}, key=parse_version_tuple)
        loader_spec = loaders[0] if len(loaders) == 1 else '*'
        mc_spec = mcs[0] if len(mcs) == 1 else f'>={mcs[0]} <={mcs[-1]}'
        if len(mcs) == 1 and len(loaders) == 1:
            if len(lvs) == 1:
                lv_spec = _default_loader_line_spec(loaders[0], lvs[0])
            else:
                line = _default_loader_line_spec(loaders[0], lvs[0])
                if all(version_spec_matches(line, v) for v in lvs):
                    lv_spec = line
                else:
                    lv_spec = f'>={lvs[0]} <={lvs[-1]}'
        else:
            lv_spec = lvs[0] if len(lvs) == 1 else f'>={lvs[0]} <={lvs[-1]}'
        out[side] = {
            'loader': loader_spec,
            'loader_version': lv_spec,
            'minecraft': mc_spec,
        }
    return out


def matches_version_pair(
    kind: str,
    item: Mapping[str, Any],
    actual_source: Mapping[str, Any],
    actual_target: Mapping[str, Any],
) -> bool:
    """Return True if ``item`` matches ``(actual_source, actual_target)`` exactly or via ``applies_to``."""
    keys = ('minecraft', 'loader', 'loader_version') if kind == 'platform' else ('java',)
    src_exact = item.get('source') if isinstance(item.get('source'), Mapping) else None
    dst_exact = item.get('target') if isinstance(item.get('target'), Mapping) else None
    if src_exact is not None and dst_exact is not None:
        if all(str(src_exact.get(k, '')).lower() == str(actual_source.get(k, '')).lower() for k in keys) and all(
            str(dst_exact.get(k, '')).lower() == str(actual_target.get(k, '')).lower() for k in keys
        ):
            return True
    for obs in item.get('observed_in') or ():
        if isinstance(obs, Mapping):
            osrc = obs.get('source')
            odst = obs.get('target')
            if isinstance(osrc, Mapping) and isinstance(odst, Mapping):
                if all(str(osrc.get(k, '')).lower() == str(actual_source.get(k, '')).lower() for k in keys) and all(
                    str(odst.get(k, '')).lower() == str(actual_target.get(k, '')).lower() for k in keys
                ):
                    return True
    applies = item.get('applies_to')
    if isinstance(applies, Mapping):
        asrc = applies.get('source')
        adst = applies.get('target')
        if isinstance(asrc, Mapping) and isinstance(adst, Mapping):
            src_ok = all(
                (str(asrc.get(k, '')).lower() == str(actual_source.get(k, '')).lower() if k == 'loader' and asrc.get(k) != '*'
                 else version_spec_matches(str(asrc.get(k, '')), str(actual_source.get(k, ''))))
                for k in keys
            )
            dst_ok = all(
                (str(adst.get(k, '')).lower() == str(actual_target.get(k, '')).lower() if k == 'loader' and adst.get(k) != '*'
                 else version_spec_matches(str(adst.get(k, '')), str(actual_target.get(k, ''))))
                for k in keys
            )
            if src_ok and dst_ok:
                return True
    return False


def _safe_rel_posix(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip() or '\\' in raw or raw.startswith('/'):
        raise ValueError(f'{label} must be a portable relative POSIX path')
    parts = raw.strip().split('/')
    if any(p in {'', '.', '..'} for p in parts):
        raise ValueError(f'{label} must not contain dot or parent traversal segments')
    return PurePosixPath(raw.strip()).as_posix()


def project_codemod_rules(rules: Any, *, kind_domain: str = 'platform') -> list[dict[str, Any]]:
    """Validate deterministic Track-1 pre-agent codemod rules."""
    if not isinstance(rules, list):
        raise ValueError('codemod_rules must be a list')
    if len(rules) > MAX_CODEMOD_RULES:
        raise ValueError('codemod_rules exceeds maximum rule count')
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, rule in enumerate(rules):
        if not isinstance(rule, Mapping) or set(rule) - CODEMOD_RULE_ALLOWED_FIELDS:
            raise ValueError('codemod rule contains unsupported fields')
        rkind = rule.get('kind')
        if rkind not in CODEMOD_RULE_KINDS:
            raise ValueError(f'codemod rule kind must be one of {sorted(CODEMOD_RULE_KINDS)}')
        rid = str(rule.get('id') or f'{rkind}-{idx + 1}').strip().lower()
        rid = re.sub(r'[^a-z0-9._-]+', '-', rid).strip('-')
        if not _ENTRY_ID_RE.fullmatch(rid):
            raise ValueError('codemod rule requires a valid stable id')
        if rid in seen_ids:
            raise ValueError(f'duplicate codemod rule id: {rid}')
        seen_ids.add(rid)

        src_val = rule.get('source_value')
        dst_val = rule.get('target_value')
        if not isinstance(src_val, str) or not src_val.strip() or len(src_val.strip()) > 256:
            raise ValueError('codemod rule requires source_value')
        if not isinstance(dst_val, str) or not dst_val.strip() or len(dst_val.strip()) > 256:
            raise ValueError('codemod rule requires target_value')
        src_clean = src_val.strip()
        dst_clean = dst_val.strip()
        if src_clean == dst_clean:
            raise ValueError('codemod rule source_value and target_value must differ')

        if rkind == 'java_import':
            if not _JAVA_QUALIFIED_CLASS_RE.fullmatch(src_clean) or not _JAVA_QUALIFIED_CLASS_RE.fullmatch(dst_clean):
                raise ValueError('java_import codemod rule requires exact qualified Java class names without wildcards')
        elif rkind == 'path_rename':
            src_clean = _safe_rel_posix(src_clean, 'path_rename source_value')
            dst_clean = _safe_rel_posix(dst_clean, 'path_rename target_value')
        elif rkind == 'json_field':
            if any(ch in src_clean or ch in dst_clean for ch in '\r\n\t\x00'):
                raise ValueError('json_field rule names must be single-line field keys')

        projected: dict[str, Any] = {
            'id': rid,
            'kind': rkind,
            'source_value': src_clean,
            'target_value': dst_clean,
        }
        if 'object_path' in rule and rule['object_path'] is not None:
            op = rule['object_path']
            if not isinstance(op, list) or len(op) > 16 or any(
                isinstance(x, bool) or not isinstance(x, (str, int)) for x in op
            ):
                raise ValueError('codemod rule object_path must be a bounded list of keys/indexes')
            if op:
                projected['object_path'] = [x.strip() if isinstance(x, str) else int(x) for x in op]
        if 'files' in rule and rule['files'] is not None:
            fl = rule['files']
            if not isinstance(fl, list) or len(fl) > 32 or any(not isinstance(x, str) or not x.strip() for x in fl):
                raise ValueError('codemod rule files must be a bounded list of glob patterns')
            if fl:
                projected['files'] = [_safe_rel_posix(x, 'files glob') for x in fl]
        if 'notes' in rule and rule['notes'] is not None:
            notes = rule['notes']
            if not isinstance(notes, str) or len(notes.strip()) > 360:
                raise ValueError('codemod rule notes must be a short string')
            if notes.strip():
                projected['notes'] = notes.strip()
        if 'applies_to' in rule and rule['applies_to'] is not None:
            projected['applies_to'] = validate_applies_to(kind_domain, rule['applies_to'])
        if 'corroborations' in rule and rule['corroborations'] is not None:
            corr = rule['corroborations']
            if type(corr) is not int or corr < 1:
                raise ValueError('corroborations must be a positive integer')
            projected['corroborations'] = corr
        if 'confidence' in rule and rule['confidence'] is not None:
            conf = rule['confidence']
            if conf not in {'provisional', 'corroborated', 'curated'}:
                raise ValueError('invalid codemod rule confidence')
            projected['confidence'] = conf
        out.append(json.loads(json.dumps(projected)))
    return out


def project_entries(entries: Any, *, schema_version: int = 1, kind_domain: str = 'platform') -> list[dict[str, Any]]:
    """Validate portable generic knowledge entries (strict v1 or SPO-first v2)."""
    if schema_version == 2:
        return project_entries_v2(entries, kind_domain=kind_domain)
    if not isinstance(entries, list) or not entries:
        raise ValueError('generic_knowledge_entries must contain entries')
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - (ENTRY_FIELDS | OPTIONAL_ENTRY_FIELDS):
            raise ValueError('knowledge entry contains unsupported/project fields')
        if not _ENTRY_ID_RE.fullmatch(entry.get('id', '')):
            raise ValueError('knowledge entry requires stable id')
        if entry['id'] in seen:
            raise ValueError('duplicate knowledge entry id')
        seen.add(entry['id'])
        for field in ENTRY_FIELDS - {'evidence'}:
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                raise ValueError(f'knowledge entry requires {field}')
        evidence = _validate_evidence_list(entry.get('evidence'), allow_empty=False)
        projected: dict[str, Any] = {key: entry[key] for key in ENTRY_FIELDS - {'evidence'}}
        projected['evidence'] = evidence
        if 'triples' in entry:
            projected['triples'] = _validate_triples(entry['triples'], strict_controlled=False)
        if 'error_signatures' in entry:
            projected['error_signatures'] = _validate_error_signatures(entry['error_signatures'])
        for pat_key in ('before_pattern', 'after_pattern'):
            if pat_key in entry:
                pat_val = entry[pat_key]
                if not isinstance(pat_val, str) or not pat_val.strip() or len(pat_val) > MAX_PATTERN_LEN:
                    raise ValueError(f'invalid {pat_key}')
                projected[pat_key] = pat_val.strip()
        result.append(json.loads(json.dumps(projected)))
    return result


def project_entries_v2(entries: Any, *, kind_domain: str = 'platform', allow_empty: bool = False) -> list[dict[str, Any]]:
    """Validate Track-2 controlled-predicate SPO GraphRAG entries (schema_version 2)."""
    if not isinstance(entries, list) or (not entries and not allow_empty):
        raise ValueError('graph entries must be a non-empty list unless codemod_rules are present')
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping) or set(entry) - V2_ALLOWED_ENTRY_FIELDS:
            raise ValueError('knowledge entry contains unsupported/project fields')
        eid = str(entry.get('id') or '').strip()
        if not _ENTRY_ID_RE.fullmatch(eid):
            raise ValueError('knowledge entry requires stable id')
        if eid in seen:
            raise ValueError('duplicate knowledge entry id')
        seen.add(eid)
        for req_field in ('category', 'summary', 'migration'):
            val = entry.get(req_field)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f'knowledge entry requires {req_field}')
        triples = _validate_triples(entry.get('triples'), strict_controlled=True)
        applicability = str(entry.get('applicability') or f"When using {triples[0]['subject']}").strip()
        compat = str(entry.get('compat') or 'Target version breaks or alters prior behavior').strip()
        verification = str(entry.get('verification') or 'Observed in verified target compile/probe migration').strip()
        evidence = _validate_evidence_list(entry.get('evidence'), allow_empty=True)
        projected: dict[str, Any] = {
            'id': eid,
            'category': entry['category'].strip(),
            'summary': entry['summary'].strip(),
            'applicability': applicability,
            'migration': entry['migration'].strip(),
            'compat': compat,
            'verification': verification,
            'triples': triples,
            'evidence': evidence,
        }
        if 'error_signatures' in entry and entry['error_signatures'] is not None:
            sigs = _validate_error_signatures(entry['error_signatures'])
            if sigs:
                projected['error_signatures'] = sigs
        for pat_key in ('before_pattern', 'after_pattern'):
            if pat_key in entry and entry[pat_key] is not None:
                pat_val = entry[pat_key]
                if not isinstance(pat_val, str) or len(pat_val.strip()) > MAX_PATTERN_LEN:
                    raise ValueError(f'invalid {pat_key}')
                if pat_val.strip():
                    projected[pat_key] = pat_val.strip()
        if 'applies_to' in entry and entry['applies_to'] is not None:
            projected['applies_to'] = validate_applies_to(kind_domain, entry['applies_to'])
        if 'corroborations' in entry and entry['corroborations'] is not None:
            corr = entry['corroborations']
            if type(corr) is not int or corr < 1:
                raise ValueError('corroborations must be a positive integer')
            projected['corroborations'] = corr
        if 'confidence' in entry and entry['confidence'] is not None:
            conf = entry['confidence']
            if conf not in {'provisional', 'corroborated', 'curated'}:
                raise ValueError('invalid entry confidence')
            projected['confidence'] = conf
        result.append(json.loads(json.dumps(projected)))
    return result


def revision_identity(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {key: manifest[key] for key in ('skill_id', 'source', 'target')} | {
        'revision': manifest.get('knowledge_revision') or manifest['bundle_sha256'],
    }
