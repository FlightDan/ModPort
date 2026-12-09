"""Source-derived behavior requirement validation without executing the original mod."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any

from .atomic_resource import atomic_publish_file
from .contracts import json_copy
from .evidence import verified_path


def source_reading_policy(value: Any) -> bool:
    """Recognize workflow v1 source-reading policy in Run configurations and headers."""
    if not isinstance(value, Mapping):
        return False
    definition = value.get("definition", value)
    if not isinstance(definition, Mapping):
        return False
    version = definition.get("workflow_version", value.get("workflow_version", 1))
    request = value.get("request", definition.get("request", {}))
    req_map = request if isinstance(request, Mapping) else {}
    mode = value.get("workflow_mode", definition.get("workflow_mode", req_map.get("workflow_mode", "migration")))
    return type(version) is int and version >= 1 and mode != "skill_generation"


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be nonblank text")
    return value


def validate_requirements(document: Any) -> dict[str, Any]:
    if not isinstance(document, Mapping) or type(document.get("schema_version")) is not int or document.get("schema_version") != 1:
        raise ValueError("behavior requirements require schema_version=1")
    rows = document.get("behaviors")
    if not isinstance(rows, list) or not rows:
        raise ValueError("behavior requirements must contain a nonempty behaviors array")
    behavior_ids: set[str] = set()
    assertion_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("behavior must be an object")
        identifier = _text(row.get("behavior_id"), "behavior_id")
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", identifier):
            raise ValueError("behavior_id must be a safe target identifier")
        if identifier in behavior_ids:
            raise ValueError(f"duplicate behavior_id: {identifier}")
        behavior_ids.add(identifier)
        _text(row.get("description"), "behavior description")
        anchors = row.get("source_anchors")
        if not isinstance(anchors, list) or not anchors:
            raise ValueError(f"{identifier}: source_anchors must be a nonempty array")
        for anchor in anchors:
            if not isinstance(anchor, Mapping):
                raise ValueError("source anchor must be an object")
            val = _text(anchor.get("path"), "source anchor path")
            p = PurePosixPath(val)
            if p.is_absolute() or "\\" in val or any(part in {"", ".", ".."} for part in val.split("/")):
                raise ValueError("source anchor path must be relative and contained")
            _text(anchor.get("symbol"), "source anchor symbol")
            for fld in ("line", "start_line", "end_line"):
                if fld in anchor and (type(anchor[fld]) is not int or anchor[fld] < 1):
                    raise ValueError(f"source anchor {fld} must be a positive integer")
            if "lines" in anchor and (not isinstance(anchor["lines"], list) or any(type(ln) is not int or ln < 1 for ln in anchor["lines"])):
                raise ValueError("source anchor lines must contain positive integers")
        assertions = row.get("assertions")
        if not isinstance(assertions, list) or not assertions:
            raise ValueError(f"{identifier}: assertions must be a nonempty array")
        for assertion in assertions:
            if not isinstance(assertion, Mapping):
                raise ValueError("assertion must be an object")
            aid = _text(assertion.get("assertion_id"), "assertion_id")
            if not re.fullmatch(r"[A-Za-z0-9_.:-]+", aid):
                raise ValueError("assertion_id must be a safe target identifier")
            if aid in assertion_ids:
                raise ValueError(f"duplicate assertion_id: {aid}")
            assertion_ids.add(aid)
            _text(assertion.get("expected"), "assertion expected")
    return json_copy(dict(document))


def read_requirements(root: str | Path, ref: Mapping[str, Any] | str | Path) -> dict[str, Any]:
    path = (Path(root) / Path(ref)) if isinstance(ref, (str, Path)) else verified_path(Path(root), ref)
    document = json.loads(path.read_text(encoding="utf-8"))
    return validate_requirements(document.get("requirements", document))


def preserve_requirement_ids(previous: Any, current: Any) -> None:
    prev = validate_requirements(previous)
    cur = validate_requirements(current)
    cur_rows = {row["behavior_id"]: row for row in cur["behaviors"]}
    for row in prev["behaviors"]:
        retained = cur_rows.get(row["behavior_id"])
        if retained is None:
            raise ValueError(f"confirmed behavior_id was removed: {row['behavior_id']}")
        retained_ids = {item["assertion_id"] for item in retained["assertions"]}
        for assertion in row["assertions"]:
            if assertion["assertion_id"] not in retained_ids:
                raise ValueError(f"confirmed assertion_id was removed: {assertion['assertion_id']}")


def requirements_from_legacy_contract(document: Any) -> dict[str, Any]:
    if not isinstance(document, Mapping):
        raise ValueError("carried source contract must be an object")
    contract = document.get("contract", document.get("source_contract", document))
    if not isinstance(contract, Mapping):
        raise ValueError("carried source contract is missing")
    rows = contract.get("behaviors", contract.get("entries", []))
    if not isinstance(rows, list):
        raise ValueError("carried source behaviors must be an array")
    behaviors = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("carried source behavior must be an object")
        assertions, anchors = [], []
        for item in row.get("assertion_contracts", []):
            if not isinstance(item, Mapping):
                raise ValueError("carried assertion must be an object")
            assertion: dict[str, Any] = {"assertion_id": item.get("assertion_id"), "expected": item.get("text")}
            if "action" in row:
                act = row["action"]
                assertion["trigger"] = "; ".join(act) if isinstance(act, list) else act
            if "preconditions" in row:
                assertion["conditions"] = json_copy(row["preconditions"])
            assertions.append(assertion)
            anchor = item.get("source_anchor")
            if not isinstance(anchor, Mapping):
                raise ValueError("carried assertion source anchor is missing")
            projected: dict[str, Any] = {
                "path": anchor.get("path"),
                "symbol": anchor.get("symbol") or row.get("source_evidence") or row.get("id"),
            }
            for name in ("line", "lines", "start_line", "end_line"):
                if name in anchor:
                    projected[name] = json_copy(anchor[name])
            if projected not in anchors:
                anchors.append(projected)
        desc = row.get("description") or row.get("source_evidence") or row.get("id")
        beh: dict[str, Any] = {
            "behavior_id": row.get("behavior_id", row.get("id")),
            "description": desc,
            "source_anchors": anchors,
            "assertions": assertions,
        }
        if "side" in row:
            beh["side"] = row["side"]
        behaviors.append(beh)
    res: dict[str, Any] = {"schema_version": 1, "behaviors": behaviors}
    if "uncertainties" in contract:
        res["uncertainties"] = json_copy(contract["uncertainties"])
    return validate_requirements(res)


@dataclass(frozen=True)
class FrozenBehaviorOutcome:
    status: str
    outputs: dict[str, Any]


class BehaviorFreezeHandler:
    """Validate and archive source-reading behavior requirements without executing the source mod."""

    def __call__(self, context: Any) -> FrozenBehaviorOutcome:
        run_dir = Path(getattr(context, "run_dir")).resolve()
        src_path = run_dir / "baseline" / ".modport" / "behavior-requirements.json"
        if not src_path.is_file():
            ws = getattr(context, "workspace", None)
            src_path = (Path(ws) / ".modport" / "behavior-requirements.json") if ws else (run_dir / "artifacts" / "behavior-requirements.json")
        reqs = validate_requirements(json.loads(src_path.read_text(encoding="utf-8")))
        src_meta_path = run_dir / "artifacts" / "source.json"
        source_commit = (
            json.loads(src_meta_path.read_text(encoding="utf-8")).get("source_commit")
            if src_meta_path.is_file()
            else None
        )
        rel_out = "artifacts/behavior-requirements.json"
        archived = {
            "schema_version": 1,
            "source_commit": source_commit,
            "source_assumption": "user_confirmed_functional",
            "verification_basis": "source_reading",
            "acceptance_status": "unverified",
            "requirements": reqs,
        }
        atomic_publish_file(run_dir / rel_out, json.dumps(archived, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        return FrozenBehaviorOutcome(
            status="completed",
            outputs={
                "source_assumption": "user_confirmed_functional",
                "verification_basis": "source_reading",
                "acceptance_status": "unverified",
                "behavior_count": len(reqs["behaviors"]),
                "artifact_refs": {"behavior_requirements": {"path": rel_out, "media_type": "application/json"}},
            },
        )
