#!/usr/bin/env python3
"""Unit and workflow-wiring tests for scripts/require-main-ci.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('require_main_ci', ROOT / 'scripts/require-main-ci.py')
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)

SERVER_REPO = 'JECT-Study/Ziper-5th-Server'
INFRA_REPO = 'JECT-Study/Ziper-5th-Infra'
SERVER_SHA = 'a' * 40
INFRA_SHA = 'b' * 40


def make_run(repo: str, sha: str, *, run_id: int = 101, status: str = 'completed',
             conclusion: str | None = 'success', branch: str = 'main', event: str = 'push') -> dict:
    return {
        'id': run_id,
        'head_sha': sha,
        'head_branch': branch,
        'event': event,
        'status': status,
        'conclusion': conclusion,
        'html_url': f'https://github.com/{repo}/actions/runs/{run_id}',
    }


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class RequireMainCiTests(unittest.TestCase):
    def test_immediate_success_passes_without_waiting(self):
        clock = FakeClock()
        logs: list[str] = []
        result = gate.wait_for_target(
            SERVER_REPO, SERVER_SHA,
            query=lambda *a, **kw: [make_run(SERVER_REPO, SERVER_SHA, run_id=42)],
            monotonic=clock.monotonic, sleep=clock.sleep, log=logs.append,
        )
        self.assertTrue(result['ok'])
        self.assertEqual(result['runId'], 42)
        self.assertEqual(clock.sleeps, [])
        self.assertTrue(any('PASS' in line and '#42' in line for line in logs))

    def test_in_progress_waits_and_passes_on_success(self):
        clock = FakeClock()
        responses = iter([
            [make_run(SERVER_REPO, SERVER_SHA, run_id=50, status='queued', conclusion=None)],
            [make_run(SERVER_REPO, SERVER_SHA, run_id=50, status='in_progress', conclusion=None)],
            [make_run(SERVER_REPO, SERVER_SHA, run_id=50, status='completed', conclusion='success')],
        ])
        logs: list[str] = []
        result = gate.wait_for_target(
            SERVER_REPO, SERVER_SHA,
            timeout_seconds=120, poll_interval_seconds=15,
            query=lambda *a, **kw: next(responses),
            monotonic=clock.monotonic, sleep=clock.sleep, log=logs.append,
        )
        self.assertTrue(result['ok'])
        self.assertEqual(clock.sleeps, [15, 15])
        self.assertTrue(any('WAIT' in line and 'in_progress' in line for line in logs))

    def test_in_progress_retry_waits_even_if_older_run_failed(self):
        clock = FakeClock()
        responses = iter([
            [
                make_run(SERVER_REPO, SERVER_SHA, run_id=61, status='in_progress', conclusion=None),
                make_run(SERVER_REPO, SERVER_SHA, run_id=60, status='completed', conclusion='failure'),
            ],
            [
                make_run(SERVER_REPO, SERVER_SHA, run_id=61, status='completed', conclusion='success'),
                make_run(SERVER_REPO, SERVER_SHA, run_id=60, status='completed', conclusion='failure'),
            ],
        ])
        result = gate.wait_for_target(
            SERVER_REPO, SERVER_SHA,
            timeout_seconds=120, poll_interval_seconds=10,
            query=lambda *a, **kw: next(responses),
            monotonic=clock.monotonic, sleep=clock.sleep, log=lambda _: None,
        )
        self.assertTrue(result['ok'])
        self.assertEqual(result['runId'], 61)
        self.assertEqual(clock.sleeps, [10])

    def test_completed_failure_fails_fast_without_waiting(self):
        clock = FakeClock()
        with self.assertRaises(gate.GateError) as ctx:
            gate.wait_for_target(
                SERVER_REPO, SERVER_SHA,
                timeout_seconds=600, poll_interval_seconds=15,
                query=lambda *a, **kw: [make_run(SERVER_REPO, SERVER_SHA, run_id=77, status='completed', conclusion='failure')],
                monotonic=clock.monotonic, sleep=clock.sleep, log=lambda _: None,
            )
        self.assertEqual(ctx.exception.reason, 'ci_not_successful')
        self.assertEqual(ctx.exception.run_id, 77)
        self.assertIn('conclusion=failure', str(ctx.exception))
        self.assertEqual(clock.sleeps, [])

    def test_in_progress_timeout_fails_with_clear_reason(self):
        clock = FakeClock()
        with self.assertRaises(gate.GateError) as ctx:
            gate.wait_for_target(
                SERVER_REPO, SERVER_SHA,
                timeout_seconds=25, poll_interval_seconds=15,
                query=lambda *a, **kw: [make_run(SERVER_REPO, SERVER_SHA, run_id=88, status='in_progress', conclusion=None)],
                monotonic=clock.monotonic, sleep=clock.sleep, log=lambda _: None,
            )
        self.assertEqual(ctx.exception.reason, 'ci_timeout')
        self.assertEqual(clock.sleeps, [15, 10])

    def test_missing_run_uses_short_grace_then_passes_when_appeared(self):
        clock = FakeClock()
        responses = iter([
            [],
            [make_run(SERVER_REPO, SERVER_SHA, run_id=91, status='in_progress', conclusion=None)],
            [make_run(SERVER_REPO, SERVER_SHA, run_id=91, status='completed', conclusion='success')],
        ])
        result = gate.wait_for_target(
            SERVER_REPO, SERVER_SHA,
            timeout_seconds=120, poll_interval_seconds=10, missing_grace_seconds=20,
            query=lambda *a, **kw: next(responses),
            monotonic=clock.monotonic, sleep=clock.sleep, log=lambda _: None,
        )
        self.assertTrue(result['ok'])
        self.assertEqual(clock.sleeps, [10, 10])

    def test_missing_run_fails_after_short_grace_without_full_timeout(self):
        clock = FakeClock()
        with self.assertRaises(gate.GateError) as ctx:
            gate.wait_for_target(
                SERVER_REPO, SERVER_SHA,
                timeout_seconds=600, poll_interval_seconds=15, missing_grace_seconds=30,
                query=lambda *a, **kw: [],
                monotonic=clock.monotonic, sleep=clock.sleep, log=lambda _: None,
            )
        self.assertEqual(ctx.exception.reason, 'ci_run_missing')
        self.assertEqual(clock.sleeps, [15, 15])

    def test_ignores_wrong_branch_or_event_runs(self):
        clock = FakeClock()
        pr_run = make_run(SERVER_REPO, SERVER_SHA, run_id=99, branch='develop', event='pull_request')
        with self.assertRaises(gate.GateError) as ctx:
            gate.wait_for_target(
                SERVER_REPO, SERVER_SHA,
                timeout_seconds=30, poll_interval_seconds=10, missing_grace_seconds=0,
                query=lambda *a, **kw: [pr_run],
                monotonic=clock.monotonic, sleep=clock.sleep, log=lambda _: None,
            )
        self.assertEqual(ctx.exception.reason, 'ci_run_missing')

    def test_transient_query_errors_retry_and_persistent_error_fails_without_leaking_token(self):
        clock = FakeClock()
        attempts = {'count': 0}

        def flaky(*args, **kwargs):
            attempts['count'] += 1
            if attempts['count'] < 3:
                raise RuntimeError('gh_api_exit_1')
            return [make_run(INFRA_REPO, INFRA_SHA, run_id=12)]

        result = gate.wait_for_target(
            INFRA_REPO, INFRA_SHA,
            timeout_seconds=60, poll_interval_seconds=5,
            query=flaky, monotonic=clock.monotonic, sleep=clock.sleep, log=lambda _: None,
        )
        self.assertTrue(result['ok'])
        self.assertEqual(clock.sleeps, [5, 5])

        clock2 = FakeClock()
        with self.assertRaises(gate.GateError) as ctx:
            gate.wait_for_target(
                INFRA_REPO, INFRA_SHA,
                timeout_seconds=60, poll_interval_seconds=5,
                query=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('gh_api_exit_1')),
                monotonic=clock2.monotonic, sleep=clock2.sleep, log=lambda _: None,
            )
        self.assertEqual(ctx.exception.reason, 'ci_query_failed')
        self.assertEqual(clock2.sleeps, [5, 5])

    def test_invalid_target_is_rejected_by_cli(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / 'scripts/require-main-ci.py'), '--target', 'invalid-spec'],
            capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)

    def test_main_writes_step_summary_on_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / 'summary.md'
            with patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': str(summary)}),                     patch.object(gate, 'wait_for_target', return_value={
                        'repository': SERVER_REPO, 'commit': SERVER_SHA, 'ok': True,
                        'reason': 'ci_success', 'status': 'completed', 'conclusion': 'success',
                        'runId': 321, 'runUrl': f'https://github.com/{SERVER_REPO}/actions/runs/321',
                    }):
                code = gate.main(['--target', f'{SERVER_REPO}:{SERVER_SHA}'])
            self.assertEqual(code, 0)
            content = summary.read_text(encoding='utf-8')
            self.assertIn('PASS', content)
            self.assertIn('run #321', content)

            summary2 = Path(directory) / 'summary-fail.md'
            err = gate.GateError(
                'ci_timeout', '[ci-gate] FAIL timed out',
                repository=SERVER_REPO, commit=SERVER_SHA, status='in_progress',
                run_id=654, run_url=f'https://github.com/{SERVER_REPO}/actions/runs/654',
            )
            with patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': str(summary2)}),                     patch.object(gate, 'wait_for_target', side_effect=err):
                code2 = gate.main(['--target', f'{SERVER_REPO}:{SERVER_SHA}'])
            self.assertEqual(code2, 1)
            content2 = summary2.read_text(encoding='utf-8')
            self.assertIn('FAIL (`ci_timeout`)', content2)
            self.assertIn('run #654', content2)

    def test_workflows_wire_bounded_ci_gate_and_preserve_main_ci(self):
        deploy_home = (ROOT / '.github/workflows/deploy-home.yml').read_text(encoding='utf-8')
        self.assertIn('python3 scripts/require-main-ci.py', deploy_home)
        self.assertIn('--target "$GITHUB_REPOSITORY:$GITHUB_SHA"', deploy_home)
        self.assertIn('--target "JECT-Study/Ziper-5th-Infra:$INFRA_SHA"', deploy_home)
        self.assertIn('DEPLOY_FAILED_STAGE:', deploy_home)

        deploy_edge = (ROOT / '.github/workflows/deploy-edge.yml').read_text(encoding='utf-8')
        self.assertIn('python3 scripts/require-main-ci.py', deploy_edge)
        self.assertIn('--target "$GITHUB_REPOSITORY:$GITHUB_SHA"', deploy_edge)

        ci_yml = (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8')
        self.assertIn("cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}", ci_yml)


if __name__ == '__main__':
    unittest.main()
