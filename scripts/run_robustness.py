"""Run explicit current-workflow robustness matrices and retain every outcome.

Examples:
  .venv/bin/python scripts/run_robustness.py --list
  .venv/bin/python scripts/run_robustness.py --family boundary --report /tmp/matrix.json
  .venv/bin/python scripts/run_robustness.py --report devdoc/validation/robustness.json
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import fnmatch
import importlib.metadata
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import traceback
import unittest


REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY / 'src'))
sys.path.insert(1, str(REPOSITORY / 'tests'))
sys.path.insert(2, str(REPOSITORY))

from robustness.catalog import FAMILIES, build_suite, flatten
from robustness.matrix import current_definitions, current_stages
from robustness.incidents import INCIDENTS, coverage as incident_coverage, requirements


def environment():
    import dispatcher_sdk
    import modport
    from modport.sdk_compat import SDK_VERSION, require_agent_control
    from modport.workflow import WORKFLOW_VERSION
    source = Path(modport.__file__).resolve()
    expected = REPOSITORY / 'src/modport/__init__.py'
    if source != expected:
        raise RuntimeError('robustness must import this workspace source: ' + str(source))
    version = importlib.metadata.version('dispatcher-sdk')
    if version != SDK_VERSION:
        raise RuntimeError(f'robustness requires dispatcher-sdk {SDK_VERSION}; found {version}')
    # Formal author and review stages require host-approved workspace MCP.
    require_agent_control()
    return {'python': sys.executable, 'modport_source': str(source),
        'sdk_source': dispatcher_sdk.__file__, 'sdk_version': version,
        'workflow_version': WORKFLOW_VERSION}


def write_report(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix='.robustness-')
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class EvidenceResult(unittest.TextTestResult):
    _severity = {'unexecuted': 0, 'running': 1, 'passed': 2, 'skipped': 3,
                 'expected_failure': 4, 'unexpected_success': 5, 'failed': 6, 'error': 7}

    def __init__(self, *args, records, publish, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = records
        self.publish = publish
        self.started = {}

    def startTest(self, test):
        self.started[test.id()] = time.monotonic()
        self.records[test.id()]['status'] = 'running'
        super().startTest(test)

    def outcome(self, test, status, detail=None):
        parent = getattr(test, 'test_case', None)
        if not isinstance(parent, unittest.TestCase):
            parent = test
        record = self.records.setdefault(parent.id(), {'test': parent.id(),
            'family': 'infrastructure', 'layer': 'test_fixture',
            'status': 'unexecuted', 'subcases': 0})
        if self._severity[status] >= self._severity[record['status']]:
            record['status'] = status
        if detail:
            record.setdefault('details', []).append(detail)

    def addSuccess(self, test):
        if self.records[test.id()]['status'] == 'running':
            self.outcome(test, 'passed')
        super().addSuccess(test)

    def addFailure(self, test, err):
        self.outcome(test, 'failed', self._exc_info_to_string(err, test))
        super().addFailure(test, err)

    def addError(self, test, err):
        fixture_error = (test.id() not in self.records
                         and not isinstance(getattr(test, 'test_case', None), unittest.TestCase))
        self.outcome(test, 'error', self._exc_info_to_string(err, test))
        if fixture_error:
            self.associate_fixture(test)
        super().addError(test, err)

    def associate_fixture(self, test):
        identity = test.id()
        # unittest represents class/module setup and teardown failures or
        # skips as synthetic holders rather than executable case identities.
        prefix, separator, scope = identity.partition(' (')
        if (separator and scope.endswith(')') and prefix in {
                'setUpClass', 'tearDownClass', 'setUpModule', 'tearDownModule'}):
            scope = scope[:-1] + '.'
            affected = [key for key in self.records if key.startswith(scope)]
        else:
            affected = [key for key in self.records if key != identity]
        self.records[identity]['affected_tests'] = affected

    def addSkip(self, test, reason):
        fixture_skip = (test.id() not in self.records
                        and not isinstance(getattr(test, 'test_case', None), unittest.TestCase))
        if isinstance(getattr(test, 'test_case', None), unittest.TestCase):
            self.records[test.test_case.id()]['subcases'] += 1
        self.outcome(test, 'skipped', reason)
        if fixture_skip:
            self.associate_fixture(test)
        super().addSkip(test, reason)

    def addExpectedFailure(self, test, err):
        self.outcome(test, 'expected_failure', self._exc_info_to_string(err, test))
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test):
        self.outcome(test, 'unexpected_success')
        super().addUnexpectedSuccess(test)

    def addSubTest(self, test, subtest, err):
        self.records[test.id()]['subcases'] += 1
        if err:
            self.outcome(test, 'failed', str(subtest) + '\n' + self._exc_info_to_string(err, test))
        super().addSubTest(test, subtest, err)

    def stopTest(self, test):
        record = self.records[test.id()]
        record['seconds'] = round(time.monotonic() - self.started[test.id()], 6)
        observation = getattr(test, 'robustness_observation', None)
        if observation is not None:
            try:
                if not isinstance(observation, dict):
                    raise TypeError('robustness observation must be an object')
                json.dumps(observation, allow_nan=False)
            except (TypeError, ValueError) as error:
                self.outcome(test, 'error', 'Invalid evidence observation: ' + str(error))
            else:
                record['observation'] = observation
        if record['status'] == 'running':
            record['status'] = 'unexecuted'
        super().stopTest(test)
        self.publish()


def shard(value):
    try:
        index, total = (int(part) for part in value.split('/'))
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError('shard must be INDEX/TOTAL, for example 1/4')
    if not 1 <= index <= total <= 64:
        raise argparse.ArgumentTypeError('shard requires 1 <= INDEX <= TOTAL <= 64')
    return index, total


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--family', action='append', choices=FAMILIES,
                        help='repeat to select families; default executes all cataloged families')
    parser.add_argument('--report', type=Path,
                        help='report destination; the default gives each shard a separate file')
    parser.add_argument('--list', action='store_true', help='show planned cells without executing them')
    parser.add_argument('--failfast', action='store_true')
    parser.add_argument('--match', help='glob matching test identities for focused repair reruns')
    parser.add_argument('--incident', action='append',
                        choices=tuple(item.incident_id for item in INCIDENTS),
                        help='repeat to select all regressions for recorded incident triggers')
    parser.add_argument('--shard', type=shard, help='stable disjoint INDEX/TOTAL partition after filtering')
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args(argv)
    if args.report is None:
        suffix = ('-shard' + str(args.shard[0]) + '-of' + str(args.shard[1])
                  if args.shard else '')
        report_dir = 'devdoc/validation' if (REPOSITORY / 'devdoc' / 'validation').is_dir() else 'build'
        args.report = REPOSITORY / (f'{report_dir}/robustness-latest' + suffix + '.json')
    families = args.family or list(FAMILIES)
    report = {'schema_version': 1, 'started_at': datetime.now(timezone.utc).isoformat(),
        'state': 'initializing', 'environment': {}, 'families': families,
        'selection': {'match': args.match, 'incident': args.incident,
                      'shard': list(args.shard) if args.shard else None},
        'counts': {}, 'cases': [], 'acceptance_status': 'unverified'}
    write_report(args.report.resolve(), report)
    phase = 'environment'
    try:
        info = environment()
        report['environment'] = info
        phase = 'catalog'
        suite = build_suite(families)
        incident_tests = {test for incident, tests in requirements() for test in tests
                          if args.incident and incident.incident_id in args.incident}
        if args.incident:
            suite = unittest.TestSuite(case for case in flatten(suite)
                                      if case.id() in incident_tests)
        if args.match:
            suite = unittest.TestSuite(case for case in flatten(suite)
                if fnmatch.fnmatchcase(case.id(), args.match))
        before_shard = {case.id() for case in flatten(suite)}
        missing_before_shard = {incident.incident_id: sorted(set(tests) - before_shard)
            for incident, tests in requirements()
            if args.incident and incident.incident_id in args.incident
            and set(tests) - before_shard}
        report['selection']['incident_omissions_before_shard'] = missing_before_shard
        if args.shard:
            index, total = args.shard
            suite = unittest.TestSuite(case for position, case in enumerate(flatten(suite))
                                      if position % total == index - 1)
        records = {case.id(): {'test': case.id(), 'family': case.family, 'layer': case.layer,
                               'status': 'unexecuted', 'subcases': 0}
                   for case in flatten(suite)}
        phase = 'workflow_metadata'
        definitions = current_definitions()
        stages = current_stages()
        # Resolve the incident manifest inside the startup error boundary as well.
        incident_coverage(records, planned=args.list)
    except Exception:
        report.update(state='catalog_error' if phase == 'catalog' else 'startup_error',
            phase=phase, error=traceback.format_exc(),
            completed_at=datetime.now(timezone.utc).isoformat())
        write_report(args.report.resolve(), report)
        return 2
    if not suite.countTestCases():
        report.update(state='empty_selection', completed_at=datetime.now(timezone.utc).isoformat())
        write_report(args.report.resolve(), report)
        return 2
    report.update({
        'workflow_stages': list(stages),
        'workflow_modes': {mode: [row['stage_id'] for row in definition['stages']]
                           for mode, definition in definitions.items()},
        'state': 'planned' if args.list else 'running',
        'acceptance_status': 'unverified',
        'limitations': ['Boundary rows cover the production outcome consumer.',
            'SDK boundary rows dispatch deterministic handlers through the real SDK.',
            'Business routing proofs use explicitly cataloged SDK/session/host fixtures.',
            'A passing framework matrix does not establish model or mod behavior acceptance.',
            'Cross-platform behavior requires execution on each actual target platform.']})

    def publish():
        report['counts'] = dict(Counter(row['status'] for row in records.values()))
        report['cases'] = list(records.values())
        report['incidents'] = incident_coverage(records, planned=args.list)
        report['incident_counts'] = dict(Counter(row['status'] for row in report['incidents']))
        write_report(args.report.resolve(), report)

    publish()
    if args.list:
        print(json.dumps({'report': str(args.report.resolve()), 'environment': info,
                          'families': families, 'planned': len(records)}))
        return 0
    result_factory = lambda *a, **kw: EvidenceResult(*a, records=records, publish=publish, **kw)
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1,
        failfast=args.failfast, resultclass=result_factory)
    try:
        result = runner.run(suite)
    except KeyboardInterrupt:
        report['state'] = 'interrupted'
        return_code = 130
    except Exception:
        report['state'] = 'harness_error'
        report['error'] = traceback.format_exc()
        return_code = 2
    else:
        incomplete = any(row['status'] != 'passed' for row in records.values())
        report['state'] = 'passed' if result.wasSuccessful() and not incomplete else 'incomplete'
        requested = [row for row in incident_coverage(records)
                     if args.incident and row['incident_id'] in args.incident]
        partial = any(row['status'] != 'passed' for row in requested)
        report['incident_scope'] = ('partial' if partial else 'complete') if requested else 'not_requested'
        if report['state'] == 'passed' and partial:
            report['state'] = ('shard_passed' if args.shard and not missing_before_shard
                               else 'incomplete')
        return_code = 0 if report['state'] in {'passed', 'shard_passed'} else 1
    finally:
        for record in records.values():
            if record['status'] == 'running':
                record['status'] = 'unexecuted'
        report['completed_at'] = datetime.now(timezone.utc).isoformat()
        publish()
    print(json.dumps({'report': str(args.report.resolve()), 'state': report['state'],
                      'counts': report['counts'], 'incident_counts': report['incident_counts'],
                      'acceptance_status': 'unverified'}))
    return return_code


if __name__ == '__main__':
    raise SystemExit(main())
