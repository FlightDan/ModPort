"""Declarative ModPort orchestration of deterministic steps and managed AI roles."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
import re
from typing import Any

from dispatcher_sdk.workflows import (
    ArtifactHandle, ConvergeTurn, DurableCounter, DurableVar, ReviewVerdict,
    Role, StepHandle, SupervisionPolicy, TicketFaultError, WorkflowContext,
    WorkflowDefinition, WorkflowEngine, subworkflow, workflow,
)

from .agent_runtime import _matches_owned_path
from .environment_repair import ACTIONS
from .probe_contract import MAX_PROBE_ADAPT_ATTEMPTS, format_probe_validation_feedback
from .sdk_compat import sdk_state_dir
from .triad_contracts import AGENT_ROLES, STEPS, ensure_steps_loaded

ensure_steps_loaded()

(
    step_source,
    step_environment,
    step_probe_prepare,
    step_probe_validate,
    step_probe_lock,
    step_codemod_prepare,
    step_compile_inventory,
    step_plan_lock,
    step_target_integrate_build,
    step_target_verify,
    step_delivery,
    step_artifact_test_report,
    step_skill_lookup,
    step_skill_publish,
) = (
    STEPS["source"],
    STEPS["environment"],
    STEPS["probe_prepare"],
    STEPS["probe_validate"],
    STEPS["probe_lock"],
    STEPS["codemod_prepare"],
    STEPS["compile_inventory"],
    STEPS["plan_lock"],
    STEPS["target_integrate_build"],
    STEPS["target_verify"],
    STEPS["delivery"],
    STEPS["artifact_test_report"],
    STEPS["skill_lookup"],
    STEPS["skill_publish"],
)
(
    role_architect,
    role_coder,
    role_code_review,
    role_skill_diff,
    role_skill_review,
    role_probe_adapter,
    role_environment_repair,
    role_supervisor,
) = (
    AGENT_ROLES["architect"],
    AGENT_ROLES["coder"],
    AGENT_ROLES["code_review"],
    AGENT_ROLES["skill_diff"],
    AGENT_ROLES["skill_review"],
    AGENT_ROLES["probe_adapter"],
    AGENT_ROLES["environment_repair"],
    AGENT_ROLES["supervisor"],
)

ALL_WORKFLOW_ROLES: dict[str, Role | StepHandle] = {**STEPS, **AGENT_ROLES}


_FAILING_FILE_PATH_RE = re.compile(
    r"(?:/workspace/|file://)?([A-Za-z0-9_./-]+\.(?:java|kt|scala|groovy|gradle(?:\.kts)?|json|toml|cfg|mcmeta)):\d+"
)


def _read_snapshot_artifact_text(engine: WorkflowEngine, snap: Mapping[str, Any], key: str) -> str | None:
    meta = (snap.get("artifacts") or {}).get(key)
    if not isinstance(meta, Mapping) or not meta.get("sha256"):
        return None
    try:
        return ArtifactHandle.from_dict(meta, blob_store=engine.blobs).read_text(encoding="utf-8")
    except Exception:
        return None


def modport_escalation_trigger(context: Mapping[str, Any]) -> str | None:
    action = context["proposed_decision"]["action"]
    if action == "escalate":
        return "pre_park_escalation"
    if action != "rework" or context["source_kind"] != "branch_fault":
        return None
    targets = set(context["resolved_target_ids"])
    unaudited = 0
    for previous in reversed(context["epoch_supervisor_decisions"]):
        if previous["action"] != "rework" or previous["decision_key"] in context["audited_decision_keys"]:
            break
        unaudited += 1
        if unaudited == 1:
            data = previous.get("data")
            prior_targets = data.get("target_ticket_ids") if isinstance(data, Mapping) else None
            if targets and targets == set(prior_targets or [previous.get("target_ticket_id")]):
                return "stagnant_duplicate_target"
        if unaudited == 2:
            return "two_round_fault_stagnation"
    return None


def enrich_modport_supervision_incident(
    engine: WorkflowEngine,
    run_id: str,
    incident: Mapping[str, Any],
) -> dict[str, Any]:
    """Attach unit ownership table, failing-file owner hints, and settled handoff excerpts."""
    store = engine.store
    tickets = store.list_tickets(run_id)
    coder_tid_by_unit: dict[str, str] = {}
    integrate_tid: str | None = None
    impl_row: Mapping[str, Any] | None = None
    integrate_row: Mapping[str, Any] | None = None
    settled_coders: list[Mapping[str, Any]] = []

    for t in tickets:
        role = str(t.get("role") or "")
        ikey = t.get("instance_key")
        srev = int(t.get("settled_rev") or 0)
        if role == "coder" and ikey:
            uid_s = str(ikey)
            if uid_s == "__integrate__":
                if str(t.get("state") or "") != "invalidated":
                    integrate_tid = str(t["ticket_id"])
                    if srev > 0:
                        integrate_row = t
            else:
                coder_tid_by_unit[uid_s] = str(t["ticket_id"])
                if srev > 0:
                    settled_coders.append(t)
        elif role == "plan_lock" and srev > 0:
            impl_row = t

    tasks_raw: list[Mapping[str, Any]] = []
    if impl_row is not None:
        impl_snap = store.get_snapshot(run_id, str(impl_row["ticket_id"]), int(impl_row["settled_rev"]))
        if impl_snap is not None:
            dev_plan_txt = _read_snapshot_artifact_text(engine, impl_snap, "normalized_dev_plan")
            if dev_plan_txt:
                try:
                    parsed_plan = json.loads(dev_plan_txt)
                    if isinstance(parsed_plan, Mapping) and isinstance(parsed_plan.get("tasks"), list):
                        tasks_raw = [item for item in parsed_plan["tasks"] if isinstance(item, Mapping)]
                except Exception:
                    pass
            if not tasks_raw and isinstance(impl_snap.get("data"), Mapping) and isinstance(impl_snap["data"].get("tasks"), list):
                tasks_raw = [item for item in impl_snap["data"]["tasks"] if isinstance(item, Mapping)]

    full_ownership: list[tuple[str, str | None, list[str]]] = []
    unit_ownership: list[dict[str, Any]] = []
    for task in tasks_raw:
        uid = str(task.get("id") or task.get("task_id") or "").strip()
        if not uid:
            continue
        owned = [str(p) for p in (task.get("owned_paths") or ()) if str(p).strip()]
        ctid = coder_tid_by_unit.get(uid)
        full_ownership.append((uid, ctid, owned))
        if len(unit_ownership) < 16:
            entry: dict[str, Any] = {
                "unit": uid,
                "ticket_id": ctid,
                "owned_paths": owned[:20],
            }
            if len(owned) > 20:
                entry["owned_paths_truncated"] = len(owned)
            unit_ownership.append(entry)

    if not unit_ownership and integrate_tid is not None:
        unit_ownership.append({
            "unit": "__integrate__",
            "ticket_id": integrate_tid,
            "owned_paths": ["**"],
        })

    err_msg = str(((incident.get("error") or {}) if isinstance(incident.get("error"), Mapping) else {}).get("message") or "")
    seen_files: list[str] = []
    for match in _FAILING_FILE_PATH_RE.finditer(err_msg):
        rel = match.group(1).removeprefix("./").strip("/")
        if rel and rel not in seen_files and ".modport/" not in rel:
            seen_files.append(rel)
            if len(seen_files) >= 24:
                break

    failing_file_owners: list[dict[str, Any]] = []
    matched_units: set[str] = set()
    for rel in seen_files:
        owners = [(uid, ctid) for uid, ctid, owned in full_ownership if owned and _matches_owned_path(rel, owned)]
        if len(owners) == 1:
            uid, ctid = owners[0]
            matched_units.add(uid)
            failing_file_owners.append({"path": rel, "owner_unit": uid, "owner_ticket_id": ctid})
        elif len(owners) > 1:
            matched_units.update(uid for uid, _ in owners)
            failing_file_owners.append({
                "path": rel,
                "owner_unit": ", ".join(uid for uid, _ in owners),
                "owner_ticket_id": integrate_tid or owners[0][1],
            })
        elif full_ownership or integrate_tid is not None:
            if integrate_tid is not None:
                failing_file_owners.append({"path": rel, "owner_unit": "coder[__integrate__]", "owner_ticket_id": integrate_tid})
            elif len(full_ownership) == 1:
                failing_file_owners.append({"path": rel, "owner_unit": full_ownership[0][0], "owner_ticket_id": full_ownership[0][1]})

    settled_handoffs: dict[str, Any] = {}
    if integrate_row is not None:
        isnap = store.get_snapshot(run_id, str(integrate_row["ticket_id"]), int(integrate_row["settled_rev"]))
        if isnap is not None:
            gc = isnap.get("git_commit") if isinstance(isnap.get("git_commit"), Mapping) else {}
            settled_handoffs["coder_integrate"] = {
                "rev": int(integrate_row["settled_rev"]),
                "changed_path_count": len(gc.get("changed_paths") or ()),
            }

    coder_handoffs: list[dict[str, Any]] = []
    prioritized_coders = sorted(
        settled_coders,
        key=lambda r: (
            0 if str(r.get("instance_key") or "") in matched_units else 1,
            -int(r.get("settled_rev") or 0),
            str(r.get("instance_key") or ""),
        ),
    )
    for crow in prioritized_coders[:4]:
        csnap = store.get_snapshot(run_id, str(crow["ticket_id"]), int(crow["settled_rev"]))
        if csnap is None:
            continue
        gc = csnap.get("git_commit") if isinstance(csnap.get("git_commit"), Mapping) else {}
        ch_entry: dict[str, Any] = {
            "unit": str(crow.get("instance_key") or ""),
            "rev": int(crow["settled_rev"]),
            "changed_path_count": len(gc.get("changed_paths") or ()),
            "changed_paths_preview": list((gc.get("changed_paths") or ())[:6]),
        }
        rep_txt = _read_snapshot_artifact_text(engine, csnap, "coder_goal_report")
        if rep_txt:
            try:
                rep_doc = json.loads(rep_txt)
                if isinstance(rep_doc, Mapping):
                    if rep_doc.get("external_blockers"):
                        ch_entry["external_blockers"] = rep_doc["external_blockers"]
                    elif rep_doc.get("verification_evidence"):
                        ch_entry["verification_evidence"] = str(rep_doc["verification_evidence"])[:200]
            except Exception:
                pass
        coder_handoffs.append(ch_entry)
    if coder_handoffs:
        settled_handoffs["coders"] = coder_handoffs

    out: dict[str, Any] = {}
    if unit_ownership:
        out["unit_ownership"] = unit_ownership
    if failing_file_owners:
        out["failing_file_owners"] = failing_file_owners
    if settled_handoffs:
        out["settled_handoffs"] = settled_handoffs
    while len(json.dumps(out, ensure_ascii=False, default=str).encode("utf-8")) > 4500:
        if "settled_handoffs" in out and isinstance(out["settled_handoffs"], dict) and "coders" in out["settled_handoffs"]:
            out["settled_handoffs"].pop("coders", None)
        elif "settled_handoffs" in out:
            out.pop("settled_handoffs", None)
        elif "unit_ownership" in out and any(len(u.get("owned_paths") or ()) > 6 for u in out["unit_ownership"]):
            for u in out["unit_ownership"]:
                u["owned_paths"] = (u.get("owned_paths") or ())[:6]
        else:
            break
    return out


def _rework_limit(req_map: Mapping[str, Any], default: int = 4) -> int:
    raw = req_map.get("max_rework_rounds")
    if raw is None and isinstance(req_map.get("request"), Mapping):
        raw = ((req_map["request"].get("budget") or {}).get("max_rework_rounds"))
    return default if raw is None else max(0, int(raw))


def _is_hex_sha(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(ch in "0123456789abcdefABCDEF" for ch in value)
    )


def _snap_field(snap: Any, key: str) -> Any:
    return snap.get(key) if isinstance(snap, Mapping) else getattr(snap, key, None)


def _snap_git_sha(snap: Any, field: str) -> str | None:
    gc = _snap_field(snap, "git_commit")
    if gc is None:
        return None
    sha = gc.get(field) if isinstance(gc, Mapping) else getattr(gc, field, None)
    return str(sha) if _is_hex_sha(sha) else None


def _has_real_project_diff(engine: WorkflowEngine, sha_a: str | None, sha_b: str | None) -> bool:
    if not (_is_hex_sha(sha_a) and _is_hex_sha(sha_b)) or sha_a == sha_b:
        return False
    try:
        paths = engine.git.changed_paths(str(sha_a), str(sha_b))
    except Exception:
        return False
    return any(
        p != ".modport" and not p.startswith(".modport/") and not p.startswith(".sdk_")
        for p in paths
    )


def _extract_reviewed_shas_from_snaps(snaps: Sequence[Any]) -> list[str]:
    build_snap = next((s for s in snaps if _snap_field(s, "role") == "target_integrate_build"), None)
    if build_snap is not None:
        bdata = _snap_field(build_snap, "data")
        if isinstance(bdata, Mapping) and _is_hex_sha(bdata.get("merged_head_sha")):
            return [str(bdata["merged_head_sha"])]
    coder_snaps = sorted(
        (s for s in snaps if _snap_field(s, "role") == "coder"),
        key=lambda s: str(_snap_field(s, "ticket_id") or ""),
    )
    coder_shas = [
        sha for cs in coder_snaps if (sha := _snap_git_sha(cs, "head_sha")) is not None
    ]
    if coder_shas:
        return coder_shas
    if build_snap is not None:
        for field in ("base_sha", "head_sha"):
            if (sha := _snap_git_sha(build_snap, field)) is not None:
                return [sha]
    return []


def _sha_sets_have_real_diff(
    engine: WorkflowEngine,
    prev_shas: Sequence[str],
    cur_shas: Sequence[str],
) -> bool:
    if len(prev_shas) != len(cur_shas):
        return True
    return any(_has_real_project_diff(engine, prev_sha, cur_sha) for prev_sha, cur_sha in zip(prev_shas, cur_shas))


def _snapshot_token(snap: Any) -> str:
    data_val = _snap_field(snap, "data")
    arts = _snap_field(snap, "artifacts")
    art_summary = (
        {
            str(k): {
                "size": getattr(v, "size_bytes", v.get("size_bytes") if isinstance(v, Mapping) else None),
                "path": getattr(v, "source_path", v.get("source_path") if isinstance(v, Mapping) else None),
            }
            for k, v in sorted(arts.items())
        }
        if isinstance(arts, Mapping)
        else {}
    )
    return json.dumps({"data": data_val, "arts": art_summary}, sort_keys=True, ensure_ascii=False, default=str)


def _made_real_progress(
    engine: WorkflowEngine,
    input_snaps: Sequence[Any],
    prior_tokens: Sequence[Sequence[str]],
    *,
    fallback_artifacts: bool = False,
) -> tuple[bool, list[str]]:
    """Return ``(made_progress, cur_tokens)`` comparing candidate Git trees or artifacts against prior rounds."""
    cur_shas = _extract_reviewed_shas_from_snaps(input_snaps)
    if cur_shas:
        if prior_tokens:
            made = all(_sha_sets_have_real_diff(engine, prev, cur_shas) for prev in prior_tokens)
            return made, cur_shas
        coder_snaps = [s for s in input_snaps if _snap_field(s, "role") == "coder"]
        made = any(
            _has_real_project_diff(engine, _snap_git_sha(cs, "base_sha"), _snap_git_sha(cs, "head_sha"))
            for cs in coder_snaps
        )
        if not made and len(cur_shas) == 1 and coder_snaps:
            made = any(
                _has_real_project_diff(engine, _snap_git_sha(cs, "head_sha"), cur_shas[0])
                for cs in coder_snaps
            )
        return made, cur_shas

    if not fallback_artifacts:
        return False, []
    cur_tokens = [_snapshot_token(s) for s in input_snaps]
    if not prior_tokens:
        return True, cur_tokens
    return all(list(prev) != cur_tokens for prev in prior_tokens), cur_tokens


async def _handle_loop_fault(
    turn: ConvergeTurn,
    fault: TicketFaultError | None,
    *,
    counter: DurableCounter,
    max_faults: int,
    label: str,
    extra_report: Mapping[str, Any] | None = None,
) -> None:
    """User-declared fault counter check before delegating recovery to supervisor."""
    counter += 1
    if int(counter) > max_faults:
        report = {label: int(counter), f"max_{label}": max_faults, **(extra_report or {})}
        await turn.park(
            f"loop {turn.loop_key!r} exceeded {label}={max_faults} (count={int(counter)})",
            report=report,
            fault=fault,
        )
    await turn.dispatch_fault(fault)


async def _meter_review_rework_or_park(
    ctx: WorkflowContext,
    turn: ConvergeTurn,
    verdict: ReviewVerdict,
    *,
    review_reworks: DurableCounter,
    max_review_reworks: int,
    stagnant_reviews: DurableCounter,
    max_stagnant_reviews: int,
    target_reworks: DurableVar[dict[str, int]],
    per_target_cap: int | None,
    reviewed_tokens: DurableVar[list[list[str]]],
    extra_counts: Mapping[str, int] | None = None,
    fallback_artifacts: bool = False,
) -> None:
    """Meter review reworks, target rework caps, and real-diff stagnation in user workflow code."""
    review_reworks += 1
    prior_history = list(reviewed_tokens.get())
    made_progress, cur_tokens = _made_real_progress(
        ctx.engine, verdict.input_snapshots, prior_history, fallback_artifacts=fallback_artifacts,
    )
    if cur_tokens:
        if cur_tokens not in prior_history:
            prior_history.append(cur_tokens)
            reviewed_tokens.set(prior_history[-24:])
    if made_progress:
        stagnant_reviews.set(0)
    else:
        stagnant_reviews += 1

    base_report: dict[str, Any] = {
        "loop_key": turn.loop_key,
        "round": turn.round,
        "next_round": turn.round + 1,
        "review_reworks": int(review_reworks),
        "stagnant_rounds": int(stagnant_reviews),
        "target_rework_counts": dict(target_reworks.get()),
        **(extra_counts or {}),
    }
    if int(review_reworks) > max_review_reworks:
        await turn.park(
            f"circuit breaker tripped on {turn.loop_key!r}: next_round={turn.round + 1} > max_rounds={1 + max_review_reworks}",
            report=base_report,
            decision=verdict,
        )

    counts = dict(target_reworks.get())
    for tid in verdict.target_ticket_ids:
        counts[tid] = int(counts.get(tid, 0)) + 1
    target_reworks.set(counts)
    base_report["target_rework_counts"] = counts

    if per_target_cap is not None and counts:
        max_tid = max(verdict.target_ticket_ids or counts.keys(), key=lambda tid: int(counts.get(tid, 0)))
        if int(counts.get(max_tid, 0)) > per_target_cap:
            idx = verdict.target_ticket_ids.index(max_tid) if max_tid in verdict.target_ticket_ids else -1
            label = verdict.target_selectors[idx] if 0 <= idx < len(verdict.target_selectors) else max_tid
            await turn.park(
                f"circuit breaker tripped on {turn.loop_key!r}: target {label} exceeded max_rounds_per_target={per_target_cap}",
                report=base_report,
                decision=verdict,
            )

    if int(stagnant_reviews) >= max_stagnant_reviews:
        await turn.park(
            f"circuit breaker tripped on {turn.loop_key!r}: stagnant for {int(stagnant_reviews)} rounds (max_stagnant_rounds={max_stagnant_reviews})",
            report=base_report,
            decision=verdict,
        )


@subworkflow(name="probe_prepare_pipeline")
async def subwf_probe_prepare(ctx: WorkflowContext, *, env: Any, source: Any) -> dict[str, Any]:
    """Prepare, optionally adapt (up to 10 attempts), host-validate, cache, and lock the target-version probe."""
    start_epoch = int(ctx.effect("probe_start_epoch", lambda: int(ctx.reopen_epoch)))
    for epoch in range(start_epoch, int(ctx.reopen_epoch) + 1):
        prep = await step_probe_prepare(env=env, source=source, epoch=epoch)
        if not bool(prep.data.get("needs_adapt")):
            locked = await step_probe_lock(env=env, source=source, bundle_source=prep)
            return locked.data

        if bool(prep.data.get("host_blocker")):
            if epoch == ctx.reopen_epoch:
                phase = str(prep.data.get("phase") or "host_environment")
                await ctx.park(
                    f"host probe preparation blocked by host environment ({phase})",
                    report={
                        "blocker": "host_probe_environment_blocked",
                        "attempts": 0,
                        "epoch": epoch,
                        "phase": phase,
                        "errors": list(prep.data.get("errors") or ()),
                        "extra_feedback": None,
                    },
                )
            continue

        last_validation: Any = prep
        extra_feedback = ""
        passed_val: Any = None
        host_blocked_attempt = 0
        for attempt in range(1, MAX_PROBE_ADAPT_ATTEMPTS + 1):
            base_fb = format_probe_validation_feedback(
                last_validation.data if isinstance(getattr(last_validation, "data", None), Mapping) else {}
            )
            eff_fb = f"{base_fb}\n\nPrevious attempt fault: {extra_feedback}" if extra_feedback else base_fb
            with ctx.inline_faults(True):
                cand = await role_probe_adapter[f"e{epoch}_a{attempt}"](
                    validation=last_validation,
                    env=env,
                    prep=prep,
                    attempt=attempt,
                    feedback=eff_fb,
                )
            if not cand.ok:
                err_msg = str((cand.fault.error or {}).get("message") if cand.fault else "probe_adapter failed")
                extra_feedback = f"attempt {attempt} adapter error: {err_msg}"
                continue
            with ctx.inline_faults(True):
                validated = await step_probe_validate(
                    env=env,
                    source=source,
                    prep=prep,
                    candidate=cand,
                    attempt=attempt,
                )
            if not validated.ok:
                err_msg = str((validated.fault.error or {}).get("message") if validated.fault else "probe_validate faulted")
                extra_feedback = f"attempt {attempt} validation fault: {err_msg}"
                continue
            if validated.data.get("status") == "passed":
                passed_val = validated
                break
            last_validation = validated
            extra_feedback = ""
            if bool(validated.data.get("host_blocker")):
                host_blocked_attempt = attempt
                break

        if passed_val is not None:
            locked = await step_probe_lock(env=env, source=source, bundle_source=passed_val)
            return locked.data

        if epoch == ctx.reopen_epoch:
            val_data = last_validation.data if isinstance(getattr(last_validation, "data", None), Mapping) else {}
            phase = str(val_data.get("phase") or "validation")
            if host_blocked_attempt:
                await ctx.park(
                    f"host probe preparation blocked by host environment ({phase})",
                    report={
                        "blocker": "host_probe_environment_blocked",
                        "attempts": host_blocked_attempt,
                        "epoch": epoch,
                        "phase": phase,
                        "errors": list(val_data.get("errors") or ()),
                        "extra_feedback": extra_feedback or None,
                    },
                )
            await ctx.park(
                f"host probe preparation failed after {MAX_PROBE_ADAPT_ATTEMPTS} adaptation attempts",
                report={
                    "blocker": "host_probe_adaptation_exhausted",
                    "attempts": MAX_PROBE_ADAPT_ATTEMPTS,
                    "epoch": epoch,
                    "phase": phase,
                    "errors": list(val_data.get("errors") or ()),
                    "extra_feedback": extra_feedback or None,
                },
            )
    raise RuntimeError("probe_prepare_pipeline exited without locking or parking")


async def _environment_with_repair(ctx: WorkflowContext, src: Any, rework_limit: int):
    """Apply only new host-approved changes and revalidate before downstream work."""
    attempted: list[str] = []
    with ctx.inline_faults(True):
        env = await step_environment(source=src)
    while not env.ok:
        error = env.fault.error or {}
        diagnostic = str(error.get("message", ""))
        match = re.match(r"environment_([a-z_]+): ", diagnostic)
        if error.get("type") != "EnvironmentFailure" or not match:
            await ctx.dispatch_fault(env.fault)
        category = match.group(1)
        allowed = [a for a in ACTIONS.get(category, ()) if a not in attempted]
        if "repo.maven.apache.org" not in diagnostic:
            allowed = [a for a in allowed if a != "central_mirror"]
        if "offline_cache" in attempted:
            allowed = [a for a in allowed if a in ("private_jdk", "alternate_launcher", "conservative_gradle")]
        if "refresh_dependencies" in attempted and "offline_cache" in allowed:
            allowed.remove("offline_cache")
        if allowed and len(attempted) < min(rework_limit, 2):
            key = f"e{ctx.reopen_epoch}_r{len(attempted) + 1}"
            choice = await role_environment_repair[key](
                diagnostic=diagnostic[:3000], attempted=list(attempted), allowed_actions=allowed,
            )
            action = choice.data.get("action")
            if action in allowed:
                attempted.append(action)
                with ctx.inline_faults(True):
                    env = await step_environment[key](source=src, repairs=list(attempted))
                continue

        decision = await ctx.supervise(env.fault)
        await ctx.park(
            f"environment preparation blocked ({category})",
            report={"blocker": "environment_" + category, "attempted": attempted, "diagnostic": diagnostic},
            fault=env.fault, decision=decision,
        )
    return env


@workflow(
    supervision=SupervisionPolicy(
        supervisor=role_supervisor,
        every_assignments=8,
        max_retries=2,
        escalation_supervisor=role_supervisor,
        escalation_trigger=modport_escalation_trigger,
        incident_enricher=enrich_modport_supervision_incident,
    )
)
async def modport_migration_workflow(ctx: WorkflowContext, request: dict[str, Any] | None = None) -> dict[str, Any]:
    req_map = dict(request or {})
    mode = str(req_map.get("workflow_mode") or "migration")
    scope = str(req_map.get("validation_scope") or "full")
    handoff_candidate = bool(req_map.get("handoff_candidate", False))
    rework_limit = _rework_limit(req_map)
    if "adaptive_probe" in req_map:
        adaptive_probe = bool(req_map["adaptive_probe"])
    else:
        adaptive_probe = (
            not bool(req_map.get("_modport_native_envelope"))
            and mode in {"migration", "artifact_verification"}
            and scope != "compile_package"
        )

    if mode == "artifact_verification":
        src = await step_source(req_map)
        env = await _environment_with_repair(ctx, src, rework_limit)
        probe_kwargs: dict[str, Any] = {}
        if adaptive_probe:
            probe_kwargs["probe"] = await subwf_probe_prepare(env=env, source=src)
        executed = await step_target_verify(source=src, env=env, **probe_kwargs)
        report = await step_artifact_test_report(executed=executed, source=src, env=env)
        return report.data

    if mode == "skill_generation":
        src = await step_source(req_map)
        env = await _environment_with_repair(ctx, src, rework_limit)
        lookup = await step_skill_lookup(source=src, env=env)
        req_skill = str(req_map.get("skill_kind") or "").strip()
        raw_kinds = lookup.data.get("requested_kinds") if isinstance(lookup.data, Mapping) else None
        valid_lookup_kinds = [str(k) for k in (raw_kinds or ()) if str(k) in ("platform", "java")]
        if valid_lookup_kinds:
            kinds = [k for k in valid_lookup_kinds if req_skill not in ("platform", "java") or k == req_skill] or [req_skill]
        elif req_skill in ("platform", "java"):
            kinds = [req_skill]
        else:
            kinds = ["platform", "java"]
        base_skill_reworks = min(rework_limit, 4) if rework_limit > 0 else (1 if ctx.reopen_epoch > 0 else 0)
        diffs: list[Any] = []
        for kind in kinds:
            skill_faults = ctx.counter(f"{kind}_skill_faults", reset_on_reopen=True)
            skill_reworks = ctx.counter(f"{kind}_skill_reworks", reset_on_reopen=True)
            skill_stagnant = ctx.counter(f"{kind}_skill_stagnant", reset_on_reopen=True)
            skill_targets = ctx.var(f"{kind}_skill_targets", {}, reset_on_reopen=True)
            skill_tokens = ctx.var(f"{kind}_skill_tokens", [], reset_on_reopen=True)
            for s_turn in ctx.converge(f"{kind}_skill_convergence", inline_faults=True):
                s_diff = await role_skill_diff[kind](lookup=lookup, env=env, kind=kind)
                if not s_diff.ok:
                    await _handle_loop_fault(s_turn, s_diff.fault, counter=skill_faults, max_faults=6, label="skill_faults")
                    continue
                s_verdict = await s_turn.review(
                    role_skill_review[kind], candidate=s_diff, lookup=lookup, kind=kind,
                    allow_rework=(base_skill_reworks > 0),
                    allow_audit=(int(skill_reworks) < base_skill_reworks),
                )
                if s_verdict.fault is not None:
                    await _handle_loop_fault(s_turn, s_verdict.fault, counter=skill_faults, max_faults=6, label="skill_faults")
                    continue
                if s_verdict.ok:
                    await s_turn.apply(s_verdict)
                    break
                if s_verdict.action == "rework":
                    await _meter_review_rework_or_park(
                        ctx, s_turn, s_verdict,
                        review_reworks=skill_reworks, max_review_reworks=base_skill_reworks,
                        stagnant_reviews=skill_stagnant, max_stagnant_reviews=2,
                        target_reworks=skill_targets, per_target_cap=None,
                        reviewed_tokens=skill_tokens, extra_counts={"skill_faults": int(skill_faults)},
                        fallback_artifacts=True,
                    )
                await s_turn.apply(s_verdict)
            diffs.append(s_diff)
        published = await step_skill_publish(lookup=lookup, diffs=diffs)
        return published.data

    src = await step_source(req_map)
    env = await _environment_with_repair(ctx, src, rework_limit)
    # Launch target-version probe preparation concurrently after environment; join only before target_verify.
    probe_ticket = subwf_probe_prepare(env=env, source=src) if adaptive_probe else None

    if handoff_candidate:
        max_review_reworks = rework_limit if rework_limit > 0 else (1 if ctx.reopen_epoch > 0 else 0)
        max_fault_reworks = max(8, max_review_reworks * 3)
        build_faults = ctx.counter("dev_build_faults", reset_on_reopen=True)
        verify_faults = ctx.counter("dev_verify_faults", reset_on_reopen=True)
        review_reworks = ctx.counter("dev_review_reworks", reset_on_reopen=True)
        stagnant_reviews = ctx.counter("dev_stagnant_reviews", reset_on_reopen=True)
        target_reworks = ctx.var("dev_target_reworks", {}, reset_on_reopen=True)
        reviewed_shas = ctx.var("dev_reviewed_shas", [], reset_on_reopen=True)
        for turn in ctx.converge("development_convergence", inline_faults=True):
            cleaned = await role_coder["__integrate__"](env=env, unit="__integrate__", source=src, base_commit=src)
            if not cleaned.ok:
                await _handle_loop_fault(turn, cleaned.fault, counter=build_faults, max_faults=max_fault_reworks, label="build_faults")
                continue
            build_snap = await step_target_integrate_build(
                candidate=cleaned, env=env, source=src, base_commit=cleaned, allow_soft_build_failure=False,
            )
            if not build_snap.ok:
                await _handle_loop_fault(turn, build_snap.fault, counter=build_faults, max_faults=max_fault_reworks, label="build_faults")
                continue
            probe_kwargs = {}
            if probe_ticket is not None:
                probe_snap = await probe_ticket
                if not probe_snap.ok:
                    await _handle_loop_fault(turn, probe_snap.fault, counter=verify_faults, max_faults=max_fault_reworks, label="verify_faults")
                    continue
                probe_kwargs["probe"] = probe_snap
            verify_snap = await step_target_verify(
                source=src, env=env, build=build_snap, scope=scope, base_commit=build_snap, **probe_kwargs,
            )
            if not verify_snap.ok:
                await _handle_loop_fault(turn, verify_snap.fault, counter=verify_faults, max_faults=max_fault_reworks, label="verify_faults")
                continue
            verdict = await turn.review(
                role_code_review, build=build_snap, verify=verify_snap, candidate=cleaned, base_commit=build_snap,
                allow_rework=(max_review_reworks > 0), allow_audit=(int(review_reworks) < max_review_reworks),
            )
            if verdict.fault is not None:
                await _handle_loop_fault(turn, verdict.fault, counter=verify_faults, max_faults=max_fault_reworks, label="verify_faults")
                continue
            if verdict.ok:
                await turn.apply(verdict)
                break
            if verdict.action == "rework":
                await _meter_review_rework_or_park(
                    ctx, turn, verdict,
                    review_reworks=review_reworks, max_review_reworks=max_review_reworks,
                    stagnant_reviews=stagnant_reviews, max_stagnant_reviews=3,
                    target_reworks=target_reworks, per_target_cap=None,
                    reviewed_tokens=reviewed_shas,
                    extra_counts={"build_faults": int(build_faults), "verify_faults": int(verify_faults)},
                )
            await turn.apply(verdict)
        delivered = await step_delivery(
            source=src, env=env, build=build_snap, verify=verify_snap, base_commit=build_snap,
        )
        return delivered.data

    # Host deterministic bootstrap: skills + scan + codemod + topology + MDK skeleton
    cprep = await step_codemod_prepare(source=src, env=env)

    # Session Domain 1: architect continuous session ("{run_id}:shared:architect") across env_adapt -> plan_author
    arch_env = await role_architect["env_adapt"](codemod=cprep, env=env, source=src, base_commit=cprep)
    inventory = await step_compile_inventory(
        arch_env=arch_env, codemod=cprep, env=env, source=src, base_commit=arch_env,
    )
    arch_plan = await role_architect["plan_author"](
        inventory=inventory, env=env, codemod=cprep, base_commit=arch_env,
    )
    impl = await step_plan_lock(plan=arch_plan, inventory=inventory, env=env, base_commit=arch_env)

    # Session Domain 2 & 3: coder (1-unit fast path or N-unit DAG + on-demand integrate) -> target_verify -> code_review
    unit_specs = list(impl.data["tasks"])
    unit_ids = [str(u["id"]) for u in unit_specs]
    coder_tickets: dict[str, Any] = {}
    for spec in unit_specs:
        uid = str(spec["id"])
        dep_ts = [coder_tickets[d] for d in (spec.get("dependencies") or ()) if d in coder_tickets]
        coder_tickets[uid] = role_coder[uid](impl=impl, deps=dep_ts, env=env, unit=uid, base=arch_env)
    ordered = [coder_tickets[uid] for uid in unit_ids]

    macro_cap = min(rework_limit, 4 + max(0, len(unit_ids) - 2)) if rework_limit > 0 else (1 if ctx.reopen_epoch > 0 else 0)
    per_target_cap = None if len(unit_ids) <= 1 else min(max(4, (1 + macro_cap + 1) // 2), 1 + macro_cap)
    max_fault_reworks = max(8, macro_cap * 3)
    build_faults = ctx.counter("dev_build_faults", reset_on_reopen=True)
    verify_faults = ctx.counter("dev_verify_faults", reset_on_reopen=True)
    review_reworks = ctx.counter("dev_review_reworks", reset_on_reopen=True)
    stagnant_reviews = ctx.counter("dev_stagnant_reviews", reset_on_reopen=True)
    target_reworks = ctx.var("dev_target_reworks", {}, reset_on_reopen=True)
    reviewed_shas = ctx.var("dev_reviewed_shas", [], reset_on_reopen=True)
    for turn in ctx.converge("development_convergence", inline_faults=True):
        coder_snaps = await ctx.all(ordered)
        if not coder_snaps.ok:
            await _handle_loop_fault(turn, coder_snaps.fault, counter=build_faults, max_faults=max_fault_reworks, label="build_faults")
            continue
        soft_merge = len(unit_ids) > 1
        first_build = await step_target_integrate_build(
            env=env,
            source=src,
            impl=impl,
            coders=ordered,
            units=unit_ids,
            base=arch_env,
            base_commit=arch_env,
            allow_soft_build_failure=soft_merge,
        )
        if not first_build.ok:
            await _handle_loop_fault(turn, first_build.fault, counter=build_faults, max_faults=max_fault_reworks, label="build_faults")
            continue
        if bool(first_build.data.get("needs_integration_fix")):
            int_fix = await role_coder["__integrate__"](
                integrated=first_build,
                impl=impl,
                env=env,
                unit="__integrate__",
                base_commit=first_build,
            )
            if not int_fix.ok:
                await _handle_loop_fault(turn, int_fix.fault, counter=build_faults, max_faults=max_fault_reworks, label="build_faults")
                continue
            build_snap = await step_target_integrate_build(
                candidate=int_fix,
                env=env,
                source=src,
                units=unit_ids,
                base_commit=int_fix,
                allow_soft_build_failure=False,
            )
            if not build_snap.ok:
                await _handle_loop_fault(turn, build_snap.fault, counter=build_faults, max_faults=max_fault_reworks, label="build_faults")
                continue
        else:
            build_snap = first_build
        probe_kwargs = {}
        if probe_ticket is not None:
            probe_snap = await probe_ticket
            if not probe_snap.ok:
                await _handle_loop_fault(turn, probe_snap.fault, counter=verify_faults, max_faults=max_fault_reworks, label="verify_faults")
                continue
            probe_kwargs["probe"] = probe_snap
        verify_snap = await step_target_verify(
            source=src, env=env, build=build_snap, scope=scope, base_commit=build_snap, **probe_kwargs,
        )
        if not verify_snap.ok:
            await _handle_loop_fault(turn, verify_snap.fault, counter=verify_faults, max_faults=max_fault_reworks, label="verify_faults")
            continue
        verdict = await turn.review(
            role_code_review, build=build_snap, verify=verify_snap, coders=coder_snaps, base_commit=build_snap,
            allow_rework=(macro_cap > 0), allow_audit=(int(review_reworks) < macro_cap),
        )
        if verdict.fault is not None:
            await _handle_loop_fault(turn, verdict.fault, counter=verify_faults, max_faults=max_fault_reworks, label="verify_faults")
            continue
        if verdict.ok:
            await turn.apply(verdict)
            break
        if verdict.action == "rework":
            await _meter_review_rework_or_park(
                ctx, turn, verdict,
                review_reworks=review_reworks, max_review_reworks=macro_cap,
                stagnant_reviews=stagnant_reviews, max_stagnant_reviews=3,
                target_reworks=target_reworks, per_target_cap=per_target_cap,
                reviewed_tokens=reviewed_shas,
                extra_counts={"build_faults": int(build_faults), "verify_faults": int(verify_faults)},
            )
        await turn.apply(verdict)

    delivered = await step_delivery(
        source=src, env=env, build=build_snap, verify=verify_snap, base_commit=build_snap,
    )
    return delivered.data


def build_supervised_workflow(*, deadline: float | None = None, max_retries: int = 2, every_assignments: int | None = 8) -> WorkflowDefinition:
    policy = SupervisionPolicy(
        supervisor=role_supervisor,
        every_assignments=every_assignments,
        max_retries=max_retries,
        deadline=deadline,
        escalation_supervisor=role_supervisor,
        escalation_trigger=modport_escalation_trigger,
        incident_enricher=enrich_modport_supervision_incident,
    )
    return WorkflowDefinition(modport_migration_workflow.fn, name=modport_migration_workflow.name, supervision=policy)


def open_modport_workflow_engine(
    run_dir: str | Path, *, handlers: Mapping[str, Callable[..., Any]] | None = None,
    agent_app: Any = None, max_workers: int = 8, enable_dbos: bool = False,
) -> WorkflowEngine:
    state_dir = sdk_state_dir(run_dir)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_dir.chmod(0o700)
    return WorkflowEngine(state_dir, handlers=handlers, agent_app=agent_app, max_workers=max_workers, enable_dbos=enable_dbos)
