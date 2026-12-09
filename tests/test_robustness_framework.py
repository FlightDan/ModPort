"""Robustness harness contract and incident reporting tests."""
# --- Source: test_robustness_framework.py ---
import contextlib

import io

import json

from pathlib import Path

import shutil

import tempfile

import unittest

from unittest.mock import patch

from scripts import run_robustness as runner

class RobustnessFrameworkTests(unittest.TestCase):
    def invoke(self, suite, *, failfast=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        destination = Path(temporary.name) / 'report.json'
        args = ['--family', 'boundary', '--report', str(destination)]
        if failfast:
            args.append('--failfast')
        with patch.object(runner, 'build_suite', return_value=suite), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = runner.main(args)
        return code, json.loads(destination.read_text())

    @staticmethod
    def case(function):
        case = unittest.FunctionTestCase(function)
        case.family, case.layer = 'reporting', 'fixture'
        return case

    def test_failure_then_skipped_subcase_retains_failure_and_counts_both(self):
        class Mixed(unittest.TestCase):
            family, layer = 'reporting', 'fixture'
            def runTest(self):
                with self.subTest(event='failure'):
                    self.fail('original failure')
                with self.subTest(event='skip'):
                    self.skipTest('namespace unavailable')
        code, report = self.invoke(unittest.TestSuite([Mixed()]))
        self.assertEqual(1, code)
        self.assertEqual({'failed': 1}, report['counts'])
        self.assertEqual(2, report['cases'][0]['subcases'])
        self.assertIn('original failure', '\n'.join(report['cases'][0]['details']))
        self.assertIn('namespace unavailable', '\n'.join(report['cases'][0]['details']))

    def test_failfast_leaves_remaining_cases_unexecuted(self):
        def fails():
            raise AssertionError('failure before remaining case')
        def never_runs():
            raise RuntimeError('should remain unexecuted')
        code, report = self.invoke(unittest.TestSuite([
            self.case(fails), self.case(never_runs)]), failfast=True)
        self.assertEqual(1, code)
        self.assertEqual({'failed': 1, 'unexecuted': 1}, report['counts'])

    def test_fixture_setup_error_is_reported_with_unexecuted_cases(self):
        class Broken(unittest.TestCase):
            family, layer = 'reporting', 'fixture'
            @classmethod
            def setUpClass(cls):
                raise RuntimeError('actual fixture startup failure')
            def runTest(self):
                raise AssertionError('fixture never became ready')
        code, report = self.invoke(unittest.TestSuite([Broken()]))
        self.assertEqual(1, code)
        self.assertEqual({'unexecuted': 1, 'error': 1}, report['counts'])
        self.assertIn('actual fixture startup failure',
            '\n'.join(report['cases'][-1]['details']))

    def test_skipped_case_cannot_make_matrix_pass(self):
        def skipped():
            raise unittest.SkipTest('required host feature unavailable')
        code, report = self.invoke(unittest.TestSuite([self.case(skipped)]))
        self.assertEqual(1, code)
        self.assertEqual('incomplete', report['state'])
        self.assertEqual({'skipped': 1}, report['counts'])

    def test_unexpected_harness_error_keeps_final_report(self):
        class BrokenSuite(unittest.TestSuite):
            def run(self, result, debug=False):
                raise RuntimeError('suite dispatcher failed')
        code, report = self.invoke(BrokenSuite([self.case(lambda: None)]))
        self.assertEqual(2, code)
        self.assertEqual('harness_error', report['state'])
        self.assertEqual({'unexecuted': 1}, report['counts'])
        self.assertIn('suite dispatcher failed', report['error'])

    def test_fixture_observation_method_does_not_interrupt_evidence_writing(self):
        class HasMethod(unittest.TestCase):
            family, layer = 'reporting', 'fixture'
            def observation(self):
                raise AssertionError('fixture helper is not report metadata')
            def runTest(self):
                pass
        code, report = self.invoke(unittest.TestSuite([HasMethod()]))
        self.assertEqual(0, code)
        self.assertEqual('passed', report['state'])
        self.assertNotIn('observation', report['cases'][0])

    def test_invalid_explicit_evidence_retains_an_error_and_final_report(self):
        class InvalidEvidence(unittest.TestCase):
            family, layer = 'reporting', 'fixture'
            def runTest(self):
                self.robustness_observation = {'invalid': object()}
        code, report = self.invoke(unittest.TestSuite([InvalidEvidence()]))
        self.assertEqual(1, code)
        self.assertEqual({'error': 1}, report['counts'])
        self.assertIn('Invalid evidence observation', report['cases'][0]['details'][0])

    def test_startup_failures_replace_a_previous_green_report(self):
        for name, phase in (('environment', 'environment'),
                            ('current_definitions', 'workflow_metadata')):
            with self.subTest(failing_phase=name), tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / 'report.json'
                destination.write_text(json.dumps({'state': 'passed', 'stale': True}))
                with patch.object(runner, name, side_effect=RuntimeError('fresh startup failure')):
                    code = runner.main(['--family', 'boundary', '--report', str(destination)])
                report = json.loads(destination.read_text())
                self.assertEqual(2, code)
                self.assertEqual('startup_error', report['state'])
                self.assertEqual(phase, report['phase'])
                self.assertNotIn('stale', report)
                self.assertIn('fresh startup failure', report['error'])
                self.assertEqual('unverified', report['acceptance_status'])

    def test_list_preserves_unexecuted_rows_without_running_cases(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        destination = Path(temporary.name) / 'planned.json'
        with contextlib.redirect_stdout(io.StringIO()):
            code = runner.main(['--family', 'boundary', '--match', 'boundary.source.*',
                                '--list', '--report', str(destination)])
        report = json.loads(destination.read_text())
        self.assertEqual(0, code)
        self.assertEqual('planned', report['state'])
        self.assertEqual({'unexecuted': 16}, report['counts'])
        self.assertEqual('unverified', report['acceptance_status'])
        self.assertIn('artifact_test_execute', report['workflow_modes']['artifact_verification'])
        self.assertIn('artifact_test_execute', report['workflow_stages'])
        self.assertEqual({'migration', 'compile_package', 'artifact_verification',
                         'skill_platform', 'skill_java'}, set(report['workflow_modes']))

    def test_shards_are_disjoint_and_together_cover_the_selected_catalogue(self):
        with tempfile.TemporaryDirectory() as directory:
            sets = []
            for index in range(1, 4):
                destination = Path(directory) / (str(index) + '.json')
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(0, runner.main(['--family', 'boundary', '--match',
                        'boundary.source.*', '--list', '--shard', str(index) + '/3',
                        '--report', str(destination)]))
                report = json.loads(destination.read_text())
                sets.append({row['test'] for row in report['cases']})
                self.assertEqual([index, 3], report['selection']['shard'])
            self.assertEqual(16, len(set.union(*sets)))
            self.assertEqual(16, sum(map(len, sets)))

    def probe_lifecycle(self, *, stop_fails, body_fails=False):
        class _StartHelper:
            @staticmethod
            def start():
                return None

        class _ProbeBase:
            def __init__(self, testcase, root):
                self.testcase = testcase
                self.root = root
                (root / 'retained-input.json').write_text('{}', encoding='utf-8')
                _StartHelper.start()

            def close(self):
                return None

            @classmethod
            def temporary(cls, testcase):
                root = Path(tempfile.mkdtemp(prefix='modport-probe-'))
                probe = cls.__new__(cls)
                def _cleanup():
                    body_ok = bool(getattr(testcase, '_body_succeeded', False))
                    try:
                        probe.close()
                        if body_ok:
                            shutil.rmtree(root, ignore_errors=True)
                    finally:
                        testcase.robustness_observation = {
                            'sdk_host_stop': {'report': {'status': 'completed'}, 'health': {'coordinator_alive': False}},
                            'probe_storage': {'retained': root.exists()},
                        }
                testcase.addCleanup(_cleanup)
                probe.__init__(testcase, root)
                return probe

        class ControlledProbe(_ProbeBase):
            def __init__(self, testcase, root):
                self.root, self.host = root, object()
                self.stop_observed = False
                (root / 'retained-input.json').write_text('{}')

            def close(self):
                self.stop_observed = True
                if not (self.root / 'retained-input.json').exists():
                    raise AssertionError('Inputs deleted before host stop')
                if stop_fails:
                    raise TimeoutError('Controlled host is still draining')

        class Lifecycle(unittest.TestCase):
            family, layer = 'reporting', 'fixture'

            def runTest(self):
                self.probe = ControlledProbe.temporary(self)
                if body_fails:
                    self.fail('Controlled body failure before host cleanup')
                self._body_succeeded = True

        case = Lifecycle()
        code, report = self.invoke(unittest.TestSuite([case]))
        self.addCleanup(shutil.rmtree, case.probe.root, ignore_errors=True)
        self.assertTrue(case.probe.stop_observed)
        return code, report, case.probe.root

    def test_host_stop_failure_is_reported_and_retains_probe_inputs(self):
        code, report, root = self.probe_lifecycle(stop_fails=True)
        self.assertEqual(1, code)
        self.assertEqual({'error': 1}, report['counts'])
        self.assertIn('Controlled host is still draining', report['cases'][0]['details'][0])
        self.assertTrue((root / 'retained-input.json').is_file())

    def test_probe_inputs_are_removed_only_after_successful_host_stop(self):
        code, report, root = self.probe_lifecycle(stop_fails=False)
        self.assertEqual(0, code)
        self.assertEqual({'passed': 1}, report['counts'])
        self.assertFalse(root.exists())

    def test_failed_body_retains_inputs_even_after_confirmed_host_stop(self):
        code, report, root = self.probe_lifecycle(stop_fails=False, body_fails=True)
        self.assertEqual(1, code)
        self.assertEqual({'failed': 1}, report['counts'])
        self.assertTrue(report['cases'][0]['observation']['probe_storage']['retained'])
        self.assertTrue((root / 'retained-input.json').is_file())

    def test_early_host_start_failure_keeps_original_error_and_cleans_stopped_probe(self):
        class _StartHelper:
            @staticmethod
            def start():
                return None

        class EarlyFailureProbe:
            def __init__(self, testcase, root):
                testcase.probe_root = root
                self.root = root
                (root / 'retained-input.json').write_text('{}', encoding='utf-8')
                _StartHelper.start()

            def close(self):
                return None

            @classmethod
            def temporary(cls, testcase):
                root = Path(tempfile.mkdtemp(prefix='modport-probe-'))
                probe = cls.__new__(cls)
                def _cleanup():
                    body_ok = bool(getattr(testcase, '_body_succeeded', False))
                    try:
                        probe.close()
                        if body_ok:
                            shutil.rmtree(root, ignore_errors=True)
                    finally:
                        testcase.robustness_observation = {
                            'sdk_host_stop': {'report': {'status': 'completed'}, 'health': {'coordinator_alive': False}},
                            'probe_storage': {'retained': root.exists()},
                        }
                testcase.addCleanup(_cleanup)
                probe.__init__(testcase, root)
                return probe

        class Lifecycle(unittest.TestCase):
            family, layer = 'reporting', 'fixture'

            def runTest(self):
                EarlyFailureProbe.temporary(self)
                self._body_succeeded = True

        case = Lifecycle()
        with patch.object(_StartHelper, 'start', side_effect=RuntimeError('Controlled host start failure')):
            code, report = self.invoke(unittest.TestSuite([case]))
        self.assertEqual(1, code)
        self.assertEqual({'error': 1}, report['counts'])
        self.assertEqual(1, len(report['cases'][0]['details']))
        self.assertIn('Controlled host start failure', report['cases'][0]['details'][0])
        self.assertEqual('completed', case.robustness_observation['sdk_host_stop']['report']['status'])
        self.assertFalse(case.robustness_observation['sdk_host_stop']['health']['coordinator_alive'])
        self.addCleanup(shutil.rmtree, case.probe_root, ignore_errors=True)
        self.assertTrue(case.robustness_observation['probe_storage']['retained'])
        self.assertTrue(case.probe_root.exists())


# --- Source: test_incident_reporting.py ---
import contextlib

import io

import json

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from scripts import run_robustness as runner

from robustness.catalog import FAMILIES, build_suite, flatten

from robustness.incidents import Incident, coverage, requirements, validate_catalog

class IncidentReportingTests(unittest.TestCase):
    def test_default_catalog_cannot_silently_omit_an_incident_regression(self):
        identities = {case.id() for case in flatten(build_suite(FAMILIES))}
        validate_catalog(identities)
        required = requirements()[0][1][0]
        with self.assertRaisesRegex(ValueError, 'missing from robustness catalog'):
            validate_catalog(identities - {required})

    def test_partial_green_skips_and_unexecuted_rows_do_not_cover_incident(self):
        incident = Incident('fixture-incident', 'retained sequence', ('historical.md',), ())
        with patch('robustness.incidents.requirements', return_value=((incident, ('one', 'two')),)):
            for records, expected in (
                    ({}, 'not_selected'),
                    ({'one': {'status': 'passed'}}, 'partial_selection'),
                    ({'one': {'status': 'passed'}, 'two': {'status': 'skipped'}}, 'incomplete'),
                    ({'one': {'status': 'passed'}, 'two': {'status': 'unexecuted'}}, 'incomplete'),
                    ({'one': {'status': 'passed'}, 'two': {'status': 'failed'}}, 'failed'),
                    ({'one': {'status': 'passed'}, 'two': {'status': 'error'}}, 'failed'),
                    ({'one': {'status': 'passed'}, 'two': {'status': 'passed'}}, 'passed')):
                with self.subTest(expected=expected, records=records):
                    self.assertEqual(expected, coverage(records)[0]['status'])
            self.assertEqual('planned', coverage({
                'one': {'status': 'unexecuted'}, 'two': {'status': 'unexecuted'}},
                planned=True)[0]['status'])

    def test_incident_cli_selects_every_required_regression_without_executing(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'planned.json'
            with contextlib.redirect_stdout(io.StringIO()):
                code = runner.main(['--incident', 'supervisor-role-custody', '--list',
                                    '--report', str(path)])
            report = json.loads(path.read_text())
        self.assertEqual(0, code)
        incident = next(row for row in report['incidents']
                        if row['incident_id'] == 'supervisor-role-custody')
        self.assertEqual('planned', incident['status'])
        self.assertEqual([], incident['missing_tests'])
        self.assertEqual(set(incident['required_tests']),
                         {row['test'] for row in report['cases']})
        self.assertTrue(all(row['status'] == 'unexecuted' for row in report['cases']))
        self.assertEqual('unverified', report['acceptance_status'])

    def test_listed_shard_cannot_claim_whole_incident_coverage(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'shard.json'
            with contextlib.redirect_stdout(io.StringIO()):
                code = runner.main(['--incident', 'supervisor-role-custody', '--shard', '1/2',
                                    '--list', '--report', str(path)])
            report = json.loads(path.read_text())
        self.assertEqual(0, code)
        incident = next(row for row in report['incidents']
                        if row['incident_id'] == 'supervisor-role-custody')
        self.assertEqual('partial_selection', incident['status'])
        self.assertTrue(incident['missing_tests'])

    def test_missing_incident_module_is_catalog_error_with_retained_report(self):
        fake = Incident('missing-fixture', 'missing current regression', (),
                        ('test_incident_module_that_does_not_exist',))
        # Use an uncached resolver so the process-wide current catalog is untouched.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'report.json'
            with patch('robustness.incidents.INCIDENTS', (fake,)), \
                    patch.object(runner, 'requirements', requirements.__wrapped__), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = runner.main(['--family', 'boundary', '--report', str(path)])
            report = json.loads(path.read_text())
        self.assertEqual(2, code)
        self.assertEqual('catalog_error', report['state'])
        self.assertIn('missing-fixture', report['error'])
        self.assertEqual('unverified', report['acceptance_status'])

    def test_teardown_errors_fail_incident_after_all_case_bodies_pass(self):
        class CleanupFails(unittest.TestCase):
            family, layer = 'incident', 'test_fixture'
            @classmethod
            def tearDownClass(cls):
                raise RuntimeError('fixture cleanup remains unconfirmed')
            def test_case(self):
                pass
        case = CleanupFails('test_case')
        incident = Incident('supervisor-role-custody', 'teardown error', (), ())
        resolved = ((incident, (case.id(),)),)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'report.json'
            with patch.object(runner, 'build_suite', return_value=unittest.TestSuite([case])), \
                    patch.object(runner, 'requirements', return_value=resolved), \
                    patch('robustness.incidents.requirements', return_value=resolved), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = runner.main(['--incident', incident.incident_id, '--report', str(path)])
            report = json.loads(path.read_text())
        self.assertEqual(1, code)
        self.assertEqual('passed', report['cases'][0]['status'])
        self.assertEqual('failed', report['incidents'][0]['status'])
        self.assertTrue(report['incidents'][0]['fixture_issues'])
        self.assertEqual('incomplete', report['state'])

    def test_filtered_requested_incident_cannot_return_whole_incident_pass(self):
        for mode in ('match', 'shard', 'match_and_shard'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / 'report.json'
                class Selected(unittest.TestCase):
                    family, layer = 'incident', 'test_fixture'
                    def test_one(self):
                        pass
                    def test_two(self):
                        pass
                cases = [Selected('test_one'), Selected('test_two')]
                incident = Incident('supervisor-role-custody', 'partial request', (), ())
                resolved = ((incident, tuple(case.id() for case in cases)),)
                args = ['--incident', incident.incident_id, '--report', str(path)]
                if mode == 'shard':
                    args += ['--shard', '1/2']
                else:
                    args += ['--match', '*.test_one']
                    if mode == 'match_and_shard':
                        args += ['--shard', '1/1']
                with patch.object(runner, 'build_suite', return_value=unittest.TestSuite(cases)), \
                        patch.object(runner, 'requirements', return_value=resolved), \
                        patch('robustness.incidents.requirements', return_value=resolved), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    code = runner.main(args)
                report = json.loads(path.read_text())
                self.assertEqual(0 if mode == 'shard' else 1, code)
                self.assertEqual('shard_passed' if mode == 'shard' else 'incomplete', report['state'])
                self.assertEqual('partial', report['incident_scope'])
                self.assertEqual('partial_selection', report['incidents'][0]['status'])

    def test_skipped_fixture_cleanup_cannot_cover_incident(self):
        class CleanupSkipped(unittest.TestCase):
            family, layer = 'incident', 'test_fixture'
            @classmethod
            def tearDownClass(cls):
                raise unittest.SkipTest('cleanup unavailable in this namespace')
            def test_case(self):
                pass
        case = CleanupSkipped('test_case')
        incident = Incident('supervisor-role-custody', 'skipped cleanup', (), ())
        resolved = ((incident, (case.id(),)),)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'report.json'
            with patch.object(runner, 'build_suite', return_value=unittest.TestSuite([case])), \
                    patch.object(runner, 'requirements', return_value=resolved), \
                    patch('robustness.incidents.requirements', return_value=resolved), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = runner.main(['--incident', incident.incident_id, '--report', str(path)])
            report = json.loads(path.read_text())
        self.assertEqual(1, code)
        self.assertEqual('passed', report['cases'][0]['status'])
        self.assertEqual('incomplete', report['incidents'][0]['status'])
        self.assertTrue(report['incidents'][0]['fixture_issues'])

if __name__ == '__main__':
    unittest.main()
