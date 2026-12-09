"""Minimal stdlib-only TOON (Token-Oriented Object Notation) encoder for prompt injection.

Internal host state, artifacts, and validation remain strict JSON. This module
converts structured dicts/lists into compact TOON only at the LLM prompt boundary.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re
from typing import Any


_NUMBER_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$")
_NEEDS_QUOTE_RE = re.compile(r'[\n\r\t:"{}\[\],#]|^\s|\s$')


def _is_primitive(value: Any) -> bool:
    return value is None or isinstance(value, (bool, int, float, str))


def _format_primitive(value: Any, *, tabular: bool = False) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if (
        not text
        or text in {"true", "false", "null"}
        or _NUMBER_RE.fullmatch(text)
        or _NEEDS_QUOTE_RE.search(text)
        or (tabular and "," in text)
    ):
        return json.dumps(text, ensure_ascii=False)
    return text


def _tabular_keys(items: Sequence[Any]) -> tuple[str, ...] | None:
    if not items or not all(isinstance(row, Mapping) for row in items):
        return None
    keys = tuple(str(k) for k in items[0].keys())
    if not keys:
        return None
    for row in items:
        if tuple(str(k) for k in row.keys()) != keys:
            return None
        if not all(_is_primitive(v) for v in row.values()):
            return None
    return keys


def _encode_mapping(mapping: Mapping[str, Any], indent: int) -> list[str]:
    prefix = " " * indent
    lines: list[str] = []
    for raw_key, val in mapping.items():
        key = str(raw_key)
        if _is_primitive(val):
            lines.append(f"{prefix}{key}: {_format_primitive(val)}")
        elif isinstance(val, Mapping):
            if not val:
                lines.append(f"{prefix}{key}: {{}}")
            else:
                lines.append(f"{prefix}{key}:")
                lines.extend(_encode_mapping(val, indent + 2))
        elif isinstance(val, (list, tuple)):
            lines.extend(_encode_named_list(key, val, indent))
        else:
            lines.append(f"{prefix}{key}: {_format_primitive(str(val))}")
    return lines


def _encode_named_list(key: str, items: Sequence[Any], indent: int) -> list[str]:
    prefix = " " * indent
    n = len(items)
    if n == 0:
        return [f"{prefix}{key}[0]:"]
    if all(_is_primitive(item) for item in items):
        joined = ",".join(_format_primitive(item, tabular=True) for item in items)
        return [f"{prefix}{key}[{n}]: {joined}"]
    cols = _tabular_keys(items)
    if cols is not None:
        header = f"{prefix}{key}[{n}]{{{','.join(cols)}}}:"
        rows = [
            f"{prefix}  " + ",".join(_format_primitive(row[c], tabular=True) for c in cols)
            for row in items
        ]
        return [header, *rows]
    lines = [f"{prefix}{key}[{n}]:"]
    for item in items:
        if isinstance(item, Mapping):
            sub = _encode_mapping(item, indent + 4)
            if sub:
                first = sub[0].lstrip()
                lines.append(f"{prefix}  - {first}")
                lines.extend(sub[1:])
            else:
                lines.append(f"{prefix}  - {{}}")
        elif _is_primitive(item):
            lines.append(f"{prefix}  - {_format_primitive(item)}")
        else:
            lines.append(f"{prefix}  - {json.dumps(item, ensure_ascii=False)}")
    return lines


def to_toon(value: Any, *, indent: int = 0) -> str:
    """Encode a JSON-compatible Python object into compact TOON text."""
    if _is_primitive(value):
        return (" " * indent) + _format_primitive(value)
    if isinstance(value, Mapping):
        if not value:
            return (" " * indent) + "{}"
        return "\n".join(_encode_mapping(value, indent))
    if isinstance(value, (list, tuple)):
        return "\n".join(_encode_named_list("items", value, indent))
    return (" " * indent) + _format_primitive(str(value))
