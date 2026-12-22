"""CLI commands, i18n, managed CLI, web server, and web data projection tests."""
# --- Source: test_cli.py ---
from pathlib import Path

import json

import unittest

from modport.cli import parser, _request, _task_summary

class CliTests(unittest.TestCase):
    @staticmethod
    def task(state='succeeded', value=None, stage='mod_analysis'):
        return {'attempts': [{'state': state,
                             'command': {'payload': {'stage_id': stage}},
                             'result': {'value': value}}]}

    def test_status_keeps_sdk_success_and_business_failure_distinct(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from modport.cli import main
        snapshot = {'status_summary': {
            'source': 'dispatcher-sdk public summary and work-availability APIs',
            'revision': 2, 'task_count': 1,
            'requested_task': {'task_id': 'analysis.retry-2',
                               'execution_state': 'succeeded',
                               'business_status': 'failed',
                               'error_code': 'relevant_skill_gap',
                               'detail': 'Missing relevant migration evidence'},
        }}
        run = SimpleNamespace(run_id='r', run_dir=Path('/run'), status='succeeded', snapshot=snapshot)
        with patch('modport.cli.MigrationOperations') as factory, patch('builtins.print') as output:
            factory.return_value.status.return_value = run
            self.assertEqual(main(['status', '--run-dir', '/run', '--run-id', 'r',
                                   '--task-id', 'analysis.retry-2']), 0)
            factory.return_value.status.assert_called_once_with(
                '/run', 'r', task_id='analysis.retry-2')
        result = json.loads(output.call_args.args[0])
        self.assertEqual(result['status'], 'succeeded')
        self.assertNotIn('snapshot', result)
        self.assertEqual(result['requested_task'], snapshot['status_summary']['requested_task'])
        self.assertEqual(result['execution']['revision'], 2)

    def test_summary_missing_business_result_is_unknown(self):
        for task in (self.task(), self.task(value='not an outcome'), {'attempts': []},
                     {'attempts': [{'state': 'succeeded', 'result': None}]}):
            with self.subTest(task=task):
                summary = _task_summary({'tasks': {'analysis': task}})
                row = summary['tasks'][0]
                self.assertEqual(row['business_status'], 'unknown')
                self.assertIsNone(row['error_code'])
                self.assertIsNone(row['review_verdict'])

    def test_summary_preserves_completed_review_and_rejected_verdict(self):
        task = self.task(value={'status': 'completed', 'outputs': {'verdict': 'rejected'}},
                         stage='research_review')
        row = _task_summary({'tasks': {'review': task}})['tasks'][0]
        self.assertEqual((row['execution_state'], row['business_status'], row['review_verdict']),
                         ('succeeded', 'completed', 'rejected'))

    def test_summary_uses_latest_attempt_and_bounds_rows_but_counts_all_tasks(self):
        tasks = {f'task-{i}': self.task(value={'status': 'completed', 'detail': 'x' * 2000})
                 for i in range(100)}
        task = self.task(value={'status': 'completed'})
        task['attempts'].extend(self.task('running')['attempts'])
        tasks['latest'] = task
        tasks['failed'] = self.task(value={'status': 'failed'})
        summary = _task_summary({'tasks': tasks})
        self.assertEqual(len(summary['tasks']), 100)
        self.assertEqual(summary['omitted_tasks'], 2)
        self.assertEqual(len(summary['tasks'][0]['detail']), 1000)
        self.assertEqual(summary['execution_state_counts'], {'succeeded': 101, 'running': 1})
        self.assertEqual(summary['business_status_counts'], {'completed': 100, 'unknown': 1, 'failed': 1})

    def args(self, *extra):
        return parser().parse_args(['compile', '--mod-id', 'example', '--source-repository', 'https://example.invalid/mod.git',
            '--source-revision', 'a' * 40, '--source-minecraft', '1.20.1', '--target-minecraft', '26.1.2', *extra])

    def test_defaults_and_explicit_unlimited_caps(self):
        import os
        from unittest.mock import patch

        budget = _request(self.args()).budget
        self.assertEqual((budget.max_seconds, budget.max_agent_assignments, budget.max_rework_rounds,
                          budget.execution_max_attempts, budget.max_tokens), (43200, None, 10, 3, None))
        unlimited = _request(self.args('--max-seconds', 'none', '--max-agent-assignments', 'none', '--max-tokens', '5000')).budget
        self.assertIsNone(unlimited.max_seconds)
        self.assertIsNone(unlimited.max_agent_assignments)
        self.assertEqual(unlimited.max_tokens, 5000)

        for argv in (
            ['compile', '--mod-id', 'example', '--source-repository', 'https://example.invalid/mod.git',
             '--source-revision', 'a' * 40, '--source-minecraft', '1.20.1', '--target-minecraft', '26.1.2',
             '--max-seconds', '300', '--max-tokens', '999', '--max-agent-assignments', '5', '--unlimited-budget'],
            ['--unlimited-budget', 'compile', '--mod-id', 'example', '--source-repository', 'https://example.invalid/mod.git',
             '--source-revision', 'a' * 40, '--source-minecraft', '1.20.1', '--target-minecraft', '26.1.2'],
        ):
            parsed = parser().parse_args(argv)
            req = _request(parsed)
            self.assertIsNone(req.budget.max_seconds)
            self.assertIsNone(req.budget.max_tokens)
            self.assertIsNone(req.budget.max_agent_assignments)
            self.assertEqual((req.budget.max_rework_rounds, req.budget.execution_max_attempts), (10, 3))

        with patch.dict(os.environ, {'MODPORT_UNLIMITED_BUDGET': '1'}, clear=False):
            env_req = _request(self.args('--max-seconds', '120', '--max-tokens', '500'))
            self.assertIsNone(env_req.budget.max_seconds)
            self.assertIsNone(env_req.budget.max_tokens)
            self.assertIsNone(env_req.budget.max_agent_assignments)

    def test_retry_with_unlimited_budget_flag_sets_unbounded_overrides(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from modport.cli import main

        run = SimpleNamespace(run_id='c', run_dir=Path('/child'), status='succeeded', snapshot={})
        with patch('modport.cli.MigrationOperations') as factory, patch('builtins.print'):
            operations = factory.return_value
            operations.retry.return_value = run
            result = main(['retry', '--parent-run-dir', '/parent', '--parent-run-id', 'p',
                           '--run-dir', '/child', '--unlimited-budget'])
            self.assertEqual(result, 0)
            operations.retry.assert_called_once_with(
                operations.load_retry_parent.return_value,
                run_dir='/child',
                run_id=None,
                budget_overrides={'max_seconds': None, 'max_tokens': None, 'max_agent_assignments': None},
                budget_reason='unlimited budget enabled',
                dependency_cache=None,
            )

    def test_compile_package_scope_is_frozen_from_cli(self):
        request = _request(self.args('--validation-scope', 'compile_package'))
        self.assertEqual('compile_package', request.validation_scope)
        self.assertEqual('compile_package', request.to_dict()['validation_scope'])

    def test_packaged_rules_match_reviewable_documents(self):
        root = Path(__file__).resolve().parents[1]
        for name in ('AGENT_RULES.md', 'EVIDENCE_PROTOCOL.md'):
            packaged = (root / 'src/modport/rules' / name).read_bytes()
            self.assertTrue(packaged)
            # Internal review copies are optional in downloaded source releases.
            review = root / 'devdoc' / name
            if review.is_file():
                self.assertEqual(review.read_bytes(), packaged)

    def test_shared_world_reset_is_explicit(self):
        self.assertFalse(_request(self.args()).test_world_reset)
        request = _request(self.args('--reset-test-world'))
        self.assertTrue(request.test_world_reset)
        self.assertTrue(request.to_dict()['test_world_reset'])

    def test_retry_defaults_do_not_override_parent_budget(self):
        args = parser().parse_args(['retry', '--parent-run-dir', '/parent', '--parent-run-id', 'p', '--run-dir', '/child'])
        self.assertFalse(hasattr(args, 'max_seconds'))
        self.assertFalse(hasattr(args, 'max_agent_assignments'))
        self.assertFalse(hasattr(args, 'inherit_harness'))
        self.assertIsNone(args.budget_reason)

    def test_retry_passes_explicit_overrides_and_cache(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from modport.cli import main
        run = SimpleNamespace(run_id='c', run_dir=Path('/child'), status='succeeded', snapshot={})
        with patch('modport.cli.MigrationOperations') as factory, patch('builtins.print'):
            operations = factory.return_value
            operations.retry.return_value = run
            result = main(['retry', '--parent-run-dir', '/parent', '--parent-run-id', 'p', '--run-dir', '/child',
                           '--max-seconds', 'none', '--max-agent-assignments', '80', '--max-rework-rounds', '20',
                           '--execution-max-attempts', '4', '--budget-reason', 'diagnostic repair', '--dependency-cache', '/cache'])
            self.assertEqual(result, 0)
            operations.load_retry_parent.assert_called_once_with("/parent", "p")
            operations.status.assert_not_called()
            operations.retry.assert_called_once_with(operations.load_retry_parent.return_value, run_dir='/child', run_id=None,
                budget_overrides={'max_seconds': None, 'max_agent_assignments': 80, 'max_rework_rounds': 20,
                                  'execution_max_attempts': 4}, budget_reason='diagnostic repair', dependency_cache='/cache')

    def test_continue_passes_assignment_increment_and_inherits_deadline_by_default(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from modport.cli import main

        run = SimpleNamespace(run_id='next', run_dir=Path('/run'), status='succeeded', snapshot={})
        with patch('modport.continuation.continue_from_planner', return_value=run) as continuation, \
                patch('modport.cli.MigrationOperations') as factory, patch('builtins.print'):
            factory.return_value.execute.return_value = run
            self.assertEqual(0, main(['continue', '--run-dir', '/run', '--run-id', 'current',
                '--next-run-id', 'successor', '--reason', 'apply approved model and budget policy',
                '--upgrade-workflow', '--additional-agent-assignments', '20']))
        self.assertEqual(20, continuation.call_args.kwargs['additional_agent_assignments'])
        self.assertTrue(continuation.call_args.kwargs['upgrade_workflow'])
        self.assertNotIn('additional_seconds', continuation.call_args.kwargs)

    def test_continue_exposes_v1_start_stage_and_rejects_legacy_stages(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from modport.cli import main, parser

        run = SimpleNamespace(run_id='current', run_dir=Path('/run'), status='succeeded', snapshot={})
        with patch('modport.continuation.continue_from_planner', return_value=run) as continuation, \
                patch('modport.cli.MigrationOperations') as factory, patch('builtins.print'):
            factory.return_value.execute.return_value = run
            self.assertEqual(0, main(['continue', '--run-dir', '/run', '--run-id', 'current',
                '--reason', 'repair target build',
                '--upgrade-workflow', '--start-stage', 'target_integrate_build',
                '--additional-agent-assignments', '50']))
        self.assertEqual('current', continuation.call_args.kwargs['next_run_id'])
        self.assertEqual('target_integrate_build', continuation.call_args.kwargs['start_stage'])
        self.assertEqual(50, continuation.call_args.kwargs['additional_agent_assignments'])
        self.assertNotIn('additional_seconds', continuation.call_args.kwargs)

        cli_p = parser('en')
        for retired in ('target_contract_freeze', 'artifact_test_design', 'test_recover'):
            with self.assertRaises(SystemExit):
                cli_p.parse_args(['continue', '--run-dir', '/run', '--run-id', 'current',
                                  '--reason', 'r', '--start-stage', retired])


# --- Source: test_cli_i18n.py ---
from contextlib import redirect_stderr, redirect_stdout

import io

import json

import os

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport import cli, cli_i18n

class CliI18nTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.preference = Path(temporary.name) / "cli-language.json"
        self.preference_patch = patch("modport.cli_i18n.preference_path", return_value=self.preference)
        self.preference_patch.start()
        self.addCleanup(self.preference_patch.stop)

    def help_output(self, arguments):
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                cli.main(arguments)
        self.assertEqual(raised.exception.code, 0)
        return stdout.getvalue()

    def test_language_flag_localizes_root_nested_and_subcommand_help(self):
        root = self.help_output(["--lang", "zh-CN", "--help"])
        run = self.help_output(["run", "--lang", "zh-CN", "--help"])
        nested = self.help_output(["dependency-cache", "fetch", "--lang", "zh", "--help"])

        for output in (root, run, nested):
            self.assertIn("用法：", output)
            self.assertIn("显示此帮助信息并退出", output)
            self.assertNotIn("usage:", output)
        self.assertIn("使用 Dispatcher SDK 将 Forge 模组迁移到 NeoForge", root)
        self.assertIn("为本次 Run 固定使用的模型 JSON 文件", run)
        self.assertIn("来源证明 URL", nested)

    def test_parser_errors_are_translated_and_keep_argparse_exit_code(self):
        stderr = io.StringIO()
        arguments = [
            "run", "--lang", "zh-CN", "--mod-id", "sample",
            "--source-repository", "https://example.invalid/sample",
            "--source-revision", "v1", "--source-minecraft", "1.20.1",
            "--target-minecraft", "1.21.1", "--validation-scope", "unknown",
        ]
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                cli.main(arguments)
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("错误：", stderr.getvalue())
        self.assertIn("无效选项：", stderr.getvalue())
        self.assertIn("用法：", stderr.getvalue())

    def test_explicit_choice_is_remembered_and_json_output_is_unchanged(self):
        machine_value = {"schema": 1, "model": "example", "enabled": True}
        stdout = io.StringIO()
        with patch("modport.cli.load_model_config", return_value=machine_value), redirect_stdout(stdout):
            self.assertEqual(cli.main(["models", "show", "--lang", "zh"]), 0)
        self.assertEqual(json.loads(stdout.getvalue()), machine_value)
        self.assertEqual(cli_i18n.load_preference(), "zh-CN")

        subsequent_help = self.help_output(["--help"])
        self.assertIn("用法：", subsequent_help)

    def test_system_locale_selection_falls_back_for_unsupported_locale(self):
        with patch.dict(os.environ, {"LC_ALL": "zh_CN.UTF-8", "LANG": "en_US.UTF-8"}, clear=True):
            self.assertEqual(cli_i18n.system_language(), "zh-CN")
        with patch.dict(os.environ, {"LC_ALL": "C", "LANG": "zh_CN.UTF-8"}, clear=True):
            self.assertEqual(cli_i18n.system_language(), "en")
        with patch.dict(os.environ, {"LANG": "fr_FR.UTF-8"}, clear=True):
            self.assertEqual(cli_i18n.system_language(), "en")
        for windows_name in ("Chinese_China", "Chinese (Simplified)_China"):
            with patch.dict(os.environ, {}, clear=True), patch(
                    "modport.cli_i18n.locale.getlocale", return_value=(windows_name, "936")):
                self.assertEqual(cli_i18n.system_language(), "zh-CN")
        with patch.dict(os.environ, {}, clear=True), patch(
                "modport.cli_i18n.locale.getlocale", return_value=("Chinese (Traditional)_Taiwan", "950")):
            self.assertEqual(cli_i18n.system_language(), "zh-CN")

    def test_program_validation_is_translated_but_raw_exception_text_is_preserved(self):
        base_arguments = [
            "run", "--lang", "zh-CN", "--mod-id", "sample",
            "--source-repository", "https://example.invalid/sample",
            "--source-revision", "v1", "--source-minecraft", "1.20.1",
            "--target-minecraft", "1.21.1",
        ]
        stderr = io.StringIO()
        with patch("modport.cli.MigrationOperations"), redirect_stderr(stderr):
            self.assertEqual(cli.main(base_arguments + ["--verify-artifact"]), 1)
        self.assertIn("run --verify-artifact 需要 --handoff", stderr.getvalue())

        stderr = io.StringIO()
        with patch("modport.cli.MigrationOperations") as operations, redirect_stderr(stderr):
            operations.return_value.run.side_effect = ValueError("SDK error: invalid execution identity")
            self.assertEqual(cli.main(base_arguments), 1)
        self.assertIn("SDK error: invalid execution identity", stderr.getvalue())


# --- Source: test_managed_cli.py ---
from pathlib import Path

import json

import time

from types import SimpleNamespace

import unittest

from unittest.mock import patch

from modport.cli import main

class ManagedCliTests(unittest.TestCase):
    def test_recent_heartbeat_does_not_claim_invisible_driver_exited(self):
        run = SimpleNamespace(run_id='r', run_dir=Path('/missing-test-run'),
            status='running', snapshot={'application_state': {}})
        with patch('modport.cli.MigrationOperations') as factory, \
                patch('modport.lifecycle.driver_snapshot_from_observation', return_value={
                    'pid': 123, 'birth': 'old', 'status': 'running',
                    'timestamp': time.time()}), \
                patch('modport.platform_runtime.process_alive', return_value=False), \
                patch('builtins.print') as printed:
            factory.return_value.status.return_value = run
            self.assertEqual(0, main(['status', '--run-dir', str(run.run_dir), '--run-id', 'r']))
        report = json.loads(printed.call_args.args[0])
        self.assertEqual('running', report['overall_status'])
        self.assertEqual('uncertain', report['runner_health']['status'])
        self.assertFalse(report['runner_health']['driver_alive'])

    def test_other_pid_namespace_does_not_trust_matching_local_pid(self):
        run = SimpleNamespace(run_id='r', run_dir=Path('/missing-test-run'),
            status='running', snapshot={'application_state': {}})
        with patch('modport.cli.MigrationOperations') as factory, \
                patch('modport.lifecycle.driver_snapshot_from_observation', return_value={
                    'pid': 123, 'birth': 'boot:1', 'pid_namespace': 'pid:[driver]',
                    'status': 'running', 'timestamp': time.time()}), \
                patch('modport.platform_runtime.pid_namespace', return_value='pid:[observer]'), \
                patch('modport.platform_runtime.process_alive', return_value=True) as alive, \
                patch('builtins.print') as printed:
            factory.return_value.status.return_value = run
            self.assertEqual(0, main(['status', '--run-dir', str(run.run_dir), '--run-id', 'r']))
        report = json.loads(printed.call_args.args[0])
        alive.assert_not_called()
        self.assertEqual('running', report['overall_status'])
        self.assertEqual('uncertain', report['runner_health']['status'])
        self.assertEqual('driver_pid_namespace_unverified', report['runner_health']['reason'])

    def test_dead_driver_is_not_presented_as_healthy_running(self):
        run = SimpleNamespace(run_id='r', run_dir=Path('/missing-test-run'),
            status='running', snapshot={'application_state': {}})
        with patch('modport.cli.MigrationOperations') as factory, \
                patch('modport.lifecycle.driver_snapshot_from_observation', return_value={
                    'pid': 123, 'birth': 'old', 'status': 'running', 'timestamp': 1}), \
                patch('modport.platform_runtime.process_alive', return_value=False), \
                patch('builtins.print') as printed:
            factory.return_value.status.return_value = run
            self.assertEqual(0, main(['status', '--run-dir', str(run.run_dir), '--run-id', 'r']))
        report = json.loads(printed.call_args.args[0])
        self.assertEqual('running', report['execution']['state'])
        self.assertEqual('execution_interrupted', report['overall_status'])
        self.assertEqual('interrupted', report['runner_health']['status'])
        self.assertEqual('unverified', report['acceptance_status'])

    def test_drive_wait_and_settled_failure_require_attention_not_restart(self):
        for status in ('waiting', 'running', 'failed', 'cancelled', 'succeeded'):
            with self.subTest(status=status):
                run = SimpleNamespace(run_id='r', run_dir=Path('/missing-test-run'),
                    status=status, snapshot={'application_state': {'acceptance_status': 'unverified'}})
                with patch('modport.cli.MigrationOperations') as factory, patch('builtins.print'):
                    factory.return_value.resume.return_value = run
                    code = main(['drive', '--run-dir', str(run.run_dir), '--run-id', 'r'])
                self.assertEqual(0 if status == 'succeeded' else 78, code)
                factory.return_value.recover.assert_not_called()
                factory.return_value.retry.assert_not_called()


# --- Source: test_web.py ---
import http.client

import hashlib

import json

from pathlib import Path

import tempfile

import threading

import unittest

from unittest.mock import Mock, patch

from modport.cli import parser, main

from modport.web import WebServer, serve

class WebTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.store = Mock()
        self.store.list_runs.return_value = [{"id": "one", "mod_id": "example"}]
        self.store.get_run.return_value = {"id": "one", "groups": []}
        self.store.get_step.return_value = {"id": "step", "result": "<script>alert(1)</script>"}
        self.store.get_live_agents.return_value = {"run_id": "one", "active_agents": [], "recent_agents": [], "incidents": []}
        try:
            self.server = WebServer(("127.0.0.1", 0), self.store, "查看密码", clock=lambda: self.now)
        except PermissionError:
            self.skipTest("network sandbox prohibits loopback sockets")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.cookie = None

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        supplied = {"Content-Type": "application/json"}
        if self.cookie:
            supplied["Cookie"] = self.cookie
        supplied.update(headers or {})
        connection.request(method, path, None if body is None else json.dumps(body), supplied)
        response = connection.getresponse()
        result = response.status, response.headers, response.read()
        connection.close()
        return result

    def login(self):
        status, headers, _ = self.request("POST", "/api/login", {"password": "查看密码"})
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def test_static_assets_work_without_login_but_all_data_require_session(self):
        import re

        status, headers, data = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertTrue(data)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        html = data.decode("utf-8")
        asset_paths = re.findall(r'(?:src|href)="\.?(/assets/[^"]+)"', html)
        self.assertTrue(asset_paths, "index.html must reference built /assets/* JS/CSS bundles")
        for asset in asset_paths:
            asset_status, asset_headers, asset_bytes = self.request("GET", asset)
            self.assertEqual(asset_status, 200, asset)
            self.assertTrue(asset_bytes, asset)
            self.assertIn("script-src 'self'", asset_headers["Content-Security-Policy"])
            self.assertEqual(asset_headers["Cache-Control"], "no-store")
        for path in ("/api/session", "/api/runs", "/api/runs/one", "/api/runs/one/steps/step"):
            self.assertEqual(self.request("GET", path)[0], 401)
        self.store.list_runs.assert_not_called()

    def test_authenticated_read_logout_and_expiry(self):
        self.login()
        self.assertEqual(json.loads(self.request("GET", "/api/runs")[2])["runs"][0]["id"], "one")
        self.assertEqual(self.request("GET", "/api/runs/one")[0], 200)
        self.assertEqual(self.request("GET", "/api/runs/one/live")[0], 200)
        self.store.get_live_agents.assert_called_once_with("one")
        self.assertEqual(self.request("GET", "/api/runs/one/steps/step")[0], 200)
        self.store.get_step.assert_called_once_with("one", "step")
        self.assertEqual(self.request("POST", "/api/logout", {})[0], 200)
        self.assertEqual(self.request("GET", "/api/runs")[0], 401)
        self.login()
        self.now += 43201
        self.assertEqual(self.request("GET", "/api/runs")[0], 401)

    def test_failed_login_rate_limit_expires(self):
        for _ in range(5):
            self.assertEqual(self.request("POST", "/api/login", {"password": "wrong"})[0], 401)
        self.assertEqual(self.request("POST", "/api/login", {"password": "查看密码"})[0], 429)
        self.now += 61
        self.login()

    def test_reject_cross_site_and_non_json_login(self):
        for headers in ({"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Content-Type": "text/plain"}, {"Origin": "null"}):
            self.assertEqual(self.request("POST", "/api/login", {"password": "查看密码"}, headers)[0], 403)
        self.assertFalse(self.server.sessions)

    def test_invalid_body_and_no_mutation_routes(self):
        self.assertEqual(self.request("POST", "/api/login", ["not a mapping"])[0], 400)
        self.assertEqual(self.request("POST", "/api/login", {"password": "x" * 9000})[0], 400)
        self.login()
        self.assertEqual(self.request("POST", "/api/runs/one/cancel", {})[0], 405)
        self.assertEqual(self.request("GET", "/../../run.json")[0], 404)
        self.assertEqual(self.request("GET", "/api/runs/one/../../run.json")[0], 404)
        self.store.get_run.assert_not_called()

    def test_errors_hide_paths_and_provider_exceptions(self):
        self.login()
        self.store.get_run.side_effect = KeyError("/private/secret")
        self.assertEqual(self.request("GET", "/api/runs/missing")[0], 404)
        self.store.get_run.side_effect = RuntimeError("password=hidden /private/file")
        status, _, data = self.request("GET", "/api/runs/one")
        self.assertEqual(status, 503)
        self.assertNotIn(b"hidden", data)
        self.assertNotIn(b"private", data)

    def test_rework_route_requires_auth_validates_and_delegates_while_cancel_stays_405(self):
        self.assertEqual(self.request("POST", "/api/runs/one/rework", {})[0], 401)
        self.store.submit_rework.assert_not_called()
        self.login()
        self.assertEqual(self.request("POST", "/api/runs/one/cancel", {})[0], 405)
        self.assertEqual(
            self.request("POST", "/api/runs/one/rework", {}, {"Origin": "http://evil.example"})[0],
            403,
        )
        for bad in ({"unknown": 1}, {"target_ticket_ids": []}, {"resume_only": "yes"}, {"instructions": 123}):
            self.assertEqual(self.request("POST", "/api/runs/one/rework", bad)[0], 400)
        self.store.submit_rework.return_value = {"ok": True, "driver_launched": True, "target_displays": ["coder[a]"]}
        status, _, data = self.request(
            "POST",
            "/api/runs/one/rework",
            {"target_ticket_ids": ["coder[a]"], "instructions": "fix mixin"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["ok"])
        self.store.submit_rework.assert_called_once_with(
            "one",
            target_ticket_ids=["coder[a]"],
            instructions="fix mixin",
            resume_only=False,
            operation_id=None,
            additional_seconds=None,
            additional_tokens=None,
            additional_agent_assignments=None,
            unlimited_budget=None,
        )
        self.store.submit_rework.side_effect = ValueError("cannot rework /secret/private/dir")
        status, _, data = self.request("POST", "/api/runs/one/rework", {})
        self.assertEqual(status, 400)
        self.assertNotIn(b"/secret", data)
        self.store.submit_rework.side_effect = RuntimeError("password=hidden /private/file")
        status, _, data = self.request("POST", "/api/runs/one/rework", {})
        self.assertEqual(status, 503)
        self.assertNotIn(b"hidden", data)
        self.assertNotIn(b"private", data)

class WebCLITests(unittest.TestCase):
    def test_temporary_token_tolerates_only_copy_formatting(self):
        server = object.__new__(WebServer)
        token = 'MP-2345-6789-2345'
        server.password_hash = hashlib.sha256(token.encode()).digest()
        server.temporary_password = True
        for value in (token, '\u2068`' + token + '`\u2069', '\ufeff\u00a0' + token + '\n',
                      '```\n' + token + '\n```', token[:3] + '\u200b' + token[3:]):
            self.assertTrue(server.password_matches(value))
        for value in (token.lower(), token + '9', '`' + token, token.replace('-', ' '),
                      token.replace('-', '\u2011'), token[:5] + ' ' + token[5:], '密码：' + token):
            self.assertFalse(server.password_matches(value))

    def test_arbitrary_passwords_remain_exact(self):
        server = object.__new__(WebServer)
        server.temporary_password = False
        for token in (' 查看密码 ', '`MP-2345-6789-2345`', 'abc\u200bdef'):
            server.password_hash = hashlib.sha256(token.encode()).digest()
            self.assertTrue(server.password_matches(token))
            self.assertFalse(server.password_matches(token.strip().replace('`', '').replace('\u200b', '')))

    def test_cli_defaults_and_dispatch_do_not_use_operations(self):
        args = parser().parse_args(["web", "--password-file", "/tmp/password"])
        self.assertEqual(args.port, 8765)
        self.assertEqual(args.host, "0.0.0.0")
        with patch("modport.web.serve", return_value=0) as server:
            self.assertEqual(main(["web", "--runs-root", "/tmp/runs", "--password-file", "/tmp/password"]), 0)
        server.assert_called_once_with("/tmp/runs", "0.0.0.0", 8765, "/tmp/password")

    def test_password_file_empty_or_oversize_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            password = Path(directory) / "password"
            for content in ("\n", "x" * 4097):
                password.write_text(content)
                with self.assertRaises(ValueError):
                    serve(directory, "127.0.0.1", 0, password)


# --- Source: test_web_data.py ---
from concurrent.futures import ThreadPoolExecutor

import hashlib

import json

import os

from pathlib import Path

import tempfile

import threading

import time

import unittest

from unittest.mock import patch

from modport.native_projection import read_run_snapshot_readonly

from modport.sdk_compat import SDK_VERSION, sdk_state_db_path

from modport.sdk_workflows import open_modport_workflow_engine

from modport.web_data import ProgressStore, _MAX_SNAPSHOT_BYTES, _safe, _step

from modport import MigrationOperations, MigrationRequest
from tests.support.stage_fakes import registry


class WebDataTests(unittest.TestCase):
    def test_health_refresh_does_not_depend_on_sdk_database_changes(self):
        row = {'state': 'running', 'active_steps': ['迁移执行']}
        health = {'pid': 123, 'birth': 'identity', 'status': 'running', 'timestamp': 100}
        with patch('modport.web_data.driver_snapshot_from_observation', return_value=health), \
                patch('modport.web_data.process_alive', return_value=False):
            observed = ProgressStore._with_driver_health(row, Path('/unused'))
            with patch('modport.web_data.time.time', return_value=105):
                recent = ProgressStore._with_driver_health(row, Path('/unused'))
        self.assertEqual('running', row['state'])
        self.assertEqual('running', observed['execution_state'])
        self.assertEqual('interrupted', observed['state'])
        self.assertIn('不能直接重跑', observed['active_steps'][0])
        self.assertEqual('running', recent['execution_state'])
        self.assertEqual('running', recent['state'])
        self.assertEqual('uncertain', recent['runner_health']['status'])
        self.assertEqual(['迁移执行'], recent['active_steps'])

    def test_other_pid_namespace_keeps_recent_run_visible_as_running(self):
        row = {'state': 'running', 'active_steps': ['迁移执行']}
        health = {'pid': 123, 'birth': 'identity', 'pid_namespace': 'pid:[driver]',
                  'status': 'running', 'timestamp': 100}
        with patch('modport.web_data.driver_snapshot_from_observation', return_value=health), \
                patch('modport.platform_runtime.pid_namespace', return_value='pid:[observer]'), \
                patch('modport.web_data.process_alive', return_value=True) as alive, \
                patch('modport.web_data.time.time', return_value=105):
            observed = ProgressStore._with_driver_health(row, Path('/unused'))
        alive.assert_not_called()
        self.assertEqual('running', observed['state'])
        self.assertEqual('uncertain', observed['runner_health']['status'])

    def test_other_pid_namespace_stale_heartbeat_is_unresponsive(self):
        row = {'state': 'running', 'active_steps': ['迁移执行']}
        health = {'pid': 123, 'birth': 'identity', 'pid_namespace': 'pid:[driver]',
                  'status': 'running', 'timestamp': 100}
        with patch('modport.web_data.driver_snapshot_from_observation', return_value=health), \
                patch('modport.platform_runtime.pid_namespace', return_value='pid:[observer]'), \
                patch('modport.web_data.time.time', return_value=140):
            observed = ProgressStore._with_driver_health(row, Path('/unused'))
        self.assertEqual('interrupted', observed['state'])
        self.assertEqual('unresponsive', observed['runner_health']['status'])
        self.assertEqual('driver_heartbeat_stale_pid_namespace_unverified',
                         observed['runner_health']['reason'])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.run = self.root / 'one'
        self.run.mkdir()
        self.header = {'format_version': 2, 'sdk_identity': {'source_version': SDK_VERSION},
                       'run_id': 'example', 'run_dir': str(self.run), 'started_at': 100,
                       'request': {'mod_id': 'Example', 'source_minecraft': '1.20.1',
                                   'target_minecraft': '26.1.2'}}
        self.write_header()
        self.engine = open_modport_workflow_engine(self.run, enable_dbos=False)
        self.addCleanup(self.engine.close)
        self.engine.store.create_or_get_run('example', 'modport_migration_workflow', self.header)
        self.store = ProgressStore(self.root)

    def get_snapshot(self):
        return read_run_snapshot_readonly(self.run, 'example')

    def write_header(self):
        (self.run / 'run.json').write_text(json.dumps(self.header))

    def expire(self):
        self.store._cache = {key: (0, fp, value) for key, (_, fp, value) in self.store._cache.items()}

    def test_real_snapshot_leaves_source_and_receipts_unchanged(self):
        original = self.get_snapshot()
        database = sdk_state_db_path(self.run)
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        result = self.store.list_runs()[0]
        self.assertFalse(result['stale'], result['error'])
        self.assertEqual('unverified', result['acceptance_status'])
        self.assertEqual(result['mod_id'], 'Example')
        self.assertEqual(result['source_version'], '1.20.1')
        self.assertEqual(len(result['id']), 64)
        self.assertEqual(self.get_snapshot(), original)
        self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), before)
        self.assertEqual(result['groups'][0]['steps'][0]['result'], '暂无结果')
        self.assertEqual(self.store.get_step(result['id'], result['groups'][0]['steps'][0]['id'])['label'], '获取源码')
        live = self.store.get_live_agents(result['id'])
        self.assertEqual('example', live['run_id'])
        self.assertEqual([], live['active_agents'])

    def test_singleflight_cache_and_defensive_copies(self):
        with patch.object(self.store, '_read', wraps=self.store._read) as read:
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda _: self.store.list_runs(), range(6)))
            self.assertEqual(read.call_count, 1)
            results[0][0]['groups'].clear()
            self.assertTrue(self.store.list_runs()[0]['groups'])

    def test_real_fork_join_dependencies_match_projected_ids(self):
        graph = {'plan_lock': [], 'coder.a': ['plan_lock'],
                 'coder.b': ['plan_lock'],
                 'target_integrate_build': ['coder.a', 'coder.b']}
        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/plan_lock', scope_path='root',
            role='plan_lock', instance_key=None, kind='stage', reworkable=False,
            owner_loop_key=None, input_digest='d0', input_lineage=[], payload={})
        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/development_convergence/coder[a]',
            scope_path='root/development_convergence', role='coder', instance_key='a',
            kind='stage', reworkable=True, owner_loop_key='root/development_convergence',
            input_digest='d1', input_lineage=[['root/plan_lock', 1]], payload={})
        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/development_convergence/coder[b]',
            scope_path='root/development_convergence', role='coder', instance_key='b',
            kind='stage', reworkable=True, owner_loop_key='root/development_convergence',
            input_digest='d2', input_lineage=[['root/plan_lock', 1]], payload={})
        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/development_convergence/target_integrate_build',
            scope_path='root/development_convergence', role='target_integrate_build', instance_key=None,
            kind='stage', reworkable=True, owner_loop_key='root/development_convergence',
            input_digest='d3', input_lineage=[
                ['root/development_convergence/coder[a]', 1],
                ['root/development_convergence/coder[b]', 1],
            ], payload={})
        original = self.get_snapshot()
        row = self.store.list_runs()[0]
        self.assertFalse(row['stale'], row['error'])
        steps = {step['id']: step for group in row['groups'] for step in group['steps']}
        opaque = lambda value: hashlib.sha256(value.encode()).hexdigest()
        for task_id, dependencies in graph.items():
            step = steps[opaque(task_id)]
            self.assertTrue(step['scheduled'])
            self.assertEqual(step['dependencies'], list(map(opaque, dependencies)))
        placeholders = [step for step in steps.values() if not step['scheduled']]
        self.assertTrue(placeholders)
        self.assertTrue(all(step['dependencies'] == [] for step in placeholders))
        self.assertEqual(self.get_snapshot(), original)

    def test_missing_dependency_references_remain_opaque_and_untruncated(self):
        dependencies = ['missing.%d' % index for index in range(25)]
        dependencies.append('missing.token=private-credential')
        snapshot = self.get_snapshot()
        snapshot['tasks'] = {'coder.g1': {'task_id': 'coder.g1',
                                        'dependencies': dependencies, 'attempts': []}}
        with patch('modport.web_data.read_run_snapshot_readonly', return_value=snapshot):
            row = self.store.list_runs()[0]
        self.assertFalse(row['stale'], row['error'])
        steps = [step for group in row['groups'] for step in group['steps']]
        step = next(step for step in steps if step['scheduled'])
        self.assertEqual(step['dependencies'], [hashlib.sha256(value.encode()).hexdigest()
                                                 for value in dependencies])
        self.assertTrue(set(step['dependencies']).isdisjoint(item['id'] for item in steps))
        self.assertNotIn('private-credential', json.dumps(row))

    def test_dependency_metadata_does_not_expose_raw_identifiers(self):
        secret = 'dependency.token=private-credential'
        step = _step('coder', {'task_id': 'coder', 'dependencies': [secret], 'attempts': []})
        self.assertTrue(step['scheduled'])
        self.assertNotIn('private-credential', json.dumps(step))
        self.assertEqual(step['dependencies'], [hashlib.sha256(secret.encode()).hexdigest()])
        placeholder = _step('coder')
        self.assertFalse(placeholder['scheduled'])
        self.assertEqual(placeholder['dependencies'], [])

    def test_preserves_last_good_result_on_refresh_failure(self):
        original = self.store.list_runs()[0]
        self.expire()
        self.header['started_at'] = 101
        self.write_header()
        with patch('modport.web_data.inspect_storage', side_effect=OSError('/secret/private/path')):
            failed = self.store.list_runs()[0]
        self.assertTrue(failed['stale'])
        self.assertEqual(failed['observed_at'], original['observed_at'])
        self.assertEqual(failed['groups'], original['groups'])
        self.assertNotIn('/secret', failed['error'])

    def test_unchanged_running_database_reuses_projection_after_ttl(self):
        original = self.store.list_runs()[0]
        self.assertEqual(original['state'], 'running')
        self.expire()
        with patch.object(self.store, '_read', side_effect=AssertionError('repeated backup')):
            refreshed = self.store.list_runs()[0]
        self.assertEqual(refreshed, original)

    def test_snapshot_budget_error_is_visible_without_persistent_cache(self):
        with patch.object(self.store, '_database_footprint', return_value=_MAX_SNAPSHOT_BYTES + 1):
            row = self.store.list_runs()[0]
        self.assertTrue(row['stale'])
        self.assertIn('资源限制', row['error'])
        self.assertFalse((self.root / '.modport-web-cache').exists())

    def test_terminal_cache_invalidates_on_database_change(self):
        self.engine.cancel_run('example', reason='user_cancelled')
        original = self.store.list_runs()[0]
        self.assertEqual(original['state'], 'cancelled')
        self.assertEqual(original['runner_health']['status'], 'stopped')
        self.assertEqual(original['runner_health']['reason'], 'sdk_run_terminal')
        detail = self.store.get_run(original['id'])
        self.assertEqual(detail['runner_health']['status'], 'stopped')
        self.expire()
        with patch.object(self.store, '_read', wraps=self.store._read) as read:
            self.store.list_runs()
            self.assertEqual(read.call_count, 0)
            self.expire()
            self.header['started_at'] = 200
            self.write_header()
            updated = self.store.list_runs()[0]
            self.assertEqual(read.call_count, 1)
            self.assertTrue(updated['stale'])

    def test_invalid_and_legacy_runs_do_not_hide_valid_run(self):
        bad = self.root / 'bad'
        bad.mkdir()
        (bad / 'run.json').write_text('{')
        legacy = self.root / 'legacy'
        legacy.mkdir()
        (legacy / 'control.sqlite3').touch()
        rows = self.store.list_runs()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(not row['stale'] for row in rows), 1)
        self.assertEqual(sum(row['state'] == 'unavailable' for row in rows), 2)
        legacy_row = next(row for row in rows if row['run_id'] == 'legacy')
        self.assertIn('旧版运行记录', legacy_row['error'])
        self.assertNotIn('FileNotFoundError', legacy_row['error'])
        self.assertEqual(legacy_row['groups'], [])

    def test_symlink_discovery_sidecars_and_unknown_ids(self):
        (self.root / 'alias').symlink_to(self.run, target_is_directory=True)
        self.assertEqual(len(self.store.list_runs()), 1)
        for identifier in ('../one', str(self.run), 'a' * 64):
            with self.assertRaises(KeyError):
                self.store.get_run(identifier)
        self.expire()
        (self.run / '.modport' / 'sdk' / 'state.sqlite3-journal').symlink_to(self.root / 'outside')
        self.assertTrue(self.store.list_runs()[0]['stale'])

    def test_incompatible_database_rejected_before_constructor(self):
        with patch('modport.web_data.inspect_storage', return_value={'compatible': False, 'schema_version': 'unsupported'}), \
                patch('modport.web_data.read_run_snapshot_readonly') as reader:
            self.assertTrue(self.store.list_runs()[0]['stale'])
            reader.assert_not_called()

    def test_business_failure_retry_and_context_allowlist(self):
        attempt = {'state': 'succeeded', 'command': {'payload': {'stage_id': 'target_build',
            'payload': {'request': {'source_minecraft': '1.20.1', 'target_minecraft': '26.1.2'},
                        'prompt': 'secret prompt'}, 'options': {'token': 'secret token'}}},
            'result': {'value': {'status': 'failed', 'detail': 'build failed password=hidden',
                'error_code': 'build_failed', 'outputs': {'summary': '<script>text</script>',
                'prompt': 'secret prompt', 'log': '/private/build.log'}}},
            'kernel_snapshot': {'attempt': 3}}
        step = _step('target_build', {'task_id': 'target_build.g2', 'dependencies': ['development_integrate'],
                                    'attempts': [attempt, attempt]})
        self.assertEqual(step['state'], 'failed')
        self.assertEqual(step['attempts'][0]['execution_retries'], 2)
        self.assertIn('返工', step['attempts'][-1]['label'])
        serialized = json.dumps(step)
        self.assertNotIn('hidden', serialized)
        self.assertNotIn('secret prompt', serialized)
        self.assertNotIn('/private/build.log', serialized)
        self.assertIn('源版本：1.20.1', step['inputs'])

    def test_all_active_parallel_tasks_and_waits_are_projected(self):
        snapshot = self.get_snapshot()
        snapshot['tasks'] = {name: {'task_id': name, 'dependencies': [], 'attempts': [
            {'state': state, 'command': {'payload': {'stage_id': stage}}, 'result': None}]}
            for name, stage, state in [('coder.g1.a', 'coder', 'running'),
                                       ('coder.g1.b', 'coder', 'queued'),
                                       ('contract_draft', 'contract_draft', 'running')]}
        snapshot['waits'] = {'admin': {'state': 'open'}}
        with patch('modport.web_data.read_run_snapshot_readonly', return_value=snapshot):
            row = self.store.list_runs()[0]
        self.assertFalse(row['stale'], row['error'])
        self.assertEqual(len(row['active_steps']), 4)
        self.assertIn('等待外部处理', row['active_steps'])

    def test_real_modport_header_is_supported(self):
        from modport import MigrationRequest, MigrationOperations
        operations = MigrationOperations(handlers=registry(), isolation_mode='thread')
        operations.submit(MigrationRequest('real', 'https://example.invalid/mod.git',
            '1.20.1', '26.1.2', source_revision='a' * 40),
            run_dir=self.root / 'real', run_id='real')
        rows = self.store.list_runs()
        row = next(row for row in rows if row['mod_id'] == 'real')
        self.assertFalse(row['stale'], row['error'])

    def test_waiting_and_terminal_reason(self):
        snapshot = self.get_snapshot()
        snapshot['waits'] = {'admin': {'state': 'open'}}
        snapshot['application_state'] = {'terminal_reason': 'needs_credentials token=secret'}
        with patch('modport.web_data.read_run_snapshot_readonly', return_value=snapshot):
            row = self.store.list_runs()[0]
        self.assertEqual(row['state'], 'waiting')
        self.assertNotIn('secret', row['error'])
        self.expire()
        snapshot['state'] = 'failed'
        self.engine.store.update_run_status('example', 'failed', error={'message': 'failed'})
        with patch('modport.web_data.read_run_snapshot_readonly', return_value=snapshot):
            row = self.store.list_runs()[0]
        self.assertEqual(row['state'], 'failed')
        self.assertEqual(row['active_steps'], [])

    def test_inherited_effective_and_invalidated_success(self):
        snapshot = self.get_snapshot()
        source = {'task_id': 'source', 'stage_id': 'source', 'command_id': 'old-source',
                  'status': 'completed', 'detail': 'inherited source', 'outputs': {}}
        snapshot['application_state'] = {'effective': {'source': source}, 'processed': ['old-build']}
        snapshot['tasks'] = {'target_build': {'task_id': 'target_build', 'dependencies': ['source'],
            'attempts': [{'state': 'succeeded', 'command': {'execution_id': 'old-build',
                'payload': {'stage_id': 'target_build'}},
                'result': {'value': {'status': 'completed', 'detail': 'old build'}}}]}}
        with patch('modport.web_data.read_run_snapshot_readonly', return_value=snapshot):
            row = self.store.list_runs()[0]
        steps = [step for group in row['groups'] for step in group['steps']]
        source_step = next(step for step in steps if step['label'] == '获取源码')
        build = next(step for step in steps if step['label'] == '目标构建')
        self.assertEqual(source_step['state'], 'succeeded')
        self.assertTrue(source_step['inherited'])
        self.assertFalse(build['inherited'])
        self.assertEqual(source_step['result'], 'inherited source')
        self.assertTrue(source_step['scheduled'])
        self.assertEqual(source_step['dependencies'], [])
        self.assertEqual(build['state'], 'pending')
        self.assertTrue(build['scheduled'])
        self.assertEqual(build['dependencies'], [source_step['id']])
        self.assertIn('失效', build['progress'])
        self.assertEqual(build['attempts'][0]['state'], 'succeeded')

    def test_rejected_review_is_failed_even_when_execution_completed(self):
        task = {'task_id': 'code_review', 'attempts': [{'state': 'succeeded',
            'command': {}, 'result': {'value': {'status': 'completed',
                'outputs': {'verdict': 'rejected'}}}}]}
        step = _step('code_review', task)
        self.assertEqual(step['state'], 'failed')
        self.assertEqual(step['attempts'][0]['state'], 'failed')

    def test_protocol_v2_review_ok_after_rework_is_succeeded_and_skips_placeholder_summary(self):
        from modport.telemetry import NO_FINAL_AGENT_MESSAGE
        rework_attempt = {
            'state': 'succeeded',
            'command': {'payload': {'stage_id': 'behavior_review'}},
            'result': {'value': {
                'status': 'completed',
                'detail': 'coding agent completed',
                'outputs': {'decision': {
                    'kind': 'review',
                    'protocol_version': 2,
                    'decision': {'action': 'rework', 'reason': 'Needs focused-button keyboard precedence.'},
                }},
            }},
        }
        placeholder_txt = self.run / 'logs' / 'agent-behavior_review-2.txt'
        placeholder_txt.parent.mkdir(parents=True, exist_ok=True)
        placeholder_txt.write_text(NO_FINAL_AGENT_MESSAGE, encoding='utf-8')
        report_md = self.run / 'report.md'
        report_md.write_text('# Reviewed\nAll 32 behavior groups verified.', encoding='utf-8')
        txt_ref = {'path': 'logs/agent-behavior_review-2.txt',
                   'sha256': hashlib.sha256(placeholder_txt.read_bytes()).hexdigest()}
        md_ref = {'path': 'report.md',
                  'sha256': hashlib.sha256(report_md.read_bytes()).hexdigest()}
        ok_attempt = {
            'state': 'succeeded',
            'command': {'payload': {'stage_id': 'behavior_review'}},
            'result': {'value': {
                'status': 'completed',
                'detail': 'coding agent completed',
                'outputs': {
                    'last_message': 'logs/agent-behavior_review-2.txt',
                    'artifact_refs': {
                        'behavior_review:last_message': txt_ref,
                        'stage_output:behavior_review:.modport/behavior-review.md': md_ref,
                    },
                    'decision': {
                        'kind': 'review',
                        'protocol_version': 2,
                        'decision': {'action': 'ok', 'reason': 'All 32 behavior groups verified.'},
                    },
                },
            }},
        }
        snapshot = self.get_snapshot()
        snapshot['tasks'] = {
            'behavior_review': {
                'task_id': 'behavior_review',
                'dependencies': ['behavior_extract'],
                'attempts': [rework_attempt, ok_attempt],
            },
            'migration_plan': {
                'task_id': 'migration_plan',
                'dependencies': [],
                'attempts': [{
                    'state': 'succeeded',
                    'command': {'payload': {'stage_id': 'migration_plan'}},
                    'result': {'value': {
                        'status': 'completed',
                        'detail': 'coding agent completed',
                        'outputs': {
                            'last_message': 'logs/agent-behavior_review-2.txt',
                            'artifact_refs': {
                                'migration_plan:last_message': txt_ref,
                                'stage_output:migration_plan:.modport/migration-plan.md': md_ref,
                            },
                        },
                    }},
                }],
            },
        }
        with patch('modport.web_data.read_run_snapshot_readonly', return_value=snapshot):
            row = self.store.list_runs()[0]
            review_step = next(s for g in row['groups'] for s in g['steps'] if s['stage_id'] == 'behavior_review')
            plan_step = next(s for g in row['groups'] for s in g['steps'] if s['stage_id'] == 'migration_plan')
            self.assertEqual(review_step['state'], 'succeeded')
            self.assertEqual([a['state'] for a in review_step['attempts']], ['failed', 'succeeded'])
            self.assertIn('focused-button', review_step['attempts'][0]['detail'])
            self.assertIn('32 behavior groups', review_step['attempts'][1]['detail'])
            self.assertIn('审查结论：ok', review_step['result'])
            fetched_review = ProgressStore(self.root).get_step(row['id'], review_step['id'])
            self.assertNotIn('No final agent message', fetched_review['result'])
            fetched_plan = ProgressStore(self.root).get_step(row['id'], plan_step['id'])
            self.assertIn('All 32 behavior groups verified.', fetched_plan['result'])

    def test_replaced_generation_is_history_not_outstanding_rework(self):
        snapshot = self.get_snapshot()
        snapshot['state'] = 'succeeded'
        outcome = {'task_id': 'acceptance_build.g2', 'stage_id': 'acceptance_build',
                   'command_id': 'new-build', 'status': 'completed', 'outputs': {}}
        snapshot['application_state'] = {'effective': {'acceptance_build': outcome},
                                         'processed': ['old-build', 'new-build']}
        snapshot['tasks'] = {
            name: {'task_id': name, 'dependencies': ['target_build.' + name.rsplit('.', 1)[-1]],
                'attempts': [{'state': 'succeeded',
                'command': {'execution_id': command, 'payload': {'stage_id': 'acceptance_build'}},
                'result': {'value': {**outcome, 'task_id': name, 'command_id': command}}}]}
            for name, command in [('acceptance_build.g1', 'old-build'), ('acceptance_build.g2', 'new-build')]}
        with patch('modport.web_data.read_run_snapshot_readonly', return_value=snapshot):
            row = self.store.list_runs()[0]
        self.assertEqual('succeeded', row['execution_state'])
        self.assertEqual('unverified', row['acceptance_status'])
        steps = [step for group in row['groups'] for step in group['steps']
                 if step['label'].startswith('验收构建')]
        self.assertEqual([step['state'] for step in steps], ['superseded', 'succeeded'])
        self.assertEqual(steps[0]['attempts'][0]['state'], 'succeeded')
        self.assertTrue(all(step['scheduled'] for step in steps))
        self.assertEqual([step['dependencies'] for step in steps], [
            [hashlib.sha256(('target_build.g%d' % generation).encode()).hexdigest()]
            for generation in (1, 2)])

    def test_referenced_summary_is_bounded_contained_and_verified(self):
        snapshot = self.get_snapshot()
        message = self.run / 'summary.md'
        message.write_text('Summary token=hidden')
        ref = {'path': 'summary.md', 'sha256': hashlib.sha256(message.read_bytes()).hexdigest()}
        snapshot['tasks'] = {'migration_plan': {'task_id': 'migration_plan', 'dependencies': [],
            'attempts': [{'state': 'succeeded', 'command': {'payload': {'stage_id': 'migration_plan'}},
                'result': {'value': {'status': 'completed', 'outputs': {
                    'artifact_refs': {'planning_summary:migration_plan': ref}}}}}]}}
        with patch('modport.web_data.read_run_snapshot_readonly', return_value=snapshot):
            row = self.store.list_runs()[0]
        step = next(step for group in row['groups'] for step in group['steps'] if step['label'] == '迁移方案')
        self.assertIn('Summary', self.store.get_step(row['id'], step['id'])['result'])
        self.assertNotIn('hidden', self.store.get_step(row['id'], step['id'])['result'])
        with self.assertRaises(ValueError):
            self.store._summary(self.run, {**ref, 'sha256': '0' * 64})
        outside = self.root / 'private.txt'
        outside.write_text('private')
        for bad in ({'path': '../private.txt'}, {'path': str(outside)}):
            with self.assertRaises(ValueError):
                self.store._summary(self.run, bad)
        message.write_bytes(b'x' * 65537)
        with self.assertRaises(ValueError):
            self.store._summary(self.run, {'path': 'summary.md'})
        pipe = self.run / 'summary-pipe'
        os.mkfifo(pipe)
        with self.assertRaises(ValueError):
            self.store._summary(self.run, {'path': pipe.name})

    def test_bounded_redaction(self):
        result = _safe('token=secret https://user:pass@example.org Bearer abc ghp_123456789012345')
        for secret in ('secret', 'user:pass', 'abc', 'ghp_123456789012345'):
            self.assertNotIn(secret, result)
        self.assertLessEqual(len(_safe('x' * 100000)), 801)

    def test_parked_converge_breaker_projects_recommendation_and_submit_rework_dispatches(self):
        from dispatcher_sdk.workflows import CircuitBreakerPolicy, CircuitBreakerTrippedError, Decision
        from dispatcher_sdk.workflows.convergence import apply_unified_decision

        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/plan_lock', scope_path='root',
            role='plan_lock', instance_key=None, kind='stage', reworkable=False,
            owner_loop_key=None, input_digest='d0', input_lineage=[], payload={},
        )
        self.engine.store.settle_ticket(
            run_id='example', ticket_id='root/plan_lock', rev=1, role='plan_lock',
            instance_key=None, input_digest='d0', input_lineage=[],
            data={'tasks': [{'id': 'a', 'owned_paths': ['src/A.java']}]},
            artifacts={}, git_commit=None, session_id=None, invocation_id='inv0',
        )
        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/development_convergence/coder[a]',
            scope_path='root/development_convergence', role='coder', instance_key='a',
            kind='stage', reworkable=True, owner_loop_key='root/development_convergence',
            input_digest='d1', input_lineage=[['root/plan_lock', 1]], payload={},
        )
        self.engine.store.settle_ticket(
            run_id='example', ticket_id='root/development_convergence/coder[a]', rev=1,
            role='coder', instance_key='a', input_digest='d1',
            input_lineage=[['root/plan_lock', 1]], data={'unit': 'a'},
            artifacts={}, git_commit=None, session_id=None, invocation_id='inv1',
        )
        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/development_convergence/target_integrate_build',
            scope_path='root/development_convergence', role='target_integrate_build', instance_key=None,
            kind='stage', reworkable=False, owner_loop_key='root/development_convergence',
            input_digest='d2', input_lineage=[['root/development_convergence/coder[a]', 1]], payload={},
        )
        self.engine.store.settle_ticket(
            run_id='example', ticket_id='root/development_convergence/target_integrate_build', rev=1,
            role='target_integrate_build', instance_key=None, input_digest='d2',
            input_lineage=[['root/development_convergence/coder[a]', 1]], data={'ok': True},
            artifacts={}, git_commit=None, session_id=None, invocation_id='inv2',
        )
        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/development_convergence/code_review',
            scope_path='root/development_convergence', role='code_review', instance_key=None,
            kind='decision', reworkable=False, owner_loop_key='root/development_convergence',
            input_digest='d3', input_lineage=[['root/development_convergence/target_integrate_build', 1]], payload={},
        )
        self.engine.store.get_or_create_loop('example', 'root/development_convergence', max_rounds=1)
        with self.assertRaises(CircuitBreakerTrippedError):
            apply_unified_decision(
                self.engine.store,
                run_id='example',
                decision_key='review:1',
                source_kind='review',
                reviewer_ticket_id='root/development_convergence/code_review',
                decision=Decision.rework(
                    target='root/development_convergence/coder[a]',
                    instructions='fix block entity registration',
                    reason='missing registry entry',
                ),
                allowed_target_ids=['root/development_convergence/coder[a]'],
                loop_key='root/development_convergence',
                round_num=1,
                breaker=CircuitBreakerPolicy(max_rounds=1),
            )
        row = self.store.list_runs()[0]
        ua = row['unblock_action']
        self.assertTrue(ua['can_unblock'])
        self.assertEqual('converge_breaker', ua['block_kind'])
        self.assertEqual(['coder[a]'], ua['recommended_displays'])
        self.assertEqual('fix block entity registration', ua['recommended_instructions'])

        with patch('modport.web_data.ensure_run_driver_active', return_value={'driver_launched': True, 'driver_mode': 'detached_cli_driver'}) as launcher:
            result = self.store.submit_rework(row['id'], instructions='also run compileJava')
        launcher.assert_called_once_with(self.run, 'example')
        self.assertTrue(result['ok'])
        self.assertEqual('rework', result['applied_action'])
        self.assertEqual(['coder[a]'], result['target_displays'])
        self.assertEqual('running', self.engine.store.get_run('example')['status'])
        coder_ticket = self.engine.store.get_ticket('example', 'root/development_convergence/coder[a]')
        self.assertEqual('pending', coder_ticket['state'])
        self.assertIn('also run compileJava', coder_ticket['rework_feedback']['instructions'])
        self.assertIn('fix block entity registration', coder_ticket['rework_feedback']['instructions'])
        build_ticket = self.engine.store.get_ticket('example', 'root/development_convergence/target_integrate_build')
        self.assertEqual('invalidated', build_ticket['state'])
        loop_row = self.engine.store.get_or_create_loop('example', 'root/development_convergence')
        self.assertEqual('active', loop_row['state'])

        # Resume-only mode reopens without invalidating settled upstream coder tickets.
        self.engine.store.update_run_status('example', 'failed', error={'message': 'transient failure'})
        with patch('modport.web_data.ensure_run_driver_active', return_value={'driver_launched': True, 'driver_mode': 'detached_cli_driver'}):
            resume_res = self.store.submit_rework(row['id'], resume_only=True)
        self.assertEqual('reopen', resume_res['applied_action'])
        self.assertEqual('running', self.engine.store.get_run('example')['status'])

    def test_parked_coordination_wait_projects_wait_reason_and_reopens_waiting_stage(self):
        from dispatcher_sdk.workflows import Decision
        from dispatcher_sdk.workflows.convergence import apply_unified_decision

        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/development_convergence/coder[__integrate__]',
            scope_path='root/development_convergence', role='coder', instance_key='__integrate__',
            kind='role', reworkable=True, owner_loop_key='root/development_convergence',
            input_digest='d1', input_lineage=[], payload={},
        )
        self.engine.store.settle_ticket(
            run_id='example', ticket_id='root/development_convergence/coder[__integrate__]', rev=1,
            role='coder', instance_key='__integrate__', input_digest='d1',
            input_lineage=[], data={'unit': '__integrate__'},
            artifacts={}, git_commit=None, session_id=None, invocation_id='inv1',
        )
        self.engine.store.register_or_invalidate_ticket(
            run_id='example', ticket_id='root/development_convergence/target_integrate_build',
            scope_path='root/development_convergence', role='target_integrate_build', instance_key=None,
            kind='step', reworkable=False, owner_loop_key='root/development_convergence',
            input_digest='d2', input_lineage=[['root/development_convergence/coder[__integrate__]', 1]], payload={},
        )
        apply_unified_decision(
            self.engine.store,
            run_id='example',
            decision_key='sup:wait:1',
            source_kind='supervisor',
            reviewer_ticket_id='supervisor:root/development_convergence/target_integrate_build',
            decision=Decision(
                action='wait',
                wait_key='operator:example:rev24-evidence-access',
                reason='Static checker flagged retired armor_material literals while evidence path was blocked.',
                instructions='Operator intervention requested: verify alignment fix and resume waiting step.',
            ),
            allowed_target_ids=['root/development_convergence/coder[__integrate__]'],
            loop_key='root/development_convergence',
            round_num=1,
            faulted_ticket_id='root/development_convergence/target_integrate_build',
        )
        (self.run / 'desktop-watchdog-state.json').write_text(json.dumps({
            'instance': 'example',
            'execution_run_id': 'example',
            'state': 'running',
            'reason': 'open_coordination_wait',
        }), encoding='utf-8')
        dead_snap = {'pid': 999999, 'birth': 'dead:1', 'status': 'stopped', 'timestamp': 10.0}
        with patch('modport.web_data.driver_snapshot_from_observation', return_value=dead_snap), \
                patch('modport.web_data.process_alive', return_value=False):
            self.expire()
            row = self.store.list_runs()[0]
        self.assertEqual('waiting', row['state'])
        self.assertEqual('stopped', row['runner_health']['status'])
        ua = row['unblock_action']
        self.assertTrue(ua['can_unblock'])
        self.assertEqual('parked_escalated', ua['block_kind'])
        self.assertIn('retired armor_material literals', ua['block_reason'])
        self.assertNotEqual('open_coordination_wait', ua['block_reason'])
        self.assertIn('Operator intervention requested', ua['recommended_instructions'])
        self.assertEqual([], ua['recommended_targets'])

        with patch('modport.web_data.ensure_run_driver_active', return_value={'driver_launched': True, 'driver_mode': 'watchdog_respawn'}):
            resumed = self.store.submit_rework(row['id'])
        self.assertTrue(resumed['ok'])
        self.assertEqual('reopen', resumed['applied_action'])
        self.assertEqual('running', self.engine.store.get_run('example')['status'])
        self.assertEqual([], self.engine.store.list_open_waits('example'))
        self.assertEqual('settled', self.engine.store.get_ticket('example', 'root/development_convergence/coder[__integrate__]')['state'])
        self.assertEqual('pending', self.engine.store.get_ticket('example', 'root/development_convergence/target_integrate_build')['state'])

class BoundedWebStatusTests(unittest.TestCase):
    """Current list projection and selected SDK evidence are separate reads."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.run = MigrationOperations(handlers=registry(), isolation_mode='thread').submit(
            MigrationRequest('example', 'https://example.invalid/mod.git', '1.20.1', '26.1.2',
                             source_revision='a' * 40),
            run_dir=self.root / 'run', run_id='bounded-web-status')
        self.store = ProgressStore(self.root)

    def test_direct_readonly_projection_keeps_run_visible_and_evidence_fresh(self):
        row = self.store.list_runs()[0]
        self.assertEqual(row['run_id'], self.run.run_id)
        self.assertEqual(row['state'], 'running')
        self.assertEqual(row['current_wait']['status'], 'none')
        evidence = self.store.get_evidence(row['id'])
        self.assertEqual(evidence['run_id'], self.run.run_id)
        self.assertEqual(evidence['revision'], 1)
        self.assertIn('last_code_change', evidence)
        self.assertIn('last_successful_authenticated_verification', evidence)
        self.assertIn('current_wait', evidence)

    def test_suppressed_watchdog_control_marks_stopped_or_superseded_not_interrupted(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sup_dir = base / 'superseded-inst'
            stop_dir = base / 'stopped-inst'
            live_dir = base / 'live-inst'
            for d in (sup_dir, stop_dir, live_dir):
                d.mkdir()
            (sup_dir / 'desktop-watchdog-control.json').write_text(json.dumps({
                'suppressed': True, 'reason': 'superseded_by_framework_repair', 'at': 100.0,
            }))
            (stop_dir / 'desktop-watchdog-control.json').write_text(json.dumps({
                'suppressed': True, 'reason': 'user_stop', 'at': 100.0,
            }))
            (live_dir / 'desktop-watchdog-control.json').write_text(json.dumps({
                'suppressed': False, 'reason': 'launch', 'at': 100.0,
            }))
            health = {'pid': 123, 'birth': 'identity', 'status': 'running', 'timestamp': 100}
            row = {'state': 'running', 'active_steps': ['运行中']}
            with patch('modport.web_data.driver_snapshot_from_observation', return_value=health), \
                    patch('modport.web_data.process_alive', return_value=False):
                obs_sup = ProgressStore._with_driver_health(row, sup_dir)
                obs_stop = ProgressStore._with_driver_health(row, stop_dir)
                obs_live = ProgressStore._with_driver_health(row, live_dir)
        self.assertEqual('superseded', obs_sup['state'])
        self.assertEqual([], obs_sup['active_steps'])
        self.assertEqual('stopped', obs_sup['runner_health']['status'])
        self.assertEqual('stopped', obs_stop['state'])
        self.assertEqual([], obs_stop['active_steps'])
        self.assertEqual('stopped', obs_stop['runner_health']['status'])
        self.assertEqual('interrupted', obs_live['state'])

if __name__ == '__main__':
    unittest.main()
