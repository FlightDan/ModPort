"""Structural validation of coder unit goal checks and .modport/goal-reports/report.json inside ephemeral workspaces."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
from typing import Any
from xml.etree import ElementTree

from .author_contracts import acceptance_report_contract, validate_report_shape
from .goal_planning import owned_path, relative_path, validate_goal


def contained_file(workspace: Path, relative: str) -> Path:
    relative_path(relative)
    root = Path(workspace).absolute()
    if root.resolve() != root:
        raise ValueError("workspace traverses a symlink")
    target = root
    for part in relative.split("/"):
        target = target / part
        if target.is_symlink():
            raise ValueError("goal path traverses a symlink")
    if not target.resolve().is_relative_to(root) or not target.is_file():
        raise ValueError(f"goal file missing or unsafe: {relative}")
    return target


def _regression_report(workspace: Path, relative: str) -> dict[str, Any]:
    """Require actual passing JUnit cases without failures, errors, or skipped cases."""
    path = contained_file(workspace, relative)
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("JUnit report exceeds 16 MiB")
    data = path.read_bytes()
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError("JUnit reports must not declare XML entities")
    try:
        document = ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise ValueError("invalid JUnit XML report") from exc
    if document.tag not in {"testsuite", "testsuites"}:
        raise ValueError("expected JUnit testsuite or testsuites")
    counts: dict[str, int] | None = None
    for node in document.iter():
        if node.tag not in {"testsuite", "testsuites"}:
            continue
        cases = list(node.iter("testcase"))
        actual = {
            "tests": len(cases),
            "failures": sum(case.find("failure") is not None for case in cases),
            "errors": sum(case.find("error") is not None for case in cases),
            "skipped": sum(case.find("skipped") is not None for case in cases),
        }
        if counts is None:
            counts = actual
        for key, count in actual.items():
            val = node.get(key)
            if val is None:
                if node.tag == "testsuite" and key in {"tests", "failures", "errors"}:
                    raise ValueError(f"JUnit report lacks {key} count")
            elif not re.fullmatch(r"[0-9]+", val) or int(val) != count:
                raise ValueError(f"JUnit {key} count disagrees with actual cases")
    if not counts or not counts["tests"] or counts["failures"] or counts["errors"] or counts["skipped"]:
        raise ValueError("regression requires actual passing tests without failures, errors or skipped cases")
    return {"path": relative, **counts}


def _check_static_file(workspace: Path, check: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(check["type"])
    if kind in {"gradle_tasks", "gradle_regression"}:
        from .build_environment import validate_baseline_gradle_tasks

        tasks = validate_baseline_gradle_tasks(check["tasks"])
        reports = [_regression_report(workspace, rel) for rel in check.get("reports", ())] if kind == "gradle_regression" and check.get("reports") else []
        return {"type": kind, "tasks": tasks, "reports": reports, "passed": True}
    path = contained_file(workspace, str(check["path"]))
    raw = path.read_bytes()
    if kind in {"json_valid", "contract_schema"}:
        body = json.loads(raw)
        if kind == "contract_schema":
            from .build_environment import validate_baseline_gradle_tasks

            if not isinstance(body, Mapping) or not body.get("behaviors", body.get("entries")):
                raise ValueError("contract schema requires behaviors")
            validate_baseline_gradle_tasks(body.get("baseline_gradle_tasks"))
    elif kind == "python_syntax":
        compile(raw, str(path), "exec", dont_inherit=True)
    return {"type": kind, "path": check["path"], "passed": True}


def validate_goal_candidate(
    workspace: Path,
    goal: Mapping[str, Any],
    *,
    task: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    changed_paths: list[str] | None = None,
    require_report: bool = True,
) -> dict[str, Any]:
    """Validate frozen unit goal checks and .modport/goal-reports/report.json inside an ephemeral workspace."""
    ws = Path(workspace)
    failures: list[str] = []
    evidence: dict[str, Any] = {"scope": "task-check acceptance", "checks": {}}
    try:
        if task is not None and context is not None:
            norm_goal = validate_goal(goal, task, context, require_double_check=True, gates_disabled=False)
        else:
            norm_goal = dict(goal)
    except (TypeError, ValueError, KeyError) as exc:
        return {"accepted": False, "failures": [str(exc)], "evidence": evidence}

    used_ids: set[str] = set()
    for idx, check in enumerate(norm_goal.get("checks") or ()):
        cid = check.get("id") if isinstance(check, Mapping) else None
        if not isinstance(cid, str) or not cid or cid in used_ids:
            cid = f"check-{idx + 1}"
        used_ids.add(cid)
        try:
            if not isinstance(check, Mapping):
                raise TypeError("check observation must be an object")
            res = _check_static_file(ws, check)
            evidence["checks"][cid] = res
        except (OSError, ValueError, TypeError, KeyError, SyntaxError) as exc:
            failures.append(f"check {cid}: {exc}")
            evidence["checks"][cid] = {"passed": False, "detail": str(exc)}

    if not require_report:
        evidence["scope"] = "local_goal_readiness"
        return {"accepted": not failures, "failures": failures, "evidence": evidence, "acceptance_status": "unverified"}

    rep_rel = str(norm_goal.get("acceptance_report") or ".modport/goal-reports/report.json")
    try:
        path = contained_file(ws, rep_rel)
        raw = path.read_text(encoding="utf-8", errors="replace")
        report = json.loads(raw)
        evidence["acceptance_report"] = {"path": rep_rel, "raw_report": raw}
        if norm_goal.get("checks") and norm_goal.get("acceptance"):
            validate_report_shape(report, acceptance_report_contract(norm_goal, double_check=True))
            expected_criteria = set(norm_goal["acceptance"])
            check_by_id = {c["id"]: c for c in norm_goal["checks"]}
            seen: set[str] = set()
            for entry in report["acceptance"]:
                criterion, refs = entry.get("criterion"), entry.get("evidence")
                if (
                    criterion not in expected_criteria or criterion in seen
                    or entry.get("state") != "passed" or not isinstance(refs, list)
                    or not refs or len(refs) != len(set(refs))
                ):
                    raise ValueError("acceptance report must pass every frozen criterion exactly once")
                seen.add(criterion)
                for ref_id in refs:
                    chk = check_by_id.get(ref_id)
                    if chk is None or criterion not in chk["acceptance"] or not evidence["checks"].get(ref_id, {}).get("passed"):
                        raise ValueError("acceptance report cites unknown, failed, or unmapped check evidence")
            if seen != expected_criteria:
                raise ValueError("acceptance report must pass every frozen criterion exactly once")
            review = report.get("self_check")
            if not isinstance(review, Mapping) or set(review) != {"state", "reviewed_paths", "checks", "summary"}:
                raise ValueError("self_check must contain exactly state, reviewed_paths, checks, summary")
            reviewed = review.get("reviewed_paths")
            if (
                review.get("state") != "passed" or not isinstance(reviewed, list)
                or not reviewed or len(reviewed) != len(set(reviewed))
                or any(not isinstance(item, str) for item in reviewed)
                or not isinstance(review.get("summary"), str) or not review["summary"].strip()
                or set(review.get("checks", [])) != set(check_by_id)
                or len(review.get("checks", [])) != len(check_by_id)
            ):
                raise ValueError("self_check must record a complete passing review and every frozen check")
            for rp in reviewed:
                owned_path(rp, norm_goal["owned_paths"])
            eff_changed = changed_paths if isinstance(changed_paths, list) else [c["path"] for c in norm_goal["checks"] if "path" in c]
            if any(p not in reviewed for p in eff_changed):
                raise ValueError("self_check omits changed candidate paths")
        evidence["acceptance_report"]["report"] = report
    except (OSError, ValueError, TypeError, KeyError) as exc:
        failures.append(f"acceptance report: {exc}")

    out: dict[str, Any] = {"accepted": not failures, "failures": failures, "evidence": evidence}
    if failures and norm_goal.get("checks") and norm_goal.get("acceptance"):
        out["expected_format"] = acceptance_report_contract(norm_goal, double_check=True)
    return out
