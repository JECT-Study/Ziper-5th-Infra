#!/usr/bin/env python3
"""Offline CLI and HTTP fixtures; these tests do not deploy to Google Cloud."""
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


deploy = load('cloud_run_deployer', 'deploy-cloud-run.py')
health = load('cloud_run_verifier', 'verify-cloud-run.py')
bootstrap = load('cloud_run_bootstrap', 'bootstrap-gcp-production.py')
SOURCE = 'a' * 40
REVISION = 'ziper-backup-s' + SOURCE
GHCR_DIGEST = 'sha256:' + 'b' * 64
AR_DIGEST = 'sha256:' + 'c' * 64
CONFIG = json.dumps({'os': 'linux', 'architecture': 'amd64',
                     'rootfs': {'type': 'layers', 'diff_ids': []}}).encode()
CONFIG_DIGEST = 'sha256:' + hashlib.sha256(CONFIG).hexdigest()


def manifest():
    return {'sourceSha': SOURCE, 'registryImage': 'ghcr.io/ject-study/ziper-server',
            'imageManifestDigest': GHCR_DIGEST, 'imageConfigDigest': CONFIG_DIGEST, 'jarSha256': 'd' * 64}


def mirror():
    return {**manifest(), 'artifactImage': deploy.AR_IMAGE, 'artifactManifestDigest': AR_DIGEST,
            'image': deploy.AR_IMAGE + '@' + AR_DIGEST}


def provider():
    versions = deploy.secret_versions(json.loads(deploy.SCHEDULE.read_text()))
    return {'metadata': {'annotations': {'run.googleapis.com/maxScale': '1', 'run.googleapis.com/minScale': '0'}},
            'spec': {'template': {'metadata': {'annotations': {
                'run.googleapis.com/cpu-throttling': 'true',
                'run.googleapis.com/startup-cpu-boost': 'true',
                'run.googleapis.com/execution-environment': 'gen2'}},
                'spec': {'containerConcurrency': 20, 'timeoutSeconds': 45, 'serviceAccountName': deploy.RUNTIME,
                         'volumes': [
                             {'name': 'config-volume-uniquename', 'secret': {'secretName': 'ziper-runtime-properties',
                              'items': [{'key': versions['ziper-runtime-properties'], 'path': 'application.properties'}]}},
                             {'name': 'ca-volume-uniquename', 'secret': {'secretName': 'ziper-db-ca',
                              'items': [{'key': versions['ziper-db-ca'], 'path': 'db-ca.pem'}]}}],
                         'containers': [
                    {'image': mirror()['image'], 'resources': {'limits': {'cpu': '1', 'memory': '1Gi'}},
                     'volumeMounts': [{'name': 'config-volume-uniquename', 'mountPath': '/run/ziper-config'},
                                      {'name': 'ca-volume-uniquename', 'mountPath': '/run/ziper'}],
                     'startupProbe': {'httpGet': {'path': '/readyz', 'port': 8080},
                                      'timeoutSeconds': 3, 'periodSeconds': 5, 'failureThreshold': 30},
                     'env': [{'name': k, 'value': v} for k, v in deploy.desired_env(SOURCE).items()]}]}}},
            'status': {'url': 'https://ziper-backup-45190721178.asia-southeast1.run.app',
                       'latestCreatedRevisionName': REVISION,
                       'latestReadyRevisionName': REVISION,
                       'traffic': [{'revisionName': REVISION, 'percent': 100}],
                       'conditions': [{'type': 'Ready', 'status': 'True'}]}}


def revision(digest=AR_DIGEST):
    template = provider()['spec']['template']
    return {**template, 'status': {'conditions': [{'type': 'Ready', 'status': 'True'}],
                       'imageDigest': deploy.AR_IMAGE + '@' + digest}}


@contextmanager
def fake_cli(*, existing=False, deny=False, mismatch=False):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        binary = root / 'bin'
        binary.mkdir()
        (root / 'config.json').write_bytes(CONFIG)
        if existing:
            (root / 'ar-present').write_text('yes')
        if deny:
            (root / 'deny').write_text('yes')
        if mismatch:
            (root / 'mismatch').write_text('yes')
        program = '''#!/usr/bin/env python3
import hashlib,io,json,os,pathlib,sys,tarfile
r=pathlib.Path(os.environ['FIXTURE_ROOT']);a=sys.argv[1:];name=pathlib.Path(sys.argv[0]).name
with (r/'commands').open('a') as f:f.write(json.dumps([name,*a])+'\\n')
if name=='gcloud':
 if a[:2]==['auth','print-access-token']:print('private-google-access-marker')
 elif a[:4]==['artifacts','docker','tags','list']:
  if (r/'deny').exists():sys.stderr.write('PERMISSION_DENIED private-response-marker');sys.exit(1)
  if not (r/'ar-present').exists():sys.stderr.write('NOT_FOUND missing package');sys.exit(1)
  image='asia-southeast1-docker.pkg.dev/ziper-production/ziper-releases/ziper-server'
  print(json.dumps([{'tag':'projects/p/locations/l/repositories/r/packages/i/tags/'+'a'*40,
                    'image':image,'version':'projects/p/locations/l/repositories/r/packages/i/versions/sha256:'+'c'*64}]))
else:
 if a[0]=='login':
  token=sys.stdin.read();d=pathlib.Path(os.environ['DOCKER_CONFIG']);d.mkdir(parents=True,exist_ok=True)
  (d/'config.json').write_text(token);(r/'auth-directory').write_text(str(d))
 elif a[0]=='push':
  (r/'ar-present').write_text('yes')
  with (r/'pushes').open('a') as f:f.write('push\\n')
 elif a[0]=='pull' and 'pkg.dev/' in a[-1]:(r/'active-ar').write_text('yes')
 elif a[0]=='save':
  c=(r/'config.json').read_bytes()
  if (r/'mismatch').exists() and (r/'active-ar').exists():c=c.replace(b'"amd64"',b'"arm64"')
  h=hashlib.sha256(c).hexdigest();m=json.dumps([{'Config':h+'.json','RepoTags':[a[1]],'Layers':[]}]).encode()
  with tarfile.open(fileobj=sys.stdout.buffer,mode='w|') as t:
   for n,b in [('manifest.json',m),(h+'.json',c)]:
    x=tarfile.TarInfo(n);x.size=len(b);t.addfile(x,io.BytesIO(b))
'''
        for name in ('docker', 'gcloud'):
            path = binary / name
            path.write_text(program)
            path.chmod(0o700)
        with patch.dict(os.environ, {'PATH': str(binary) + os.pathsep + os.environ['PATH'],
                                     'FIXTURE_ROOT': str(root), 'GITHUB_ACTOR': 'fixture-actor',
                                     'GHCR_TOKEN': 'private-ghcr-marker'}):
            yield root


class CloudRunDeployTests(unittest.TestCase):
    def test_sdk592_missing_revision_and_service_are_recognized_only_for_the_exact_read(self):
        for plural, singular, name in [('revisions', 'revision', REVISION), ('services', 'service', 'ziper-backup')]:
            args = ['gcloud', 'run', plural, 'describe', name, '--region', deploy.REGION]
            message = f'ERROR: (gcloud.run.{plural}.describe) Cannot find {singular} [{name}]\n'
            def run(command, **kwargs):
                return subprocess.CompletedProcess(command, 1, b'', message.encode())
            with self.subTest(kind=plural):
                self.assertIsNone(deploy.cli(args, missing=True, run=run))
                with self.assertRaises(deploy.Refused):
                    deploy.cli(args, run=run)
                with self.assertRaises(deploy.Refused):
                    deploy.cli([*args[:4], 'different-resource', *args[5:]], missing=True, run=run)

    def test_missing_does_not_swallow_permission_or_ambiguous_provider_errors(self):
        args = ['gcloud', 'run', 'revisions', 'describe', REVISION]
        for message in ['PERMISSION_DENIED NOT_FOUND fixture-private-marker',
                        'UNAUTHENTICATED NOT_FOUND fixture-private-marker',
                        f'ERROR: (gcloud.run.revisions.describe) Cannot find revision [{REVISION}]\nextra-private-marker',
                        'NOT_FOUND_IN_CACHE fixture-private-marker', 'fixture-private-marker']:
            def run(command, **kwargs):
                return subprocess.CompletedProcess(command, 1, b'', message.encode())
            with self.subTest(message=message), self.assertRaises(deploy.Refused) as error:
                deploy.cli(args, missing=True, run=run)
            self.assertNotIn('private-marker', str(error.exception))

    def test_private_verifier_cli_starts_and_rejects_missing_token_without_disclosure(self):
        script = str(Path(__file__).with_name('verify-cloud-run.py'))
        help_result = subprocess.run([sys.executable, script, '--help'], capture_output=True, text=True)
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn('--source', help_result.stdout)
        env = {key: value for key, value in os.environ.items() if key != 'CLOUD_RUN_ID_TOKEN'}
        result = subprocess.run([sys.executable, script, '--url', 'https://ziper-backup-fixture.run.app',
                                 '--source', SOURCE], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertIn('private ID token environment', result.stderr)

    def test_actual_cli_mirror_pins_both_digests_and_cleans_credentials(self):
        with fake_cli() as root:
            result = deploy.prepare(manifest(), root / 'release.json')
            self.assertEqual(result, mirror())
            calls = (root / 'commands').read_text()
            self.assertIn(manifest()['registryImage'] + '@' + GHCR_DIGEST, calls)
            self.assertIn(deploy.AR_IMAGE + '@' + AR_DIGEST, calls)
            self.assertNotIn('private-ghcr-marker', calls)
            self.assertNotIn('private-google-access-marker', calls)
            self.assertNotIn('private-', (root / 'release.json').read_text())
            self.assertFalse(Path((root / 'auth-directory').read_text()).exists())
            self.assertEqual((root / 'pushes').read_text().splitlines(), ['push'])
            deploy.prepare(manifest(), root / 'release.json')
            self.assertEqual((root / 'pushes').read_text().splitlines(), ['push'])

    def test_auth_failure_is_not_absence_and_never_pushes(self):
        with fake_cli(deny=True) as root:
            with self.assertRaises(deploy.Refused) as error:
                deploy.prepare(manifest(), root / 'release.json')
            self.assertNotIn('private-response-marker', str(error.exception))
            self.assertFalse((root / 'pushes').exists())
            self.assertFalse((root / 'release.json').exists())
            self.assertFalse(Path((root / 'auth-directory').read_text()).exists())

    def test_existing_mirror_with_wrong_config_is_refused_without_push(self):
        with fake_cli(existing=True, mismatch=True) as root:
            with self.assertRaises(deploy.Refused):
                deploy.prepare(manifest(), root / 'release.json')
            self.assertFalse((root / 'pushes').exists())
            self.assertFalse((root / 'release.json').exists())
            self.assertFalse(Path((root / 'auth-directory').read_text()).exists())

    def test_manifest_rejects_repository_digest_and_source_substitution(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mirror.json'
            for replacement in ({'artifactImage': 'attacker.test/image'},
                                {'artifactManifestDigest': 'latest'}, {'sourceSha': 'f' * 40},
                                {'image': deploy.AR_IMAGE + ':latest'}):
                path.write_text(json.dumps({**mirror(), **replacement}))
                with self.subTest(replacement=replacement), self.assertRaises(deploy.Refused):
                    deploy.read_mirror(path, SOURCE)

    def test_schedule_boundary_is_end_exclusive_and_has_no_override(self):
        for utc, allowed in [('2026-11-06T17:29:59+00:00', True),
                             ('2026-11-06T17:30:00+00:00', False),
                             ('2026-11-06T20:59:59+00:00', False),
                             ('2026-11-06T21:00:00+00:00', True)]:
            with self.subTest(utc=utc):
                self.assertEqual(deploy.deployment_allowed(datetime.fromisoformat(utc)), allowed)

    def test_schedule_blocks_before_provider_calls_and_rechecks_before_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'release.json'
            with patch.object(deploy, 'deployment_allowed', return_value=False), patch.object(deploy, 'gcloud') as api:
                with self.assertRaises(deploy.Refused): deploy.deploy(mirror(), output)
                api.assert_not_called()
            with patch.object(deploy, 'deployment_allowed', side_effect=[True, False]), patch.object(deploy, 'gcloud', return_value=None) as api:
                with self.assertRaises(deploy.Refused): deploy.deploy(mirror(), output)
                self.assertEqual(api.call_count, 2)

    def test_not_ready_previous_deployment_is_not_automatically_reissued(self):
        service = provider()
        service['status']['latestCreatedRevisionName'] = 'ziper-backup-00002-pending'
        with tempfile.TemporaryDirectory() as directory, patch.object(deploy, 'deployment_allowed', return_value=True), \
                patch.object(deploy, 'gcloud', side_effect=[None, json.dumps(service)]) as api:
            with self.assertRaises(deploy.Refused) as error:
                deploy.deploy(mirror(), Path(directory) / 'release.json')
            self.assertEqual(str(error.exception), 'preceding_deployment_not_ready_inspect_before_retry')
            self.assertEqual(api.call_count, 2)

    def test_terminally_failed_preceding_revision_can_be_superseded_by_new_source(self):
        previous_ready = 'ziper-backup-s' + '9' * 40
        previous_failed = 'ziper-backup-s' + '8' * 40
        service = provider()
        service['status'].update({
            'latestCreatedRevisionName': previous_failed,
            'latestReadyRevisionName': previous_ready,
            'traffic': [{'revisionName': previous_ready, 'percent': 100, 'latestRevision': True}],
            'conditions': [
                {'type': 'Ready', 'status': 'False', 'reason': 'HealthCheckContainerError'},
                {'type': 'ConfigurationsReady', 'status': 'False', 'reason': 'HealthCheckContainerError'},
                {'type': 'RoutesReady', 'status': 'False', 'reason': 'HealthCheckContainerError'},
            ],
        })
        failed_rev = revision()
        failed_rev['status']['conditions'] = [
            {'type': 'Ready', 'status': 'False', 'reason': 'HealthCheckContainerError',
             'message': 'private-log-link-marker'},
        ]
        with tempfile.TemporaryDirectory() as directory, patch.object(deploy, 'deployment_allowed', return_value=True), \
                patch.object(deploy, 'gcloud', side_effect=[
                    None, json.dumps(service), json.dumps(failed_rev), '{}',
                    json.dumps(provider()), json.dumps(revision()),
                ]) as api:
            result = deploy.deploy(mirror(), Path(directory) / 'release.json')
            self.assertEqual(result['revision'], REVISION)
            mutations = [call.args for call in api.call_args_list if call.args[:2] == ('run', 'deploy')]
            self.assertEqual(len(mutations), 1)
            self.assertEqual(api.call_args_list[2].args[:4], ('run', 'revisions', 'describe', previous_failed))

    def test_reconciling_or_unready_traffic_preceding_revision_is_still_refused(self):
        previous_ready = 'ziper-backup-s' + '9' * 40
        previous_created = 'ziper-backup-s' + '8' * 40

        def make_service(*, ready_status='False', config_status='False', traffic_ready=True,
                         latest_created=previous_created):
            service = provider()
            service['status'].update({
                'latestCreatedRevisionName': latest_created,
                'latestReadyRevisionName': previous_ready,
                'traffic': [{'revisionName': previous_ready if traffic_ready else previous_created, 'percent': 100}],
                'conditions': [
                    {'type': 'Ready', 'status': ready_status},
                    {'type': 'ConfigurationsReady', 'status': config_status},
                ],
            })
            return service

        reconciling_rev = revision()
        reconciling_rev['status']['conditions'] = [{'type': 'Ready', 'status': 'Unknown'}]

        cases = [
            ('reconciling_service', make_service(ready_status='Unknown'), []),
            ('config_ready_unknown', make_service(config_status='Unknown'), []),
            ('traffic_not_on_ready', make_service(traffic_ready=False), []),
            ('same_target_revision', make_service(latest_created=REVISION), []),
            ('reconciling_revision', make_service(), [json.dumps(reconciling_rev)]),
            ('missing_revision', make_service(), [None]),
        ]
        for label, service, extra_reads in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory, \
                    patch.object(deploy, 'deployment_allowed', return_value=True), \
                    patch.object(deploy, 'gcloud', side_effect=[None, json.dumps(service), *extra_reads]) as api:
                with self.assertRaises(deploy.Refused) as error:
                    deploy.deploy(mirror(), Path(directory) / 'release.json')
                self.assertEqual(str(error.exception), 'preceding_deployment_not_ready_inspect_before_retry')
                self.assertFalse(any(call.args[:2] == ('run', 'deploy') for call in api.call_args_list))

    def test_deploy_outcome_unknown_classifies_failed_revision_reason_without_disclosure(self):
        failed_rev = revision()
        failed_rev['status']['conditions'] = [
            {'type': 'Ready', 'status': 'False', 'reason': 'HealthCheckContainerError',
             'message': 'private-schema-validation-marker'},
        ]

        def fake_gcloud(*args, **kwargs):
            if args[:2] == ('run', 'deploy'):
                raise deploy.Refused('gcloud_run_deploy_ziper-backup_outcome_unknown')
            if args[:4] == ('run', 'revisions', 'describe', REVISION):
                if fake_gcloud.calls == 0:
                    fake_gcloud.calls += 1
                    return None
                return json.dumps(failed_rev)
            if args[:3] == ('run', 'services', 'describe'):
                return None
            raise AssertionError(f'unexpected gcloud call: {args}')

        fake_gcloud.calls = 0
        with tempfile.TemporaryDirectory() as directory, patch.object(deploy, 'deployment_allowed', return_value=True), \
                patch.object(deploy, 'gcloud', side_effect=fake_gcloud):
            with self.assertRaises(deploy.Refused) as error:
                deploy.deploy(mirror(), Path(directory) / 'release.json')
            self.assertEqual(str(error.exception), 'cloud_run_revision_failed_HealthCheckContainerError')
            self.assertNotIn('private-schema-validation-marker', str(error.exception))

    def test_deploy_home_workflow_deploys_home_before_cloud_run_backup(self):
        workflow = (Path(__file__).resolve().parent.parent / '.github/workflows/deploy-home.yml').read_text()
        deploy_pos = workflow.index('\n  deploy:\n')
        backup_pos = workflow.index('\n  backup:\n')
        notify_pos = workflow.index('\n  notify:\n')
        self.assertLess(deploy_pos, backup_pos)
        self.assertLess(backup_pos, notify_pos)
        deploy_block = workflow[deploy_pos:backup_pos]
        backup_block = workflow[backup_pos:notify_pos]
        self.assertIn('needs: publish', deploy_block)
        self.assertIn('scripts/verify-origin.ts', deploy_block)
        self.assertIn('name: home-origin-health-attempt-', deploy_block)
        self.assertIn('needs: [publish, deploy]', backup_block)
        self.assertIn("needs.publish.outputs.deferred == 'true' && needs.deploy.result == 'skipped'", backup_block)
        self.assertIn("needs.deploy.outputs.deferred != 'true'", backup_block)

    def test_ready_same_release_is_read_and_verified_without_redeployment(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(deploy, 'deployment_allowed', return_value=True), \
                patch.object(deploy, 'gcloud', side_effect=[json.dumps(revision()), json.dumps(provider())]) as api:
            result = deploy.deploy(mirror(), Path(directory) / 'release.json')
            self.assertEqual(result['imageDigest'], AR_DIGEST)
            self.assertEqual(result['revision'], REVISION)
            self.assertFalse(any(call.args[:2] == ('run', 'deploy') for call in api.call_args_list))

    def test_one_deploy_uses_secret_files_and_no_public_invocation_flag(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(deploy, 'deployment_allowed', return_value=True), \
                patch.object(deploy, 'gcloud', side_effect=[None, None, '{}', json.dumps(provider()), json.dumps(revision())]) as api:
            result = deploy.deploy(mirror(), Path(directory) / 'release.json')
            self.assertEqual(result['service'], 'ziper-backup')
            mutations = [call.args for call in api.call_args_list if call.args[:2] == ('run', 'deploy')]
            self.assertEqual(len(mutations), 1)
            args = mutations[0]
            self.assertIn('--cpu-throttling', args)
            self.assertIn('--cpu-boost', args)
            self.assertNotIn('--no-cpu-boost', args)
            self.assertIn('--timeout=45', args)
            self.assertIn('--max=1', args)
            self.assertIn('--min=0', args)
            self.assertIn('--revision-suffix=s' + SOURCE, args)
            self.assertFalse(any('allow-unauthenticated' in arg for arg in args))
            self.assertTrue(any('ziper-runtime-properties:' + deploy.pinned_secret_versions()['ziper-runtime-properties'] in arg for arg in args))
            self.assertTrue(any('SPRING_FLYWAY_ENABLED=false' in arg for arg in args))
            deployment_env = next(arg.removeprefix('--set-env-vars=') for arg in args
                                  if arg.startswith('--set-env-vars='))
            self.assertIn('APP_STORAGE_WORKERENABLED=false', deployment_env.split(','))

    def test_revision_requires_cpu_boost_and_45s_timeout(self):
        disabled_boost = revision()
        disabled_boost['metadata']['annotations']['run.googleapis.com/startup-cpu-boost'] = 'false'
        self.assertFalse(deploy.revision_matches(disabled_boost, mirror()))

        short_timeout = revision()
        short_timeout['spec']['timeoutSeconds'] = 30
        self.assertFalse(deploy.revision_matches(short_timeout, mirror()))

    def test_revision_requires_disabled_image_mirror_worker(self):
        for value in (None, 'true'):
            with self.subTest(value=value):
                changed = revision()
                env = changed['spec']['containers'][0]['env']
                env[:] = [entry for entry in env if entry['name'] != 'APP_STORAGE_WORKERENABLED']
                if value is not None:
                    env.append({'name': 'APP_STORAGE_WORKERENABLED', 'value': value})
                self.assertFalse(deploy.revision_matches(changed, mirror()))

    def test_new_revision_replaces_inherited_volumes_in_one_mutation(self):
        existing = provider()
        template = existing['spec']['template']['spec']
        template['volumes'] += [dict(volume, name=volume['name'] + '-orphan')
                                for volume in template['volumes'][:]]
        with tempfile.TemporaryDirectory() as directory, patch.object(deploy, 'deployment_allowed', return_value=True), \
                patch.object(deploy, 'gcloud', side_effect=[None, json.dumps(existing), '{}',
                                                          json.dumps(provider()), json.dumps(revision())]) as api:
            deploy.deploy(mirror(), Path(directory) / 'release.json')
            mutations = [call.args for call in api.call_args_list
                         if call.args[:2] == ('run', 'deploy') or 'update' in call.args]
            self.assertEqual(len(mutations), 1)
            self.assertIn('--clear-volumes', mutations[0])
            self.assertIn('--clear-volume-mounts', mutations[0])

    def test_ready_revision_must_match_pinned_artifact_digest(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(deploy, 'deployment_allowed', return_value=True), \
                patch.object(deploy, 'gcloud', side_effect=[json.dumps(revision(GHCR_DIGEST))]):
            with self.assertRaises(deploy.Refused) as error:
                deploy.deploy(mirror(), Path(directory) / 'release.json')
            self.assertEqual(str(error.exception), 'cloud_run_revision_image_mismatch')

    def test_existing_revision_drift_fails_without_deploying(self):
        changed = revision()
        changed['spec']['containers'][0]['env'][0]['value'] = 'wrong'
        with tempfile.TemporaryDirectory() as directory, patch.object(deploy, 'deployment_allowed', return_value=True), \
                patch.object(deploy, 'gcloud', return_value=json.dumps(changed)) as api:
            with self.assertRaises(deploy.Refused) as error:
                deploy.deploy(mirror(), Path(directory) / 'release.json')
            self.assertEqual(str(error.exception), 'immutable_revision_configuration_drift_requires_new_source')
            self.assertEqual(api.call_count, 1)

    def test_cloud_run_mounts_the_pinned_versions_from_production_policy(self):
        policy = json.loads(deploy.SCHEDULE.read_text())
        rotated = {**policy['secretVersions'], 'ziper-runtime-properties': '3', 'ziper-db-ca': '2'}
        with patch.object(deploy, 'pinned_secret_versions', return_value=rotated):
            flag = deploy.secret_flag()
            self.assertIn('ziper-runtime-properties:3', flag)
            self.assertIn('ziper-db-ca:2', flag)
            self.assertNotIn('ziper-home-migration-properties', flag)
            # A revision still mounting the previous version is drift, not an accepted state.
            self.assertFalse(deploy.revision_matches(revision(), mirror()))
            current = revision()
            for volume in current['spec']['volumes']:
                volume['secret']['items'][0]['key'] = rotated[volume['secret']['secretName']]
            self.assertTrue(deploy.revision_matches(current, mirror()))

    def test_missing_or_unpinned_secret_versions_refuse_deployment_flags(self):
        for versions in (None, {'ziper-runtime-properties': 'latest', 'ziper-db-ca': '1',
                                'ziper-home-migration-properties': '1'}):
            with self.subTest(versions=versions), tempfile.TemporaryDirectory() as directory:
                policy = Path(directory) / 'production.json'
                value = json.loads(deploy.SCHEDULE.read_text())
                value.pop('secretVersions')
                if versions:
                    value['secretVersions'] = versions
                policy.write_text(json.dumps(value))
                with patch.object(deploy, 'SCHEDULE', policy), self.assertRaises(SystemExit):
                    deploy.secret_flag()

    def test_revision_requires_exact_runtime_identity(self):
        for identity in (None, 'default', 'attacker@ziper-production.iam.gserviceaccount.com'):
            changed = revision()
            changed['spec']['serviceAccountName'] = identity
            with self.subTest(identity=identity):
                self.assertFalse(deploy.revision_matches(changed, mirror()))

    def test_secret_volume_drift_and_overlapping_mounts_are_rejected(self):
        def wrong_name(resource): resource['spec']['volumes'][0]['secret']['secretName'] = 'another-secret'
        def wrong_version(resource): resource['spec']['volumes'][0]['secret']['items'][0]['key'] = 'latest'
        def wrong_file(resource): resource['spec']['volumes'][0]['secret']['items'][0]['path'] = '../application.properties'
        def nested_mount(resource): resource['spec']['containers'][0]['volumeMounts'][0]['mountPath'] = '/run/ziper/config'
        def extra_mount(resource): resource['spec']['containers'][0]['volumeMounts'].append({'name': 'config-volume-uniquename', 'mountPath': '/etc'})
        def duplicate_volume(resource): resource['spec']['volumes'][1]['name'] = resource['spec']['volumes'][0]['name']
        def missing_item(resource): resource['spec']['volumes'][0]['secret']['items'] = []
        def optional(resource): resource['spec']['volumes'][0]['secret']['optional'] = True
        for mutation in (wrong_name, wrong_version, wrong_file, nested_mount, extra_mount, duplicate_volume, missing_item, optional):
            changed = revision()
            mutation(changed)
            with self.subTest(mutation=mutation.__name__):
                self.assertFalse(deploy.revision_matches(changed, mirror()))

    def test_same_project_secret_aliases_resolve_without_assuming_volume_names(self):
        changed = revision()
        changed['metadata']['annotations']['run.googleapis.com/secrets'] = (
            'properties-uuid:projects/45190721178/secrets/ziper-runtime-properties,'
            'ca-uuid:projects/ziper-production/secrets/ziper-db-ca')
        changed['spec']['volumes'][0]['secret']['secretName'] = 'properties-uuid'
        changed['spec']['volumes'][1]['secret']['secretName'] = 'ca-uuid'
        self.assertTrue(deploy.revision_matches(changed, mirror()))
        changed['metadata']['annotations']['run.googleapis.com/secrets'] = (
            'properties-uuid:projects/999999999/secrets/ziper-runtime-properties,'
            'ca-uuid:projects/ziper-production/secrets/ziper-db-ca')
        self.assertFalse(deploy.revision_matches(changed, mirror()))

    def test_unknown_or_unused_secret_alias_is_not_ignored(self):
        for aliases in ('unused:projects/45190721178/secrets/ziper-db-ca',
                        'bad:projects/45190721178/secrets/unknown',
                        'dup:projects/45190721178/secrets/ziper-db-ca,dup:projects/45190721178/secrets/ziper-db-ca'):
            changed = revision()
            changed['metadata']['annotations']['run.googleapis.com/secrets'] = aliases
            with self.subTest(aliases=aliases):
                self.assertFalse(deploy.revision_matches(changed, mirror()))

    def test_reconciling_revision_is_polled_read_only_then_reused(self):
        pending = revision()
        pending['status']['conditions'][0]['status'] = 'Unknown'
        elapsed = [0]
        with patch.object(deploy, 'gcloud', return_value=json.dumps(revision())) as api:
            result = deploy.wait_for_revision(pending, REVISION, mirror(), now=lambda: elapsed[0],
                                              sleep=lambda value: elapsed.__setitem__(0, elapsed[0] + value))
            self.assertTrue(deploy.is_ready(result))
            self.assertEqual(elapsed[0], 5)
            self.assertEqual(api.call_args.args[:3], ('run', 'revisions', 'describe'))

    def test_failed_revision_returns_only_reason_code_without_raw_message(self):
        failed = revision()
        failed['status']['conditions'][0] = {'type': 'Ready', 'status': 'False',
                                            'reason': 'HealthCheckFailed', 'message': 'private-db-url-marker'}
        with self.assertRaises(deploy.Refused) as error:
            deploy.wait_for_revision(failed, REVISION, mirror())
        self.assertEqual(str(error.exception), 'cloud_run_revision_failed_HealthCheckFailed')

    def test_reconciling_revision_deadline_never_issues_deploy(self):
        pending = revision()
        pending['status']['conditions'][0]['status'] = 'Unknown'
        clock = [0]
        with patch.object(deploy, 'gcloud', return_value=json.dumps(pending)) as api:
            with self.assertRaises(deploy.Refused) as error:
                deploy.wait_for_revision(pending, REVISION, mirror(), now=lambda: clock[0],
                    sleep=lambda value: clock.__setitem__(0, clock[0] + value), budget=12)
            self.assertEqual(str(error.exception), 'revision_still_reconciling_no_deploy_reissued')
            self.assertEqual(clock[0], 12)
            self.assertTrue(all(call.args[:3] == ('run', 'revisions', 'describe') for call in api.call_args_list))

    def test_deferred_cli_emits_output_without_claiming_provider_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'release.json'
            path.write_text(json.dumps(mirror()))
            output = root / 'outputs'
            stdout = io.StringIO()
            with patch.dict(os.environ, {'GITHUB_OUTPUT': str(output)}), \
                    patch.object(deploy, 'deployment_allowed', return_value=False), \
                    patch.object(sys, 'argv', ['deploy-cloud-run.py', 'deploy', '--source', SOURCE, '--release', str(path)]), \
                    patch.object(sys, 'stdout', stdout), patch.object(deploy, 'gcloud') as api:
                self.assertEqual(deploy.main(), 0)
                api.assert_not_called()
            self.assertEqual(output.read_text(), 'deferred=true\n')
            self.assertEqual(json.loads(stdout.getvalue())['result'], 'deferred')

    def test_health_real_http_fixture_checks_auth_negotiation_and_both_paths(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            code = 200
            extra = False
            wrong_release = False

            def do_GET(self):
                requests.append({'path': self.path, 'accept': self.headers.get('Accept'),
                                 'authorization': self.headers.get('Authorization'),
                                 'serverlessAuthorization': self.headers.get('X-Serverless-Authorization')})
                self.send_response(self.code)
                self.send_header('Content-Type', 'application/json' if self.headers.get('Accept') == 'application/json'
                                 else 'application/vnd.spring-boot.actuator.v3+json')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Ziper-Origin', 'cloudrun')
                self.send_header('X-Ziper-Release', 'b' * 40 if self.wrong_release else SOURCE)
                self.end_headers()
                self.wfile.write(json.dumps({'status': 'UP', **({'private': 'private-body-marker'} if self.extra else {})}).encode())

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = 'http://127.0.0.1:' + str(server.server_port)
                elapsed = []
                result = health.verify(url, SOURCE, 'private-id-token-marker' * 3, sleep=elapsed.append)
                self.assertTrue(result['ok'])
                self.assertEqual(len(requests), 6)
                self.assertEqual(elapsed, [10, 10])
                self.assertTrue(all(r['accept'] == 'application/json' for r in requests))
                self.assertTrue(all(r['serverlessAuthorization'].startswith('Bearer ') for r in requests))
                self.assertTrue(all(r['authorization'] is None for r in requests))
                self.assertNotIn('private-id-token-marker', json.dumps(result))
                for option, value in [('code', 403), ('extra', True), ('wrong_release', True)]:
                    setattr(Handler, option, value)
                    before = len(requests)
                    result = health.verify(url, SOURCE, 'private-id-token-marker' * 3, sleep=elapsed.append)
                    self.assertFalse(result['ok'])
                    self.assertEqual(len(requests), before + 1)
                    self.assertNotIn('private-body-marker', json.dumps(result))
                    setattr(Handler, option, 200 if option == 'code' else False)
            finally:
                server.shutdown()
                thread.join()


class PrivateHealthVerificationTests(unittest.TestCase):
    def ok(self, path):
        return {'path': path, 'ok': True, 'status': 200}

    def test_cold_start_timeout_and_503_recover_within_startup_timeout(self):
        clock = [0.0]
        sleeps = []
        seen_timeouts = []
        outcomes = iter([
            ('timeout', 60.0),
            ({'path': '/livez', 'ok': False, 'status': 503, 'reason': 'http_error', 'retryable': True}, 1.0),
            (self.ok('/livez'), 0.2), (self.ok('/readyz'), 0.2),
            (self.ok('/livez'), 0.1), (self.ok('/readyz'), 0.1),
            (self.ok('/livez'), 0.1), (self.ok('/readyz'), 0.1),
        ])

        def fake_check(url, path, source, token, *, timeout=30):
            seen_timeouts.append((path, timeout))
            outcome, duration = next(outcomes)
            clock[0] += duration
            if outcome == 'timeout':
                raise TimeoutError('raw-secret-must-not-leak')
            return outcome

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        report = health.verify('https://ziper-backup-test.a.run.app', SOURCE, 'private-id-token-marker' * 3,
                               checks=3, interval=10, timeout=60, startup_timeout=240, retry_interval=5,
                               check=fake_check, now=lambda: clock[0], sleep=fake_sleep)
        self.assertTrue(report['ok'])
        self.assertEqual(report['termination'], 'healthy')
        self.assertEqual(report['attempts'], 5)
        self.assertEqual(report['consecutiveSuccesses'], 3)
        self.assertEqual(len(report['samples']), 3)
        self.assertEqual(sleeps, [5, 5, 10, 10])
        self.assertTrue(all(pair == [self.ok('/livez'), self.ok('/readyz')] for pair in report['samples']))
        self.assertEqual(seen_timeouts[0], ('/livez', 60))
        self.assertEqual(report['events'][0]['reason'], 'private_health_timeout')
        self.assertTrue(report['events'][0]['retryable'])
        self.assertEqual(report['events'][1]['status'], 503)
        self.assertTrue(report['events'][1]['retryable'])
        serialized = json.dumps(report)
        self.assertNotIn('raw-secret-must-not-leak', serialized)
        self.assertNotIn('private-id-token-marker', serialized)

    def test_transient_failure_resets_consecutive_successes_and_samples(self):
        clock = [0.0]
        sleeps = []
        outcomes = iter([
            self.ok('/livez'), self.ok('/readyz'),
            self.ok('/livez'), self.ok('/readyz'),
            self.ok('/livez'), {'path': '/readyz', 'ok': False, 'status': 503, 'reason': 'http_error', 'retryable': True},
            self.ok('/livez'), self.ok('/readyz'),
            self.ok('/livez'), self.ok('/readyz'),
            self.ok('/livez'), self.ok('/readyz'),
        ])

        def fake_check(url, path, source, token, *, timeout=30):
            clock[0] += 0.5
            return next(outcomes)

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        report = health.verify('https://ziper-backup-test.a.run.app', SOURCE, 't' * 40,
                               checks=3, interval=10, timeout=60, startup_timeout=240, retry_interval=5,
                               check=fake_check, now=lambda: clock[0], sleep=fake_sleep)
        self.assertTrue(report['ok'])
        self.assertEqual(report['termination'], 'healthy')
        self.assertEqual(report['attempts'], 6)
        self.assertEqual(report['consecutiveSuccesses'], 3)
        self.assertEqual(len(report['samples']), 3)
        self.assertEqual(sleeps, [10, 10, 5, 10, 10])

    def test_non_retryable_errors_fail_fast_even_with_startup_timeout(self):
        cases = [
            ('http_401', {'path': '/livez', 'ok': False, 'status': 401, 'reason': 'http_error', 'retryable': False}, 'http_error'),
            ('http_403', {'path': '/livez', 'ok': False, 'status': 403, 'reason': 'http_error', 'retryable': False}, 'http_error'),
            ('http_500', {'path': '/livez', 'ok': False, 'status': 500, 'reason': 'http_error', 'retryable': False}, 'http_error'),
            ('contract', {'path': '/livez', 'ok': False, 'status': 200, 'reason': 'response_contract_invalid', 'retryable': False}, 'response_contract_invalid'),
            ('redirect', health.Refused('redirect_rejected'), 'redirect_rejected'),
            ('tls', URLError(ssl.SSLError('raw-tls-marker')), 'tls_error'),
            ('dns_permanent', URLError(socket.gaierror(socket.EAI_NONAME, 'raw-dns-marker')), 'private_health_request_failed'),
        ]
        for name, outcome, expected_reason in cases:
            with self.subTest(case=name):
                calls = []
                sleeps = []

                def fake_check(url, path, source, token, *, timeout=30):
                    calls.append(path)
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome

                report = health.verify('https://ziper-backup-test.a.run.app', SOURCE, 't' * 40,
                                       timeout=60, startup_timeout=240, retry_interval=5,
                                       check=fake_check, sleep=sleeps.append)
                self.assertFalse(report['ok'])
                self.assertEqual(report['termination'], 'non_retryable')
                self.assertEqual(report['reason'], expected_reason)
                self.assertEqual(calls, ['/livez'])
                self.assertEqual(sleeps, [])
                serialized = json.dumps(report)
                self.assertNotIn('raw-tls-marker', serialized)
                self.assertNotIn('raw-dns-marker', serialized)

    def test_default_fail_fast_mode_does_not_retry_transient_failures(self):
        calls = []
        sleeps = []

        def fake_check(url, path, source, token, *, timeout=30):
            calls.append(path)
            return {'path': path, 'ok': False, 'status': 503, 'reason': 'http_error', 'retryable': True}

        report = health.verify('https://ziper-backup-test.a.run.app', SOURCE, 't' * 40,
                               check=fake_check, sleep=sleeps.append)
        self.assertFalse(report['ok'])
        self.assertEqual(report['termination'], 'fail_fast')
        self.assertEqual(calls, ['/livez'])
        self.assertEqual(sleeps, [])

    def test_startup_deadline_bounds_last_request_timeout_and_sleep(self):
        clock = [0.0]
        sleeps = []
        seen_timeouts = []

        def fake_check(url, path, source, token, *, timeout=30):
            seen_timeouts.append(timeout)
            clock[0] += timeout
            raise TimeoutError()

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        report = health.verify('https://ziper-backup-test.a.run.app', SOURCE, 't' * 40,
                               checks=3, interval=10, timeout=60, startup_timeout=100, retry_interval=5,
                               check=fake_check, now=lambda: clock[0], sleep=fake_sleep)
        self.assertFalse(report['ok'])
        self.assertEqual(report['termination'], 'deadline')
        self.assertEqual(report['reason'], 'private_health_startup_deadline_exceeded')
        self.assertEqual(seen_timeouts, [60, 35.0])
        self.assertEqual(sleeps, [5])
        self.assertEqual(clock[0], 100.0)

    def test_final_success_at_exact_deadline_is_healthy(self):
        clock = [0.0]
        sleeps = []
        attempt = [0]

        def fake_check(url, path, source, token, *, timeout=30):
            if path == '/readyz':
                attempt[0] += 1
                if attempt[0] == 2:
                    clock[0] = 20.0
            return self.ok(path)

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        report = health.verify('https://ziper-backup-test.a.run.app', SOURCE, 't' * 40,
                               checks=2, interval=10, timeout=60, startup_timeout=20, retry_interval=5,
                               check=fake_check, now=lambda: clock[0], sleep=fake_sleep)
        self.assertTrue(report['ok'])
        self.assertEqual(report['termination'], 'healthy')
        self.assertEqual(report['consecutiveSuccesses'], 2)
        self.assertEqual(len(report['samples']), 2)

    def test_real_slow_http_server_times_out_then_recovers_and_writes_atomic_progress(self):
        counter = {'calls': 0}

        class SlowColdStartHandler(BaseHTTPRequestHandler):
            redirect = False

            def do_GET(self):
                counter['calls'] += 1
                if self.redirect:
                    self.send_response(302)
                    self.send_header('Location', 'https://example.invalid/')
                    self.end_headers()
                    return
                if counter['calls'] == 1:
                    time.sleep(0.45)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Ziper-Origin', 'cloudrun')
                self.send_header('X-Ziper-Release', SOURCE)
                self.end_headers()
                try:
                    self.wfile.write(json.dumps({'status': 'UP'}).encode())
                except BrokenPipeError:
                    pass

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), SlowColdStartHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = 'http://127.0.0.1:' + str(server.server_port)
                with tempfile.TemporaryDirectory() as directory:
                    output = Path(directory) / 'cloud-run-health.json'
                    snapshots = []

                    def save(report):
                        pending = output.with_name(output.name + '.next')
                        pending.write_text(json.dumps(report, indent=2) + '\n')
                        pending.replace(output)
                        snapshots.append(report['termination'])

                    report = health.verify(url, SOURCE, 'private-id-token-marker' * 3,
                                           checks=2, interval=0.01, timeout=0.15, startup_timeout=5,
                                           retry_interval=0.05, progress=save)
                    self.assertTrue(report['ok'])
                    self.assertEqual(report['termination'], 'healthy')
                    self.assertEqual(len(report['samples']), 2)
                    self.assertGreaterEqual(report['attempts'], 3)
                    self.assertEqual(report['events'][0]['reason'], 'private_health_timeout')
                    self.assertTrue(report['events'][0]['retryable'])
                    self.assertIn('running', snapshots)
                    self.assertEqual(snapshots[-1], 'healthy')
                    saved = json.loads(output.read_text())
                    self.assertEqual(saved, report)
                    self.assertNotIn('private-id-token-marker', output.read_text())

                    SlowColdStartHandler.redirect = True
                    before = counter['calls']
                    redirect_report = health.verify(url, SOURCE, 'private-id-token-marker' * 3,
                                                    checks=2, interval=0.01, timeout=1, startup_timeout=5,
                                                    retry_interval=0.05)
                    self.assertFalse(redirect_report['ok'])
                    self.assertEqual(redirect_report['termination'], 'non_retryable')
                    self.assertEqual(redirect_report['reason'], 'redirect_rejected')
                    self.assertEqual(counter['calls'], before + 1)
            finally:
                server.shutdown()
                thread.join()

    def test_deploy_home_workflow_configures_bounded_cloud_run_startup_timeout(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/deploy-home.yml').read_text()
        self.assertIn('timeout --signal=KILL 255s python3 scripts/verify-cloud-run.py', workflow)
        self.assertIn('--checks 3 --interval 10 --timeout 60', workflow)
        self.assertIn('--startup-timeout 240 --retry-interval 5', workflow)
        self.assertIn('--output dist/cloud-run-health.json', workflow)

    def test_cli_output_satisfies_paired_evidence_contract(self):
        paired = load('paired_evidence', 'verify-paired-evidence.py')
        root = Path(__file__).resolve().parents[1]
        evidence = root / 'docs/evidence/2026-11-07/resumed-paired'
        execution = json.loads((evidence / 'execution.json').read_text())
        source = execution['sourceSha']
        with tempfile.TemporaryDirectory() as directory:
            attempt_dir = Path(directory) / 'attempt'
            shutil.copytree(evidence / 'attempt-1', attempt_dir)
            output = attempt_dir / 'cloud-run-health-attempt-1/cloud-run-health.json'
            stdout = io.StringIO()
            with patch.dict(os.environ, {'CLOUD_RUN_ID_TOKEN': 'private-id-token-marker' * 3}), \
                    patch.object(sys, 'argv', [
                        'verify-cloud-run.py',
                        '--url', 'https://ziper-backup-test.a.run.app',
                        '--source', source,
                        '--checks', '3', '--interval', '1',
                        '--timeout', '60', '--startup-timeout', '240', '--retry-interval', '5',
                        '--output', str(output),
                    ]), \
                    patch.object(sys, 'stdout', stdout), \
                    patch.object(health, 'probe', side_effect=lambda url, path, src, tok, *, timeout=30: self.ok(path)), \
                    patch.object(health.time, 'sleep'):
                self.assertEqual(health.main(), 0)
            written = json.loads(output.read_text())
            self.assertEqual(written['termination'], 'healthy')
            self.assertEqual(written['consecutiveSuccesses'], 3)
            self.assertNotIn('private-id-token-marker', output.read_text())
            verified = paired.verify(attempt_dir, source, execution['infraSha'], str(execution['runId']), 1)
            self.assertTrue(verified['ok'])


class OidcTrustTests(unittest.TestCase):
    def trust(self, subject=None):
        return {'oidc': {'issuerUri': 'https://token.actions.githubusercontent.com'},
                'attributeMapping': bootstrap.OIDC_MAPPING,
                'attributeCondition': bootstrap.oidc_condition(subject or bootstrap.OIDC_SUBJECT)}

    def test_legacy_subject_is_migrated_without_removing_main_or_environment(self):
        with patch.object(bootstrap, 'run', side_effect=[self.trust(bootstrap.OIDC_LEGACY_SUBJECT), {}, self.trust()]) as command:
            bootstrap.ensure_wif_provider('ziper-github', 'ziper-server')
        update = command.call_args_list[1].args[0]
        self.assertIn('update-oidc', update)
        self.assertIn('--attribute-condition=' + self.trust()['attributeCondition'], update)
        self.assertIn("assertion.ref == 'refs/heads/main'", update[-1])
        self.assertIn('@1440603337:environment:production', update[-1])

    def test_matching_trust_is_only_read(self):
        with patch.object(bootstrap, 'run', side_effect=[self.trust(), self.trust()]) as command:
            bootstrap.ensure_wif_provider('ziper-github', 'ziper-server')
        self.assertTrue(all('describe' in call.args[0] for call in command.call_args_list))

    def test_unknown_condition_or_issuer_is_not_overwritten(self):
        for field in ('condition', 'issuer'):
            with self.subTest(field=field):
                trust = self.trust()
                if field == 'condition':
                    trust['attributeCondition'] += " && assertion.environment == 'production'"
                else:
                    trust['oidc']['issuerUri'] = 'https://unexpected.invalid'
                with patch.object(bootstrap, 'run', return_value=trust) as command:
                    with self.assertRaises(SystemExit):
                        bootstrap.ensure_wif_provider('ziper-github', 'ziper-server')
                self.assertEqual(command.call_count, 1)

    def test_update_requires_matching_provider_readback(self):
        with patch.object(bootstrap, 'run', side_effect=[self.trust(bootstrap.OIDC_LEGACY_SUBJECT), {}, self.trust(bootstrap.OIDC_LEGACY_SUBJECT)]):
            with self.assertRaises(SystemExit):
                bootstrap.ensure_wif_provider('ziper-github', 'ziper-server')


class SecretSourceTests(unittest.TestCase):
    def test_import_splits_migrator_credentials_out_of_the_shared_runtime_secret(self):
        shared, migration = bootstrap.runtime_bundles(
            '# comment\nDB_PASSWORD="fixture-runtime"\nMIGRATION_PASSWORD=fixture-migrator\nJWT_ISSUER=ziper-server\n')
        self.assertEqual(shared, b'DB_PASSWORD=fixture-runtime\nJWT_ISSUER=ziper-server\n')
        self.assertEqual(migration, b'MIGRATION_PASSWORD=fixture-migrator\n')
        with self.assertRaises(SystemExit):
            bootstrap.runtime_bundles('DB_PASSWORD=fixture-runtime\n')

    def test_cloud_run_runtime_cannot_read_the_home_migrator_secret(self):
        self.assertEqual(bootstrap.SECRET_READERS['ziper-home-migration-properties'], (bootstrap.CONFIG_READER,))
        for name in ('ziper-runtime-properties', 'ziper-db-ca'):
            self.assertEqual(set(bootstrap.SECRET_READERS[name]), {bootstrap.RUNTIME, bootstrap.CONFIG_READER})
        self.assertEqual(set(bootstrap.SECRET_READERS), set(deploy.secret_versions(json.loads(deploy.SCHEDULE.read_text()))))

    def test_without_import_an_empty_secret_is_refused_and_nothing_is_uploaded(self):
        with patch.object(bootstrap, 'run', side_effect=[{'name': 'existing'}, []]) as command:
            with self.assertRaises(SystemExit):
                bootstrap.ensure_secret('ziper-home-migration-properties')
        self.assertFalse(any('add' in call.args[0] and 'versions' in call.args[0] for call in command.call_args_list))


if __name__ == '__main__':
    unittest.main()
