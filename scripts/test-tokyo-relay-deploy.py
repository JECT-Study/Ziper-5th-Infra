#!/usr/bin/env python3
"""Unit tests for scripts/deploy-tokyo-relay.py (offline, zero GCP calls)."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import unittest

SCRIPT = Path(__file__).resolve().parent / 'deploy-tokyo-relay.py'
SPEC = importlib.util.spec_from_file_location('deploy_tokyo_relay', SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class FakeResponse:
    def __init__(self, status, headers, body=b'{}'):
        self.status = status
        self.headers = headers
        self._body = body

    def read(self, _n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FakeOpener:
    def __init__(self, responses):
        self.responses = responses
        self.urls = []

    def open(self, req, timeout=15):
        self.urls.append(req.full_url)
        for suffix, resp in self.responses.items():
            if req.full_url.endswith(suffix):
                return resp
        raise AssertionError(f'Unexpected URL: {req.full_url}')


class TokyoRelayDeployTests(unittest.TestCase):
    def base_args(self, **overrides):
        argv = [
            '--project', overrides.get('project', 'ziper-edge-relay'),
            '--region', overrides.get('region', 'asia-northeast1'),
            '--image', overrides.get('image', 'asia-northeast1-docker.pkg.dev/ziper-edge-relay/ziper-relay/ziper-edge-relay:v1'),
            '--upstream-origin', overrides.get('upstream_origin', 'https://api-ziper.joonamin.dev'),
            '--min-instances', str(overrides.get('min_instances', 0)),
            '--max-instances', str(overrides.get('max_instances', 2)),
        ]
        if overrides.get('client_ip_header'):
            argv += ['--client-ip-header', overrides['client_ip_header']]
        if overrides.get('proxy_secret_ref'):
            argv += ['--proxy-secret-ref', overrides['proxy_secret_ref']]
        return MOD.parse_args(argv)

    def test_rejects_ziper_production_and_invalid_boundaries(self):
        with self.assertRaises(MOD.Refused):
            MOD.validate_config(self.base_args(project='ziper-production',
                                               image='asia-northeast1-docker.pkg.dev/ziper-production/r/img:v1'))
        with self.assertRaises(MOD.Refused):
            MOD.validate_config(self.base_args(upstream_origin='http://api-ziper.joonamin.dev'))
        with self.assertRaises(MOD.Refused):
            MOD.validate_config(self.base_args(upstream_origin='https://api.invalid'))
        with self.assertRaises(MOD.Refused):
            MOD.validate_config(self.base_args(upstream_origin='https://api-ziper.joonamin.dev/readyz'))
        with self.assertRaises(MOD.Refused):
            MOD.validate_config(self.base_args(min_instances=1))
        with self.assertRaises(MOD.Refused):
            MOD.validate_config(self.base_args(max_instances=10))
        with self.assertRaises(MOD.Refused):
            MOD.validate_config(self.base_args(client_ip_header='X-Ziper-Client-Ip'))
        with self.assertRaises(MOD.Refused):
            MOD.validate_config(self.base_args(image='asia-northeast1-docker.pkg.dev/other-project/r/img:v1'))

    def test_deploy_creates_sa_service_and_5min_warmup_cron(self):
        cfg = MOD.validate_config(self.base_args(
            client_ip_header='X-Ziper-Client-Ip',
            proxy_secret_ref='ziper-relay-edge-secret:1',
        ))
        calls = []

        def fake_run(cmd, capture_output=True, timeout=300):
            calls.append(cmd)
            if cmd[1:4] == ['iam', 'service-accounts', 'describe']:
                return subprocess.CompletedProcess(cmd, 1, b'', b'NOT_FOUND')
            if cmd[1:4] == ['run', 'services', 'describe']:
                payload = json.dumps({'status': {'url': 'https://ziper-edge-relay-abc-an.a.run.app'}}).encode()
                return subprocess.CompletedProcess(cmd, 0, payload, b'')
            if cmd[1:4] == ['scheduler', 'jobs', 'describe']:
                return subprocess.CompletedProcess(cmd, 1, b'', b'NOT_FOUND')
            return subprocess.CompletedProcess(cmd, 0, b'{}', b'')

        opener = FakeOpener({
            '/_relay/healthz': FakeResponse(200, {'X-Ziper-Relay': 'asia-northeast1'}),
            '/readyz': FakeResponse(200, {
                'X-Ziper-Relay': 'asia-northeast1',
                'CF-Ray': 'abcdef1234567890-NRT',
                'CF-Placement': 'remote-ICN',
            }, b'{"secret_body_should_not_leak":true}'),
        })

        receipt = MOD.deploy(cfg, run=fake_run, opener=opener)
        self.assertEqual(receipt['project'], 'ziper-edge-relay')
        self.assertEqual(receipt['warmupCron']['action'], 'created')
        self.assertEqual(receipt['warmupCron']['schedule'], '*/5 * * * *')
        self.assertEqual(receipt['warmupCron']['targetPath'], '/_relay/healthz')
        self.assertEqual(receipt['verification']['cfRayColo'], 'NRT')
        self.assertEqual(receipt['verification']['cfPlacement'], 'remote-ICN')
        self.assertNotIn('secret_body_should_not_leak', json.dumps(receipt))

        deploy_cmd = next(c for c in calls if c[1:3] == ['run', 'deploy'])
        self.assertIn('--min-instances', deploy_cmd)
        self.assertIn('0', deploy_cmd)
        self.assertIn('--max-instances', deploy_cmd)
        self.assertIn('--no-cpu-boost', deploy_cmd)
        timeout_idx = deploy_cmd.index('--timeout')
        self.assertEqual(deploy_cmd[timeout_idx + 1], '60')
        self.assertIn('--set-secrets', deploy_cmd)

        cron_cmd = next(c for c in calls if c[1:4] == ['scheduler', 'jobs', 'create'])
        self.assertIn('https://ziper-edge-relay-abc-an.a.run.app/_relay/healthz', cron_cmd)
        self.assertIn('--attempt-deadline', cron_cmd)
        self.assertIn('15s', cron_cmd)
        self.assertIn('--max-retry-attempts', cron_cmd)
        self.assertIn('0', cron_cmd)

    def test_deploy_updates_existing_warmup_cron(self):
        cfg = MOD.validate_config(self.base_args())
        calls = []

        def fake_run(cmd, capture_output=True, timeout=300):
            calls.append(cmd)
            if cmd[1:4] == ['run', 'services', 'describe']:
                payload = json.dumps({'status': {'url': 'https://ziper-edge-relay-abc-an.a.run.app'}}).encode()
                return subprocess.CompletedProcess(cmd, 0, payload, b'')
            return subprocess.CompletedProcess(cmd, 0, b'{}', b'')

        receipt = MOD.deploy(cfg, run=fake_run, skip_verify=True)
        self.assertEqual(receipt['warmupCron']['action'], 'updated')
        self.assertTrue(any(c[1:4] == ['scheduler', 'jobs', 'update'] for c in calls))


if __name__ == '__main__':
    unittest.main()
