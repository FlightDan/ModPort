"""Real incident triggers mapped to executable, current-workflow regressions.

Evidence paths document where a trigger was observed. Tests use isolated generic
fixtures, never reopen those historical Runs, and do not require the evidence
directory to exist. Selection and execution are separate coverage states.
"""
from dataclasses import dataclass
from functools import lru_cache
import unittest


@dataclass(frozen=True)
class Incident:
    incident_id: str
    trigger: str
    evidence: tuple[str, ...]
    selectors: tuple[str, ...]


INCIDENTS = (
    Incident('provisional-compile-locked-shared-java',
        'Environment preparation locks Java in shared Gradle storage. The provisional '
        'compile consumer must use that launcher when no Run-private cache exists.',
        ('runs/hyperbox-v143-20261122/instances/desktop-6b24a3f049754fdbbca0143839678190/'
         'artifacts/executions/desktop-6b24a3f049754fdbbca0143839678190:early_compile:2/receipt.json',), (
            'test_probes_and_manifest_alignment.SourceCompileProbeTests.test_current_compile_probe_consumes_locked_shared_java',)),
    Incident('supervisor-role-custody',
        'A normally returned supervisor has only a nested stopped session; the next role '
        'preparation fails before model entry and must retain the actual previous writer.',
        ('devdoc/validation/check-20261030T0600Z/RESULTS.md',), (
            'test_handoff_contracts.HandoffAndWaitRecoveryTests',
            'test_development_and_cleanup.FinalGateBreakerTests')),
    Incident('persistent-launch-readiness',
        'A durable launch is admitted but misses its entry observation window; '
        'confirmation must preserve the same driver/watchdog and original failure.',
        ('devdoc/validation/check-20261029T1954Z/RESULTS.md',), (
            'test_runner_and_watchdog.WatchdogServiceTests.test_service_start_failure_is_visible_in_receipt',
            'test_runner_and_watchdog.WatchdogServiceTests.test_actual_process_handshake_rejects_marker_after_process_exit')),
    Incident('managed-test-role-session',
        'A test author or reviewer resumes a selected stopped session under a fresh '
        'SDK execution budget. A returned child failure retains its original cause.',
        ('devdoc/ROBUSTNESS_TESTING.md#sdk-081-接入回归', 'devdoc/SDK_DEFECTS.md'), (
            'test_agent_control.MountedAgentControlTests.test_goal_validator_same_session_resume_and_cross_role_rejection',
            'test_upstream_api_faults.AgentFailureDetailTests.test_preserves_sdk_handler_error_and_redacts_credentials')),
    Incident('claimed-execution-preentry-timeout',
        'Claim diagnostics, delivery readback or entry budget admission fails before '
        'the handler starts. The original lease must publish its bounded failure.',
        ('devdoc/SDK_DEFECTS.md#2026-11-19',), (
            'test_workflow_compilation.ExecutionBudgetTests.test_absolute_deadline_api_applies_reserve_once_and_bounds_remaining_timeout',)),
    Incident('late-parent-and-effect-settlement',
        'A worker returns or parks an effect before its parent confirms settlement. '
        'Recovery needs the original budget sample and matching effect evidence.',
        ('devdoc/SDK_DEFECTS.md#2026-11-19',), (
            'test_sdk09_workflows.SDK09WorkflowIntegrationTests.test_production_migration_operations_end_to_end_parallel_dag_rework_and_supervision',)),
    Incident('late-or-missing-original-worker-cleanup',
        'Cancellation is delivered while the exact worker tree proof is delayed '
        'or unavailable. Only matching original cleanup may release custody.',
        ('devdoc/SDK_DEFECTS.md#2026-11-19', 'devdoc/SDK_DEFECTS.md#2026-11-20'), (
            'test_desktop_and_platform.HostDriverStopTests.test_stop_retains_bound_containment_before_unlink_and_reader_survives_unload',
            'test_desktop_and_platform.HostDriverStopTests.test_unconfirmed_stop_preserves_unknown_and_does_not_prevent_disable')),
    Incident('agent-invocation-wait-and-stream',
        'Agent IPC must return the specified invocation while its Run is still '
        'open, and provider streaming must close after revocation or accept failure.',
        ('devdoc/SDK_DEFECTS.md', 'build/sdk-release/0.8.1/source/CHANGELOG.md#081'), (
            'test_agent_control.MountedAgentControlTests.test_live_opencode_1_19_6_loopback_and_supervisor_readonly_cache_mounts',)),
    Incident('linux-owner-loss-cleanup-handoff',
        'The Runtime exits after cancelling a worker. The exact Linux containment proof '
        'must survive and reach the serial author and the nested workspace consumer.',
        ('devdoc/SDK_DEFECTS.md#2026-11-21',), (
            'test_audit_and_telemetry.ProcessRuntimeTests.test_timeout_kills_external_writer_and_keeps_effect_uncertain',)),
    Incident('cancelled-outer-author-retains-native-owner',
        'Outer author cancellation can leave its native workspace owner unresolved. '
        'Preserve the old workspace, rotate only the selected replacement, and allow '
        'public app shutdown to finish after its exact cleanup becomes available.',
        ('devdoc/SDK_DEFECTS.md#2026-11-19', 'devdoc/SDK_DEFECTS.md#2026-11-21'), (
            'test_agent_control.MountedAgentControlTests.test_single_mounted_engine_covers_parallel_coders_tests_and_cleanup_without_scoped_split',)),
    Incident('managed-revision-preserves-predecessor-custody',
        'A resumed managed generation uses the live host lease for policy commits '
        'and keeps automatic settlement within that generation.',
        ('devdoc/SDK_DEFECTS.md#2026-11-21',), (
            'test_runner_and_watchdog.ManagedContinuationTests',)),
    Incident('degenerate-empty-list-stage-handoff',
        'Upstream snapshots/outputs arrive as [] or omit details/dependencies across stage boundaries; '
        'normalizers, inventory, bridge, review, cleanup, and supervisor must stay isolated and fail closed.',
        ('runs/hyperbox-2.0.0-native-sdk09-20261207', 'devdoc/SDK_DEFECTS.md'), (
            'test_handoff_contracts.HandoffContractMatrixTests',)),
    Incident('upstream-sse-truncation-and-empty-turn-wire-faults',
        'Upstream LLM endpoints return empty 200 SSE streams, truncated JSON/tool_calls, empty content '
        'HTTP 400 Range errors, or 429 hard monthly quota exhaustion requiring protocol retry and fallback.',
        ('runs/hyperbox-2.0.0-native-sdk09-20261207', 'devdoc/SDK_DEFECTS.md'), (
            'test_upstream_api_faults.UpstreamAPIFaultInjectionTests',)),
)


def _flatten(suite):
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from _flatten(case)
        else:
            yield case


@lru_cache(maxsize=1)
def requirements():
    """Resolve explicit selectors only; missing or renamed regressions fail loudly."""
    ids = [item.incident_id for item in INCIDENTS]
    if len(ids) != len(set(ids)):
        raise ValueError('duplicate robustness incident identity')
    resolved = []
    for incident in INCIDENTS:
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromNames(incident.selectors)
        if loader.errors:
            raise ValueError('incident regression could not load: ' + incident.incident_id +
                             '\n' + '\n'.join(loader.errors))
        tests = tuple(sorted({case.id() for case in _flatten(suite)}))
        if not tests:
            raise ValueError('incident has no executable regression: ' + incident.incident_id)
        resolved.append((incident, tests))
    return tuple(resolved)


def validate_catalog(identities):
    available = set(identities)
    missing = {incident.incident_id: sorted(set(tests) - available)
               for incident, tests in requirements() if set(tests) - available}
    if missing:
        raise ValueError('incident regressions missing from robustness catalog: ' + str(missing))


def coverage(records, *, planned=False):
    """Only every required, selected, actually passed test establishes a pass."""
    rows = []
    for incident, tests in requirements():
        selected = [test for test in tests if test in records]
        missing = sorted(set(tests) - records.keys())
        states = {records[test]['status'] for test in selected}
        fixture_issues = [key for key, record in records.items()
                          if record['status'] != 'passed'
                          and set(record.get('affected_tests', ())) & set(tests)]
        if (any(records[key]['status'] == 'error' for key in fixture_issues)
                or states & {'failed', 'error', 'unexpected_success', 'expected_failure'}):
            status = 'failed'
        elif not selected:
            status = 'not_selected'
        elif missing:
            status = 'partial_selection'
        elif fixture_issues:
            status = 'incomplete'
        elif states == {'passed'}:
            status = 'passed'
        elif planned:
            status = 'planned'
        else:
            status = 'incomplete'
        rows.append({'incident_id': incident.incident_id, 'trigger': incident.trigger,
            'source_evidence': list(incident.evidence), 'status': status,
            'required_tests': list(tests), 'selected_tests': selected, 'missing_tests': missing,
            'fixture_issues': fixture_issues})
    return rows
