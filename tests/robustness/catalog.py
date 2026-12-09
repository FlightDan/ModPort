"""Bounded current-path tests; retired workflows are not discovered implicitly."""
from dataclasses import dataclass
import unittest

from .api_fault_matrix import api_fault_suite
from .handoff_matrix import handoff_contract_suite
from .matrix import boundary_suite
from .sdk_matrix import sdk_boundary_suite
from .incidents import validate_catalog


@dataclass(frozen=True)
class Group:
    family: str
    layer: str
    selectors: tuple[str, ...]


GROUPS = (
    Group('framework', 'evidence_reporting', (
        'test_robustness_framework',
        'test_models_and_contracts.ModelsTests.test_manifest_uses_sdk_schema_and_rejects_old_schema')),
    Group('mode', 'hard_gates_and_manifest', (
        'test_probes_and_manifest_alignment.ManifestAlignmentTests',
        'test_probes_and_manifest_alignment.NeoForgeProbeTests',
        'test_artifact_handoff_and_verification.ArtifactVerificationWorkflowTests')),
    Group('handoff', 'producer_consumer', (
        'test_handoff_contracts',)),
    Group('concurrency', 'host_routing', (
        'test_sdk09_workflows.SDK09WorkflowIntegrationTests',)),
    Group('settlement', 'business_settlement', (
        'test_workflow_compilation.CompilePackageCompletionTests',
        'test_probes_and_manifest_alignment.SourceCompileProbeTests.test_current_compile_probe_consumes_locked_shared_java')),
    Group('launch', 'host_supervision', (
        'test_runner_and_watchdog.PartialLaunchTests',
        'test_runner_and_watchdog.DriverBootstrapTests')),
    Group('incident', 'recorded_failure_sequence', (
        'test_agent_control.MountedAgentControlTests',
        'test_upstream_api_faults.AgentFailureDetailTests',
        'test_upstream_api_faults.UpstreamAPIFaultInjectionTests',
        'test_workflow_compilation.ExecutionBudgetTests',
        'test_development_and_cleanup.FinalGateBreakerTests',
        'test_runner_and_watchdog.MissingWorkerCleanupTests',
        'test_audit_and_telemetry.ProcessRuntimeTests',
        'test_runner_and_watchdog.ManagedContinuationTests')),
)
FAMILIES = ('boundary', 'sdk_boundary', 'handoff_contract', 'api_fault', *(group.family for group in GROUPS))


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def build_suite(families):
    selected = set(families)
    unknown = selected - set(FAMILIES)
    if unknown:
        raise ValueError('unknown robustness families: ' + ', '.join(sorted(unknown)))
    cases = []
    if 'boundary' in selected:
        cases.extend(flatten(boundary_suite()))
    if 'sdk_boundary' in selected:
        cases.extend(flatten(sdk_boundary_suite()))
    if 'handoff_contract' in selected:
        cases.extend(flatten(handoff_contract_suite()))
    if 'api_fault' in selected:
        cases.extend(flatten(api_fault_suite()))
    for group in GROUPS:
        if group.family not in selected:
            continue
        loader = unittest.TestLoader()
        loaded = loader.loadTestsFromNames(group.selectors)
        if loader.errors:
            raise ValueError('robustness catalog could not load:\n' + '\n'.join(loader.errors))
        for case in flatten(loaded):
            case.family, case.layer = group.family, group.layer
            cases.append(case)
    identities = [case.id() for case in cases]
    if len(identities) != len(set(identities)):
        raise ValueError('robustness catalog contains duplicate test identities')
    if selected == set(FAMILIES):
        validate_catalog(identities)
    return unittest.TestSuite(cases)
