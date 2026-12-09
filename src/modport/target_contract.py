"""Pure structural validation of executable target test contracts against behavior requirements."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path, PurePosixPath
import re
from typing import Any

from .evidence import verified_path
from .runtime_result_identity import RUNTIME_TEST_SOURCE_SUFFIXES, validate_runtime_result_identity


def target_only_workflow(value: Any) -> bool:
    if hasattr(value, "options"):
        value = value.options
    if not isinstance(value, Mapping):
        return False
    definition = value.get("definition", value)
    if not isinstance(definition, Mapping):
        return False
    return int(definition.get("workflow_version", value.get("workflow_version", 1))) >= 1


def _ids(values: Any, label: str) -> list[str]:
    if (
        not isinstance(values, list) or not values
        or any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", item) for item in values)
        or len(values) != len(set(values))
    ):
        raise ValueError(f"{label} must contain unique nonempty identifiers")
    return values


def _contained_path(value: Any, prefix: str, suffix: str | None = None) -> str:
    if not isinstance(value, str):
        raise ValueError("target declaration requires a contained path")
    p = PurePosixPath(value)
    if (
        p.is_absolute() or "\\" in value or ".." in p.parts
        or any(part in {"", "."} for part in value.split("/"))
        or not value.startswith(prefix) or (suffix and p.suffix != suffix)
    ):
        raise ValueError(f"target declaration path must be contained under {prefix}")
    return value


def validate_target_contract(
    requirements: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Validate that target test declarations cover all frozen assertions with real runtime identities."""
    if not isinstance(candidate, Mapping):
        raise ValueError("target functional contract must be an object")
    req_rows = requirements.get("behaviors")
    tgt_rows = candidate.get("behaviors")
    if not isinstance(req_rows, list) or not req_rows:
        raise ValueError("source-reading requirements contain no behaviors")
    if not isinstance(tgt_rows, list) or not tgt_rows:
        raise ValueError("target declarations contain no behaviors")
    required: dict[str, Mapping[str, Any]] = {}
    assertions: set[str] = set()
    for row in req_rows:
        if not isinstance(row, Mapping):
            raise ValueError("source-reading behavior must be an object")
        bid = row.get("behavior_id")
        _ids([bid], "behavior ID")
        if bid in required:
            raise ValueError("source-reading behavior IDs repeat")
        anchors, expected = row.get("source_anchors"), row.get("assertions")
        if not isinstance(anchors, list) or not anchors:
            raise ValueError(f"{bid}: source anchors are missing")
        if not isinstance(expected, list) or not expected:
            raise ValueError(f"{bid}: assertions are missing")
        for anchor in anchors:
            if not isinstance(anchor, Mapping) or not isinstance(anchor.get("symbol"), str) or not anchor["symbol"].strip():
                raise ValueError(f"{bid}: a source anchor needs a symbol")
            _contained_path(anchor.get("path"), "")
        for assertion in expected:
            if not isinstance(assertion, Mapping):
                raise ValueError(f"{bid}: assertion must be an object")
            aid = assertion.get("assertion_id")
            _ids([aid], "assertion ID")
            if aid in assertions:
                raise ValueError("source-reading assertion IDs repeat")
            if not isinstance(assertion.get("expected"), str) or not assertion["expected"].strip():
                raise ValueError(f"{aid}: expected observation is missing")
            assertions.add(aid)
        required[bid] = row

    targets: dict[str, Mapping[str, Any]] = {}
    for row in tgt_rows:
        if not isinstance(row, Mapping):
            raise ValueError("target behavior must be an object")
        bid = row.get("id", row.get("behavior_id"))
        if not isinstance(bid, str) or bid in targets:
            raise ValueError("target behavior IDs are missing or repeated")
        targets[bid] = row
    if set(targets) != set(required):
        raise ValueError("target behavior IDs must cover all source-reading requirements")

    normalized = deepcopy(dict(candidate))
    norm_rows, all_tests = [], []
    for bid, src in required.items():
        row = deepcopy(dict(targets[bid]))
        tests = _ids(row.get("test_mapping"), f"{bid} test_mapping")
        all_tests.extend(tests)
        if row.get("side") not in {"client", "server", "both"}:
            raise ValueError(f"{bid}: target side is missing")
        for key in ("preconditions", "action"):
            vals = row.get(key)
            if not isinstance(vals, list) or not vals or any(not isinstance(v, str) or not v.strip() for v in vals):
                raise ValueError(f"{bid}: executable {key} is missing")
        records = row.get("assertion_contracts")
        if not isinstance(records, list) or any(not isinstance(item, Mapping) for item in records):
            raise ValueError(f"{bid}: assertion_contracts are missing")
        by_id = {item.get("assertion_id"): item for item in records}
        exp_ids = {item["assertion_id"] for item in src["assertions"]}
        if len(by_id) != len(records) or set(by_id) != exp_ids:
            raise ValueError(f"{bid}: every frozen assertion must have target coverage")
        mapped, frozen_assertions = set(), []
        for exp in src["assertions"]:
            aid = exp["assertion_id"]
            rec = deepcopy(dict(by_id[aid]))
            links = _ids(rec.get("test_ids"), f"{aid} test_ids")
            if not set(links).issubset(tests):
                raise ValueError(f"{aid}: assertion links undeclared target tests")
            if rec.get("text") != exp["expected"]:
                raise ValueError(f"{aid}: target assertion must preserve the frozen expectation")
            mapped.update(links)
            rec["source_anchors"] = deepcopy(src["source_anchors"])
            rec.pop("source_anchor", None)
            for key in ("trigger", "conditions"):
                if key in exp:
                    rec[key] = deepcopy(exp[key])
            frozen_assertions.append(rec)
        if mapped != set(tests):
            raise ValueError(f"{bid}: target tests have no frozen assertion coverage")
        row.update(
            id=bid,
            source_evidence=src["description"],
            source_anchors=deepcopy(src["source_anchors"]),
            assertions=[item["expected"] for item in src["assertions"]],
            assertion_contracts=frozen_assertions,
        )
        norm_rows.append(row)

    _ids(all_tests, "target test IDs")
    declarations = candidate.get("test_evidence")
    if not isinstance(declarations, Mapping) or set(declarations) != set(all_tests):
        raise ValueError("target test_evidence must declare every mapped test exactly once")
    tasks = candidate.get("baseline_gradle_tasks")
    if (
        not isinstance(tasks, list) or not tasks or len(tasks) != len(set(tasks))
        or any(
            not isinstance(t, str)
            or not re.fullmatch(r":?[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)*", t)
            or t.split(":")[-1] in {"help", "tasks", "properties", "runClient", "runServer"}
            for t in tasks
        )
    ):
        raise ValueError("target verification needs executable test Gradle tasks")
    paths, identities = [], set()
    from .retry_policy import is_harness_source

    for test_id, decl in declarations.items():
        if not isinstance(decl, Mapping) or decl.get("evidence_kind") != "runtime" or decl.get("executor") not in {"junit", "gametest"}:
            raise ValueError(f"{test_id}: an executable target runtime declaration is required")
        p = _contained_path(decl.get("path"), ".modport/evidence/", ".json")
        paths.append(p)
        ops = decl.get("runtime_operations")
        if not isinstance(ops, list) or not ops or any(not isinstance(v, str) or not v.strip() for v in ops):
            raise ValueError(f"{test_id}: concrete runtime operations are required")
        try:
            id_key = validate_runtime_result_identity(
                decl.get("result_identity"), native=decl["executor"] == "gametest", gradle_tasks=tasks
            )
        except ValueError as exc:
            raise ValueError(f"{test_id}: {exc}") from exc
        if id_key in identities:
            raise ValueError("target XML result identities repeat")
        identities.add(id_key)
        sources = decl.get("test_source_files")
        if not isinstance(sources, list) or not sources or len(sources) != len(set(sources)):
            raise ValueError(f"{test_id}: target test source files are missing")
        for src_file in sources:
            _contained_path(src_file, ".modport/")
            if PurePosixPath(src_file).suffix not in RUNTIME_TEST_SOURCE_SUFFIXES or not is_harness_source(src_file):
                raise ValueError(f"{test_id}: target test source must be executable harness source")
            if workspace is not None:
                verified_path(Path(workspace), {"path": src_file})
    files = candidate.get("baseline_evidence_files")
    if len(paths) != len(set(paths)) or not isinstance(files, list) or sorted(paths) != sorted(files):
        raise ValueError("target tests require distinct declared evidence files")
    normalized.update(schema_version=1, behaviors=norm_rows)
    return normalized
