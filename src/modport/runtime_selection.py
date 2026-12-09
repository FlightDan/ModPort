"""Frozen host selection of a separately preserved target runtime."""
from collections.abc import Mapping
import re
from uuid import uuid4


def validate_runtime_selection(value):
    if not isinstance(value, Mapping):
        raise ValueError('target runtime selection must be an object')
    identifier, reason = value.get('environment_id'), value.get('reason')
    if (not isinstance(identifier, str)
            or not re.fullmatch(r'[0-9a-f]{32}', identifier)):
        raise ValueError('target runtime environment_id must be a host UUID component')
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError('target runtime isolation requires a reason')
    return {'environment_id': identifier, 'reason': reason}


def new_runtime_selection(reason):
    return validate_runtime_selection({'environment_id': uuid4().hex, 'reason': reason})
