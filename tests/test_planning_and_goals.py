"""Execution planning schema, issue coverage, goal planning/validation, and working goal tests."""
from __future__ import annotations

# --- Source: test_goal_planning.py ---
import copy

import json

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport.goal_planning import GOAL_PROMPT, step_goal_prepare, validate_goal
from tests.support.builders import make_run_root, make_step_context

def sample():
    task = {'id': 'one', 'objective': 'Write valid metadata', 'owned_paths': ['metadata'],
            'dependencies': [], 'acceptance': ['Metadata is valid JSON'],
            'validation_checks': [{'id': 'metadata-json', 'type': 'json_valid', 'path': 'metadata/output.json',
                                   'acceptance': ['Metadata is valid JSON']}]}
    context = {str(i): {'path': f'context-{i}.json'} for i in range(4)}
    goal = {'task_id': 'one', 'objective': 'Write valid metadata',
            'owned_paths': ['metadata'], 'dependencies': [], 'acceptance': task['acceptance'][:],
            'context_refs': context, 'stop_conditions': ['All frozen checks pass'],
            'acceptance_report': '.modport/goal-reports/report.json',
            'checks': [{'id': 'metadata-json', 'type': 'json_valid', 'path': 'metadata/output.json',
                        'acceptance': task['acceptance'][:]}]}
    return task, context, goal

class GoalPlanningTests(unittest.TestCase):
    def test_gates_disabled_uses_task_as_advisory_goal_without_check_schema_gate(self):
        task, _, _ = sample()
        task.update(owned_paths=['src/main/java'], acceptance=[],
                    validation_checks=[{'type': 'unknown', 'path': '../diagnostic'}])
        goal = validate_goal({}, task, {}, require_double_check=True, gates_disabled=True)
        self.assertEqual(['src/main/java'], goal['owned_paths'])
        self.assertEqual([], goal['acceptance'])
        self.assertEqual(task['validation_checks'], goal['checks'])
        self.assertEqual('.modport/goal-reports/report.json', goal['acceptance_report'])

    def test_step_goal_prepare_projects_unit_goal_and_dependency_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root, sha = make_run_root(Path(directory), run_id='goal-prep')
            task, _, _ = sample()
            plan_doc = {
                'tasks': [
                    {'id': 'dep0', 'objective': 'Prepare base', 'owned_paths': ['base'], 'dependencies': [], 'acceptance': ['Base ready']},
                    {**task, 'dependencies': ['dep0']},
                ]
            }
            ctx = make_step_context(
                root, ticket_id='goal_prepare.one', role='goal_prepare', base_sha=sha,
                input_artifacts={'development_plan': (json.dumps(plan_doc), '.modport/in/development-plan.json')},
            )
            out = step_goal_prepare.fn(
                ctx, impl={'tasks': plan_doc['tasks']}, plan={},
                deps=[{'unit': 'dep0', 'status': 'completed', 'touched_files': ['base/A.java']}],
                unit='one',
            )
            self.assertEqual('one', out['task_id'])
            self.assertEqual(['metadata'], out['owned_paths'])
            self.assertEqual(1, out['acceptance_count'])
            self.assertEqual(1, out['check_count'])
            goal_doc = json.loads((ctx.workspace / '.modport/out/coder-goal.json').read_text(encoding='utf-8'))
            self.assertEqual(['dep0'], goal_doc['dependencies'])
            self.assertEqual([{'unit': 'dep0', 'status': 'completed', 'touched_files': ['base/A.java']}], goal_doc['dependency_outputs'])
            self.assertIn('assigned coder', GOAL_PROMPT)

            with self.assertRaisesRegex(ValueError, 'not present'):
                step_goal_prepare.fn(ctx, impl={'tasks': plan_doc['tasks']}, plan={}, deps=[], unit='missing_unit')

    def test_rejects_changed_boundary_criteria_context_and_unmapped_criteria(self):
        task, context, goal = sample()
        for key, value in [('owned_paths', ['other']), ('dependencies', ['other']),
                           ('acceptance', ['Waived']), ('context_refs', {}), ('checks', [])]:
            with self.subTest(key=key), self.assertRaises(Exception):
                validate_goal({**goal, key: value}, task, context)

    def test_rejects_shell_and_escape_and_outside_ownership_checks(self):
        task, context, goal = sample()
        for change in [{'type': 'shell'}, {'path': '../secret'}, {'command': 'echo pass'}, {'path': 'unowned/file.json'}]:
            bad = copy.deepcopy(goal)
            bad['checks'][0].update(change)
            with self.subTest(change=change), self.assertRaises(Exception):
                validate_goal(bad, task, context)

    def test_double_check_requires_frozen_validation_checks_and_full_criterion_coverage(self):
        task, context, goal = sample()
        unreviewed = {k: v for k, v in task.items() if k != 'validation_checks'}
        with self.assertRaisesRegex(ValueError, 'frozen validation_checks'):
            validate_goal(goal, unreviewed, context, require_double_check=True)

        task['acceptance'].append('Existing metadata behavior is preserved')
        goal['acceptance'] = task['acceptance'][:]
        with self.assertRaisesRegex(ValueError, 'drop source acceptance'):
            validate_goal(goal, task, context, require_double_check=True)
        goal['checks'].append({
            'id': 'regression', 'type': 'gradle_regression', 'tasks': [':test'],
            'reports': ['build/test-results/test/TEST-Metadata.xml'],
            'acceptance': [task['acceptance'][1]],
        })
        task['validation_checks'] = copy.deepcopy(goal['checks'])
        result = validate_goal(goal, task, context, require_double_check=True)
        self.assertEqual(['json_valid', 'gradle_regression'], [c['type'] for c in result['checks']])


# --- Source: test_goal_validation.py ---
from modport.goal_validation import validate_goal_candidate

class GoalValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.task, self.context, self.goal = sample()
        (self.root / 'metadata').mkdir()
        (self.root / 'metadata/output.json').write_text('{}', encoding='utf-8')
        self.report = self.root / self.goal['acceptance_report']
        self.report.parent.mkdir(parents=True)
        self.write_report()

    def write_report(self, state='passed', refs=None, self_check=True):
        doc = {
            'acceptance': [{
                'criterion': self.task['acceptance'][0],
                'state': state,
                'evidence': refs if refs is not None else ['metadata-json'],
            }],
        }
        if self_check:
            doc['self_check'] = {
                'state': 'passed',
                'reviewed_paths': ['metadata/output.json'],
                'checks': [c['id'] for c in self.goal['checks']],
                'summary': 'Checked JSON syntax and task ownership.',
            }
        self.report.write_text(json.dumps(doc), encoding='utf-8')

    def validate(self, **kwargs):
        return validate_goal_candidate(self.root, self.goal, **kwargs)

    def test_failed_check_then_corrected_candidate_passes(self):
        (self.root / 'metadata/output.json').write_text('broken', encoding='utf-8')
        self.assertFalse(self.validate()['accepted'])
        (self.root / 'metadata/output.json').write_text('{}', encoding='utf-8')
        result = self.validate()
        self.assertTrue(result['accepted'], result)
        self.assertEqual(result['evidence']['scope'], 'task-check acceptance')

    def test_report_alone_or_pending_or_fake_evidence_never_passes(self):
        for state, refs in [('pending', ['metadata-json']), ('passed', ['invented']), ('passed', [])]:
            self.write_report(state, refs)
            self.assertFalse(self.validate()['accepted'])
        self.report.write_text('{"accepted":true}', encoding='utf-8')
        self.assertFalse(self.validate()['accepted'])

    def test_symlink_check_and_report_are_rejected(self):
        target = self.root / 'metadata/output.json'
        target.unlink()
        target.symlink_to(self.report)
        self.assertFalse(self.validate()['accepted'])
        target.unlink()
        target.write_text('{}', encoding='utf-8')
        self.report.unlink()
        self.report.symlink_to(target)
        self.assertFalse(self.validate()['accepted'])

    def test_python_is_compiled_without_execution(self):
        target = self.root / 'metadata/code.py'
        target.write_text("raise RuntimeError('must not execute')\n", encoding='utf-8')
        self.goal['checks'][0].update(type='python_syntax', path='metadata/code.py')
        self.write_report()
        self.goal['owned_paths'] = ['metadata']
        res = validate_goal_candidate(self.root, self.goal, changed_paths=['metadata/code.py'])
        self.assertFalse(res['accepted'])  # reviewed_paths did not include metadata/code.py yet
        doc = json.loads(self.report.read_text(encoding='utf-8'))
        doc['self_check']['reviewed_paths'] = ['metadata/code.py']
        self.report.write_text(json.dumps(doc), encoding='utf-8')
        self.assertTrue(validate_goal_candidate(self.root, self.goal, changed_paths=['metadata/code.py'])['accepted'])

    def test_regression_rejects_empty_failed_skipped_malformed_and_forged_totals(self):
        rel_xml = 'module/build/test-results/test/TEST-Suite.xml'
        self.goal['checks'][0] = {
            'id': 'metadata-json', 'type': 'gradle_regression',
            'tasks': [':module:test'], 'reports': [rel_xml],
            'acceptance': self.task['acceptance'],
        }
        self.write_report()
        xml_path = self.root / rel_xml
        xml_path.parent.mkdir(parents=True, exist_ok=True)
        bad_reports = [
            '<testsuite tests="0" failures="0" errors="0"/>',
            '<testsuite tests="1" failures="0" errors="0"/>',
            '<testsuite tests="1" failures="1" errors="0"><testcase><failure/></testcase></testsuite>',
            '<testsuite tests="1" failures="0" errors="1"><testcase><error/></testcase></testsuite>',
            '<testsuite tests="1" failures="0" errors="0" skipped="1"><testcase><skipped/></testcase></testsuite>',
            '<testsuite tests="1" failures="0" errors="0"><testcase><failure/></testcase></testsuite>',
            '<testsuite><testcase/></testsuite>',
            '<broken',
            '<!DOCTYPE x [<!ENTITY test "ok">]><testsuite/>',
        ]
        for report in bad_reports:
            with self.subTest(report=report):
                xml_path.write_text(report, encoding='utf-8')
                self.assertFalse(self.validate()['accepted'])

        passing = '<testsuite tests="1" failures="0" errors="0"><testcase name="behavior"/></testsuite>'
        xml_path.write_text(passing, encoding='utf-8')
        ok = self.validate()
        self.assertTrue(ok['accepted'], ok)
        self.assertEqual(1, ok['evidence']['checks']['metadata-json']['reports'][0]['tests'])

    def test_requires_complete_self_check_and_owned_reviewed_paths(self):
        self.write_report(self_check=False)
        self.assertFalse(self.validate()['accepted'])
        self.write_report(self_check=True)
        self.assertTrue(self.validate()['accepted'])
        report = json.loads(self.report.read_text(encoding='utf-8'))
        review = dict(report['self_check'])
        for key, value in [
            ('state', 'pending'),
            ('summary', ''),
            ('reviewed_paths', ['other/file']),
            ('checks', []),
            ('checks', ['metadata-json', 'fake']),
        ]:
            self.report.write_text(json.dumps({**report, 'self_check': {**review, key: value}}), encoding='utf-8')
            with self.subTest(key=key, value=value):
                self.assertFalse(self.validate()['accepted'])


# --- Source: test_goal_regression_evidence.py ---
import json

from pathlib import Path

import tempfile

import unittest

from modport.regression_evidence import install_gradle_test_listener, validate_gradle_test_execution

class GradleExecutionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.nonce = 'a' * 64
        self.script, self.report = install_gradle_test_listener(self.root, self.nonce)
        self.check = {'tasks': [':test'], 'reports': ['build/test-results/test/TEST-Behavior.xml']}
        self.record = {'nonce': self.nonce, 'tasks': {':test': {'executed': True, 'tests': 1,
                       'failures': 0, 'skipped': 0, 'report_directory': '/workspace/build/test-results/test'}}}

    def validate(self):
        return validate_gradle_test_execution(self.root, self.check, self.report, self.nonce)

    def test_execution_record_must_be_present_fresh_and_nonce_bound(self):
        with self.assertRaises(ValueError):
            self.validate()
        path = self.root / self.report
        path.write_text(json.dumps(self.record))
        self.assertEqual(self.validate()['tasks'][':test']['reports'], self.check['reports'])
        self.record['nonce'] = 'b' * 64
        path.write_text(json.dumps(self.record))
        with self.assertRaisesRegex(ValueError, 'nonce'):
            self.validate()
        with self.assertRaisesRegex(ValueError, 'fresh'):
            install_gradle_test_listener(self.root, self.nonce)

    def test_execution_record_symlink_is_rejected(self):
        original = self.root / 'other.json'
        original.write_text(json.dumps(self.record))
        (self.root / self.report).symlink_to(original)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.validate()

    def test_each_task_needs_distinct_report_output(self):
        self.record['tasks'][':otherTest'] = self.record['tasks'][':test']
        self.check['tasks'].append(':otherTest')
        (self.root / self.report).write_text(json.dumps(self.record))
        with self.assertRaisesRegex(ValueError, 'distinct'):
            self.validate()


# --- Source: test_planning_schema.py ---
import copy

import unittest

from modport.planning_schema import (
    FAILURE_ANALYSIS_TEMPLATE, PlanningValidationError, validate_failure_analysis,
)

class DiagnosisSchemaTests(unittest.TestCase):
    def test_template_satisfies_shared_type_contract(self):
        validate_failure_analysis({'failure_analysis': copy.deepcopy(FAILURE_ANALYSIS_TEMPLATE)})

    def test_field_errors_distinguish_missing_empty_and_wrong_types(self):
        cases = [
            ('previous_attempts_analysis', {}, 'invalid_type', 'object'),
            ('previous_attempts_analysis', [], 'invalid_type', 'array'),
            ('previous_attempts_analysis', None, 'invalid_type', 'null'),
            ('previous_attempts_analysis', '  ', 'empty_value', 'string'),
            ('cause', False, 'invalid_type', 'boolean'),
            ('unknowns', '', 'invalid_type', 'string'),
            ('evidence_refs', [], 'empty_value', 'array'),
            ('evidence_refs', ['alias', 'alias'], 'duplicate_value', 'array'),
        ]
        for field, value, code, actual in cases:
            with self.subTest(field=field, value=value):
                analysis = copy.deepcopy(FAILURE_ANALYSIS_TEMPLATE)
                analysis[field] = value
                with self.assertRaises(PlanningValidationError) as raised:
                    validate_failure_analysis({'failure_analysis': analysis})
                self.assertEqual('/failure_analysis/' + field, raised.exception.diagnostic['path'])
                self.assertEqual(code, raised.exception.diagnostic['code'])
                self.assertEqual(actual, raised.exception.diagnostic['actual_type'])
        analysis = copy.deepcopy(FAILURE_ANALYSIS_TEMPLATE)
        del analysis['previous_attempts_analysis']
        with self.assertRaises(PlanningValidationError) as raised:
            validate_failure_analysis({'failure_analysis': analysis})
        self.assertEqual('missing_field', raised.exception.diagnostic['code'])
        self.assertEqual('string', raised.exception.diagnostic['expected_type'])

    def test_nested_element_errors_identify_array_index(self):
        analysis = copy.deepcopy(FAILURE_ANALYSIS_TEMPLATE)
        analysis['unknowns'] = [{}]
        with self.assertRaises(PlanningValidationError) as raised:
            validate_failure_analysis({'failure_analysis': analysis})
        self.assertEqual('/failure_analysis/unknowns/0', raised.exception.diagnostic['path'])
        self.assertEqual('string', raised.exception.diagnostic['expected_type'])

class PlanningWireShapeTests(unittest.TestCase):
    def test_all_bad_acceptance_fields_reported_together(self):
        from modport.planning_schema import CHECKS_SCHEMA, validate_shape
        checks = [{'id': f'T{i}', 'type': 'json_valid', 'path': f'owned/{i}.json',
                   'acceptance': 'Exact criterion'} for i in range(5)]
        with self.assertRaises(PlanningValidationError) as raised:
            validate_shape(checks, CHECKS_SCHEMA, '/tasks/0/validation_checks')
        errors = raised.exception.diagnostics
        self.assertEqual(5, len(errors))
        self.assertEqual([f'/tasks/0/validation_checks/{i}/acceptance' for i in range(5)],
                         [error['path'] for error in errors])
        self.assertTrue(all(error['expected_type'] == 'array' for error in errors))
        for check in checks:
            check['acceptance'] = [check['acceptance']]
        validate_shape(checks, CHECKS_SCHEMA)

    def test_check_type_selects_exact_fields(self):
        from modport.planning_schema import CHECKS_SCHEMA, validate_shape
        variants = [('json_valid', {'path': 'owned/file.json'}),
                    ('gradle_tasks', {'tasks': [':test']}),
                    ('gradle_regression', {'tasks': [':test'], 'reports': ['build/TEST-Suite.xml']})]
        for kind, fields in variants:
            check = {'id': 'check', 'type': kind, 'acceptance': ['criterion'], **fields}
            validate_shape([check], CHECKS_SCHEMA)
            for field in fields:
                bad = {key: value for key, value in check.items() if key != field}
                with self.subTest(kind=kind, missing=field), self.assertRaises(PlanningValidationError):
                    validate_shape([bad], CHECKS_SCHEMA)
            wrong = 'path' if kind.startswith('gradle') else 'tasks'
            with self.subTest(kind=kind, extra=wrong), self.assertRaises(PlanningValidationError):
                validate_shape([{**check, wrong: 'unexpected'}], CHECKS_SCHEMA)

    def test_deferred_tasks_allow_empty_checks_but_immediate_requires_complexity(self):
        from modport.planning_schema import planning_shape, validate_shape
        task = {'id': 'later', 'kind': 'deferred', 'objective': 'Later verification',
                'inputs': ['source'], 'outputs': ['result'], 'issue_ids': ['I1'],
                'strategy_ids': ['S1'], 'dependencies': [], 'acceptance': ['criterion'],
                'owned_paths': [], 'validation_checks': []}
        validate_shape({'tasks': [task]}, planning_shape(2))
        task.update(kind='coder', owned_paths=['owned'], validation_checks=[
            {'id': 'check', 'type': 'json_valid', 'path': 'owned/file.json', 'acceptance': ['criterion']}])
        with self.assertRaises(PlanningValidationError) as raised:
            validate_shape({'tasks': [task]}, planning_shape(2))
        self.assertEqual('/tasks/0/complexity', raised.exception.diagnostic['path'])

    def test_review_decision_requires_its_own_fields(self):
        from modport.planning_schema import planning_shape, validate_shape
        for decision in ('parallel', 'sequential', 'replan'):
            with self.subTest(decision=decision), self.assertRaises(PlanningValidationError):
                validate_shape({'parallel_decision': decision, 'reason': 'Evidence'}, planning_shape(3))
        validate_shape({'parallel_decision': 'prepare_first', 'reason': 'Required interface'}, planning_shape(3))


# --- Source: test_plan_issue_coverage.py ---
import unittest

from modport.execution_plan import normalize_execution_plan, retain_inventory_issues

class IssueCoverageTests(unittest.TestCase):
    def test_omissions_remain_unresolved_without_creating_tasks(self):
        plan = normalize_execution_plan({'tasks': [{'id': 'one', 'objective': 'Fix issue a', 'dependencies': [], 'issue_ids': ['a', 'unknown']}]})
        facts = {'migration_inventory': {'issues': [{'issue_id': 'a'}, {'issue_id': 'b'}]}}
        result = retain_inventory_issues(plan, facts)
        self.assertEqual(['one'], [task['id'] for task in result['tasks']])
        self.assertEqual(['b'], result['issue_coverage']['omitted_issue_ids'])
        self.assertEqual(['unknown'], result['issue_coverage']['unknown_claim_ids'])
        self.assertFalse(result['issue_coverage']['resolution_verified'])
        self.assertEqual('b', result['unresolved_issues'][0]['host_issue']['issue_id'])
        dispatched = normalize_execution_plan(result)
        self.assertEqual(result['unresolved_issues'], dispatched['unresolved_issues'])
        self.assertEqual([{'issue_id': 'b'}], dispatched['tasks'][0]['unresolved_inventory_issues'])

    def test_explicit_unresolved_is_not_claimed_as_work_or_repeated(self):
        plan = normalize_execution_plan({'tasks': [{'id': 'one', 'objective': 'Check unresolved', 'dependencies': []}], 'unresolved_issues': ['b']})
        facts = {'migration_inventory': {'issues': [{'issue_id': 'b'}]}}
        result = retain_inventory_issues(plan, facts)
        self.assertEqual([], result['issue_coverage']['omitted_issue_ids'])
        self.assertEqual([], result['issue_coverage']['claimed_issue_ids'])
        self.assertEqual(['b'], result['unresolved_issues'])


# --- Source: test_working_goal.py ---
import tempfile

import time

import unittest

from pathlib import Path

from types import SimpleNamespace

from modport.working_goal import update_working_goal_workspace, validate_working_goal

class WorkingGoalSessionTests(unittest.TestCase):
    def test_workspace_working_goal_appends_revisions_preserves_original_objective_and_rejects_bad_workspaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ephem-ws"
            missing = update_working_goal_workspace(ws, {"objective": "Step 1", "reason": "Before mkdir"})
            self.assertTrue(missing["isError"])

            ws.mkdir(parents=True, exist_ok=True)
            first = update_working_goal_workspace(
                ws,
                {"objective": "Build runnable jar", "reason": "Initial checkpoint", "next_steps": ["Run gradle build"]},
            )
            self.assertFalse(first["isError"], first)
            self.assertEqual(1, first["value"]["working_goal"]["revision"])

            updated = update_working_goal_workspace(
                ws,
                {
                    "objective": "Verify packaged jar",
                    "reason": "Build succeeded",
                    "completed_steps": ["Ran gradle build"],
                    "next_steps": ["Check neoforge.mods.toml"],
                },
            )
            self.assertFalse(updated["isError"], updated)
            self.assertEqual(2, updated["value"]["working_goal"]["revision"])
            saved = json.loads((ws / ".modport/working-goal.json").read_text(encoding="utf-8"))
            self.assertEqual("Build runnable jar", saved["original_objective"])
            self.assertEqual("Verify packaged jar", saved["current"]["objective"])
            self.assertEqual(2, len(saved["revisions"]))

            link_ws = root / "symlink-ws"
            link_ws.symlink_to(ws)
            self.assertTrue(update_working_goal_workspace(link_ws, {"objective": "Escape", "reason": "Bad"})["isError"])
            with self.assertRaises(ValueError):
                validate_working_goal({"objective": "", "reason": "Empty objective"})

if __name__ == '__main__':
    unittest.main()
